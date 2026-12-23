#!/usr/bin/env python3
"""统一配置加载模块（v2.0）：支持单会话配置与多频道热加载配置，兼容环境变量覆盖。"""
from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PLACEHOLDER_UUID = "00000000-0000-0000-0000-000000000000"


def script_dir() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent


def config_path() -> pathlib.Path:
    env_cfg = os.environ.get("MUSE_BRIDGE_CONFIG", "").strip()
    if env_cfg:
        return pathlib.Path(env_cfg).expanduser().resolve()
    return script_dir() / "config.json"


def config_mtime() -> float:
    path = config_path()
    try:
        return path.stat().st_mtime if path.exists() else 0.0
    except OSError:
        return 0.0


def load_raw_config() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8-sig")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"配置文件顶层必须是 JSON 对象: {path}")
    return data


def get_app_data_dir() -> pathlib.Path:
    env_val = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_val:
        return pathlib.Path(env_val).expanduser()
    return pathlib.Path.home() / ".gemini" / "antigravity"


def get_data_dir(cfg: dict[str, Any] | None = None) -> pathlib.Path:
    cfg = load_raw_config() if cfg is None else cfg
    for candidate in (
        os.environ.get("MUSE_BRIDGE_DATA_DIR", "").strip(),
        os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip(),
        str(cfg.get("data_dir", "") or "").strip(),
    ):
        if candidate:
            return pathlib.Path(candidate).expanduser()
    return get_app_data_dir() / "sidecar_data" / "muse-inbox" / "data"


def get_channels_map(cfg: dict[str, Any] | None = None) -> tuple[str, dict[str, dict[str, str]]]:
    """解析多频道映射表；兼容仅配置 default_conversation_id / allowed_conversations 的 v1 配置。"""
    cfg = load_raw_config() if cfg is None else cfg
    channels: dict[str, dict[str, str]] = {}

    raw_channels = cfg.get("channels")
    if isinstance(raw_channels, dict):
        for name, item in raw_channels.items():
            if not isinstance(item, dict):
                continue
            cid = str(item.get("conversation_id", "") or "").strip().lower()
            if not UUID_RE.match(cid) or cid == PLACEHOLDER_UUID:
                continue
            ch = str(name).strip().lower()
            if not ch:
                continue
            channels[ch] = {
                "channel": ch,
                "label": str(item.get("label") or ch),
                "conversation_id": cid,
                "queue_dir": str(item.get("queue_dir") or ("muse_tasks" if ch == "main" else f"{ch}_tasks")),
                "send_script": str(item.get("send_script") or "send-to-dy.ps1"),
            }

    # 向后兼容 v1：若未配置有效 channels，从 default_conversation_id / allowed_conversations 自动合成
    if not channels:
        default_cid = (
            os.environ.get("MUSE_BRIDGE_DEFAULT_CONV", "").strip()
            or str(cfg.get("default_conversation_id", "") or "").strip()
        ).lower()
        cands: list[str] = []
        if UUID_RE.match(default_cid) and default_cid != PLACEHOLDER_UUID:
            cands.append(default_cid)
        env_list = os.environ.get("MUSE_BRIDGE_ALLOWED_CONVS", "").strip()
        raw_allowed = [x.strip() for x in env_list.split(",") if x.strip()] if env_list else (
            cfg.get("allowed_conversations") if isinstance(cfg.get("allowed_conversations"), list) else []
        )
        for item in raw_allowed:
            s = str(item or "").strip().lower()
            if UUID_RE.match(s) and s != PLACEHOLDER_UUID and s not in cands:
                cands.append(s)

        for idx, cid in enumerate(cands):
            ch = "main" if idx == 0 else f"channel_{idx + 1}"
            channels[ch] = {
                "channel": ch,
                "label": "Main Controller" if idx == 0 else f"Channel {idx + 1}",
                "conversation_id": cid,
                "queue_dir": "muse_tasks" if idx == 0 else f"{ch}_tasks",
                "send_script": "send-to-dy.ps1",
            }

    default_ch = (
        os.environ.get("MUSE_BRIDGE_DEFAULT_CHANNEL", "").strip()
        or str(cfg.get("default_channel", "") or "").strip()
    ).lower()
    if default_ch not in channels:
        default_ch = next(iter(channels.keys()), "main")
    return default_ch, channels


def get_default_conversation_id(cfg: dict[str, Any] | None = None, required: bool = False) -> str:
    cfg = load_raw_config() if cfg is None else cfg
    val = (
        os.environ.get("MUSE_BRIDGE_DEFAULT_CONV", "").strip()
        or str(cfg.get("default_conversation_id", "") or "").strip()
    ).lower()
    if not UUID_RE.match(val) or val == PLACEHOLDER_UUID:
        def_ch, ch_map = get_channels_map(cfg)
        if def_ch in ch_map:
            val = ch_map[def_ch]["conversation_id"]
    if not UUID_RE.match(val) or val == PLACEHOLDER_UUID:
        val = ""
        if isinstance(cfg.get("allowed_conversations"), list):
            for item in cfg["allowed_conversations"]:
                s = str(item or "").strip().lower()
                if UUID_RE.match(s) and s != PLACEHOLDER_UUID:
                    val = s
                    break
    if required and (not UUID_RE.match(val) or val == PLACEHOLDER_UUID):
        raise ValueError(
            "未配置有效的目标会话 ID。请复制 config.example.json 为 config.json 并填写 "
            "default_conversation_id 或 channels（也可设置环境变量 MUSE_BRIDGE_DEFAULT_CONV）。"
        )
    return val


def get_allowed_conversations(cfg: dict[str, Any] | None = None) -> set[str]:
    cfg = load_raw_config() if cfg is None else cfg
    env_list = os.environ.get("MUSE_BRIDGE_ALLOWED_CONVS", "").strip()
    raw_items: list[str] = []
    if env_list:
        raw_items.extend([x.strip() for x in env_list.split(",") if x.strip()])
    elif isinstance(cfg.get("allowed_conversations"), list):
        raw_items.extend([str(x or "").strip() for x in cfg["allowed_conversations"]])

    allowed = {
        x.lower()
        for x in raw_items
        if UUID_RE.match(x.lower()) and x.lower() != PLACEHOLDER_UUID
    }
    _, ch_map = get_channels_map(cfg)
    for info in ch_map.values():
        allowed.add(info["conversation_id"])

    default_conv = get_default_conversation_id(cfg, required=False)
    if UUID_RE.match(default_conv) and default_conv != PLACEHOLDER_UUID:
        allowed.add(default_conv)
    return allowed


def resolve_conversation_or_channel(raw: str, cfg: dict[str, Any] | None = None, required: bool = False) -> str:
    """支持传入会话 UUID 或频道别名，解析为小写 UUID。"""
    cfg = load_raw_config() if cfg is None else cfg
    val = (raw or "").strip().lower()
    if not val:
        return get_default_conversation_id(cfg, required=required)
    _, ch_map = get_channels_map(cfg)
    if val in ch_map:
        return ch_map[val]["conversation_id"]
    if required and (not UUID_RE.match(val) or val == PLACEHOLDER_UUID):
        raise ValueError(f"无效的 conversation_id 或频道名: {raw}")
    return val


def get_poll_interval_ms(cfg: dict[str, Any] | None = None) -> int:
    cfg = load_raw_config() if cfg is None else cfg
    try:
        ms = int(cfg.get("poll_interval_ms", 400))
    except (TypeError, ValueError):
        ms = 400
    return max(100, ms)
