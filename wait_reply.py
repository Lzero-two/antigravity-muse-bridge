#!/usr/bin/env python3
"""等待指定 Antigravity 桌面会话在 transcript.jsonl 中产生新回复并输出 JSON（v2.0）。

v2.0 核心升级：
1. 持久化游标（read_cursors.json）：未显式指定 --after-step 且未传 --from-now 时，
   自动接着上次已读步号续读，彻底消灭空窗期漏收回复；
2. 支持 --since-last-user 与 --settle-ms 多条回复静默聚合；
3. 自动从 transcript_full.jsonl 还原被截断的长回复；
4. 自动兼容会话 UUID 或 config.json 中的频道别名。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import bridge_common as bc  # noqa: E402
import config_loader as cl  # noqa: E402


def parse_iso_age_sec(iso_str: str) -> float | None:
    if not iso_str:
        return None
    try:
        s = iso_str.replace("Z", "+00:00")
        t = dt.datetime.fromisoformat(s)
        if t.tzinfo is None:
            t = t.astimezone()
        return max(0.0, (dt.datetime.now(t.tzinfo) - t).total_seconds())
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="高可靠等待 Antigravity 会话新回复（支持持久化游标防漏收）")
    ap.add_argument("--conversation-id", default="", help="会话 UUID 或频道别名（省略则读取 config.json 默认会话）")
    ap.add_argument("--after-step", type=int, default=-1, help="显式起始步号；<0 时默认启用持久化游标防漏收")
    ap.add_argument("--print-baseline", action="store_true", help="仅打印当前最大 step_index 并退出")
    ap.add_argument("--from-now", action="store_true", help="忽略历史游标，仅等待此刻之后的新回复")
    ap.add_argument("--since-last-user", action="store_true", help="从最近一条 USER 输入步之后开始读取回复")
    ap.add_argument("--no-mark-read", action="store_true", help="读取后不推进持久化游标")
    ap.add_argument("--settle-ms", type=int, default=0, help="收到回复后额外静默聚合毫秒数（如 1200 防连续回复早退）")
    ap.add_argument("--timeout-sec", type=float, default=300.0)
    ap.add_argument("--poll-ms", type=int, default=400)
    ap.add_argument("--include-progress", action="store_true")
    args = ap.parse_args()

    conv_id = cl.resolve_conversation_or_channel(args.conversation_id, required=True)
    init_scan = bc.scan_transcript_replies(conv_id, after_step=10**9)

    if args.print_baseline:
        print(init_scan["max_step"])
        return 0

    baseline_mode = "explicit_after_step"
    if args.after_step >= 0:
        after_step = args.after_step
    elif args.since_last_user and init_scan["last_user_step"] >= 0:
        after_step = init_scan["last_user_step"]
        baseline_mode = "since_last_user"
    elif args.from_now:
        after_step = init_scan["max_step"]
        baseline_mode = "from_now"
    else:
        cursor = bc.get_read_cursor(conv_id)
        if cursor >= 0 and cursor <= init_scan["max_step"]:
            after_step = cursor
            baseline_mode = "persisted_cursor"
        elif init_scan["last_user_step"] >= 0 and init_scan["last_final_step"] > init_scan["last_user_step"]:
            age = parse_iso_age_sec(init_scan["last_user_created_at"])
            if age is not None and age <= 30.0:
                after_step = init_scan["last_user_step"]
                baseline_mode = "recent_user_catchup"
            else:
                after_step = init_scan["max_step"]
                baseline_mode = "seed_current_max"
        else:
            after_step = init_scan["max_step"]
            baseline_mode = "seed_current_max"

    deadline = time.monotonic() + max(0.0, float(args.timeout_sec))
    poll_s = max(0.1, int(args.poll_ms) / 1000.0)
    settle_s = max(0.0, int(args.settle_ms) / 1000.0)
    first_seen_at: float | None = None
    last_replies: list[dict] = []

    while True:
        scan = bc.scan_transcript_replies(
            conv_id,
            after_step=after_step,
            include_progress=args.include_progress,
        )
        if scan["exists"] and scan["max_step"] >= 0 and scan["max_step"] < after_step:
            after_step = -1
            continue

        if scan["replies"]:
            last_replies = scan["replies"]
            if settle_s <= 0:
                break
            if first_seen_at is None:
                first_seen_at = time.monotonic()
            elif time.monotonic() - first_seen_at >= settle_s:
                break

        if time.monotonic() >= deadline:
            if last_replies:
                break
            ch_info = bc.channel_by_conv(conv_id)
            print(
                json.dumps(
                    {
                        "status": "timeout",
                        "conversation_id": conv_id,
                        "channel": ch_info["channel"] if ch_info else "",
                        "after_step": after_step,
                        "baseline_mode": baseline_mode,
                        "timeout_sec": args.timeout_sec,
                        "current_max_step": scan["max_step"],
                        "last_final_step": scan["last_final_step"],
                        "last_progress_step": scan["last_progress_step"],
                        "last_progress_snippet": scan["last_progress_snippet"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        time.sleep(poll_s)

    latest = last_replies[-1]
    cursor_now = bc.get_read_cursor(conv_id)
    if not args.no_mark_read:
        cursor_now = bc.advance_read_cursor(conv_id, latest["step_index"], source="wait_reply")

    out = {
        "status": "ok",
        "conversation_id": conv_id,
        "step_index": latest["step_index"],
        "next_after_step": latest["step_index"],
        "is_final": latest["is_final"],
        "has_tool_calls": latest["has_tool_calls"],
        "created_at": latest["created_at"],
        "content": latest["content"],
        "baseline_mode": baseline_mode,
        "cursor_advanced_to": cursor_now,
        "reply_count": len(last_replies),
    }
    if len(last_replies) > 1:
        out["all_replies"] = last_replies
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
