#!/usr/bin/env python3
"""等待指定频道（默认 main/muse_tasks）待办任务单，带心跳、租约自动回收与原子认领（v2.0）。

退出码约定：
  0: 领取到普通任务（status == "task"）
  3: 领取到结束待命信号（status == "stop"）
  2: 超时无新任务（status == "timeout"）
  1: 异常错误
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import bridge_common as bc  # noqa: E402
import config_loader as cl  # noqa: E402


def try_claim_next(channel: str, dirs: dict[str, pathlib.Path], peek: bool) -> tuple[int, dict] | None:
    bc.reclaim_expired_leases(dirs)
    files = sorted(dirs["pending"].glob("*.json"), key=lambda p: p.name)
    for src in files:
        if peek:
            task = bc.read_json_safe(src)
            if not task:
                continue
            is_stop = (
                str(task.get("type", "")).strip().lower() == "stop"
                or str(task.get("action", "")).strip().lower() == "stop_waiting"
            )
            return (3 if is_stop else 0), {
                "status": "stop" if is_stop else "task",
                "channel": channel,
                "peek": True,
                "pending_path": str(src),
                "checked_at": bc.now_iso(),
                "task": task,
            }

        dst = dirs["in_progress"] / src.name
        if dst.exists():
            dst = dirs["in_progress"] / f"{src.stem}_{int(time.time() * 1000)}{src.suffix}"
        try:
            os.replace(src, dst)
        except (FileNotFoundError, PermissionError):
            continue

        task = bc.read_json_safe(dst)
        if not task:
            try:
                shutil.move(str(dst), str(dirs["failed"] / dst.name))
            except OSError:
                pass
            continue

        is_stop = (
            str(task.get("type", "")).strip().lower() == "stop"
            or str(task.get("action", "")).strip().lower() == "stop_waiting"
        )
        if is_stop:
            task["completed_at"] = bc.now_iso()
            bc.atomic_write_json(dirs["completed"] / dst.name, task)
            dst.unlink(missing_ok=True)
            bc.write_channel_heartbeat(channel, dirs, "stopped", note="received stop signal")
            return 3, {
                "status": "stop",
                "channel": channel,
                "claimed_at": bc.now_iso(),
                "task": task,
            }

        lease_sec = max(60, int(task.get("lease_sec") or bc.DEFAULT_LEASE_SEC))
        tid = str(task.get("task_id") or dst.stem)
        task["channel"] = channel
        task["claimed_at"] = bc.now_iso()
        task["claimed_by_pid"] = os.getpid()
        task["lease_expires_ts"] = bc.now_ts() + lease_sec
        task["status"] = "in_progress"
        bc.atomic_write_json(dst, task)
        bc.write_channel_heartbeat(channel, dirs, "busy", task_id=tid, note=str(task.get("title", ""))[:80])
        return 0, {
            "status": "task",
            "channel": channel,
            "claimed_path": str(dst),
            "in_progress_path": str(dst),
            "claimed_at": task["claimed_at"],
            "lease_sec": lease_sec,
            "task": task,
        }
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="等待并认领 Antigravity 派发给 Muse 的专属任务单")
    ap.add_argument("--channel", default="", help="可选：频道别名（默认使用 config.json 中的 default_channel）")
    ap.add_argument("--timeout-sec", type=float, default=1800.0)
    ap.add_argument("--poll-ms", type=int, default=400)
    ap.add_argument("--peek", action="store_true")
    args = ap.parse_args()

    def_ch, _ = cl.get_channels_map()
    ch = (args.channel or def_ch).strip().lower()
    dirs = bc.queue_dirs_for(ch)

    deadline = time.monotonic() + max(0.0, args.timeout_sec)
    poll_s = max(0.1, args.poll_ms / 1000.0)
    last_hb = 0.0

    while True:
        if not args.peek and (time.monotonic() - last_hb >= 2.0):
            bc.write_channel_heartbeat(ch, dirs, "waiting", note=f"listening {ch}")
            last_hb = time.monotonic()

        found = try_claim_next(ch, dirs, args.peek)
        if found is not None:
            rc, payload = found
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return rc

        if time.monotonic() >= deadline:
            if not args.peek:
                bc.write_channel_heartbeat(ch, dirs, "idle_timeout", note="wait timeout")
            print(
                json.dumps(
                    {
                        "status": "timeout",
                        "channel": ch,
                        "queue_dir": str(dirs["pending"]),
                        "timeout_sec": args.timeout_sec,
                        "checked_at": bc.now_iso(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        time.sleep(poll_s)


if __name__ == "__main__":
    raise SystemExit(main())
