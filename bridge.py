#!/usr/bin/env python3
"""Antigravity Sidecar v2.0（Muse 双向可靠桥接守护进程）：
1. 热加载 config.json 白名单与多频道配置（无需重启即可新增/切换会话）；
2. 消费 inbox/*.json，经官方 agentapi send-message --as-user 静默投递，内置指数退避重试 + transcript 增长核验；
3. 增量监听白名单会话 transcript.jsonl 写入 outbox/（修复日志截断压缩后漏重置步号问题）；
4. 健康心跳 bridge.health.json + 离线待办看门狗（自动回收超时租约并触发防骚扰离线唤醒提醒）。
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import bridge_common as bc  # noqa: E402
import config_loader as cl  # noqa: E402

BRIDGE_VERSION = "2.0"
DATA_DIR = cl.get_data_dir()
INBOX = DATA_DIR / "inbox"
DONE = DATA_DIR / "done"
FAILED = DATA_DIR / "failed"
OUTBOX = DATA_DIR / "outbox"
OUTBOX_BY_CONV = OUTBOX / "by_conv"
for d in (INBOX, DONE, FAILED, OUTBOX, OUTBOX_BY_CONV):
    d.mkdir(parents=True, exist_ok=True)

OUTBOX_LATEST = OUTBOX / "latest.json"
OUTBOX_EVENTS = OUTBOX / "events.jsonl"
OUTBOX_STATE = OUTBOX / "state.json"
HEALTH_FILE = DATA_DIR / "bridge.health.json"

MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
RETRY_BACKOFFS = (0.8, 2.0, 4.0)
OFFLINE_WAKE_GRACE_SEC = 12.0

STARTED_AT = bc.now_iso()
STATS_LOCK = threading.Lock()
STATS = {
    "sent_ok": 0,
    "sent_fail": 0,
    "retry_attempts": 0,
    "verified_in_transcript": 0,
    "outbox_replies": 0,
    "offline_wake_alerts": 0,
    "last_send_at": "",
    "last_reply_at": "",
}

CFG_LOCK = threading.Lock()
_CFG_MTIME = -1.0
_DEF_CH = "main"
_CH_MAP: dict[str, dict[str, str]] = {}
_ALLOWED: set[str] = set()
_DEF_CONV = ""
_POLL_S = 0.4


def log(msg: str) -> None:
    print(f"[{bc.now_iso()}] {msg}", flush=True)


def get_config_snapshot() -> tuple[str, dict[str, dict[str, str]], set[str], str, float]:
    global _CFG_MTIME, _DEF_CH, _CH_MAP, _ALLOWED, _DEF_CONV, _POLL_S
    mt = cl.config_mtime()
    if mt != _CFG_MTIME:
        with CFG_LOCK:
            if mt != _CFG_MTIME:
                try:
                    raw_cfg = cl.load_raw_config()
                    _DEF_CH, _CH_MAP = cl.get_channels_map(raw_cfg)
                    _ALLOWED = cl.get_allowed_conversations(raw_cfg)
                    _DEF_CONV = cl.get_default_conversation_id(raw_cfg, required=False)
                    _POLL_S = max(0.1, cl.get_poll_interval_ms(raw_cfg) / 1000.0)
                    _CFG_MTIME = mt
                    log(f"RELOAD config default={_DEF_CH} channels={list(_CH_MAP.keys())} allowed={len(_ALLOWED)}")
                except Exception as e:
                    log(f"CONFIG RELOAD ERROR: {e}")
    with CFG_LOCK:
        return _DEF_CH, dict(_CH_MAP), set(_ALLOWED), _DEF_CONV, _POLL_S


def resolve_agentapi() -> list[str]:
    exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE")
    if exe and pathlib.Path(exe).exists():
        return [exe, "agentapi"]
    found = shutil.which("agentapi")
    if found:
        if os.name == "nt" and found.lower().endswith((".bat", ".cmd")):
            try:
                bat_text = pathlib.Path(found).read_text(encoding="utf-8", errors="replace")
                m = re.search(r'"([^"]+\.exe)"\s+agentapi', bat_text, flags=re.IGNORECASE)
                if m and pathlib.Path(m.group(1)).exists():
                    return [m.group(1), "agentapi"]
            except OSError:
                pass
        return [found]
    raise RuntimeError("未找到 agentapi 可执行文件（确认本脚本由 Antigravity Sidecar 启动）")


def write_receipt(target_dir: pathlib.Path, stem: str, payload: dict) -> None:
    bc.atomic_write_json(target_dir / f"{stem}.receipt.json", payload)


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
        content = bc.lookup_full_content(logs_dir, step_index, content)
    has_tool_calls = bool(obj.get("tool_calls"))
    return {
        "conversation_id": conv_id,
        "step_index": step_index,
        "next_after_step": step_index,
        "is_final": not has_tool_calls,
        "has_tool_calls": has_tool_calls,
        "created_at": obj.get("created_at", ""),
        "recorded_at": bc.now_iso(),
        "content": content,
    }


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
    state = bc.read_json_safe(OUTBOX_STATE) or {}
    while True:
        try:
            _, _, allowed, default_conv, poll_s = get_config_snapshot()
            dirty = False
            for conv_id in sorted(allowed):
                logs_dir = bc.logs_dir_for(conv_id)
                tpath = logs_dir / "transcript.jsonl"
                if conv_id not in state:
                    conv_state, latest_ev = seed_conversation_state(conv_id, logs_dir)
                    state[conv_id] = conv_state
                    dirty = True
                    if latest_ev is not None:
                        conv_latest = OUTBOX_BY_CONV / f"{conv_id}.latest.json"
                        if not conv_latest.exists():
                            bc.atomic_write_json(conv_latest, latest_ev)
                        if conv_id == default_conv and not OUTBOX_LATEST.exists():
                            bc.atomic_write_json(OUTBOX_LATEST, latest_ev)
                    log(
                        f"OUTBOX seed {conv_id} offset={conv_state['offset']} "
                        f"last_step={conv_state['last_step_index']} last_final={conv_state['last_final_step_index']}"
                    )

                if not tpath.exists():
                    continue
                st = state.setdefault(conv_id, {"offset": 0, "last_step_index": -1, "last_final_step_index": -1})
                size = tpath.stat().st_size
                offset = int(st.get("offset", 0))
                if size < offset:
                    log(f"OUTBOX reset after truncate conv={conv_id} old_offset={offset} new_size={size}")
                    offset = 0
                    st["offset"] = 0
                    st["last_step_index"] = -1
                    st["last_final_step_index"] = -1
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
                        bc.atomic_write_json(OUTBOX_BY_CONV / f"{conv_id}.latest.json", ev)
                        if conv_id == default_conv:
                            bc.atomic_write_json(OUTBOX_LATEST, ev)
                    with STATS_LOCK:
                        STATS["outbox_replies"] += 1
                        STATS["last_reply_at"] = bc.now_iso()
                    log(f"OUTBOX reply conv={conv_id} step={ev['step_index']} final={ev['is_final']} len={len(ev['content'])}")

                st["last_step_index"] = last_step
                st["last_final_step_index"] = last_final_step

            if dirty:
                bc.atomic_write_json(OUTBOX_STATE, state)
        except Exception as e:
            log(f"OUTBOX ERROR: {e}")
            poll_s = 0.5
        time.sleep(poll_s)


def health_and_wake_watchdog() -> None:
    while True:
        try:
            def_ch, ch_map, _, _, _ = get_config_snapshot()
            for ch in ch_map:
                dirs = bc.queue_dirs_for(ch)
                bc.reclaim_expired_leases(dirs)
                pending_files = sorted(dirs["pending"].glob("*.json"), key=lambda p: p.name)
                if not pending_files:
                    continue
                if bc.inspect_channel_listener(ch, dirs)["online"]:
                    continue
                now = bc.now_ts()
                for pf in pending_files:
                    try:
                        age = now - pf.stat().st_mtime
                    except OSError:
                        continue
                    if age < OFFLINE_WAKE_GRACE_SEC:
                        continue
                    task = bc.read_json_safe(pf) or {}
                    if str(task.get("type", "")).lower() == "stop":
                        continue
                    tid = str(task.get("task_id") or pf.stem)
                    title = str(task.get("title") or "Pending task")
                    if bc.maybe_notify_offline_wake(ch, tid, title):
                        with STATS_LOCK:
                            STATS["offline_wake_alerts"] += 1
                        log(f"WAKE_ALERT channel={ch} task_id={tid} age={age:.1f}s")

            with STATS_LOCK:
                stats_copy = dict(STATS)
            bc.atomic_write_json(
                HEALTH_FILE,
                {
                    "version": BRIDGE_VERSION,
                    "pid": os.getpid(),
                    "started_at": STARTED_AT,
                    "heartbeat_at": bc.now_iso(),
                    "heartbeat_ts": bc.now_ts(),
                    "default_channel": def_ch,
                    "channels": {k: v["conversation_id"] for k, v in ch_map.items()},
                    "agentapi": shutil.which("agentapi") or os.environ.get("ANTIGRAVITY_AGENTAPI_EXE") or "",
                    "stats": stats_copy,
                },
            )
        except Exception as e:
            log(f"WATCHDOG ERROR: {e}")
        time.sleep(5.0)


def transcript_size(conv_id: str) -> int:
    tpath = bc.logs_dir_for(conv_id) / "transcript.jsonl"
    try:
        return tpath.stat().st_size if tpath.exists() else 0
    except OSError:
        return 0


def wait_transcript_growth(conv_id: str, pre_size: int, timeout_s: float = 2.5) -> tuple[bool, int]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        cur = transcript_size(conv_id)
        if cur > pre_size:
            return True, cur - pre_size
        time.sleep(0.2)
    cur = transcript_size(conv_id)
    return (cur > pre_size), max(0, cur - pre_size)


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
        receipt = {"status": "failed", "reason": f"读取/解析 JSON 失败: {e}", "time": bc.now_iso()}
        write_receipt(FAILED, stem, receipt)
        shutil.move(str(f), str(FAILED / f.name))
        with STATS_LOCK:
            STATS["sent_fail"] += 1
        log(f"FAIL {f.name}: {receipt['reason']}")
        return

    retries.pop(str(f), None)
    try:
        _, ch_map, allowed, _, _ = get_config_snapshot()
        if not isinstance(data, dict):
            raise ValueError("JSON 顶层必须是对象")
        conv_id = str(data.get("conversation_id", "")).strip().lower()
        if conv_id in ch_map:
            conv_id = ch_map[conv_id]["conversation_id"]
        text = data.get("text", "")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text 必须为非空字符串")
        if not cl.UUID_RE.match(conv_id) or conv_id not in allowed:
            raise ValueError(f"conversation_id 不在白名单中: {conv_id}（请检查 config.json 的 channels 或 allowed_conversations）")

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

        pre_size = transcript_size(conv_id)
        log(f"SEND {f.name} -> {conv_id} (as_user={as_user}, len={len(text)})")

        last_res: subprocess.CompletedProcess[str] | None = None
        last_err = ""
        attempts = 0
        for idx in range(len(RETRY_BACKOFFS) + 1):
            attempts = idx + 1
            try:
                res = subprocess.run(
                    cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, shell=False
                )
                last_res = res
                if res.returncode == 0:
                    break
                last_err = (res.stderr or res.stdout or "").strip()
            except subprocess.TimeoutExpired as te:
                last_res = None
                last_err = f"agentapi timeout: {te}"
            if idx < len(RETRY_BACKOFFS):
                backoff = RETRY_BACKOFFS[idx]
                with STATS_LOCK:
                    STATS["retry_attempts"] += 1
                log(f"RETRY {f.name} attempt={attempts} backoff={backoff}s err={last_err[:140]}")
                time.sleep(backoff)

        ok = last_res is not None and last_res.returncode == 0
        verified, delta_bytes = wait_transcript_growth(conv_id, pre_size, timeout_s=2.5) if ok else (False, 0)
        receipt = {
            "status": "ok" if ok else "failed",
            "bridge_version": BRIDGE_VERSION,
            "conversation_id": conv_id,
            "as_user": as_user,
            "attempts": attempts,
            "returncode": last_res.returncode if last_res is not None else -1,
            "verified_in_transcript": verified,
            "transcript_delta_bytes": delta_bytes,
            "stdout": (last_res.stdout or "").strip() if last_res is not None else "",
            "stderr": (last_res.stderr or "").strip() if last_res is not None else last_err,
            "time": bc.now_iso(),
        }
        target_dir = DONE if ok else FAILED
        write_receipt(target_dir, stem, receipt)
        shutil.move(str(f), str(target_dir / f.name))
        with STATS_LOCK:
            if ok:
                STATS["sent_ok"] += 1
                STATS["last_send_at"] = bc.now_iso()
                if verified:
                    STATS["verified_in_transcript"] += 1
            else:
                STATS["sent_fail"] += 1
        log(f"{'OK' if ok else 'FAIL'} {f.name} rc={receipt['returncode']} attempts={attempts} verified={verified}")
    except Exception as e:
        receipt = {"status": "failed", "bridge_version": BRIDGE_VERSION, "reason": str(e), "time": bc.now_iso()}
        write_receipt(FAILED, stem, receipt)
        if f.exists():
            shutil.move(str(f), str(FAILED / f.name))
        with STATS_LOCK:
            STATS["sent_fail"] += 1
        log(f"FAIL {f.name}: {e}")


def main() -> None:
    def_ch, ch_map, allowed, _, poll_s = get_config_snapshot()
    log(
        f"Muse inbox bridge v{BRIDGE_VERSION} started. data_dir={DATA_DIR} "
        f"default={def_ch} channels={list(ch_map.keys())} allowed={len(allowed)}"
    )
    threading.Thread(target=watch_outbox, name="outbox-watcher", daemon=True).start()
    threading.Thread(target=health_and_wake_watchdog, name="health-watchdog", daemon=True).start()

    retries: dict[str, int] = {}
    while True:
        try:
            _, _, _, _, poll_s = get_config_snapshot()
            for f in sorted(INBOX.glob("*.json")):
                process_file(f, retries)
        except Exception as e:
            log(f"LOOP ERROR: {e}")
        time.sleep(poll_s)


if __name__ == "__main__":
    main()
