#!/usr/bin/env python3
"""等待总控派发到 muse_tasks/pending/ 的专属任务单，并原子认领输出 JSON。

退出码约定：
  0: 领取到普通任务（status == "task"）
  3: 领取到结束待命信号（status == "stop"，task.type == "stop"）
  2: 超时无新任务（status == "timeout"）
  1: 异常错误
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import shutil
import sys
import time

from config_loader import get_data_dir, load_raw_config

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def tasks_root() -> pathlib.Path:
    return get_data_dir(load_raw_config()) / "muse_tasks"


def try_claim_next(
    pending_dir: pathlib.Path,
    claimed_dir: pathlib.Path,
    failed_dir: pathlib.Path,
    peek: bool,
) -> tuple[int, dict] | None:
    files = sorted(pending_dir.glob("*.json"), key=lambda p: p.name)
    for src in files:
        if peek:
            try:
                task = json.loads(src.read_text(encoding="utf-8-sig"))
            except (json.JSONDecodeError, PermissionError, OSError):
                continue
            if not isinstance(task, dict):
                continue
            is_stop = (
                str(task.get("type", "")).strip().lower() == "stop"
                or str(task.get("action", "")).strip().lower() == "stop_waiting"
            )
            return (3 if is_stop else 0), {
                "status": "stop" if is_stop else "task",
                "peek": True,
                "pending_path": str(src),
                "checked_at": now_iso(),
                "task": task,
            }

        dst = claimed_dir / src.name
        if dst.exists():
            dst = claimed_dir / f"{src.stem}_{int(time.time() * 1000)}{src.suffix}"
        try:
            os.replace(src, dst)
        except (FileNotFoundError, PermissionError):
            continue

        try:
            task = json.loads(dst.read_text(encoding="utf-8-sig"))
            if not isinstance(task, dict):
                raise ValueError("任务单 JSON 顶层必须是对象")
        except Exception as e:
            bad_dst = failed_dir / dst.name
            try:
                shutil.move(str(dst), str(bad_dst))
                (failed_dir / f"{dst.stem}.error.txt").write_text(
                    f"[{now_iso()}] 解析任务单失败: {e}\n", encoding="utf-8"
                )
            except OSError:
                pass
            continue

        is_stop = (
            str(task.get("type", "")).strip().lower() == "stop"
            or str(task.get("action", "")).strip().lower() == "stop_waiting"
        )
        return (3 if is_stop else 0), {
            "status": "stop" if is_stop else "task",
            "claimed_path": str(dst),
            "claimed_at": now_iso(),
            "task": task,
        }
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="等待并认领总控派发给 Muse 的专属任务单")
    ap.add_argument("--timeout-sec", type=float, default=1800.0, help="等待超时秒数（0 表示仅瞬间轮询一次）")
    ap.add_argument("--poll-ms", type=int, default=500, help="轮询间隔毫秒数")
    ap.add_argument("--peek", action="store_true", help="仅查看不认领（不移出 pending）")
    args = ap.parse_args()

    root = tasks_root()
    pending_dir = root / "pending"
    claimed_dir = root / "claimed"
    failed_dir = root / "failed"
    for d in (pending_dir, claimed_dir, failed_dir):
        d.mkdir(parents=True, exist_ok=True)

    deadline = time.monotonic() + max(0.0, args.timeout_sec)
    poll_s = max(0.1, args.poll_ms / 1000.0)

    while True:
        found = try_claim_next(pending_dir, claimed_dir, failed_dir, args.peek)
        if found is not None:
            rc, payload = found
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return rc

        if time.monotonic() >= deadline:
            print(
                json.dumps(
                    {
                        "status": "timeout",
                        "queue_dir": str(pending_dir),
                        "timeout_sec": args.timeout_sec,
                        "checked_at": now_iso(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        time.sleep(poll_s)


if __name__ == "__main__":
    raise SystemExit(main())
