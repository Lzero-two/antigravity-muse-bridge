#!/usr/bin/env python3
"""Antigravity 总控向任务队列原子投递任务单或结束待命信号（v2.0）。

支持多频道（--channel）、租约（--lease-sec）、秒级认领确认（--wait-claim-sec）与离线轻提醒。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import sys
import time
import uuid

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import bridge_common as bc  # noqa: E402
import config_loader as cl  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="向 Muse 任务队列原子派发任务单或结束待命信号")
    ap.add_argument("--channel", default="", help="可选：频道别名（默认使用 config.json 中的 default_channel）")
    ap.add_argument("--type", choices=["browser_task", "general_task", "stop"], default="browser_task")
    ap.add_argument("--scope", choices=["channel", "all"], default="channel", help="仅 stop 有效：单频道停或全局休眠")
    ap.add_argument("--title", default="")
    ap.add_argument("--url", default="")
    ap.add_argument("--instructions", default="")
    ap.add_argument("--payload-json", default="{}")
    ap.add_argument("--lease-sec", type=int, default=bc.DEFAULT_LEASE_SEC)
    ap.add_argument("--wait-claim-sec", type=float, default=0.0, help="可选：派单后等待 Muse 秒级认领确认的秒数")
    ap.add_argument("--no-reply", action="store_true")
    ap.add_argument("--from-conv", default="")
    args = ap.parse_args()

    try:
        payload_obj = json.loads(args.payload_json)
        if not isinstance(payload_obj, dict):
            raise ValueError("payload-json 必须是 JSON 对象")
    except Exception as e:
        print(f"ERROR: 解析 --payload-json 失败: {e}", file=sys.stderr)
        return 1

    def_ch, all_ch = cl.get_channels_map()
    ch = (args.channel or def_ch).strip().lower()
    from_conv = (
        args.from_conv.strip().lower()
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip().lower()
        or all_ch.get(ch, {}).get("conversation_id")
        or cl.get_default_conversation_id(required=False)
    )

    now = dt.datetime.now().astimezone()
    task_id = f"{now.strftime('%Y%m%d_%H%M%S_%f')[:19]}_{uuid.uuid4().hex[:8]}"
    is_stop = args.type == "stop"

    task = {
        "task_id": task_id,
        "channel": ch,
        "type": "stop" if is_stop else args.type,
        "scope": args.scope if is_stop else "channel",
        "action": "stop_waiting" if is_stop else "run",
        "title": args.title or ("无后续任务，结束待命" if is_stop else "浏览器协作任务"),
        "url": "" if is_stop else args.url,
        "instructions": args.instructions
        or (
            "当前已无后续待执行任务，请停止等待并不要续挂待命脚本。"
            if is_stop
            else ""
        ),
        "payload": payload_obj,
        "lease_sec": max(60, int(args.lease_sec)),
        "retry_count": 0,
        "reply_required": False if is_stop else (not args.no_reply),
        "created_at": bc.now_iso(),
        "from_conversation_id": from_conv,
    }

    if not is_stop and not task["instructions"].strip():
        print("ERROR: 非 stop 任务必须提供 --instructions", file=sys.stderr)
        return 1

    dirs = bc.queue_dirs_for(ch)
    bc.reclaim_expired_leases(dirs)
    dst = dirs["pending"] / f"{task_id}.json"
    bc.atomic_write_json(dst, task)

    delivery_state = "dispatched"
    wait_sec = max(0.0, float(args.wait_claim_sec))
    if wait_sec > 0:
        end_t = time.monotonic() + wait_sec
        while time.monotonic() < end_t:
            if not dst.exists():
                delivery_state = "claimed_by_muse"
                break
            time.sleep(0.2)

    listener = bc.inspect_channel_listener(ch, dirs)
    toast_sent = False
    warning = ""
    if delivery_state != "claimed_by_muse":
        if listener["online"]:
            delivery_state = "queued_listener_online" if listener["status"] != "ONLINE_BUSY_EXECUTING" else "queued_listener_busy"
        else:
            delivery_state = "queued_listener_offline"
            warning = f"LISTENER_OFFLINE: Muse 当前未在线监听频道 {ch}，建议唤醒 Muse 运行 wait-muse-hub.ps1。"
            if not is_stop:
                toast_sent = bc.maybe_notify_offline_wake(ch, task_id, task["title"])

    print(
        json.dumps(
            {
                "status": "dispatched",
                "delivery_state": delivery_state,
                "channel": ch,
                "task_id": task_id,
                "path": str(dst),
                "type": task["type"],
                "action": task["action"],
                "listener": listener,
                "pending_count": len(list(dirs["pending"].glob("*.json"))),
                "offline_toast_triggered": toast_sent,
                "warning": warning,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
