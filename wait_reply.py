#!/usr/bin/env python3
"""等待指定 Antigravity 桌面会话在 transcript.jsonl 中产生新的回复并输出 JSON。"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

from config_loader import get_app_data_dir, get_default_conversation_id, load_raw_config

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def logs_dir_for(conv_id: str) -> pathlib.Path:
    return get_app_data_dir() / "brain" / conv_id / ".system_generated" / "logs"


def current_max_step(tpath: pathlib.Path) -> tuple[int, int]:
    """返回 (当前文件字节偏移, 最大 step_index)。"""
    if not tpath.exists():
        return 0, -1
    data = tpath.read_bytes()
    max_step = -1
    for raw_line in data.splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        si = obj.get("step_index")
        if isinstance(si, int) and si > max_step:
            max_step = si
    return len(data), max_step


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


def parse_match(conv_id: str, logs_dir: pathlib.Path, obj: dict, after_step: int, include_progress: bool) -> dict | None:
    if obj.get("source") != "MODEL" or obj.get("type") != "PLANNER_RESPONSE" or obj.get("status") != "DONE":
        return None
    si = obj.get("step_index")
    if not isinstance(si, int) or si <= after_step:
        return None
    content = obj.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    has_tool_calls = bool(obj.get("tool_calls"))
    if has_tool_calls and not include_progress:
        return None
    truncated = obj.get("truncated_fields") or []
    if isinstance(truncated, list) and "content" in truncated:
        content = lookup_full_content(logs_dir, si, content)
    return {
        "status": "ok",
        "conversation_id": conv_id,
        "step_index": si,
        "next_after_step": si,
        "is_final": not has_tool_calls,
        "has_tool_calls": has_tool_calls,
        "created_at": obj.get("created_at", ""),
        "content": content,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="等待目标 Antigravity 会话输出新回复")
    ap.add_argument("--conversation-id", default="", help="目标会话 ID（缺省读取 config.json / MUSE_BRIDGE_DEFAULT_CONV）")
    ap.add_argument("--after-step", type=int, default=-1)
    ap.add_argument("--print-baseline", action="store_true", help="仅打印当前最大 step_index 并退出")
    ap.add_argument("--timeout-sec", type=float, default=300.0)
    ap.add_argument("--poll-ms", type=int, default=500)
    ap.add_argument("--include-progress", action="store_true")
    args = ap.parse_args()

    conv_id = args.conversation_id.strip().lower()
    if not conv_id:
        try:
            conv_id = get_default_conversation_id(load_raw_config(), required=True)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1

    logs_dir = logs_dir_for(conv_id)
    tpath = logs_dir / "transcript.jsonl"

    if args.print_baseline:
        _, max_step = current_max_step(tpath)
        print(max_step)
        return 0

    if args.after_step < 0:
        offset, after_step = current_max_step(tpath)
    else:
        after_step = args.after_step
        offset = 0

    deadline = time.monotonic() + max(0.0, args.timeout_sec)
    poll_s = max(0.1, args.poll_ms / 1000.0)

    while True:
        if tpath.exists():
            size = tpath.stat().st_size
            if size < offset:
                offset = 0
            if size > offset:
                with tpath.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                last_nl = chunk.rfind(b"\n")
                if last_nl != -1:
                    complete = chunk[: last_nl + 1]
                    offset += len(complete)
                    for raw_line in complete.splitlines():
                        if not raw_line.strip():
                            continue
                        try:
                            obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:
                            continue
                        match = parse_match(conv_id, logs_dir, obj, after_step, args.include_progress)
                        if match is not None:
                            print(json.dumps(match, ensure_ascii=False, indent=2))
                            return 0

        if time.monotonic() >= deadline:
            print(
                json.dumps(
                    {
                        "status": "timeout",
                        "conversation_id": conv_id,
                        "after_step": after_step,
                        "timeout_sec": args.timeout_sec,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        time.sleep(poll_s)


if __name__ == "__main__":
    raise SystemExit(main())
