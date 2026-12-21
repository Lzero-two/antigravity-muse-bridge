#!/usr/bin/env python3
"""统一配置加载模块：优先读取环境变量，其次读取同目录 config.json。"""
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


def get_default_conversation_id(cfg: dict[str, Any] | None = None, required: bool = False) -> str:
    cfg = load_raw_config() if cfg is None else cfg
    val = (
        os.environ.get("MUSE_BRIDGE_DEFAULT_CONV", "").strip()
        or str(cfg.get("default_conversation_id", "") or "").strip()
    ).lower()
    if not val and isinstance(cfg.get("allowed_conversations"), list):
        for item in cfg["allowed_conversations"]:
            s = str(item or "").strip().lower()
            if UUID_RE.match(s) and s != PLACEHOLDER_UUID:
                val = s
                break
    if required and (not UUID_RE.match(val) or val == PLACEHOLDER_UUID):
        raise ValueError(
            "未配置有效的目标会话 ID。请复制 config.example.json 为 config.json 并填写 "
            "default_conversation_id（或设置环境变量 MUSE_BRIDGE_DEFAULT_CONV）。"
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
    default_conv = get_default_conversation_id(cfg, required=False)
    if UUID_RE.match(default_conv) and default_conv != PLACEHOLDER_UUID:
        allowed.add(default_conv)
    return allowed


def get_poll_interval_ms(cfg: dict[str, Any] | None = None) -> int:
    cfg = load_raw_config() if cfg is None else cfg
    try:
        ms = int(cfg.get("poll_interval_ms", 500))
    except (TypeError, ValueError):
        ms = 500
    return max(100, ms)
