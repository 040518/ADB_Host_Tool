# -*- coding: utf-8 -*-
r"""CAN 助手本地配置持久化（%APPDATA%\ADB_Host_Tool\can_assistant.json）。"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Dict

from core.can_signals import builtin_signal_presets

DEFAULT_TX_PRESETS = [
    {"enabled": False, "name": "RK3568 计数测试", "can_id": "101", "is_extended": False,
     "is_rtr": False, "data": "00 00 00 01 52 4B 33 35", "period_ms": 500},
    {"enabled": False, "name": "STM32 心跳测试", "can_id": "201", "is_extended": False,
     "is_rtr": False, "data": "00 00 00 00 00 00 00 00", "period_ms": 500},
    {"enabled": False, "name": "紧急急停帧", "can_id": "080", "is_extended": False,
     "is_rtr": False, "data": "FF 00 00 00 00 00 00 FF", "period_ms": 1000},
]


def default_config() -> Dict[str, Any]:
    arm_rules = [r.to_dict() for r in builtin_signal_presets()["机械臂 0x201 关节角 + 0x202 电源"]]
    return {
        "version": 1,
        "can": {
            "channel": 0x51,
            "bitrate": 500000,
            "listen_only": False,
            "overwrite_mode": True,
            "id_filter": "",
        },
        "tx_items": [dict(item) for item in DEFAULT_TX_PRESETS],
        "signal_rules": arm_rules,
        "channel_colors": {},
    }


def config_path() -> str:
    base = os.environ.get("APPDATA") if os.name == "nt" else os.path.expanduser("~/.config")
    if not base:
        base = os.path.expanduser("~")
    directory = os.path.join(base, "ADB_Host_Tool")
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, "can_assistant.json")


def load_config(path: str = "") -> Dict[str, Any]:
    cfg = default_config()
    target = path or config_path()
    try:
        with open(target, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            can_sec = saved.get("can")
            if isinstance(can_sec, dict):
                cfg["can"].update(can_sec)
            tx_items = saved.get("tx_items")
            if isinstance(tx_items, list):
                cfg["tx_items"] = [x for x in tx_items if isinstance(x, dict)]
            rules = saved.get("signal_rules")
            if isinstance(rules, list):
                cfg["signal_rules"] = [x for x in rules if isinstance(x, dict)]
            colors = saved.get("channel_colors")
            if isinstance(colors, dict):
                cfg["channel_colors"] = {str(k): str(v) for k, v in colors.items()}
    except (OSError, ValueError, TypeError):
        pass
    return cfg


def save_config(config: Dict[str, Any], path: str = "") -> tuple[bool, str]:
    target = path or config_path()
    directory = os.path.dirname(os.path.abspath(target))
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".can_", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return True, target
    except OSError as e:
        return False, str(e)
