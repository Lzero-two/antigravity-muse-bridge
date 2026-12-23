#!/usr/bin/env python3
"""Antigravity <-> Muse 统一多频道事件枢纽（v2.0）。

单进程同时守望全部已配置频道的任务队列与新聊天回复：
- wait     : 监听任务单 + 持久化游标新回复，自动写心跳与防重复双挂互斥（RC=4）；
- dispatch : 向任意频道派单，支持 --wait-claim-sec 秒级接单确认与离线提醒；
- ack      : 跨频道统一结单 / 报失败 / 续租；
- status   : 输出全景健康体检报告；
- mark-read: 对齐已读回复游标。

退出码约定（wait 子命令）：
  0: 收到新任务（task）、新回复（reply）或单频道停挂（channel_stop）
  3: 收到全局停止待命信号（stop）
  2: 超时无新事件（timeout）
  4: 被更新的 Hub 实例接管（superseded）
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
import uuid

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import bridge_common as bc  # noqa: E402
import config_loader as cl  # noqa: E402


def resolve_target_channels(channels_arg: str) -> list[str]:
    _, all_ch = cl.get_channels_map()
    if not all_ch:
        raise ValueError("尚未在 config.json 中配置任何有效频道或会话 UUID。")
    raw = (channels_arg or "all").strip().lower()
    if raw in ("", "all", "*"):
        return list(all_ch.keys())
    selected = []
    for tok in raw.split(","):
        t = tok.strip().lower()
        if t in all_ch and t not in selected:
            selected.append(t)
    if not selected:
        raise ValueError(f"无有效频道: {channels_arg}（可选: {','.join(all_ch.keys())}）")
    return selected


def write_hub_heartbeat(
    selected_channels: list[str],
    state: str,
    instance_id: str,
    watch_replies: bool,
    current_channel: str = "",
    current_task_id: str = "",
    note: str = "",
) -> None:
    hb = {
        "version": "2.0",
        "pid": os.getpid(),
        "instance_id": instance_id,
        "state": state,
        "channels": selected_channels,
        "watch_replies": watch_replies,
        "current_channel": current_channel,
        "current_task_id": current_task_id,
        "note": note,
        "updated_at": bc.now_iso(),
        "updated_ts": bc.now_ts(),
    }
    bc.atomic_write_json(cl.get_data_dir() / "hub.heartbeat.json", hb)
    for ch in selected_channels:
        dirs = bc.queue_dirs_for(ch)
        if state == "waiting":
            bc.write_channel_heartbeat(
                ch, dirs, "waiting",
                note=f"unified_hub ({','.join(selected_channels)})",
                mode="unified_hub",
                instance_id=instance_id,
            )
        elif state == "busy" and ch == current_channel:
            bc.write_channel_heartbeat(
                ch, dirs, "busy",
                task_id=current_task_id,
                note=note,
                mode="unified_hub",
                instance_id=instance_id,
            )


def is_superseded(instance_id: str) -> bool:
    hb = bc.read_json_safe(cl.get_data_dir() / "hub.heartbeat.json")
    if not hb:
        return False
    other_id = str(hb.get("instance_id") or "")
    other_pid = int(hb.get("pid") or 0)
    return bool(other_id and other_id != instance_id and other_pid != os.getpid() and bc.is_pid_alive(other_pid))


def try_claim_any_task(selected_channels: list[str], all_ch: dict[str, dict], instance_id: str, peek: bool) -> tuple[int, dict] | None:
    candidates: list[tuple[str, str, pathlib.Path, dict[str, pathlib.Path]]] = []
    for ch in selected_channels:
        dirs = bc.queue_dirs_for(ch)
        bc.reclaim_expired_leases(dirs)
        for p in dirs["pending"].glob("*.json"):
            candidates.append((p.name, ch, p, dirs))
    candidates.sort(key=lambda t: (t[0], t[1]))

    for _, ch, src, dirs in candidates:
        info = all_ch[ch]
        if peek:
            task = bc.read_json_safe(src)
            if not task:
                continue
            is_stop = str(task.get("type", "")).lower() == "stop" or str(task.get("action", "")).lower() == "stop_waiting"
            scope = str(task.get("scope", "channel")).lower()
            if is_stop and (scope == "all" or len(selected_channels) == 1):
                return 3, {"status": "stop", "peek": True, "channel": ch, "scope": scope, "task": task}
            if is_stop:
                return 0, {"status": "channel_stop", "peek": True, "channel": ch, "remaining_channels": [c for c in selected_channels if c != ch], "task": task}
            return 0, {"status": "task", "peek": True, "channel": ch, "send_script": info["send_script"], "task": task}

        dst = dirs["in_progress"] / src.name
        if dst.exists():
            dst = dirs["in_progress"] / f"{src.stem}_{int(time.time() * 1000)}.json"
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

        is_stop = str(task.get("type", "")).lower() == "stop" or str(task.get("action", "")).lower() == "stop_waiting"
        if is_stop:
            scope = str(task.get("scope", "channel")).lower()
            task["completed_at"] = bc.now_iso()
            bc.atomic_write_json(dirs["completed"] / dst.name, task)
            dst.unlink(missing_ok=True)
            bc.write_channel_heartbeat(ch, dirs, "stopped", note="received stop signal", mode="unified_hub", instance_id=instance_id)
            if scope == "all" or len(selected_channels) == 1:
                write_hub_heartbeat(selected_channels, "stopped", instance_id, True, current_channel=ch, note="global stop")
                return 3, {
                    "status": "stop",
                    "channel": ch,
                    "scope": scope,
                    "claimed_at": bc.now_iso(),
                    "task": task,
                    "next_step_hint": "已收到全局停止待命信号，请停止等待且不要续挂 wait-muse-hub.ps1。",
                }
            remaining = [c for c in selected_channels if c != ch]
            return 0, {
                "status": "channel_stop",
                "channel": ch,
                "remaining_channels": remaining,
                "claimed_at": bc.now_iso(),
                "task": task,
                "next_step_hint": f"频道 {ch} 已宣布暂停待命；其余频道可继续监听：wait-muse-hub.ps1 -Channels {','.join(remaining)}",
            }

        lease_sec = max(60, int(task.get("lease_sec") or bc.DEFAULT_LEASE_SEC))
        tid = str(task.get("task_id") or dst.stem)
        task["channel"] = ch
        task["claimed_at"] = bc.now_iso()
        task["claimed_by_pid"] = os.getpid()
        task["claimed_by_mode"] = "unified_hub"
        task["lease_expires_ts"] = bc.now_ts() + lease_sec
        task["status"] = "in_progress"
        bc.atomic_write_json(dst, task)
        write_hub_heartbeat(
            selected_channels, "busy", instance_id, True,
            current_channel=ch, current_task_id=tid, note=str(task.get("title", ""))[:80],
        )
        return 0, {
            "status": "task",
            "channel": ch,
            "channel_label": info["label"],
            "conversation_id": info["conversation_id"],
            "send_script": info["send_script"],
            "in_progress_path": str(dst),
            "claimed_at": task["claimed_at"],
            "lease_sec": lease_sec,
            "task": task,
            "ack_hint": f"完成后用 {info['send_script']} -Channel {ch} -TaskId {tid} -Text '...' 自动结单回传，再挂回 wait-muse-hub.ps1。",
        }
    return None


def seed_missing_cursors(selected_channels: list[str], all_ch: dict[str, dict]) -> None:
    for ch in selected_channels:
        cid = all_ch[ch]["conversation_id"]
        if bc.get_read_cursor(cid) < 0:
            scan = bc.scan_transcript_replies(cid, after_step=10**9)
            seed_step = max(scan["last_final_step"], 0) if scan["max_step"] >= 0 else 0
            bc.advance_read_cursor(cid, seed_step, source="hub_seed", force=True)


def try_fetch_any_reply(selected_channels: list[str], all_ch: dict[str, dict], peek: bool) -> tuple[int, dict] | None:
    for ch in selected_channels:
        info = all_ch[ch]
        cid = info["conversation_id"]
        cursor = bc.get_read_cursor(cid)
        if cursor < 0:
            continue
        scan = bc.scan_transcript_replies(cid, after_step=cursor, include_progress=False)
        if not scan["replies"]:
            continue
        latest = scan["replies"][-1]
        if not peek:
            bc.advance_read_cursor(cid, latest["step_index"], source="hub_reply")
        return 0, {
            "status": "reply",
            "channel": ch,
            "channel_label": info["label"],
            "conversation_id": cid,
            "send_script": info["send_script"],
            "step_index": latest["step_index"],
            "next_after_step": latest["step_index"],
            "created_at": latest["created_at"],
            "content": latest["content"],
            "unread_count": len(scan["replies"]),
            "all_replies": scan["replies"] if len(scan["replies"]) > 1 else None,
            "next_step_hint": f"处理完毕后可用 {info['send_script']} -Channel {ch} 回复，并继续挂回 wait-muse-hub.ps1。",
        }
    return None


def cmd_wait(args: argparse.Namespace) -> int:
    _, all_ch = cl.get_channels_map()
    selected = resolve_target_channels(args.channels)
    watch_replies = not args.no_watch_replies
    instance_id = f"hub_{os.getpid()}_{uuid.uuid4().hex[:8]}"

    if watch_replies:
        seed_missing_cursors(selected, all_ch)

    deadline = time.monotonic() + max(0.0, float(args.timeout_sec))
    poll_s = max(0.15, int(args.poll_ms) / 1000.0)
    last_hb = 0.0

    if not args.peek:
        write_hub_heartbeat(selected, "waiting", instance_id, watch_replies, note="unified hub started")
        last_hb = time.monotonic()

    while True:
        _, all_ch = cl.get_channels_map()
        if args.channels.strip().lower() in ("", "all", "*") and all_ch:
            new_sel = list(all_ch.keys())
            if new_sel != selected:
                selected = new_sel
                if watch_replies:
                    seed_missing_cursors(selected, all_ch)

        if not args.peek and is_superseded(instance_id):
            print(json.dumps({
                "status": "superseded",
                "instance_id": instance_id,
                "checked_at": bc.now_iso(),
                "note": "检测到更新的统一 Hub 监听器已接管，本旧实例优雅退出。",
            }, ensure_ascii=False, indent=2))
            return 4

        if not args.peek and (time.monotonic() - last_hb >= 2.0):
            write_hub_heartbeat(selected, "waiting", instance_id, watch_replies, note="listening")
            last_hb = time.monotonic()

        found_task = try_claim_any_task(selected, all_ch, instance_id, args.peek)
        if found_task is not None:
            rc, payload = found_task
            payload["all_queues"] = bc.get_all_queues_summary()
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return rc

        if watch_replies:
            found_reply = try_fetch_any_reply(selected, all_ch, args.peek)
            if found_reply is not None:
                rc, payload = found_reply
                payload["all_queues"] = bc.get_all_queues_summary()
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return rc

        if time.monotonic() >= deadline:
            if not args.peek:
                write_hub_heartbeat(selected, "idle_timeout", instance_id, watch_replies, note="timeout")
            print(json.dumps({
                "status": "timeout",
                "channels": selected,
                "timeout_sec": args.timeout_sec,
                "checked_at": bc.now_iso(),
                "next_step_hint": "本轮等待自然到期，若仍需待命请续挂 wait-muse-hub.ps1。",
            }, ensure_ascii=False, indent=2))
            return 2

        time.sleep(poll_s)


def cmd_dispatch(args: argparse.Namespace) -> int:
    def_ch, all_ch = cl.get_channels_map()
    ch = (args.channel or def_ch).strip().lower()
    if ch not in all_ch:
        print(f"ERROR: 未知频道 {ch}（可选: {','.join(all_ch.keys())}）", file=sys.stderr)
        return 1
    try:
        payload_obj = json.loads(args.payload_json)
        if not isinstance(payload_obj, dict):
            raise ValueError("payload-json 必须是 JSON 对象")
    except Exception as e:
        print(f"ERROR: 解析 --payload-json 失败: {e}", file=sys.stderr)
        return 1

    now = dt.datetime.now().astimezone()
    task_id = f"{now.strftime('%Y%m%d_%H%M%S_%f')[:19]}_{uuid.uuid4().hex[:8]}"
    is_stop = args.type == "stop"
    instructions = args.instructions or (
        f"频道 {ch} 当前已无后续任务，请结束待命。" if is_stop else ""
    )
    if not is_stop and not instructions.strip():
        print("ERROR: 非 stop 任务必须提供 --instructions", file=sys.stderr)
        return 1

    info = all_ch[ch]
    task = {
        "task_id": task_id,
        "channel": ch,
        "type": "stop" if is_stop else args.type,
        "scope": args.scope if is_stop else "channel",
        "action": "stop_waiting" if is_stop else "run",
        "title": args.title or ("结束待命信号" if is_stop else f"{info['label']} 协作任务"),
        "url": "" if is_stop else args.url,
        "instructions": instructions,
        "payload": payload_obj,
        "lease_sec": max(60, int(args.lease_sec)),
        "retry_count": 0,
        "reply_required": False if is_stop else (not args.no_reply),
        "created_at": bc.now_iso(),
        "from_conversation_id": info["conversation_id"],
    }

    dirs = bc.queue_dirs_for(ch)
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
            warning = f"LISTENER_OFFLINE: Muse 未在线监听频道 {ch}，任务已排队，请唤醒 Muse 运行 wait-muse-hub.ps1"
            if not is_stop:
                toast_sent = bc.maybe_notify_offline_wake(ch, task_id, task["title"])

    print(json.dumps({
        "status": "dispatched",
        "delivery_state": delivery_state,
        "channel": ch,
        "task_id": task_id,
        "path": str(dst),
        "listener": listener,
        "offline_toast_triggered": toast_sent,
        "warning": warning,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_ack(args: argparse.Namespace) -> int:
    _, all_ch = cl.get_channels_map()
    targets = [args.channel.strip().lower()] if args.channel else list(all_ch.keys())
    tid = args.task_id.strip()

    for ch in targets:
        if ch not in all_ch:
            continue
        dirs = bc.queue_dirs_for(ch)
        matches = list(dirs["in_progress"].glob(f"{tid}*.json"))
        if not matches:
            continue
        src = matches[0]
        task = bc.read_json_safe(src) or {"task_id": tid}
        if args.status == "renew":
            extra = max(60, int(args.extend_sec))
            task["lease_expires_ts"] = bc.now_ts() + extra
            task["last_renewed_at"] = bc.now_iso()
            bc.atomic_write_json(src, task)
            bc.write_channel_heartbeat(ch, dirs, "busy", task_id=tid, note="lease renewed")
            print(json.dumps({"status": "renewed", "channel": ch, "task_id": tid, "extend_sec": extra}, ensure_ascii=False))
            return 0

        task["finished_at"] = bc.now_iso()
        task["result_status"] = args.status
        if args.note:
            task["result_note"] = args.note
        target_dir = dirs["completed"] if args.status == "done" else dirs["failed"]
        dst = target_dir / src.name
        bc.atomic_write_json(dst, task)
        src.unlink(missing_ok=True)
        bc.write_channel_heartbeat(ch, dirs, "idle_after_ack", note=f"acked {tid}")
        print(json.dumps({
            "status": "acked",
            "channel": ch,
            "task_id": tid,
            "result_status": args.status,
            "archived_path": str(dst),
            "all_queues": bc.get_all_queues_summary(),
        }, ensure_ascii=False, indent=2))
        return 0

    print(json.dumps({"status": "not_found_in_progress", "task_id": tid}, ensure_ascii=False))
    return 1


def cmd_mark_read(args: argparse.Namespace) -> int:
    _, all_ch = cl.get_channels_map()
    selected = resolve_target_channels(args.channels)
    updated = {}
    for ch in selected:
        cid = all_ch[ch]["conversation_id"]
        scan = bc.scan_transcript_replies(cid, after_step=10**9)
        target_step = max(scan["last_final_step"], 0) if scan["max_step"] >= 0 else 0
        bc.advance_read_cursor(cid, target_step, source="manual_mark_read", force=True)
        updated[ch] = {"conversation_id": cid, "read_cursor": target_step}
    print(json.dumps({"status": "ok", "updated": updated}, ensure_ascii=False, indent=2))
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    health = bc.read_json_safe(cl.get_data_dir() / "bridge.health.json")
    bridge_alive = False
    bridge_age = None
    if health:
        pid = int(health.get("pid") or 0)
        bridge_age = round(max(0.0, bc.now_ts() - float(health.get("heartbeat_ts") or 0.0)), 1)
        bridge_alive = bc.is_pid_alive(pid) and bridge_age <= 20.0

    failed_dir = cl.get_data_dir() / "failed"
    recent_failed = []
    if failed_dir.exists():
        for rp in sorted(failed_dir.glob("*.receipt.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]:
            rec = bc.read_json_safe(rp) or {}
            recent_failed.append({"file": rp.name, "time": rec.get("time", ""), "reason": rec.get("reason") or rec.get("stderr", "")[:160]})

    summary = bc.get_all_queues_summary()
    diagnostics = []
    if not bridge_alive:
        diagnostics.append("bridge.py 心跳缺失或未运行：请确认 Antigravity Sidecar 中已启用 muse-inbox。")
    if not summary["unified_hub"]["online"]:
        offline_chs = [c for c, v in summary["channels"].items() if not v["listener_online"]]
        if offline_chs:
            diagnostics.append(f"Muse 监听未覆盖频道 {','.join(offline_chs)}：建议运行 wait-muse-hub.ps1。")
    if summary["total_pending"] > 0:
        diagnostics.append(f"当前全频道共有 {summary['total_pending']} 条待领任务。")
    if summary["total_unread_replies"] > 0:
        diagnostics.append(f"当前有 {summary['total_unread_replies']} 条未读回复，挂起 wait-muse-hub.ps1 将立即返回。")

    print(json.dumps({
        "bridge_version": health.get("version") if health else "unknown",
        "bridge_alive": bridge_alive,
        "bridge_pid": health.get("pid") if health else None,
        "bridge_heartbeat_age_sec": bridge_age,
        "bridge_stats": health.get("stats") if health else None,
        "summary": summary,
        "recent_failed_deliveries": recent_failed,
        "diagnostics": diagnostics or ["ALL_GREEN"],
    }, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Antigravity <-> Muse 统一多频道事件枢纽 v2.0")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_wait = sub.add_parser("wait", help="统一监听全部或指定频道的任务单 + 新回复")
    p_wait.add_argument("--channels", default="all", help="all 或逗号分隔频道名")
    p_wait.add_argument("--timeout-sec", type=float, default=1800.0)
    p_wait.add_argument("--poll-ms", type=int, default=400)
    p_wait.add_argument("--no-watch-replies", action="store_true")
    p_wait.add_argument("--peek", action="store_true")

    p_disp = sub.add_parser("dispatch", help="向指定频道派单并可选等待秒级认领确认")
    p_disp.add_argument("--channel", default="")
    p_disp.add_argument("--type", choices=["browser_task", "general_task", "stop"], default="browser_task")
    p_disp.add_argument("--scope", choices=["channel", "all"], default="channel")
    p_disp.add_argument("--title", default="")
    p_disp.add_argument("--url", default="")
    p_disp.add_argument("--instructions", default="")
    p_disp.add_argument("--payload-json", default="{}")
    p_disp.add_argument("--lease-sec", type=int, default=bc.DEFAULT_LEASE_SEC)
    p_disp.add_argument("--wait-claim-sec", type=float, default=0.0)
    p_disp.add_argument("--no-reply", action="store_true")

    p_ack = sub.add_parser("ack", help="跨频道统一结单、失败归档或续租")
    p_ack.add_argument("--task-id", required=True)
    p_ack.add_argument("--channel", default="")
    p_ack.add_argument("--status", choices=["done", "failed", "renew"], default="done")
    p_ack.add_argument("--note", default="")
    p_ack.add_argument("--extend-sec", type=int, default=900)

    p_mr = sub.add_parser("mark-read", help="重置已读回复游标到最新步号")
    p_mr.add_argument("--channels", default="all")

    sub.add_parser("status", help="输出桥接全景健康体检 JSON")

    args = ap.parse_args()
    if args.cmd == "wait":
        return cmd_wait(args)
    if args.cmd == "dispatch":
        return cmd_dispatch(args)
    if args.cmd == "ack":
        return cmd_ack(args)
    if args.cmd == "mark-read":
        return cmd_mark_read(args)
    if args.cmd == "status":
        return cmd_status(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
