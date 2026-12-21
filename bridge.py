#!/usr/bin/env python3
"""Antigravity Sidecar：
1. 监听 inbox/*.json 并通过官方 agentapi send-message --as-user 静默投递至白名单桌面会话；
2. 增量监听白名单会话的 transcript.jsonl，将新回复实时落盘到 outbox/（latest.json / events.jsonl / state.json）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time

from config_loader import (
    UUID_RE,
    get_allowed_conversations,
    get_app_data_dir,
    get_data_dir,
    get_poll_interval_ms,
    load_raw_config,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

CFG = load_raw_config()
ALLOWED_CONVERSATIONS = get_allowed_conversations(CFG)
APP_DATA_DIR = get_app_data_dir()
DATA_DIR = get_data_dir(CFG)
POLL_SECONDS = get_poll_interval_ms(CFG) / 1000.0

INBOX = DATA_DIR / "inbox"
DONE = DATA_DIR / "done"
FAILED = DATA_DIR / "failed"
OUTBOX = DATA_DIR / "outbox"
for d in (INBOX, DONE, FAILED, OUTBOX):
    d.mkdir(parents=True, exist_ok=True)

OUTBOX_LATEST = OUTBOX / "latest.json"
OUTBOX_EVENTS = OUTBOX / "events.jsonl"
OUTBOX_STATE = OUTBOX / "state.json"

MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(f"[{now_iso()}] {msg}", flush=True)


def atomic_write_json(path: pathlib.Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def resolve_agentapi() -> list[str]:
    found = shutil.which("agentapi")
    if found:
        return [found]
    exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE")
    if exe and pathlib.Path(exe).exists():
        return [exe, "agentapi"]
    raise RuntimeError("未找到 agentapi 可执行文件（请确认本脚本由 Antigravity Sidecar 启动）")


def write_receipt(target_dir: pathlib.Path, stem: str, payload: dict) -> None:
    atomic_write_json(target_dir / f"{stem}.receipt.json", payload)


def lookup_full_content(logs_dir: pathlib.Path, step_index: int, fallback: str) -> str:
    full_path = logs_dir / "transcript_full.jsonl"
    if not full_path.exists():
        return fallback
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if f'"step_index":{step_index}' not in line and f'"step_index": {step_index}' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("step_index") == step_index and isinstance(obj.get("content"), str):
                    return obj["content"]
    except OSError:
        pass
    return fallback


def parse_reply_event(conv_id: str, logs_dir: pathlib.Path, obj: dict) -> dict | None:
    if obj.get("source") != "MODEL" or obj.get("type") != "PLANNER_RESPONSE" or obj.get("status") != "DONE":
        return None
    content = obj.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    step_index = obj.get("step_index")
    if not isinstance(step_index, int):
        return None
    truncated = obj.get("truncated_fields") or []
    if isinstance(truncated, list) and "content" in truncated:
        content = lookup_full_content(logs_dir, step_index, content)
    has_tool_calls = bool(obj.get("tool_calls"))
    return {
        "conversation_id": conv_id,
        "step_index": step_index,
        "next_after_step": step_index,
        "is_final": not has_tool_calls,
        "has_tool_calls": has_tool_calls,
        "created_at": obj.get("created_at", ""),
        "recorded_at": now_iso(),
        "content": content,
    }


def load_outbox_state() -> dict[str, dict]:
    if not OUTBOX_STATE.exists():
        return {}
    try:
        data = json.loads(OUTBOX_STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def seed_conversation_state(conv_id: str, logs_dir: pathlib.Path) -> tuple[dict, dict | None]:
    tpath = logs_dir / "transcript.jsonl"
    if not tpath.exists():
        return {"offset": 0, "last_step_index": -1, "last_final_step_index": -1}, None
    last_step = -1
    last_final_step = -1
    latest_final_event: dict | None = None
    data = tpath.read_bytes()
    for raw_line in data.splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        si = obj.get("step_index")
        if isinstance(si, int) and si > last_step:
            last_step = si
        ev = parse_reply_event(conv_id, logs_dir, obj)
        if ev and ev["is_final"] and ev["step_index"] >= last_final_step:
            last_final_step = ev["step_index"]
            latest_final_event = ev
    return {
        "offset": len(data),
        "last_step_index": last_step,
        "last_final_step_index": last_final_step,
    }, latest_final_event


def watch_outbox() -> None:
    state = load_outbox_state()
    state_dirty = False
    for conv_id in sorted(ALLOWED_CONVERSATIONS):
        if conv_id not in state:
            logs_dir = APP_DATA_DIR / "brain" / conv_id / ".system_generated" / "logs"
            conv_state, latest_ev = seed_conversation_state(conv_id, logs_dir)
            state[conv_id] = conv_state
            state_dirty = True
            if latest_ev is not None and not OUTBOX_LATEST.exists():
                atomic_write_json(OUTBOX_LATEST, latest_ev)
            log(
                f"OUTBOX seed {conv_id} offset={conv_state['offset']} "
                f"last_step={conv_state['last_step_index']} last_final={conv_state['last_final_step_index']}"
            )
    if state_dirty:
        atomic_write_json(OUTBOX_STATE, state)

    while True:
        try:
            dirty = False
            for conv_id in sorted(ALLOWED_CONVERSATIONS):
                logs_dir = APP_DATA_DIR / "brain" / conv_id / ".system_generated" / "logs"
                tpath = logs_dir / "transcript.jsonl"
                if not tpath.exists():
                    continue
                st = state.setdefault(conv_id, {"offset": 0, "last_step_index": -1, "last_final_step_index": -1})
                size = tpath.stat().st_size
                offset = int(st.get("offset", 0))
                if size < offset:
                    offset = 0
                    st["offset"] = 0
                    dirty = True
                if size == offset:
                    continue
                with tpath.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                last_nl = chunk.rfind(b"\n")
                if last_nl == -1:
                    continue
                complete = chunk[: last_nl + 1]
                st["offset"] = offset + len(complete)
                dirty = True
                last_step = int(st.get("last_step_index", -1))
                last_final_step = int(st.get("last_final_step_index", -1))

                for raw_line in complete.splitlines():
                    if not raw_line.strip():
                        continue
                    try:
                        obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    si = obj.get("step_index")
                    if not isinstance(si, int) or si <= last_step:
                        continue
                    last_step = si
                    ev = parse_reply_event(conv_id, logs_dir, obj)
                    if ev is None:
                        continue
                    with OUTBOX_EVENTS.open("a", encoding="utf-8") as ef:
                        ef.write(json.dumps(ev, ensure_ascii=False) + "\n")
                    if ev["is_final"] and ev["step_index"] > last_final_step:
                        last_final_step = ev["step_index"]
                        atomic_write_json(OUTBOX_LATEST, ev)
                    log(
                        f"OUTBOX reply conv={conv_id} step={ev['step_index']} "
                        f"final={ev['is_final']} len={len(ev['content'])}"
                    )

                st["last_step_index"] = last_step
                st["last_final_step_index"] = last_final_step

            if dirty:
                atomic_write_json(OUTBOX_STATE, state)
        except Exception as e:
            log(f"OUTBOX ERROR: {e}")
        time.sleep(POLL_SECONDS)


def process_file(f: pathlib.Path, retries: dict[str, int]) -> None:
    stem = f.stem
    try:
        raw = f.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (json.JSONDecodeError, PermissionError, OSError) as e:
        key = str(f)
        cnt = retries.get(key, 0) + 1
        retries[key] = cnt
        if cnt < 4:
            return
        retries.pop(key, None)
        receipt = {
            "status": "failed",
            "reason": f"读取/解析 JSON 失败: {e}",
            "time": now_iso(),
        }
        write_receipt(FAILED, stem, receipt)
        shutil.move(str(f), str(FAILED / f.name))
        log(f"FAIL {f.name}: {receipt['reason']}")
        return

    retries.pop(str(f), None)
    try:
        if not isinstance(data, dict):
            raise ValueError("JSON 顶层必须是对象")
        conv_id = str(data.get("conversation_id", "")).strip().lower()
        text = data.get("text", "")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text 必须为非空字符串")
        if not UUID_RE.match(conv_id) or conv_id not in ALLOWED_CONVERSATIONS:
            raise ValueError(
                f"conversation_id 不在白名单中: {conv_id}（请核对 config.json 中的 allowed_conversations）"
            )

        as_user = bool(data.get("as_user", True))
        model = data.get("model")
        title = data.get("title")

        cmd = resolve_agentapi() + ["send-message"]
        if isinstance(title, str) and title.strip():
            cmd.append(f"--title={title.strip()[:120]}")
        if as_user:
            cmd.append("--as-user")
            if isinstance(model, str) and model.strip():
                if not MODEL_RE.match(model.strip()):
                    raise ValueError(f"非法 model 参数: {model}")
                cmd.append(f"--model={model.strip()}")
        cmd += ["--", conv_id, text]

        log(f"SEND {f.name} -> {conv_id} (as_user={as_user}, len={len(text)})")
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            shell=False,
        )
        receipt = {
            "status": "ok" if res.returncode == 0 else "failed",
            "conversation_id": conv_id,
            "as_user": as_user,
            "returncode": res.returncode,
            "stdout": (res.stdout or "").strip(),
            "stderr": (res.stderr or "").strip(),
            "time": now_iso(),
        }
        target_dir = DONE if res.returncode == 0 else FAILED
        write_receipt(target_dir, stem, receipt)
        shutil.move(str(f), str(target_dir / f.name))
        log(f"{'OK' if res.returncode == 0 else 'FAIL'} {f.name} rc={res.returncode} err={receipt['stderr'][:200]}")
    except Exception as e:
        receipt = {
            "status": "failed",
            "reason": str(e),
            "time": now_iso(),
        }
        write_receipt(FAILED, stem, receipt)
        if f.exists():
            shutil.move(str(f), str(FAILED / f.name))
        log(f"FAIL {f.name}: {e}")


def main() -> None:
    if not ALLOWED_CONVERSATIONS:
        log("WARNING: allowed_conversations 为空！请在 config.json 中填写至少一个有效的 Antigravity 会话 ID。")
    log(
        f"Muse inbox bridge started. data_dir={DATA_DIR} agentapi={shutil.which('agentapi')} "
        f"allowed={sorted(ALLOWED_CONVERSATIONS)}"
    )
    watcher = threading.Thread(target=watch_outbox, name="outbox-watcher", daemon=True)
    watcher.start()

    retries: dict[str, int] = {}
    while True:
        try:
            for f in sorted(INBOX.glob("*.json")):
                process_file(f, retries)
        except Exception as e:
            log(f"LOOP ERROR: {e}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
