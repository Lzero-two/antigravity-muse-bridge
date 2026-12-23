#!/usr/bin/env python3
"""Antigravity <-> Muse Bridge v2.0 公共可靠底座模块（纯标准库，零外部依赖）。

提供：
1. 原子 JSON 读写与跨平台 PID 存活检测；
2. 持久化已读游标（read_cursors.json），根治两次调用空窗期漏收回复；
3. 多频道统一队列目录、租约回收（Lease）与心跳巡检；
4. 离线待办任务防骚扰桌面提醒（Windows NotifyIcon，支持 MUSE_DISABLE_TOAST=1 关闭）。
"""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import os
import pathlib
import re
import subprocess
import time
import uuid

import config_loader as cl

HEARTBEAT_STALE_SEC = 15.0
DEFAULT_LEASE_SEC = 900
MAX_RETRIES = 2


def now_ts() -> float:
    return time.time()


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def logs_dir_for(conv_id: str) -> pathlib.Path:
    return cl.get_app_data_dir() / "brain" / conv_id.strip().lower() / ".system_generated" / "logs"


def atomic_write_json(path: pathlib.Path, obj: dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.03 * (attempt + 1))


def read_json_safe(path: pathlib.Path) -> dict | None:
    if not path.exists():
        return None
    for attempt in range(3):
        try:
            obj = json.loads(path.read_text(encoding="utf-8-sig"))
            return obj if isinstance(obj, dict) else None
        except (PermissionError, json.JSONDecodeError):
            if attempt < 2:
                time.sleep(0.02)
        except OSError:
            return None
    return None


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def channel_by_conv(conv_id: str) -> dict | None:
    cid = conv_id.strip().lower()
    _, ch_map = cl.get_channels_map()
    for info in ch_map.values():
        if info["conversation_id"] == cid:
            return info
    return None


def queue_dirs_for(channel_name: str, custom_root: pathlib.Path | None = None) -> dict[str, pathlib.Path]:
    _, ch_map = cl.get_channels_map()
    ch = (channel_name or "main").strip().lower()
    if custom_root is not None:
        base = custom_root
    else:
        qdir = ch_map.get(ch, {}).get("queue_dir") or ("muse_tasks" if ch == "main" else f"{ch}_tasks")
        base = cl.get_data_dir() / qdir
    dirs = {
        "root": base,
        "pending": base / "pending",
        "in_progress": base / "in_progress",
        "claimed": base / "in_progress",
        "completed": base / "completed",
        "failed": base / "failed",
        "control": base / "control",
    }
    for key in ("root", "pending", "in_progress", "completed", "failed", "control"):
        dirs[key].mkdir(parents=True, exist_ok=True)
    return dirs


# -------------------------
# 持久化已读游标（防空窗期漏收回复）
# -------------------------

def cursors_path() -> pathlib.Path:
    return cl.get_data_dir() / "outbox" / "read_cursors.json"


def load_read_cursors() -> dict[str, dict]:
    obj = read_json_safe(cursors_path())
    return obj if isinstance(obj, dict) else {}


def get_read_cursor(conv_id: str) -> int:
    cid = conv_id.strip().lower()
    entry = load_read_cursors().get(cid)
    if isinstance(entry, dict) and isinstance(entry.get("last_read_step"), int):
        return int(entry["last_read_step"])
    return -1


def advance_read_cursor(conv_id: str, step_index: int, source: str = "wait_reply", force: bool = False) -> int:
    cid = conv_id.strip().lower()
    if step_index < 0:
        return get_read_cursor(cid)
    data = load_read_cursors()
    cur = data.get(cid)
    prev = int(cur.get("last_read_step", -1)) if isinstance(cur, dict) else -1
    if not force and step_index < prev:
        return prev
    data[cid] = {
        "last_read_step": int(step_index),
        "updated_at": now_iso(),
        "updated_ts": now_ts(),
        "source": source,
    }
    atomic_write_json(cursors_path(), data)
    return int(step_index)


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


def scan_transcript_replies(
    conv_id: str,
    after_step: int = -1,
    include_progress: bool = False,
) -> dict:
    cid = conv_id.strip().lower()
    logs_dir = logs_dir_for(cid)
    tpath = logs_dir / "transcript.jsonl"
    result = {
        "exists": tpath.exists(),
        "size": 0,
        "max_step": -1,
        "last_user_step": -1,
        "last_user_created_at": "",
        "last_final_step": -1,
        "last_progress_step": -1,
        "last_progress_snippet": "",
        "replies": [],
    }
    if not tpath.exists():
        return result

    data = tpath.read_bytes()
    result["size"] = len(data)
    for raw_line in data.splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        si = obj.get("step_index")
        if not isinstance(si, int):
            continue
        if si > result["max_step"]:
            result["max_step"] = si

        src = obj.get("source")
        typ = obj.get("type")
        if src == "USER" or typ == "USER_INPUT":
            if si >= result["last_user_step"]:
                result["last_user_step"] = si
                result["last_user_created_at"] = str(obj.get("created_at") or "")
            continue

        if src != "MODEL" or typ != "PLANNER_RESPONSE" or obj.get("status") != "DONE":
            continue
        content = obj.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        has_tools = bool(obj.get("tool_calls"))
        if not has_tools and si > result["last_final_step"]:
            result["last_final_step"] = si
        if has_tools and si > result["last_progress_step"]:
            result["last_progress_step"] = si
            result["last_progress_snippet"] = content.strip()[:160]

        if si <= after_step:
            continue
        if has_tools and not include_progress:
            continue

        truncated = obj.get("truncated_fields") or []
        if isinstance(truncated, list) and "content" in truncated:
            content = lookup_full_content(logs_dir, si, content)
        result["replies"].append({
            "conversation_id": cid,
            "step_index": si,
            "next_after_step": si,
            "is_final": not has_tools,
            "has_tool_calls": has_tools,
            "created_at": str(obj.get("created_at") or ""),
            "content": content,
        })
    return result


# -------------------------
# 租约回收、统一心跳与全局体检
# -------------------------

def reclaim_expired_leases(dirs: dict[str, pathlib.Path], max_retries: int = MAX_RETRIES) -> list[dict]:
    reclaimed: list[dict] = []
    now = now_ts()
    for p in sorted(dirs["in_progress"].glob("*.json"), key=lambda x: x.name):
        task = read_json_safe(p)
        if not task:
            continue
        lease_exp = float(task.get("lease_expires_ts") or 0.0)
        if lease_exp <= 0 or now < lease_exp:
            continue
        retries = int(task.get("retry_count") or 0) + 1
        task["retry_count"] = retries
        task["last_reclaimed_at"] = now_iso()
        if retries > max_retries:
            task["status"] = "failed_lease_timeout"
            atomic_write_json(dirs["failed"] / p.name, task)
            p.unlink(missing_ok=True)
            reclaimed.append({"task_id": task.get("task_id"), "action": "moved_to_failed", "retry_count": retries})
        else:
            task["status"] = "pending_requeued"
            task.pop("claimed_at", None)
            task.pop("lease_expires_ts", None)
            atomic_write_json(dirs["pending"] / p.name, task)
            p.unlink(missing_ok=True)
            reclaimed.append({"task_id": task.get("task_id"), "action": "requeued_to_pending", "retry_count": retries})
    return reclaimed


def write_channel_heartbeat(
    channel_name: str,
    dirs: dict[str, pathlib.Path],
    state: str,
    task_id: str = "",
    note: str = "",
    mode: str = "channel_waiter",
    instance_id: str = "",
) -> None:
    _, ch_map = cl.get_channels_map()
    conv_id = ch_map.get(channel_name, {}).get("conversation_id", "")
    hb = {
        "channel": channel_name,
        "conversation_id": conv_id,
        "pid": os.getpid(),
        "mode": mode,
        "instance_id": instance_id,
        "state": state,
        "current_task_id": task_id,
        "note": note,
        "updated_at": now_iso(),
        "updated_ts": now_ts(),
    }
    atomic_write_json(dirs["root"] / "listener.heartbeat.json", hb)


def inspect_hub_listener() -> dict:
    hb = read_json_safe(cl.get_data_dir() / "hub.heartbeat.json")
    if not hb:
        return {"online": False, "status": "OFFLINE_NO_HUB", "pid": None, "channels": []}
    pid = int(hb.get("pid") or 0)
    age = round(max(0.0, now_ts() - float(hb.get("updated_ts") or 0.0)), 1)
    state = str(hb.get("state") or "")
    ch_list = hb.get("channels") if isinstance(hb.get("channels"), list) else []
    pid_ok = is_pid_alive(pid) if pid else False
    if state == "waiting" and pid_ok and age <= HEARTBEAT_STALE_SEC:
        return {
            "online": True,
            "status": "ONLINE_HUB_WAITING",
            "pid": pid,
            "instance_id": hb.get("instance_id", ""),
            "channels": ch_list,
            "watch_replies": bool(hb.get("watch_replies", True)),
            "age_sec": age,
            "updated_at": hb.get("updated_at"),
        }
    return {
        "online": False,
        "status": "OFFLINE_HUB_STALE_OR_EXITED",
        "pid": pid,
        "pid_alive": pid_ok,
        "last_state": state,
        "channels": ch_list,
        "age_sec": age,
        "updated_at": hb.get("updated_at"),
    }


def inspect_channel_listener(channel_name: str, dirs: dict[str, pathlib.Path] | None = None) -> dict:
    ch = (channel_name or "main").strip().lower()
    dirs = dirs or queue_dirs_for(ch)
    hub = inspect_hub_listener()
    if hub["online"] and (ch in hub["channels"] or "*" in hub["channels"]):
        return {
            "online": True,
            "status": "ONLINE_VIA_UNIFIED_HUB",
            "mode": "unified_hub",
            "pid": hub["pid"],
            "age_sec": hub["age_sec"],
            "updated_at": hub.get("updated_at"),
        }

    hb = read_json_safe(dirs["root"] / "listener.heartbeat.json")
    if not hb:
        return {"online": False, "status": "OFFLINE_NO_HEARTBEAT", "pid": None, "age_sec": None}
    pid = int(hb.get("pid") or 0)
    age = round(max(0.0, now_ts() - float(hb.get("updated_ts") or 0.0)), 1)
    state = str(hb.get("state") or "")
    pid_ok = is_pid_alive(pid) if pid else False
    if state == "waiting" and pid_ok and age <= HEARTBEAT_STALE_SEC:
        return {
            "online": True,
            "status": "ONLINE_WAITING",
            "mode": hb.get("mode", "channel_waiter"),
            "pid": pid,
            "age_sec": age,
            "updated_at": hb.get("updated_at"),
        }
    if state == "busy":
        if list(dirs["in_progress"].glob("*.json")):
            return {
                "online": True,
                "status": "ONLINE_BUSY_EXECUTING",
                "mode": hb.get("mode", "channel_waiter"),
                "pid": pid,
                "current_task_id": hb.get("current_task_id", ""),
                "age_sec": age,
                "updated_at": hb.get("updated_at"),
            }
    return {
        "online": False,
        "status": "OFFLINE_STALE_OR_EXITED",
        "pid": pid,
        "pid_alive": pid_ok,
        "last_state": state,
        "age_sec": age,
        "updated_at": hb.get("updated_at"),
    }


def get_all_queues_summary() -> dict:
    _, ch_map = cl.get_channels_map()
    hub = inspect_hub_listener()
    per_ch: dict[str, dict] = {}
    total_pending = 0
    total_in_progress = 0
    total_unread_replies = 0

    for ch, info in ch_map.items():
        dirs = queue_dirs_for(ch)
        reclaimed = reclaim_expired_leases(dirs)
        listener = inspect_channel_listener(ch, dirs)
        p_cnt = len(list(dirs["pending"].glob("*.json")))
        ip_cnt = len(list(dirs["in_progress"].glob("*.json")))
        c_cnt = len(list(dirs["completed"].glob("*.json")))
        f_cnt = len(list(dirs["failed"].glob("*.json")))
        total_pending += p_cnt
        total_in_progress += ip_cnt

        cursor = get_read_cursor(info["conversation_id"])
        scan = scan_transcript_replies(info["conversation_id"], after_step=cursor if cursor >= 0 else 10**9)
        unread_cnt = len(scan["replies"]) if cursor >= 0 else 0
        total_unread_replies += unread_cnt

        per_ch[ch] = {
            "label": info["label"],
            "conversation_id": info["conversation_id"],
            "listener_online": listener["online"],
            "listener_status": listener["status"],
            "pending": p_cnt,
            "in_progress": ip_cnt,
            "completed": c_cnt,
            "failed": f_cnt,
            "reclaimed": len(reclaimed),
            "read_cursor": cursor,
            "latest_final_step": scan["last_final_step"],
            "unread_replies": unread_cnt,
        }

    return {
        "checked_at": now_iso(),
        "unified_hub": hub,
        "total_pending": total_pending,
        "total_in_progress": total_in_progress,
        "total_unread_replies": total_unread_replies,
        "channels": per_ch,
    }


def maybe_notify_offline_wake(channel_name: str, task_id: str, title: str, min_global_gap_sec: float = 30.0) -> bool:
    """当任务积压在 pending 且 Muse 未在线监听时，去重触发一次轻提醒并写入 wake_alerts.jsonl。"""
    state_file = cl.get_data_dir() / "wake_alerts_sent.json"
    st = read_json_safe(state_file) or {"sent_ids": {}, "last_toast_ts": 0.0}
    sent_ids = st.get("sent_ids") if isinstance(st.get("sent_ids"), dict) else {}
    now = now_ts()
    if task_id in sent_ids:
        return False
    if now - float(st.get("last_toast_ts") or 0.0) < min_global_gap_sec:
        return False

    sent_ids = {k: v for k, v in sent_ids.items() if now - float(v) < 86400}
    sent_ids[task_id] = now
    st["sent_ids"] = sent_ids
    st["last_toast_ts"] = now
    atomic_write_json(state_file, st)

    alert_rec = {
        "time": now_iso(),
        "channel": channel_name,
        "task_id": task_id,
        "title": title,
        "reason": "muse_listener_offline",
    }
    try:
        with (cl.get_data_dir() / "wake_alerts.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(alert_rec, ensure_ascii=False) + "\n")
    except OSError:
        pass

    if os.name != "nt" or os.environ.get("MUSE_DISABLE_TOAST") == "1":
        return True

    safe_ch = re.sub(r"['\"`\r\n]", "", channel_name)[:24]
    safe_title = re.sub(r"['\"`\r\n]", "", title)[:64]
    ps_code = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.BalloonTipTitle = 'Antigravity -> Muse Pending Task'; "
        f"$n.BalloonTipText = '[{safe_ch}] {safe_title} (Muse listener offline - run wait-muse-hub.ps1)'; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(5000); "
        "Start-Sleep -Milliseconds 5200; "
        "$n.Dispose()"
    )
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_code],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except Exception:
        pass
    return True
