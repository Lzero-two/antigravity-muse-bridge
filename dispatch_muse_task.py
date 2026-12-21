#!/usr/bin/env python3
"""总控向 muse_tasks/pending/ 原子投递任务单或结束待命信号的辅助脚本。"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import sys
import uuid

from config_loader import get_data_dir, get_default_conversation_id, load_raw_config

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def tasks_pending_dir() -> pathlib.Path:
    p = get_data_dir(load_raw_config()) / "muse_tasks" / "pending"
    p.mkdir(parents=True, exist_ok=True)
    return p


def main() -> int:
    cfg = load_raw_config()
    default_from = os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or get_default_conversation_id(cfg, required=False)

    ap = argparse.ArgumentParser(description="向 Muse 专属任务队列原子派发任务单或结束待命信号")
    ap.add_argument("--type", choices=["browser_task", "general_task", "stop"], default="browser_task")
    ap.add_argument("--title", default="")
    ap.add_argument("--url", default="")
    ap.add_argument("--instructions", default="")
    ap.add_argument("--payload-json", default="{}")
    ap.add_argument("--no-reply", action="store_true")
    ap.add_argument("--from-conv", default=default_from)
    args = ap.parse_args()

    try:
        payload_obj = json.loads(args.payload_json)
        if not isinstance(payload_obj, dict):
            raise ValueError("payload-json 必须是 JSON 对象")
    except Exception as e:
        print(f"ERROR: 解析 --payload-json 失败: {e}", file=sys.stderr)
        return 1

    now = dt.datetime.now().astimezone()
    ts_prefix = now.strftime("%Y%m%d_%H%M%S_%f")[:19]
    short_id = uuid.uuid4().hex[:8]
    task_id = f"{ts_prefix}_{short_id}"

    is_stop = args.type == "stop"
    task = {
        "task_id": task_id,
        "type": "stop" if is_stop else args.type,
        "action": "stop_waiting" if is_stop else "run",
        "title": args.title or ("无后续任务，结束待命" if is_stop else "浏览器协作任务"),
        "url": "" if is_stop else args.url,
        "instructions": args.instructions
        or (
            "当前已无后续待执行任务，请停止等待并不要续挂 wait-muse-task.ps1。"
            if is_stop
            else ""
        ),
        "payload": payload_obj,
        "reply_required": False if is_stop else (not args.no_reply),
        "created_at": now_iso(),
        "from_conversation_id": args.from_conv,
    }

    if not is_stop and not task["instructions"].strip():
        print("ERROR: 非 stop 任务必须提供 --instructions", file=sys.stderr)
        return 1

    pending = tasks_pending_dir()
    dst = pending / f"{task_id}.json"
    tmp = pending / f"{task_id}.tmp"
    tmp.write_text(json.dumps(task, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, dst)

    print(
        json.dumps(
            {
                "status": "dispatched",
                "task_id": task_id,
                "path": str(dst),
                "type": task["type"],
                "action": task["action"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
