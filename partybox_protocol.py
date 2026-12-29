#!/usr/bin/env python3
"""
JBL PartyBox GATT-over-Classic (L2CAP PSM 31 / ATT) protocol & session layer.

Supports full control of JBL PartyBox speakers (verified on JBL PartyBox Encore 2, PID 0x2118):
- Bass Boost (OFF / DEEP / PUNCHY)
- 7-Band Parametric EQ & Factory Presets (0xE1/0xE2/0xE3) + Legacy 3-Band EQ fallback (0x91/0x92/0x93)
- Lightshow Master Switch, Patterns, RGB Static/Auto Colors, and 6 Zone Sub-Switches (0x31/0x32/0x33)
- Device Info, Battery / AC Mains Status, Audio Source, Firmware, Panel Lock, Feedback Tone, Power Off
- Player Volume (0..32), Mute, Transport (Play / Pause / Next / Prev)
- Microphone / Karaoke EQ (Bass / Treble / Echo) (0x71/0x72/0x73)
- DJ Sound Effects (0x51/0x52/0x53)
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
from pathlib import Path
import socket
import struct
import subprocess
import time
from typing import Any, Callable, Optional

JBL_SERVICE_UUID = "65786365-6c70-6f69-6e74-2e636f6d0000"
SVC_UUID_LE = bytes.fromhex("00006d6f632e746e696f706c65637865")
CHAR_RX_LE = bytes.fromhex("01006d6f632e746e696f706c65637865")
CHAR_TX_LE = bytes.fromhex("02006d6f632e746e696f706c65637865")
L2CAP_ATT_PSM = 31  # 0x001F (ATT over BR/EDR)

IDENT = 0xAA

# Commands using 2-byte big-endian length field on PartyBox / Harman SDK
LONG_LENGTH_COMMANDS = frozenset({0x96, 0x97, 0x98, 0x99, 0xE2, 0xE3})

# Protocol command bytes
CMD_ACK = 0x00
CMD_POWER_OFF = 0x03
CMD_REQ_DEV_INFO = 0x11
CMD_RET_DEV_INFO = 0x12
CMD_SET_DEV_INFO = 0x13
CMD_REQ_LIGHT_INFO = 0x31
CMD_RET_LIGHT_INFO = 0x32
CMD_SET_LIGHT_INFO = 0x33
CMD_NOTIFY_LIGHT = 0x34
CMD_REQ_PLAYER_INFO = 0x41
CMD_RET_PLAYER_INFO = 0x42
CMD_SET_PLAYER_INFO = 0x43
CMD_REQ_DJEFFECT = 0x51
CMD_RET_DJEFFECT = 0x52
CMD_SET_DJEFFECT = 0x53
CMD_NOTIFY_DJEFFECT = 0x54
CMD_REQ_BASS_BOOST = 0x61
CMD_RET_BASS_BOOST = 0x62
CMD_SET_BASS_BOOST = 0x63
CMD_NOTIFY_EQ_CHANGE = 0x64
CMD_REQ_KARAOKE = 0x71
CMD_RET_KARAOKE = 0x72
CMD_SET_KARAOKE = 0x73
CMD_NOTIFY_KARAOKE = 0x74
CMD_REQ_SIMPLE_EQ = 0x91
CMD_RET_SIMPLE_EQ = 0x92
CMD_SET_SIMPLE_EQ = 0x93
CMD_REQ_FEATURE_INFO = 0xA1
CMD_RET_FEATURE_INFO = 0xA2
CMD_REQ_7BAND_EQ = 0xE1
CMD_RET_7BAND_EQ = 0xE2
CMD_SET_7BAND_EQ = 0xE3
CMD_HEARTBEAT = 0xEA
CMD_REQ_FEEDBACK_TONE = 0xF1
CMD_RET_FEEDBACK_TONE = 0xF2
CMD_SET_FEEDBACK_TONE = 0xF3
CMD_UNSUPPORTED = 0xEE

#ATT PDU opcodes
ATT_ERROR_RSP = 0x01
ATT_MTU_REQ = 0x02
ATT_MTU_RSP = 0x03
ATT_FIND_INFO_REQ = 0x04
ATT_FIND_INFO_RSP = 0x05
ATT_FIND_BY_TYPE_REQ = 0x06
ATT_READ_BY_TYPE_REQ = 0x08
ATT_READ_BY_TYPE_RSP = 0x09
ATT_READ_BY_GROUP_REQ = 0x10
ATT_WRITE_REQ = 0x12
ATT_WRITE_RSP = 0x13
ATT_WRITE_CMD = 0x52
ATT_NOTIFY = 0x1B
ATT_INDICATE = 0x1D
ATT_CONFIRM = 0x1E
ATT_RESPONSE_OPCODES = frozenset({0x01, 0x03, 0x05, 0x07, 0x09, 0x0B, 0x0D, 0x0F, 0x11, 0x13, 0x17, 0x19, 0x21})
ATT_NO_REPLY_OPCODES = frozenset({ATT_CONFIRM, ATT_WRITE_CMD, 0xD2})

# Bass Boost Modes
MODES: dict[int, tuple[str, str, str]] = {
    0: ("off", "OFF", "ブーストなし（動画・トーク・深夜向け）"),
    1: ("deep", "DEEP", "Level 1：深く沈み込む重低音（映画・EDM向け）"),
    2: ("punchy", "PUNCHY", "Level 2：アタック感のある低音（ロック・ポップス向け）"),
}

MODE_ALIASES: dict[str, int] = {
    "0": 0,
    "off": 0,
    "none": 0,
    "1": 1,
    "deep": 1,
    "level1": 1,
    "2": 2,
    "punchy": 2,
    "level2": 2,
}

# Product ID -> Model Name
PRODUCTS: dict[str, str] = {
    "1f61": "JBL PartyBox 710",
    "1f5f": "JBL PartyBox 110",
    "1f5d": "JBL PartyBox 310",
    "2063": "JBL PartyBox Encore Essential",
    "2062": "JBL PartyBox Encore",
    "20dd": "JBL PartyBox Stage 320",
    "20e2": "JBL PartyBox Club 120",
    "2118": "JBL PartyBox Encore 2",
    "2120": "JBL PartyBox 520",
    "212e": "JBL PartyBox Encore Essential 2",
    "2156": "JBL PartyBox 720",
    "215b": "JBL PartyBox On-The-Go 2",
    "2173": "JBL PartyBox Encore 2 AI",
    "216a": "JBL PartyBox On-The-Go 2 AI",
    "2095": "JBL PartyBox Ultimate",
}

AUDIO_SOURCES: dict[int, str] = {
    0: "なし",
    1: "Bluetooth",
    2: "AUX",
    3: "USB",
    4: "Optical",
    7: "USB Audio",
}

PLAYER_STATUS_NAMES: dict[int, str] = {
    0: "停止",
    1: "一時停止中",
    2: "再生中",
}

PLAY_ACTION_PAUSE = 1
PLAY_ACTION_PLAY = 2
PLAY_ACTION_PREV = 3
PLAY_ACTION_NEXT = 4
VOLUME_MAX = 32

# Lightshow Patterns
LIGHT_PATTERNS: dict[int, tuple[str, str]] = {
    1: ("rock", "Rock"),
    2: ("neon", "Neon"),
    3: ("club", "Club"),
    4: ("flow", "Flow"),
    5: ("ripple", "Ripple"),
    6: ("cross", "Cross"),
    7: ("flash", "Flash"),
    9: ("loop", "Loop"),
    10: ("bounce", "Bounce"),
    11: ("trim", "Trim"),
    12: ("switch", "Switch"),
    13: ("freeze", "Freeze"),
    8: ("custom", "Custom"),
}

LIGHT_ZONE_TOKENS: tuple[tuple[int, str], ...] = (
    (0x38, "ゾーン 1 (メインリング)"),
    (0x39, "ゾーン 2 (ストロボ上)"),
    (0x40, "ゾーン 3 (ストロボ下)"),
    (0x41, "ゾーン 4 (スターリー/中央)"),
    (0x42, "ゾーン 5 (サイドバーL)"),
    (0x43, "ゾーン 6 (サイドバーR)"),
)

LIGHT_COLOR_PALETTE: tuple[tuple[str, str], ...] = (
    ("JBLオレンジ", "#FF5500"),
    ("ネオンシアン", "#00E5FF"),
    ("マゼンタ", "#FF007F"),
    ("エレクトリック紫", "#9D4EDD"),
    ("ライムグリーン", "#00F56B"),
    ("クリムゾン赤", "#FF1E1E"),
    ("ディープブルー", "#2563EB"),
    ("アンバー暖色", "#FFB703"),
    ("ピュアホワイト", "#FFFFFF"),
)

# ---------------------------------------------------------------------------
# 7-Band Parametric EQ Definitions (0xE1 / 0xE2 / 0xE3)
# ---------------------------------------------------------------------------

FILTER_LOW_SHELF = 0
FILTER_PEAKING = 1
FILTER_HIGH_SHELF = 2
FILTER_LOW_PASS = 3
FILTER_HIGH_PASS = 4

EQ_FREQUENCIES: tuple[int, ...] = (125, 250, 500, 1000, 2000, 4000, 8000)
EQ_LABELS: tuple[str, ...] = ("125Hz", "250Hz", "500Hz", "1kHz", "2kHz", "4kHz", "8kHz")

# Custom C2 filter shape: (filter_type, freq, q)
CUSTOM_EQ_SHAPE: tuple[tuple[int, float, float], ...] = (
    (FILTER_LOW_SHELF, 125.0, 0.707),
    (FILTER_PEAKING, 250.0, 2.0),
    (FILTER_PEAKING, 500.0, 2.0),
    (FILTER_PEAKING, 1000.0, 2.0),
    (FILTER_PEAKING, 2000.0, 2.0),
    (FILTER_PEAKING, 4000.0, 2.0),
    (FILTER_HIGH_SHELF, 8000.0, 0.707),
)

# Preset category ID -> (slug, display_name, description, [(filter_type, gain, freq, q), ...])
EQ_PRESETS: dict[int, tuple[str, str, str, tuple[tuple[int, float, float, float], ...]]] = {
    0x06: (
        "signature",
        "JBL Signature",
        "JBL標準のバランスに優れたサウンド",
        (
            (FILTER_LOW_SHELF, 0.0, 125.0, 0.707),
            (FILTER_PEAKING, 0.0, 250.0, 2.0),
            (FILTER_PEAKING, 0.0, 500.0, 2.0),
            (FILTER_PEAKING, 0.0, 1000.0, 2.0),
            (FILTER_PEAKING, 0.0, 2000.0, 2.0),
            (FILTER_PEAKING, 0.0, 4000.0, 2.0),
            (FILTER_HIGH_SHELF, 0.0, 8000.0, 0.707),
        ),
    ),
    0x22: (
        "chill",
        "Chill",
        "低域と高域の刺激を抑えた穏やかなBGM・夜間向け",
        (
            (FILTER_LOW_SHELF, -4.0, 200.0, 0.5),
            (FILTER_PEAKING, 0.0, 250.0, 2.0),
            (FILTER_PEAKING, 0.0, 500.0, 2.0),
            (FILTER_PEAKING, 0.0, 1000.0, 2.0),
            (FILTER_PEAKING, -3.0, 1500.0, 1.0),
            (FILTER_LOW_PASS, 0.0, 10000.0, 0.7),
            (FILTER_HIGH_SHELF, -3.0, 6000.0, 0.5),
        ),
    ),
    0x08: (
        "energetic",
        "Energetic",
        "中低域のパンチと明瞭感を強めたライブ向け",
        (
            (FILTER_LOW_SHELF, -2.0, 60.0, 0.707),
            (FILTER_PEAKING, 7.0, 200.0, 1.5),
            (FILTER_PEAKING, 0.0, 500.0, 2.0),
            (FILTER_PEAKING, 3.0, 1500.0, 2.0),
            (FILTER_PEAKING, 0.0, 2000.0, 2.0),
            (FILTER_PEAKING, 2.0, 7000.0, 2.0),
            (FILTER_HIGH_SHELF, 0.0, 8000.0, 0.707),
        ),
    ),
    0x03: (
        "vocal",
        "Vocal",
        "低域を抑えて声・セリフを聞き取りやすく強調",
        (
            (FILTER_LOW_SHELF, -5.0, 80.0, 0.5),
            (FILTER_PEAKING, 0.0, 250.0, 2.0),
            (FILTER_PEAKING, 0.0, 500.0, 2.0),
            (FILTER_PEAKING, 4.0, 1000.0, 1.0),
            (FILTER_PEAKING, -2.0, 9000.0, 0.7),
            (FILTER_PEAKING, 4.0, 4000.0, 1.0),
            (FILTER_LOW_PASS, 0.0, 9000.0, 0.7),
        ),
    ),
    0xC2: (
        "custom",
        "Custom",
        "7バンド自由調整カスタムEQ",
        (),
    ),
}

EQ_PRESET_ALIASES: dict[str, int] = {
    "signature": 0x06,
    "jbl": 0x06,
    "default": 0x06,
    "chill": 0x22,
    "relax": 0x22,
    "energetic": 0x08,
    "energy": 0x08,
    "vocal": 0x03,
    "voice": 0x03,
    "custom": 0xC2,
}

# Default DJ Sound Effects catalog
DJ_EFFECT_PRESETS: tuple[tuple[int, str, str], ...] = (
    (1, "Horn", "エアホーン"),
    (2, "Clapping", "拍手・歓声"),
    (3, "Scratch", "DJスクラッチ"),
    (4, "Bark", "ドッグバーク"),
    (5, "Ready", "Are You Ready"),
    (6, "Laser", "レーザー音"),
    (7, "Let's Go", "Let's Go!"),
    (8, "Hands Up", "Hands Up!"),
    (9, "Booing", "ブーイング"),
    (10, "Heyyy", "Heyyy!"),
    (11, "Game Show", "ファンファーレ"),
    (12, "Jump", "Jump!"),
)

# Legacy 3-band EQ byte mapping (-2..+2 <-> 4..0)
_SIMPLE_EQ_LV_TO_BYTE = {-2: 4, -1: 3, 0: 2, 1: 1, 2: 0}
_SIMPLE_EQ_BYTE_TO_LV = {v: k for k, v in _SIMPLE_EQ_LV_TO_BYTE.items()}


class PartyBoxError(RuntimeError):
    """Raised when Bluetooth discovery or speaker communication fails."""


@dataclasses.dataclass
class SpeakerDevice:
    mac: str
    name: str
    connected: bool
    dbus_path: str


@dataclasses.dataclass
class GattHandles:
    tx_handle: int
    tx_use_write_req: bool
    rx_handle: int
    cccd_handle: Optional[int]


@dataclasses.dataclass
class SpeakerState:
    mac: str = ""
    name: str = ""
    product_id: str = ""
    model_name: str = "JBL PartyBox"
    firmware: str = ""
    serial: str = ""
    audio_source: str = "Bluetooth"
    stereo_mode: str = ""

    # Power / Battery
    battery_percent: Optional[int] = None
    charging: bool = False
    ac_powered: bool = False

    # Player
    volume: int = 0
    muted: bool = False
    player_status: int = 0  # 0=off, 1=paused, 2=playing
    song: str = ""
    artist: str = ""

    # Sound / Bass / EQ
    bass_boost: int = 0
    has_7band_eq: bool = True
    eq_category: int = 0x06  # 0x06=Signature, 0x22=Chill, 0x08=Energetic, 0x03=Vocal, 0xC2=Custom
    eq_custom_gains: list[float] = dataclasses.field(default_factory=lambda: [0.0] * 7)
    # Fallback 3-band EQ
    simple_eq_enabled: bool = False
    simple_eq_bands: list[int] = dataclasses.field(default_factory=lambda: [0, 0, 0])

    # Lightshow
    light_on: bool = False
    light_pattern: int = 2
    light_static_color: bool = False
    light_rgb: tuple[int, int, int] = (255, 85, 0)
    light_zones: dict[int, bool] = dataclasses.field(default_factory=dict)
    supported_patterns: list[int] = dataclasses.field(default_factory=lambda: [2, 9, 10, 11, 12, 13, 8])

    # Mic / Karaoke
    mic_bass: int = 0     # -6..+6
    mic_treble: int = 0   # -6..+6
    mic_echo: int = 2     # 0..12

    # DJ Effects
    dj_info: tuple[int, ...] = ()

    # Device settings
    feedback_tone: bool = False
    lock_panel: bool = False
    volume_boost: bool = False
    features: dict[int, bool] = dataclasses.field(default_factory=dict)

    def battery_summary(self) -> str:
        if self.ac_powered:
            return "AC電源駆動"
        if self.battery_percent is not None:
            bolt = "⚡充電中 " if self.charging else ""
            return f"{bolt}{self.battery_percent}%"
        return "不明"

    def active_eq_name(self) -> str:
        if self.eq_category in EQ_PRESETS:
            return EQ_PRESETS[self.eq_category][1]
        return f"Preset (0x{self.eq_category:02X})"

    def active_eq_bands(self) -> list[tuple[int, float, float, float]]:
        """Return [(filter_type, gain_db, freq_hz, q)] for currently active EQ preset or Custom curve."""
        if self.eq_category in EQ_PRESETS and self.eq_category != 0xC2:
            return list(EQ_PRESETS[self.eq_category][3])
        gains = (self.eq_custom_gains + [0.0] * 7)[:7]
        return [
            (ftype, float(g), freq, q)
            for (ftype, freq, q), g in zip(CUSTOM_EQ_SHAPE, gains)
        ]


_HANDLE_CACHE: dict[str, GattHandles] = {}
_HANDLE_CACHE_PATH = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "jbl-bass-control" / "handles.json"


def _load_disk_handle_cache() -> None:
    if _HANDLE_CACHE or not _HANDLE_CACHE_PATH.exists():
        return
    try:
        raw = json.loads(_HANDLE_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for mac, item in raw.items():
                if isinstance(item, dict) and "tx_handle" in item and "rx_handle" in item:
                    _HANDLE_CACHE[mac.upper()] = GattHandles(
                        tx_handle=int(item["tx_handle"]),
                        tx_use_write_req=bool(item.get("tx_use_write_req", True)),
                        rx_handle=int(item["rx_handle"]),
                        cccd_handle=int(item["cccd_handle"]) if item.get("cccd_handle") is not None else None,
                    )
    except Exception:
        pass


def _save_disk_handle_cache() -> None:
    try:
        _HANDLE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            mac: dataclasses.asdict(h)
            for mac, h in _HANDLE_CACHE.items()
        }
        _HANDLE_CACHE_PATH.write_text(json.dumps(payload), encoding="utf-8")
    except Exception:
        pass


def _invalidate_handle_cache(mac: str) -> None:
    _HANDLE_CACHE.pop(mac.upper(), None)
    _save_disk_handle_cache()


# ---------------------------------------------------------------------------
# RBJ Biquad Frequency Response Helper (for GUI EQ Curve Visualization)
# ---------------------------------------------------------------------------


def biquad_band_db(freq: float, filter_type: int, gain_db: float, f0: float, q: float, fs: float = 48000.0) -> float:
    if q <= 0 or f0 <= 0 or freq <= 0:
        return 0.0
    a = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * f0 / fs
    sin_w0 = math.sin(w0)
    cos_w0 = math.cos(w0)
    alpha = sin_w0 / (2.0 * q)

    if filter_type == FILTER_PEAKING:
        b0 = 1.0 + alpha * a
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * a
        a0 = 1.0 + alpha / a
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / a
    elif filter_type == FILTER_LOW_SHELF:
        s = 2.0 * math.sqrt(a) * alpha
        b0 = a * ((a + 1.0) - (a - 1.0) * cos_w0 + s)
        b1 = 2.0 * a * ((a - 1.0) - (a + 1.0) * cos_w0)
        b2 = a * ((a + 1.0) - (a - 1.0) * cos_w0 - s)
        a0 = (a + 1.0) + (a - 1.0) * cos_w0 + s
        a1 = -2.0 * ((a - 1.0) + (a + 1.0) * cos_w0)
        a2 = (a + 1.0) + (a - 1.0) * cos_w0 - s
    elif filter_type == FILTER_HIGH_SHELF:
        s = 2.0 * math.sqrt(a) * alpha
        b0 = a * ((a + 1.0) + (a - 1.0) * cos_w0 + s)
        b1 = -2.0 * a * ((a - 1.0) + (a + 1.0) * cos_w0)
        b2 = a * ((a + 1.0) + (a - 1.0) * cos_w0 - s)
        a0 = (a + 1.0) - (a - 1.0) * cos_w0 + s
        a1 = 2.0 * ((a - 1.0) - (a + 1.0) * cos_w0)
        a2 = (a + 1.0) - (a - 1.0) * cos_w0 - s
    elif filter_type == FILTER_LOW_PASS:
        b0 = (1.0 - cos_w0) / 2.0
        b1 = 1.0 - cos_w0
        b2 = (1.0 - cos_w0) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    elif filter_type == FILTER_HIGH_PASS:
        b0 = (1.0 + cos_w0) / 2.0
        b1 = -(1.0 + cos_w0)
        b2 = (1.0 + cos_w0) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    else:
        return 0.0

    w = 2.0 * math.pi * freq / fs
    cw = math.cos(w)
    sw = math.sin(w)
    c2w = math.cos(2.0 * w)
    s2w = math.sin(2.0 * w)
    nr = b0 + b1 * cw + b2 * c2w
    ni = -(b1 * sw + b2 * s2w)
    dr = a0 + a1 * cw + a2 * c2w
    di = -(a1 * sw + a2 * s2w)
    denom = dr * dr + di * di
    if denom <= 1e-18:
        return 0.0
    mag_sq = max(1e-18, (nr * nr + ni * ni) / denom)
    return 10.0 * math.log10(mag_sq)


def eq_curve_response_db(freq: float, bands: list[tuple[int, float, float, float]], fs: float = 48000.0) -> float:
    return sum(biquad_band_db(freq, ftype, gain, f0, q, fs) for ftype, gain, f0, q in bands)


def snap_custom_band_gain(band_index: int, gain: float) -> float:
    """Snap custom EQ band gain to JBL's step grid (Band 0: -9..+6 with 0.75/0.5 step; Bands 1..6: -6..+6 in 0.5 step)."""
    if band_index == 0:
        clamped = max(-9.0, min(6.0, float(gain)))
        step = 0.75 if clamped < 0 else 0.5
    else:
        clamped = max(-6.0, min(6.0, float(gain)))
        step = 0.5
    snapped = round(clamped / step) * step
    return 0.0 if abs(snapped) < 1e-6 else round(snapped, 2)


# ---------------------------------------------------------------------------
# Frame Builder & Stream Parser
# ---------------------------------------------------------------------------


def encode_aa_frame(cmd: int, payload: bytes = b"", *, force_long: Optional[bool] = None) -> bytes:
    is_long = (cmd in LONG_LENGTH_COMMANDS or len(payload) > 255) if force_long is None else force_long
    if is_long:
        return bytes([IDENT, cmd & 0xFF]) + len(payload).to_bytes(2, "big") + payload
    return bytes([IDENT, cmd & 0xFF, len(payload)]) + payload


def encode_tlv_cmd(cmd: int, token: int, value: bytes | int, dev_idx: int = 0) -> bytes:
    if isinstance(value, int):
        val_bytes = bytes([value & 0xFF])
    else:
        val_bytes = bytes(value)
    return encode_aa_frame(cmd, bytes([dev_idx & 0xFF, token & 0xFF, len(val_bytes)]) + val_bytes)


def build_7band_eq_frame(category: int, custom_gains: Optional[list[float]] = None, sample_rate: int = 48000) -> bytes:
    if category in EQ_PRESETS and category != 0xC2:
        bands = list(EQ_PRESETS[category][3])
    else:
        category = 0xC2
        gains = ((custom_gains or [0.0] * 7) + [0.0] * 7)[:7]
        bands = [
            (ftype, snap_custom_band_gain(idx, g), freq, q)
            for idx, ((ftype, freq, q), g) in enumerate(zip(CUSTOM_EQ_SHAPE, gains))
        ]

    payload = bytearray([category & 0xFF, category & 0xFF, len(bands)])
    payload.extend(struct.pack(">I", sample_rate))
    for ftype, gain, freq, q in bands:
        payload.extend(struct.pack(">Bfff", ftype & 0xFF, float(gain), float(freq), float(q)))
    return encode_aa_frame(CMD_SET_7BAND_EQ, bytes(payload), force_long=True)


class FrameStreamDecoder:
    """Reassembles concatenated or split 0xAA frames from notification payloads."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def clear(self) -> None:
        self._buf.clear()

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self._buf.extend(data)
        frames: list[tuple[int, bytes]] = []
        while self._buf:
            if self._buf[0] != IDENT:
                idx = self._buf.find(IDENT)
                if idx < 0:
                    self._buf.clear()
                    break
                del self._buf[:idx]
            if len(self._buf) < 3:
                break
            cmd = self._buf[1]
            is_long = cmd in LONG_LENGTH_COMMANDS
            hdr = 4 if is_long else 3
            if len(self._buf) < hdr:
                break
            plen = int.from_bytes(self._buf[2:4], "big") if is_long else self._buf[2]
            if len(self._buf) < hdr + plen:
                break
            payload = bytes(self._buf[hdr : hdr + plen])
            del self._buf[: hdr + plen]
            frames.append((cmd, payload))
        return frames


def apply_frame_to_state(state: SpeakerState, cmd: int, payload: bytes) -> None:
    """Parse an incoming (cmd, payload) frame and update SpeakerState in place."""
    if cmd == CMD_RET_DEV_INFO and len(payload) >= 2:
        i = 1  # payload[0] is dev_idx
        while i + 2 <= len(payload):
            tok, ln = payload[i], payload[i + 1]
            val = payload[i + 2 : i + 2 + ln]
            i += 2 + ln
            if not val:
                continue
            if tok == 0x31:
                pid = val.hex().lower()
                state.product_id = pid.upper()
                swapped = pid[2:4] + pid[0:2] if len(pid) == 4 else pid
                model = PRODUCTS.get(pid) or PRODUCTS.get(swapped)
                if model:
                    state.model_name = model
            elif tok == 0x33:
                b = val[0]
                if b == 0xF0:
                    state.ac_powered = True
                    state.charging = False
                    state.battery_percent = None
                else:
                    state.ac_powered = False
                    state.charging = bool(b & 0x80)
                    state.battery_percent = b & 0x7F
            elif tok == 0x36:
                state.audio_source = AUDIO_SOURCES.get(val[0], f"Source {val[0]}")
            elif tok == 0x37 and len(val) == 6:
                state.mac = ":".join(f"{x:02X}" for x in val)
            elif tok == 0x3A:
                state.stereo_mode = val.decode("utf-8", "replace").strip()
            elif tok == 0x40:
                state.serial = val.decode("ascii", "replace").strip()
            elif tok == 0x41:
                state.firmware = ".".join(str(x) for x in val)
            elif tok == 0x54:
                state.volume_boost = bool(val[0])
            elif tok == 0x55:
                state.lock_panel = bool(val[0])
            elif tok == 0xC1:
                state.name = val.decode("utf-8", "replace").strip()

    elif cmd == CMD_RET_FEATURE_INFO:
        i = 0
        while i + 2 <= len(payload):
            tok, ln = payload[i], payload[i + 1]
            val = payload[i + 2 : i + 2 + ln]
            i += 2 + ln
            if ln == 1 and val:
                state.features[tok] = val[0] == 1

    elif cmd == CMD_RET_PLAYER_INFO and len(payload) >= 2:
        i = 1
        while i + 2 <= len(payload):
            tok, ln = payload[i], payload[i + 1]
            val = payload[i + 2 : i + 2 + ln]
            i += 2 + ln
            num = int.from_bytes(val, "big") if val else 0
            if tok == 0x41:
                state.player_status = num
            elif tok == 0x42:
                state.volume = num
            elif tok == 0x43:
                state.muted = bool(num)
            elif tok == 0x44:
                state.song = val.decode("utf-8", "replace").strip()
            elif tok == 0x45:
                state.artist = val.decode("utf-8", "replace").strip()

    elif cmd == CMD_RET_BASS_BOOST and payload:
        if payload[0] in MODES:
            state.bass_boost = payload[0]

    elif cmd == CMD_RET_LIGHT_INFO and len(payload) >= 2:
        i = 1
        while i + 2 <= len(payload):
            tok, ln = payload[i], payload[i + 1]
            val = payload[i + 2 : i + 2 + ln]
            i += 2 + ln
            if not val:
                continue
            if tok == 0x31:
                state.light_pattern = val[0]
            elif tok == 0x32 and len(val) >= 3:
                state.light_rgb = (val[0], val[1], val[2])
            elif tok == 0x36:
                state.light_static_color = bool(val[0])
            elif tok in (0x38, 0x39, 0x40, 0x41, 0x42, 0x43):
                state.light_zones[tok] = bool(val[0])
            elif tok == 0x4A:
                pats = [b for b in val if b in LIGHT_PATTERNS]
                if pats:
                    state.supported_patterns = pats
            elif tok == 0x99:
                state.light_on = bool(val[0])

    elif cmd == CMD_RET_7BAND_EQ and len(payload) >= 7:
        active_cat, _curve_cat, count = payload[0], payload[1], payload[2]
        if len(payload) >= 7 + count * 13:
            state.has_7band_eq = True
            state.eq_category = active_cat
            gains: list[float] = []
            for idx in range(min(count, 7)):
                off = 7 + idx * 13
                _ftype, gain, _freq, _q = struct.unpack(">Bfff", payload[off : off + 13])
                gains.append(round(float(gain), 2))
            if len(gains) == 7:
                state.eq_custom_gains = gains

    elif cmd == CMD_RET_SIMPLE_EQ and len(payload) >= 6:
        cat = payload[1]
        state.simple_eq_enabled = bool(payload[2])
        state.simple_eq_bands = [
            _SIMPLE_EQ_BYTE_TO_LV.get(payload[3], 0),
            _SIMPLE_EQ_BYTE_TO_LV.get(payload[4], 0),
            _SIMPLE_EQ_BYTE_TO_LV.get(payload[5], 0),
        ]
        if not state.has_7band_eq and cat in EQ_PRESETS:
            state.eq_category = cat

    elif cmd == CMD_RET_KARAOKE and len(payload) >= 3:
        state.mic_bass = max(-6, min(6, int(payload[0]) - 6))
        state.mic_treble = max(-6, min(6, int(payload[1]) - 6))
        state.mic_echo = max(0, min(12, int(payload[2])))

    elif cmd == CMD_NOTIFY_KARAOKE and len(payload) >= 2:
        pid, val = payload[0], payload[1]
        if pid == 1:
            state.mic_bass = max(-6, min(6, int(val) - 6))
        elif pid == 2:
            state.mic_treble = max(-6, min(6, int(val) - 6))
        elif pid == 3:
            state.mic_echo = max(0, min(12, int(val)))

    elif cmd == CMD_RET_DJEFFECT and payload:
        state.dj_info = tuple(payload)

    elif cmd == CMD_RET_FEEDBACK_TONE and payload:
        state.feedback_tone = bool(payload[0])


# ---------------------------------------------------------------------------
# BlueZ Discovery & Host-Initiated Reconnect
# ---------------------------------------------------------------------------


def discover_speakers(target_mac: Optional[str] = None) -> list[SpeakerDevice]:
    """Query BlueZ via busctl JSON to find paired JBL PartyBox speakers."""
    try:
        out = subprocess.check_output(
            [
                "busctl",
                "--json=short",
                "call",
                "org.bluez",
                "/",
                "org.freedesktop.DBus.ObjectManager",
                "GetManagedObjects",
            ],
            text=True,
            timeout=3.5,
        )
        root = json.loads(out)["data"][0]
    except Exception as exc:
        raise PartyBoxError(f"BlueZ (Bluetooth) 情報の取得に失敗しました: {exc}") from exc

    devices: list[SpeakerDevice] = []
    for path, ifaces in root.items():
        dev = ifaces.get("org.bluez.Device1")
        if not dev:
            continue
        mac = str(dev.get("Address", {}).get("data", "")).upper()
        name = str(dev.get("Name", {}).get("data") or dev.get("Alias", {}).get("data") or mac)
        connected = bool(dev.get("Connected", {}).get("data", False))
        uuids = [u.lower() for u in dev.get("UUIDs", {}).get("data", [])]

        if target_mac:
            if mac == target_mac.upper():
                devices.append(SpeakerDevice(mac=mac, name=name, connected=connected, dbus_path=path))
        else:
            is_partybox = (
                JBL_SERVICE_UUID in uuids
                or "partybox" in name.lower()
                or any(u.startswith(f"0000{pid}-") for pid in PRODUCTS for u in uuids)
            )
            if is_partybox:
                devices.append(SpeakerDevice(mac=mac, name=name, connected=connected, dbus_path=path))

    devices.sort(key=lambda d: (not d.connected, d.name))
    return devices


def select_speaker(target_mac: Optional[str] = None) -> SpeakerDevice:
    devices = discover_speakers(target_mac)
    if not devices:
        if target_mac:
            return SpeakerDevice(mac=target_mac.upper(), name=target_mac.upper(), connected=True, dbus_path="")
        raise PartyBoxError("ペアリング済みの JBL PartyBox が見つかりません。")
    return devices[0]


def reconnect_speaker_host_initiated(device: SpeakerDevice) -> None:
    """Force a Linux-initiated Classic Bluetooth connection (fixes speaker-initiated PSM 31 drops)."""
    if not device.dbus_path:
        devs = discover_speakers(device.mac)
        if not devs:
            raise PartyBoxError("再接続対象のデバイスが BlueZ 上に見つかりません。")
        device = devs[0]

    _invalidate_handle_cache(device.mac)
    if device.connected:
        subprocess.run(
            ["busctl", "call", "org.bluez", device.dbus_path, "org.bluez.Device1", "Disconnect"],
            check=False,
            timeout=6.0,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(1.2)

    res = subprocess.run(
        ["busctl", "call", "org.bluez", device.dbus_path, "org.bluez.Device1", "Connect"],
        capture_output=True,
        text=True,
        timeout=14.0,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        low = err.lower()
        # Only use temporary block recovery when racing the speaker's own reconnect ("busy" / "inprogress")
        if "busy" in low or "inprogress" in low:
            try:
                subprocess.run(
                    [
                        "busctl", "call", "org.bluez", device.dbus_path,
                        "org.freedesktop.DBus.Properties", "Set", "ssv",
                        "org.bluez.Device1", "Blocked", "b", "true",
                    ],
                    check=False,
                    timeout=4.0,
                )
                time.sleep(1.8)
            finally:
                subprocess.run(
                    [
                        "busctl", "call", "org.bluez", device.dbus_path,
                        "org.freedesktop.DBus.Properties", "Set", "ssv",
                        "org.bluez.Device1", "Blocked", "b", "false",
                    ],
                    check=False,
                    timeout=4.0,
                )
            time.sleep(0.3)
            res2 = subprocess.run(
                ["busctl", "call", "org.bluez", device.dbus_path, "org.bluez.Device1", "Connect"],
                capture_output=True,
                text=True,
                timeout=14.0,
            )
            if res2.returncode == 0:
                time.sleep(1.0)
                return
            err = (res2.stderr or res2.stdout).strip()
            low = err.lower()

        if "br-connection-unknown" in low or "page-timeout" in low or "host is down" in low:
            raise PartyBoxError(
                f"{device.name} に接続できませんでした（スピーカーの電源がオフ/オートスタンバイ状態か、範囲外の可能性があります）。"
            )
        raise PartyBoxError(f"Bluetooth 再接続に失敗しました: {err}")

    time.sleep(1.0)


# ---------------------------------------------------------------------------
# ATT-over-L2CAP (PSM 31) Session
# ---------------------------------------------------------------------------


class PartyBoxSession:
    """ATT-over-L2CAP (PSM 31) control session to a JBL PartyBox speaker."""

    def __init__(self, mac: str, timeout: float = 6.0) -> None:
        self.mac = mac.upper()
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self.decoder = FrameStreamDecoder()
        self.pending_frames: list[tuple[int, bytes]] = []

    def __enter__(self) -> "PartyBoxSession":
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        sock.settimeout(self.timeout)
        try:
            sock.connect((self.mac, L2CAP_ATT_PSM))
        except OSError as exc:
            sock.close()
            raise PartyBoxError(
                f"スピーカー ({self.mac}) の制御チャンネルに接続できませんでした ({exc})。\n"
                "スマホの JBL PartyBox アプリが開いている場合は閉じるか、「BT再接続」を試してください。"
            ) from exc
        self.sock = sock
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _answer_peer_att_request(self, pdu: bytes) -> None:
        """Answer ATT client requests sent by the speaker so it doesn't drop the channel."""
        assert self.sock is not None
        op = pdu[0]
        if op == ATT_MTU_REQ:
            reply = bytes([ATT_MTU_RSP]) + struct.pack("<H", 512)
        else:
            handle = pdu[1:3] if len(pdu) >= 3 else b"\x00\x00"
            code = 0x0A if op in (ATT_FIND_INFO_REQ, ATT_FIND_BY_TYPE_REQ, ATT_READ_BY_TYPE_REQ, ATT_READ_BY_GROUP_REQ) else 0x06
            reply = bytes([ATT_ERROR_RSP, op]) + handle + bytes([code])
        try:
            self.sock.send(reply)
        except OSError as exc:
            raise PartyBoxError(f"スピーカーとの通信が切断されました ({exc})。") from exc

    def _handle_incoming_att(self, pkt: bytes) -> Optional[bytes]:
        """Process incoming ATT packet; return response PDU if it's an ATT response, else None."""
        assert self.sock is not None
        op = pkt[0]
        if op in (ATT_NOTIFY, ATT_INDICATE):
            if op == ATT_INDICATE:
                try:
                    self.sock.send(bytes([ATT_CONFIRM]))
                except OSError as exc:
                    raise PartyBoxError(f"スピーカーとの通信が切断されました ({exc})。") from exc
            if len(pkt) > 3:
                self.pending_frames.extend(self.decoder.feed(pkt[3:]))
            return None
        if op in ATT_RESPONSE_OPCODES:
            return pkt
        if op not in ATT_NO_REPLY_OPCODES:
            self._answer_peer_att_request(pkt)
        return None

    def _att_request(self, pdu: bytes, timeout: Optional[float] = None) -> bytes:
        assert self.sock is not None
        wait = timeout if timeout is not None else min(self.timeout, 4.0)
        deadline = time.monotonic() + wait
        try:
            self.sock.settimeout(wait)
            self.sock.send(pdu)
            while time.monotonic() < deadline:
                rem = max(0.05, deadline - time.monotonic())
                self.sock.settimeout(rem)
                pkt = self.sock.recv(1024)
                if not pkt:
                    raise PartyBoxError("スピーカーから切断されました。")
                rsp = self._handle_incoming_att(pkt)
                if rsp is not None:
                    return rsp
        except TimeoutError as exc:
            raise PartyBoxError("ATT リクエストがタイムアウトしました。") from exc
        except OSError as exc:
            raise PartyBoxError(
                f"スピーカーから制御チャンネルが切断されました ({exc})。\n"
                "頻繁に切れる場合は「BT再接続」を1回実行すると安定します。"
            ) from exc
        raise PartyBoxError("ATT リクエストがタイムアウトしました。")

    def _discover_handles(self) -> GattHandles:
        _load_disk_handle_cache()
        if self.mac in _HANDLE_CACHE:
            return _HANDLE_CACHE[self.mac]

        # Discover characteristics across 0x0001..0xFFFF and stop early once both RX and TX are found
        tx_handle: Optional[int] = None
        tx_props = 0
        rx_handle: Optional[int] = None

        start = 0x0001
        while start <= 0xFFFF:
            resp = self._att_request(struct.pack("<BHHH", ATT_READ_BY_TYPE_REQ, start, 0xFFFF, 0x2803))
            if resp[0] == ATT_ERROR_RSP or resp[0] != ATT_READ_BY_TYPE_RSP or len(resp) < 4:
                break
            elen = resp[1]
            payload = resp[2:]
            last_decl = start
            for i in range(0, len(payload) - elen + 1, elen):
                chunk = payload[i : i + elen]
                if len(chunk) < 5:
                    continue
                decl_h, props, val_h = struct.unpack("<HBH", chunk[:5])
                uuid_le = chunk[5:]
                if uuid_le == CHAR_TX_LE:
                    tx_handle = val_h
                    tx_props = props
                elif uuid_le == CHAR_RX_LE:
                    rx_handle = val_h
                last_decl = decl_h
            if (tx_handle is not None and rx_handle is not None) or last_decl >= 0xFFFF or last_decl < start:
                break
            start = last_decl + 1

        if tx_handle is None or rx_handle is None:
            raise PartyBoxError("JBL 送受信用キャラクタリスティックが見つかりませんでした。")

        use_write_req = bool(tx_props & 0x08) or not bool(tx_props & 0x04)
        handles = GattHandles(
            tx_handle=tx_handle,
            tx_use_write_req=use_write_req,
            rx_handle=rx_handle,
            cccd_handle=rx_handle + 1,
        )
        _HANDLE_CACHE[self.mac] = handles
        _save_disk_handle_cache()
        return handles

    def _prepare(self) -> GattHandles:
        handles = self._discover_handles()
        if handles.cccd_handle is not None:
            resp = self._att_request(struct.pack("<BHH", ATT_WRITE_REQ, handles.cccd_handle, 0x0001))
            if resp[0] == ATT_ERROR_RSP:
                # Cached handle layout may be outdated; rediscover once
                _invalidate_handle_cache(self.mac)
                handles = self._discover_handles()
                if handles.cccd_handle is not None:
                    self._att_request(struct.pack("<BHH", ATT_WRITE_REQ, handles.cccd_handle, 0x0001))
        return handles

    def send_frame(self, handles: GattHandles, frame: bytes) -> None:
        assert self.sock is not None
        if handles.tx_use_write_req:
            resp = self._att_request(struct.pack("<BH", ATT_WRITE_REQ, handles.tx_handle) + frame)
            if resp[0] == ATT_ERROR_RSP:
                _invalidate_handle_cache(self.mac)
                handles = self._prepare()
                resp2 = self._att_request(struct.pack("<BH", ATT_WRITE_REQ, handles.tx_handle) + frame)
                if resp2[0] == ATT_ERROR_RSP:
                    raise PartyBoxError(f"コマンド書き込みエラー (ATT Error: {resp2.hex()})")
        else:
            try:
                self.sock.send(struct.pack("<BH", ATT_WRITE_CMD, handles.tx_handle) + frame)
            except OSError as exc:
                raise PartyBoxError(f"スピーカーへの送信に失敗しました ({exc})。") from exc

    def collect_frames(self, wait_seconds: float = 0.45, stop_on_cmds: Optional[set[int]] = None, ack_for: Optional[int] = None) -> list[tuple[int, bytes]]:
        assert self.sock is not None
        collected: list[tuple[int, bytes]] = []
        deadline = time.monotonic() + wait_seconds

        def check_done(cmd: int, payload: bytes) -> bool:
            if stop_on_cmds and cmd in stop_on_cmds:
                return True
            if ack_for is not None and cmd == CMD_ACK and len(payload) >= 2 and payload[0] == ack_for:
                return True
            return False

        while True:
            while self.pending_frames:
                item = self.pending_frames.pop(0)
                collected.append(item)
                if check_done(*item):
                    return collected

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.sock.settimeout(min(0.18, remaining))
            try:
                pkt = self.sock.recv(1024)
            except TimeoutError:
                continue
            except OSError:
                break
            if not pkt:
                break
            self._handle_incoming_att(pkt)
        return collected

    def _send_and_expect_ack(self, handles: GattHandles, frame: bytes, cmd_byte: int, wait_seconds: float = 1.2) -> list[tuple[int, bytes]]:
        self.send_frame(handles, frame)
        frames = self.collect_frames(wait_seconds=wait_seconds, ack_for=cmd_byte)
        for rcmd, payload in frames:
            if rcmd == CMD_ACK and len(payload) >= 2 and payload[0] == cmd_byte:
                if payload[1] != 0x00:
                    raise PartyBoxError(f"スピーカーがコマンド 0x{cmd_byte:02X} を拒否しました (status=0x{payload[1]:02X})")
            elif rcmd == CMD_UNSUPPORTED and payload and payload[0] == cmd_byte:
                raise PartyBoxError(f"このスピーカーはコマンド 0x{cmd_byte:02X} に非対応です。")
        return frames

    # -----------------------------------------------------------------------
    # Full State Snapshot Query
    # -----------------------------------------------------------------------

    def get_full_state(self, speaker_name: str = "") -> SpeakerState:
        handles = self._prepare()
        self.pending_frames.clear()
        state = SpeakerState(mac=self.mac, name=speaker_name)

        queries = [
            (encode_aa_frame(CMD_REQ_DEV_INFO), 0.18, None),
            (encode_aa_frame(CMD_REQ_FEATURE_INFO), 0.16, {CMD_RET_FEATURE_INFO}),
            (encode_aa_frame(CMD_REQ_PLAYER_INFO), 0.16, {CMD_RET_PLAYER_INFO}),
            (encode_aa_frame(CMD_REQ_BASS_BOOST), 0.16, {CMD_RET_BASS_BOOST}),
            (encode_aa_frame(CMD_REQ_LIGHT_INFO), 0.18, {CMD_NOTIFY_LIGHT}),
            (encode_aa_frame(CMD_REQ_7BAND_EQ), 0.18, {CMD_RET_7BAND_EQ}),
            (encode_aa_frame(CMD_REQ_KARAOKE), 0.16, {CMD_RET_KARAOKE}),
            (encode_aa_frame(CMD_REQ_DJEFFECT), 0.15, {CMD_RET_DJEFFECT}),
            (encode_aa_frame(CMD_REQ_FEEDBACK_TONE), 0.15, {CMD_RET_FEEDBACK_TONE}),
        ]

        got_any = False
        got_7band = False
        for q_frame, wait_s, stop_cmds in queries:
            try:
                self.send_frame(handles, q_frame)
                frames = self.collect_frames(wait_seconds=wait_s, stop_on_cmds=stop_cmds)
            except PartyBoxError:
                if got_any:
                    break
                raise
            for rcmd, payload in frames:
                got_any = True
                if rcmd == CMD_RET_7BAND_EQ:
                    got_7band = True
                apply_frame_to_state(state, rcmd, payload)

        if not got_7band and self.sock is not None:
            state.has_7band_eq = False
            try:
                self.send_frame(handles, encode_aa_frame(CMD_REQ_SIMPLE_EQ, b"\x00"))
                for rcmd, payload in self.collect_frames(wait_seconds=0.18, stop_on_cmds={CMD_RET_SIMPLE_EQ}):
                    got_any = True
                    apply_frame_to_state(state, rcmd, payload)
            except PartyBoxError:
                pass

        if not got_any:
            raise PartyBoxError(
                "スピーカーから状態応答がありませんでした。\n"
                "スピーカー側から自動接続された場合は「BT再接続」を押すと改善します。"
            )
        return state

    # -----------------------------------------------------------------------
    # Individual Feature Controls
    # -----------------------------------------------------------------------

    def get_bass_boost(self) -> int:
        handles = self._prepare()
        self.pending_frames.clear()
        self.send_frame(handles, encode_aa_frame(CMD_REQ_BASS_BOOST))
        for rcmd, payload in self.collect_frames(wait_seconds=1.6, stop_on_cmds={CMD_RET_BASS_BOOST}):
            if rcmd == CMD_RET_BASS_BOOST and payload and payload[0] in MODES:
                return payload[0]
        raise PartyBoxError(
            "スピーカーから Bass Boost 状態の応答がありませんでした。\n"
            "スピーカー側から自動接続された場合は「BT再接続」を押すと改善します。"
        )

    def set_bass_boost(self, level: int) -> int:
        if level not in MODES:
            raise ValueError(f"Invalid Bass Boost level: {level}")
        handles = self._prepare()
        self.pending_frames.clear()
        frames = self._send_and_expect_ack(handles, encode_aa_frame(CMD_SET_BASS_BOOST, bytes([level])), CMD_SET_BASS_BOOST)
        for rcmd, payload in frames:
            if rcmd == CMD_RET_BASS_BOOST and payload:
                return payload[0]
        return level

    def set_eq(self, category: int, custom_gains: Optional[list[float]] = None) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        frame = build_7band_eq_frame(category, custom_gains)
        self._send_and_expect_ack(handles, frame, CMD_SET_7BAND_EQ, wait_seconds=1.4)

    def set_simple_eq(self, enabled: bool, bass: int, mid: int, treble: int) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        b_bytes = [_SIMPLE_EQ_LV_TO_BYTE[max(-2, min(2, int(v)))] for v in (bass, mid, treble)]
        frame = encode_aa_frame(CMD_SET_SIMPLE_EQ, bytes([0x00, 0xC1, 1 if enabled else 0, *b_bytes]))
        self._send_and_expect_ack(handles, frame, CMD_SET_SIMPLE_EQ)

    def set_light_switch(self, on: bool, fallback_pattern: int = 2) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, 0x99, 1 if on else 0), CMD_SET_LIGHT_INFO)
        if on and fallback_pattern > 0:
            self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, 0x31, fallback_pattern), CMD_SET_LIGHT_INFO)

    def set_light_pattern(self, pattern_id: int) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        if pattern_id > 0:
            self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, 0x99, 1), CMD_SET_LIGHT_INFO)
        self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, 0x31, pattern_id), CMD_SET_LIGHT_INFO)

    def set_light_color(self, r: int, g: int, b: int, static: bool = True) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        if static:
            payload = bytes([0x00, 0x36, 0x01, 0x01, 0x32, 0x03, r & 0xFF, g & 0xFF, b & 0xFF])
            self._send_and_expect_ack(handles, encode_aa_frame(CMD_SET_LIGHT_INFO, payload), CMD_SET_LIGHT_INFO)
        else:
            self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, 0x36, 0), CMD_SET_LIGHT_INFO)

    def set_light_zone(self, zone_token: int, on: bool) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, zone_token, 1 if on else 0), CMD_SET_LIGHT_INFO)

    def set_volume(self, volume: int) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        clamped = max(0, min(VOLUME_MAX, int(volume)))
        self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_PLAYER_INFO, 0x42, clamped), CMD_SET_PLAYER_INFO)

    def set_mute(self, muted: bool) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_PLAYER_INFO, 0x43, 1 if muted else 0), CMD_SET_PLAYER_INFO)

    def player_action(self, action: int) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_PLAYER_INFO, 0x41, action), CMD_SET_PLAYER_INFO)

    def set_mic_param(self, param_id: int, value: int) -> None:
        """param_id: 1=Bass (-6..+6), 2=Treble (-6..+6), 3=Echo (0..12)."""
        handles = self._prepare()
        self.pending_frames.clear()
        if param_id in (1, 2):
            wire_val = max(0, min(12, int(value) + 6))
        elif param_id == 3:
            wire_val = max(0, min(12, int(value)))
        else:
            raise ValueError(f"Invalid mic param_id: {param_id}")
        self._send_and_expect_ack(handles, encode_aa_frame(CMD_SET_KARAOKE, bytes([param_id, wire_val])), CMD_SET_KARAOKE)

    def set_mic_all(self, bass: int, treble: int, echo: int) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        for pid, wire_val in (
            (1, max(0, min(12, int(bass) + 6))),
            (2, max(0, min(12, int(treble) + 6))),
            (3, max(0, min(12, int(echo)))),
        ):
            self._send_and_expect_ack(handles, encode_aa_frame(CMD_SET_KARAOKE, bytes([pid, wire_val])), CMD_SET_KARAOKE)
            time.sleep(0.05)

    def trigger_dj_effect(self, effect_id: int, mode: str = "2byte") -> None:
        """Trigger a DJ sound effect pad (effect_id: 0..15; 0=stop)."""
        handles = self._prepare()
        self.pending_frames.clear()
        eid = max(0, min(255, int(effect_id)))
        if mode == "1byte":
            payload = bytes([eid])
        elif mode == "tlv":
            payload = bytes([0x00, 0x31, 0x01, eid])
        else:
            payload = bytes([eid, 0x01 if eid > 0 else 0x00])
        self._send_and_expect_ack(handles, encode_aa_frame(CMD_SET_DJEFFECT, payload), CMD_SET_DJEFFECT)

    def set_feedback_tone(self, on: bool) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        self._send_and_expect_ack(handles, encode_aa_frame(CMD_SET_FEEDBACK_TONE, bytes([1 if on else 0])), CMD_SET_FEEDBACK_TONE)

    def set_lock_panel(self, on: bool) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_DEV_INFO, 0x55, 1 if on else 0), CMD_SET_DEV_INFO)

    def set_device_name(self, new_name: str) -> None:
        raw = new_name.strip().encode("utf-8")[:16]
        if not raw:
            raise ValueError("スピーカー名が空です。")
        handles = self._prepare()
        self.pending_frames.clear()
        self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_DEV_INFO, 0xC1, raw), CMD_SET_DEV_INFO)

    def power_off(self) -> None:
        handles = self._prepare()
        self.pending_frames.clear()
        self.send_frame(handles, encode_aa_frame(CMD_POWER_OFF, bytes([0x04])))
        self.collect_frames(wait_seconds=0.5, ack_for=CMD_POWER_OFF)

    def apply_scene_dict(self, scene: dict[str, Any]) -> None:
        """Apply multiple settings (Bass Boost, EQ, Lightshow, Volume) atomically in a single Bluetooth session."""
        handles = self._prepare()
        self.pending_frames.clear()

        if scene.get("bass_boost") is not None:
            lv = int(scene["bass_boost"])
            if lv in MODES:
                self._send_and_expect_ack(handles, encode_aa_frame(CMD_SET_BASS_BOOST, bytes([lv])), CMD_SET_BASS_BOOST)
                time.sleep(0.06)

        if scene.get("eq_category") is not None:
            cat = int(scene["eq_category"])
            gains = scene.get("eq_custom_gains")
            frame = build_7band_eq_frame(cat, gains)
            self._send_and_expect_ack(handles, frame, CMD_SET_7BAND_EQ, wait_seconds=1.4)
            time.sleep(0.06)

        if scene.get("light_on") is not None:
            on = bool(scene["light_on"])
            self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, 0x99, 1 if on else 0), CMD_SET_LIGHT_INFO)
            time.sleep(0.05)
            if on:
                pat = scene.get("light_pattern")
                if pat is not None and int(pat) > 0:
                    self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, 0x31, int(pat)), CMD_SET_LIGHT_INFO)
                    time.sleep(0.05)
                if scene.get("light_static_color") and scene.get("light_rgb"):
                    r, g, b = (int(x) & 0xFF for x in scene["light_rgb"][:3])
                    payload = bytes([0x00, 0x36, 0x01, 0x01, 0x32, 0x03, r, g, b])
                    self._send_and_expect_ack(handles, encode_aa_frame(CMD_SET_LIGHT_INFO, payload), CMD_SET_LIGHT_INFO)
                    time.sleep(0.05)
                elif scene.get("light_static_color") is False:
                    self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_LIGHT_INFO, 0x36, 0), CMD_SET_LIGHT_INFO)
                    time.sleep(0.05)

        if scene.get("volume") is not None:
            vol = max(0, min(VOLUME_MAX, int(scene["volume"])))
            self._send_and_expect_ack(handles, encode_tlv_cmd(CMD_SET_PLAYER_INFO, 0x42, vol), CMD_SET_PLAYER_INFO)


def connect_and_get_full_state(
    device: SpeakerDevice,
    *,
    auto_reconnect: bool = False,
    on_status: Optional[Callable[[str], None]] = None,
) -> tuple[SpeakerState, bool]:
    """Fetch full speaker state with a non-disruptive retry and optional host-initiated BT reconnect.

    Returns (state, did_reconnect).
    """
    if not device.connected:
        raise PartyBoxError(f"{device.name} ({device.mac}) が Bluetooth 接続されていません。")

    def _fetch(timeout: float = 4.0) -> SpeakerState:
        with PartyBoxSession(device.mac, timeout=timeout) as session:
            st = session.get_full_state(speaker_name=device.name)
        if not st.name:
            st.name = device.name
        return st

    try:
        return _fetch(timeout=4.0), False
    except PartyBoxError as first_err:
        # If the L2CAP connect itself timed out and auto_reconnect is enabled, skip redundant retry
        # and proceed directly to host-initiated BT reconnect to minimize startup delay.
        is_connect_timeout = "timed out" in str(first_err).lower()
        if not (is_connect_timeout and auto_reconnect):
            _invalidate_handle_cache(device.mac)
            time.sleep(0.35)
            try:
                return _fetch(timeout=3.0), False
            except PartyBoxError as second_err:
                if not auto_reconnect:
                    raise second_err from first_err
        elif not auto_reconnect:
            raise first_err

    # Speaker is Bluetooth-connected but PSM 31 control channel is unresponsive
    # (typically happens after speaker-initiated auto-reconnect).
    if on_status is not None:
        on_status(f"{device.name} はBT接続済みですが応答がないため、PC側から自動再接続中...")
    reconnect_speaker_host_initiated(device)
    if on_status is not None:
        on_status(f"{device.name} の再接続完了。状態を取得中...")
    return _fetch(timeout=6.0), True
