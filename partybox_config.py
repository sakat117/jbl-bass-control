#!/usr/bin/env python3
"""
Configuration & Scene Preset persistence for JBL PartyBox Controller.
Stored under ~/.config/jbl-bass-control/config.json.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "jbl-bass-control"
CONFIG_PATH = CONFIG_DIR / "config.json"

BUILTIN_SCENES: list[dict[str, Any]] = [
    {
        "id": "night",
        "name": "深夜・ナイト",
        "desc": "Bass OFF ＋ Chill EQ ＋ ライト消灯",
        "builtin": True,
        "bass_boost": 0,
        "eq_category": 0x22,  # Chill
        "light_on": False,
    },
    {
        "id": "talk",
        "name": "動画・トーク",
        "desc": "Bass OFF ＋ Vocal EQ ＋ ライト消灯",
        "builtin": True,
        "bass_boost": 0,
        "eq_category": 0x03,  # Vocal
        "light_on": False,
    },
    {
        "id": "cinema",
        "name": "映画・シネマ",
        "desc": "Bass DEEP ＋ Energetic EQ ＋ 暖色アンビエント光",
        "builtin": True,
        "bass_boost": 1,
        "eq_category": 0x08,  # Energetic
        "light_on": True,
        "light_pattern": 13,  # Freeze
        "light_static_color": True,
        "light_rgb": [255, 140, 20],
    },
    {
        "id": "party",
        "name": "パーティー全開",
        "desc": "Bass PUNCHY ＋ JBL Signature ＋ Neonライト",
        "builtin": True,
        "bass_boost": 2,
        "eq_category": 0x06,  # JBL Signature
        "light_on": True,
        "light_pattern": 2,  # Neon
        "light_static_color": False,
    },
]

DEFAULT_CONFIG: dict[str, Any] = {
    "custom_scenes": [],
    "saved_eq_curves": {
        "ウォーム低音": [3.0, 2.0, 0.5, 0.0, -0.5, 1.0, 1.5],
        "クリアドンシャリ": [3.5, 1.5, -1.0, -0.5, 1.5, 3.0, 4.0],
        "深夜小音量補正": [-4.5, -2.0, 0.5, 2.0, 1.5, 0.5, -1.0],
    },
    "dj_send_mode": "2byte",
    "auto_refresh_sec": 60,
    "auto_reconnect": True,
}


def load_config() -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not CONFIG_PATH.exists():
        return cfg
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if isinstance(raw.get("custom_scenes"), list):
                cfg["custom_scenes"] = raw["custom_scenes"]
            if isinstance(raw.get("saved_eq_curves"), dict):
                cfg["saved_eq_curves"].update(raw["saved_eq_curves"])
            if raw.get("dj_send_mode") in ("2byte", "1byte", "tlv"):
                cfg["dj_send_mode"] = raw["dj_send_mode"]
            if isinstance(raw.get("auto_refresh_sec"), int):
                cfg["auto_refresh_sec"] = max(0, raw["auto_refresh_sec"])
            if isinstance(raw.get("auto_reconnect"), bool):
                cfg["auto_reconnect"] = raw["auto_reconnect"]
    except Exception:
        pass
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = CONFIG_PATH.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(CONFIG_PATH)


def get_all_scenes(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    if cfg is None:
        cfg = load_config()
    custom = [s for s in cfg.get("custom_scenes", []) if isinstance(s, dict) and s.get("id") and s.get("name")]
    return copy.deepcopy(BUILTIN_SCENES) + custom


def find_scene(identifier: str, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    needle = identifier.strip().lower()
    for scene in get_all_scenes(cfg):
        if str(scene.get("id", "")).lower() == needle or str(scene.get("name", "")).lower() == needle:
            return scene
    return None
