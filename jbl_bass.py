#!/usr/bin/env python3
"""
JBL PartyBox Full Controller for Linux (GATT-over-Classic / L2CAP PSM 31).

Supports both CLI and compact tabbed PyQt6 GUI + System Tray using Python stdlib + PyQt6.
Verified on JBL PartyBox Encore 2 (Alba PartyBox E2, PID 0x2118) on Ubuntu / BlueZ:
- Bass Boost (OFF / DEEP / PUNCHY)
- Scene One-Click Presets (Night / Talk / Cinema / Party + Custom Saved Scenes)
- 7-Band Parametric Equalizer (JBL Signature / Chill / Energetic / Vocal / Custom + Live Curve)
- Lightshow Control (ON/OFF, Patterns, Color Swatches & Picker, 6 Zone Sub-Switches)
- Microphone / Karaoke EQ (Bass / Treble / Echo) & DJ Sound Effect Pads
- Battery / AC Power Indicator, Master Volume & Transport, Panel Lock, Feedback Tone, Power Off
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import sys
import time
from typing import Any, Callable, Optional

from partybox_config import find_scene, get_all_scenes, load_config, save_config
from partybox_protocol import (
    CHAR_RX_LE,
    CHAR_TX_LE,
    CUSTOM_EQ_SHAPE,
    DJ_EFFECT_PRESETS,
    EQ_FREQUENCIES,
    EQ_LABELS,
    EQ_PRESET_ALIASES,
    EQ_PRESETS,
    JBL_SERVICE_UUID,
    L2CAP_ATT_PSM,
    LIGHT_COLOR_PALETTE,
    LIGHT_PATTERNS,
    LIGHT_ZONE_TOKENS,
    MODE_ALIASES,
    MODES,
    PLAY_ACTION_NEXT,
    PLAY_ACTION_PAUSE,
    PLAY_ACTION_PLAY,
    PLAY_ACTION_PREV,
    PLAYER_STATUS_NAMES,
    SVC_UUID_LE,
    VOLUME_MAX,
    GattHandles,
    PartyBoxError,
    PartyBoxSession,
    SpeakerDevice,
    SpeakerState,
    connect_and_get_full_state,
    discover_speakers,
    eq_curve_response_db,
    reconnect_speaker_host_initiated,
    select_speaker,
    snap_custom_band_gain,
)

__all__ = [
    "MODES",
    "MODE_ALIASES",
    "JBL_SERVICE_UUID",
    "SVC_UUID_LE",
    "CHAR_RX_LE",
    "CHAR_TX_LE",
    "L2CAP_ATT_PSM",
    "PartyBoxError",
    "SpeakerDevice",
    "GattHandles",
    "SpeakerState",
    "PartyBoxSession",
    "discover_speakers",
    "select_speaker",
    "reconnect_speaker_host_initiated",
    "query_bass_boost",
    "change_bass_boost",
    "query_full_state",
]


# ---------------------------------------------------------------------------
# High-Level Synchronous Helpers (CLI & Backward Compatibility)
# ---------------------------------------------------------------------------


def _require_connected_device(mac: Optional[str] = None) -> SpeakerDevice:
    dev = select_speaker(mac)
    if not dev.connected:
        raise PartyBoxError(f"{dev.name} ({dev.mac}) が Bluetooth 接続されていません。")
    return dev


def query_bass_boost(mac: Optional[str] = None) -> tuple[SpeakerDevice, int]:
    dev = _require_connected_device(mac)
    with PartyBoxSession(dev.mac) as session:
        level = session.get_bass_boost()
    return dev, level


def change_bass_boost(level: int, mac: Optional[str] = None) -> tuple[SpeakerDevice, int]:
    dev = _require_connected_device(mac)
    with PartyBoxSession(dev.mac) as session:
        new_level = session.set_bass_boost(level)
    return dev, new_level


def query_full_state(mac: Optional[str] = None) -> tuple[SpeakerDevice, SpeakerState]:
    dev = _require_connected_device(mac)
    with PartyBoxSession(dev.mac) as session:
        state = session.get_full_state(speaker_name=dev.name)
    if not state.name:
        state.name = dev.name
    return dev, state


def parse_hex_color(text: str) -> tuple[int, int, int]:
    cleaned = text.strip().lstrip("#")
    if len(cleaned) != 6:
        raise ValueError("カラーは #RRGGBB 形式で指定してください。")
    return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)


# ---------------------------------------------------------------------------
# PyQt6 Tabbed GUI & System Tray Mode
# ---------------------------------------------------------------------------


def run_gui(target_mac: Optional[str] = None, start_in_tray: bool = False) -> int:
    from PyQt6.QtCore import QPointF, Qt, QThread, QTimer, pyqtSignal
    from PyQt6.QtGui import (
        QAction,
        QActionGroup,
        QColor,
        QFont,
        QIcon,
        QKeySequence,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QShortcut,
    )
    from PyQt6.QtWidgets import (
        QApplication,
        QCheckBox,
        QColorDialog,
        QComboBox,
        QFrame,
        QGridLayout,
        QHBoxLayout,
        QInputDialog,
        QLabel,
        QLineEdit,
        QMenu,
        QMessageBox,
        QPushButton,
        QSlider,
        QSpinBox,
        QSystemTrayIcon,
        QTabWidget,
        QVBoxLayout,
        QWidget,
    )

    class EqCurveWidget(QWidget):
        """Compact live RBJ biquad frequency response curve widget."""

        def __init__(self, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self.setMinimumHeight(86)
            self.setMaximumHeight(98)
            self._bands: list[tuple[int, float, float, float]] = list(EQ_PRESETS[0x06][3])

        def set_bands(self, bands: list[tuple[int, float, float, float]]) -> None:
            self._bands = list(bands)
            self.update()

        def paintEvent(self, _event: Any) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w = float(self.width())
            h = float(self.height())
            pad_l, pad_r, pad_t, pad_b = 28.0, 10.0, 8.0, 16.0
            pw = max(10.0, w - pad_l - pad_r)
            ph = max(10.0, h - pad_t - pad_b)

            # Background box
            painter.setPen(QPen(QColor("#2F3542"), 1.0))
            painter.setBrush(QColor("#1B1E26"))
            painter.drawRoundedRect(0, 0, int(w) - 1, int(h) - 1, 8, 8)

            # Horizontal dB grid lines (+6, 0, -6)
            max_db = 9.5
            font = painter.font()
            font.setPointSize(8)
            painter.setFont(font)

            for db_mark in (6.0, 0.0, -6.0):
                y = pad_t + ph * (0.5 - db_mark / (2.0 * max_db))
                pen = QPen(QColor("#3E4656" if db_mark == 0 else "#282D38"), 1.0, Qt.PenStyle.DashLine if db_mark != 0 else Qt.PenStyle.SolidLine)
                painter.setPen(pen)
                painter.drawLine(int(pad_l), int(y), int(w - pad_r), int(y))
                painter.setPen(QColor("#7C8597"))
                lbl = f"{int(db_mark):+d}" if db_mark != 0 else "0dB"
                painter.drawText(3, int(y + 3), lbl)

            # Vertical frequency markers matching 7 bands
            f_min, f_max = 50.0, 14000.0
            log_min, log_max = math.log10(f_min), math.log10(f_max)
            for freq, text in ((125, "125"), (500, "500"), (1000, "1k"), (4000, "4k"), (8000, "8k")):
                tx = pad_l + pw * ((math.log10(freq) - log_min) / (log_max - log_min))
                painter.setPen(QPen(QColor("#252A34"), 1.0))
                painter.drawLine(int(tx), int(pad_t), int(tx), int(pad_t + ph))
                painter.setPen(QColor("#7C8597"))
                painter.drawText(int(tx - 10), int(h - 3), text)

            # Compute response curve
            steps = 72
            pts: list[QPointF] = []
            for i in range(steps + 1):
                ratio = i / steps
                freq = 10.0 ** (log_min + ratio * (log_max - log_min))
                db = max(-max_db, min(max_db, eq_curve_response_db(freq, self._bands)))
                x = pad_l + ratio * pw
                y = pad_t + ph * (0.5 - db / (2.0 * max_db))
                pts.append(QPointF(x, y))

            if pts:
                zero_y = pad_t + ph * 0.5
                fill_path = QPainterPath()
                fill_path.moveTo(pts[0].x(), zero_y)
                for pt in pts:
                    fill_path.lineTo(pt)
                fill_path.lineTo(pts[-1].x(), zero_y)
                fill_path.closeSubpath()

                grad = QLinearGradient(0.0, pad_t, 0.0, pad_t + ph)
                grad.setColorAt(0.0, QColor(255, 107, 43, 95))
                grad.setColorAt(0.5, QColor(255, 107, 43, 25))
                grad.setColorAt(1.0, QColor(59, 130, 246, 70))
                painter.fillPath(fill_path, grad)

                stroke_path = QPainterPath()
                stroke_path.moveTo(pts[0])
                for pt in pts[1:]:
                    stroke_path.lineTo(pt)
                painter.setPen(QPen(QColor("#FF6B2B"), 2.2))
                painter.drawPath(stroke_path)

    class BtTaskWorker(QThread):
        succeeded = pyqtSignal(str, object, str)  # task_name, SpeakerState | None, status_msg
        failed = pyqtSignal(str, bool, object)  # error_msg, silent, SpeakerDevice | None
        progress = pyqtSignal(str)  # intermediate status message

        def __init__(
            self,
            task_name: str,
            mac: Optional[str],
            fn: Callable[..., tuple[Optional[SpeakerState], str]],
            *,
            needs_session: bool = True,
            silent: bool = False,
            pass_progress: bool = False,
        ) -> None:
            super().__init__()
            self.task_name = task_name
            self.mac = mac
            self.fn = fn
            self.needs_session = needs_session
            self.silent = silent
            self.pass_progress = pass_progress

        def run(self) -> None:
            dev: Optional[SpeakerDevice] = None
            try:
                dev = select_speaker(self.mac)
                if not self.needs_session:
                    if self.pass_progress:
                        st, msg = self.fn(dev, None, self.progress.emit)
                    else:
                        st, msg = self.fn(dev, None)
                    self.succeeded.emit(self.task_name, st, msg)
                    return
                if not dev.connected:
                    raise PartyBoxError(f"{dev.name} ({dev.mac}) が Bluetooth 接続されていません。")
                with PartyBoxSession(dev.mac) as session:
                    if self.pass_progress:
                        st, msg = self.fn(dev, session, self.progress.emit)
                    else:
                        st, msg = self.fn(dev, session)
                self.succeeded.emit(self.task_name, st, msg)
            except Exception as exc:
                self.failed.emit(str(exc), self.silent, dev)

    class PartyBoxControlWindow(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.target_mac = target_mac
            self.cfg = load_config()
            self.state = SpeakerState()
            self.connected_ok = False
            self.worker: Optional[BtTaskWorker] = None
            self._queued_task: Optional[tuple[str, Callable[..., Any], bool, bool, str, bool]] = None
            self._last_auto_reconnect_ts: Optional[float] = None
            self._updating_ui = False
            self._quitting = False
            self._tray_notified = False

            # Widget registries
            self.mode_buttons: dict[int, QPushButton] = {}
            self.eq_preset_buttons: dict[int, QPushButton] = {}
            self.eq_sliders: list[QSlider] = []
            self.eq_val_labels: list[QLabel] = []
            self.light_pattern_buttons: dict[int, QPushButton] = {}
            self.light_zone_checks: dict[int, QCheckBox] = {}

            # Tray actions
            self.tray_icon: Optional[QSystemTrayIcon] = None
            self.tray_status_act: Optional[QAction] = None
            self.tray_bass_actions: dict[int, QAction] = {}
            self.tray_eq_actions: dict[int, QAction] = {}
            self.tray_light_act: Optional[QAction] = None
            self.tray_scene_menu: Optional[QMenu] = None

            # Debounce timers
            self.vol_timer = QTimer(self)
            self.vol_timer.setSingleShot(True)
            self.vol_timer.setInterval(180)
            self.vol_timer.timeout.connect(self._commit_volume)

            self.eq_timer = QTimer(self)
            self.eq_timer.setSingleShot(True)
            self.eq_timer.setInterval(260)
            self.eq_timer.timeout.connect(self._commit_custom_eq)

            self.mic_timer = QTimer(self)
            self.mic_timer.setSingleShot(True)
            self.mic_timer.setInterval(220)
            self.mic_timer.timeout.connect(self._commit_mic)

            self.poll_timer = QTimer(self)
            self.poll_timer.timeout.connect(self._on_auto_poll)
            poll_sec = int(self.cfg.get("auto_refresh_sec", 60))
            if poll_sec >= 15:
                self.poll_timer.start(poll_sec * 1000)

            icon_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "icon.svg")
            if os.path.exists(icon_path):
                raw_icon = QIcon(icon_path)
                self.app_icon = QIcon()
                for size in (16, 22, 24, 32, 48, 64):
                    pm = raw_icon.pixmap(size, size)
                    if not pm.isNull():
                        self.app_icon.addPixmap(pm)
                if self.app_icon.isNull():
                    self.app_icon = raw_icon
            else:
                self.app_icon = QIcon.fromTheme("audio-speakers")

            self.setWindowTitle("JBL PartyBox Controller")
            self.setWindowIcon(self.app_icon)
            self.setMinimumWidth(440)
            self.resize(456, 560)

            self._build_ui()
            self._setup_shortcuts()
            self._setup_tray()
            self.refresh_state()

        # -------------------------------------------------------------------
        # UI Construction
        # -------------------------------------------------------------------

        def _build_ui(self) -> None:
            self.setStyleSheet(
                """
                QWidget {
                    background-color: #16181D;
                    color: #F3F4F6;
                    font-size: 12.5px;
                }
                QFrame#HeaderCard, QFrame.SectionCard {
                    background-color: #20232B;
                    border: 1px solid #2F3542;
                    border-radius: 10px;
                }
                QLabel#BatteryBadge {
                    background-color: #2A303C;
                    border: 1px solid #3D4657;
                    border-radius: 9px;
                    padding: 3px 9px;
                    font-size: 11.5px;
                    font-weight: bold;
                    color: #E5E7EB;
                }
                QTabWidget::pane {
                    border: 1px solid #2D323F;
                    border-radius: 9px;
                    background-color: #1B1E25;
                    top: -1px;
                }
                QTabBar::tab {
                    background-color: #20242D;
                    color: #9CA3AF;
                    border: 1px solid #2D323F;
                    border-bottom: none;
                    border-top-left-radius: 7px;
                    border-top-right-radius: 7px;
                    padding: 6px 11px;
                    margin-right: 3px;
                    font-weight: 600;
                }
                QTabBar::tab:selected {
                    background-color: #1B1E25;
                    color: #FF6B2B;
                    border-color: #FF6B2B;
                    border-bottom: 1px solid #1B1E25;
                }
                QTabBar::tab:hover:!selected {
                    color: #E5E7EB;
                    background-color: #262B36;
                }
                QPushButton.ModeBtn {
                    background-color: #232731;
                    border: 2px solid #333947;
                    border-radius: 9px;
                    padding: 9px 12px;
                    text-align: left;
                    color: #E5E7EB;
                }
                QPushButton.ModeBtn:hover {
                    border-color: #FF6B2B;
                    background-color: #2A2F3B;
                }
                QPushButton.ModeBtn[active="true"] {
                    background-color: #3A2016;
                    border: 2px solid #FF5500;
                    color: #FFFFFF;
                }
                QPushButton.ChipBtn {
                    background-color: #242934;
                    border: 1px solid #383F4E;
                    border-radius: 7px;
                    padding: 6px 9px;
                    color: #D1D5DB;
                    font-weight: 600;
                }
                QPushButton.ChipBtn:hover {
                    border-color: #FF6B2B;
                    background-color: #2D3341;
                }
                QPushButton.ChipBtn[active="true"] {
                    background-color: #FF5500;
                    border-color: #FF7733;
                    color: #FFFFFF;
                }
                QPushButton.SceneBtn {
                    background-color: #232833;
                    border: 1px solid #373E4D;
                    border-radius: 8px;
                    padding: 8px 10px;
                    text-align: left;
                    color: #E5E7EB;
                }
                QPushButton.SceneBtn:hover {
                    border-color: #FF6B2B;
                    background-color: #2C3240;
                }
                QPushButton.PadBtn {
                    background-color: #252A36;
                    border: 1px solid #3A4254;
                    border-radius: 8px;
                    padding: 8px 6px;
                    color: #F3F4F6;
                    font-weight: 600;
                }
                QPushButton.PadBtn:hover {
                    background-color: #3A2218;
                    border-color: #FF6B2B;
                }
                QPushButton.PadBtn:pressed {
                    background-color: #FF5500;
                    color: #FFFFFF;
                }
                QPushButton.UtilBtn {
                    background-color: #232732;
                    border: 1px solid #383F4E;
                    border-radius: 7px;
                    padding: 6px 10px;
                    color: #D1D5DB;
                }
                QPushButton.UtilBtn:hover {
                    background-color: #2E3442;
                    border-color: #525B70;
                }
                QPushButton.DangerBtn {
                    background-color: #351C20;
                    border: 1px solid #6E2C35;
                    border-radius: 7px;
                    padding: 6px 10px;
                    color: #FCA5A5;
                }
                QPushButton.DangerBtn:hover {
                    background-color: #4B2228;
                    border-color: #EF4444;
                }
                QSlider::groove:horizontal {
                    height: 6px;
                    background: #2C3240;
                    border-radius: 3px;
                }
                QSlider::sub-page:horizontal {
                    background: #FF6B2B;
                    border-radius: 3px;
                }
                QSlider::handle:horizontal {
                    background: #F9FAFB;
                    border: 2px solid #FF5500;
                    width: 13px;
                    margin: -5px 0;
                    border-radius: 7px;
                }
                QSlider::groove:vertical {
                    width: 6px;
                    background: #2C3240;
                    border-radius: 3px;
                }
                QSlider::add-page:vertical {
                    background: #FF6B2B;
                    border-radius: 3px;
                }
                QSlider::handle:vertical {
                    background: #F9FAFB;
                    border: 2px solid #FF5500;
                    height: 13px;
                    margin: 0 -5px;
                    border-radius: 7px;
                }
                QLineEdit, QComboBox, QSpinBox {
                    background-color: #232833;
                    border: 1px solid #3A4152;
                    border-radius: 6px;
                    padding: 4px 8px;
                    color: #F3F4F6;
                }
                QCheckBox {
                    spacing: 6px;
                    background: transparent;
                }
                """
            )

            root = QVBoxLayout(self)
            root.setContentsMargins(13, 12, 13, 11)
            root.setSpacing(9)

            # ---- Header Card (Speaker + Battery + Quick Volume) ----
            header = QFrame()
            header.setObjectName("HeaderCard")
            h_vbox = QVBoxLayout(header)
            h_vbox.setContentsMargins(12, 9, 12, 9)
            h_vbox.setSpacing(6)

            top_row = QHBoxLayout()
            title_col = QVBoxLayout()
            title_col.setSpacing(1)

            self.title_label = QLabel("JBL PartyBox Controller")
            tfont = QFont()
            tfont.setPointSize(11)
            tfont.setBold(True)
            self.title_label.setFont(tfont)
            self.title_label.setStyleSheet("color: #FF6B2B; background: transparent;")

            self.device_label = QLabel("スピーカーを確認中...")
            self.device_label.setStyleSheet("color: #9CA3AF; font-size: 11.5px; background: transparent;")

            title_col.addWidget(self.title_label)
            title_col.addWidget(self.device_label)
            top_row.addLayout(title_col, 1)

            self.battery_badge = QLabel("電源確認中")
            self.battery_badge.setObjectName("BatteryBadge")
            top_row.addWidget(self.battery_badge, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
            h_vbox.addLayout(top_row)

            # Quick Volume row
            vol_row = QHBoxLayout()
            vol_row.setSpacing(8)
            self.mute_btn = QPushButton("音量")
            self.mute_btn.setProperty("class", "UtilBtn")
            self.mute_btn.setFixedWidth(56)
            self.mute_btn.clicked.connect(self._toggle_mute)
            vol_row.addWidget(self.mute_btn)

            self.vol_slider = QSlider(Qt.Orientation.Horizontal)
            self.vol_slider.setRange(0, VOLUME_MAX)
            self.vol_slider.setValue(0)
            self.vol_slider.valueChanged.connect(self._on_vol_slider_changed)
            vol_row.addWidget(self.vol_slider, 1)

            self.vol_value_label = QLabel("0 / 32")
            self.vol_value_label.setFixedWidth(48)
            self.vol_value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.vol_value_label.setStyleSheet("color: #D1D5DB; font-size: 11.5px; background: transparent;")
            vol_row.addWidget(self.vol_value_label)
            h_vbox.addLayout(vol_row)

            root.addWidget(header)

            # ---- Main Tab Widget ----
            self.tabs = QTabWidget()
            self.tabs.addTab(self._build_sound_tab(), "サウンド")
            self.tabs.addTab(self._build_eq_tab(), "イコライザー")
            self.tabs.addTab(self._build_light_tab(), "ライト")
            self.tabs.addTab(self._build_mic_dj_tab(), "マイク & DJ")
            self.tabs.addTab(self._build_device_tab(), "デバイス")
            root.addWidget(self.tabs, 1)

            # ---- Bottom Utility Controls ----
            util_row = QHBoxLayout()
            util_row.setSpacing(7)

            self.refresh_btn = QPushButton("状態を再取得 (R)")
            self.refresh_btn.setProperty("class", "UtilBtn")
            self.refresh_btn.clicked.connect(lambda: self.refresh_state(silent=False))
            util_row.addWidget(self.refresh_btn)

            self.reconnect_btn = QPushButton("BT再接続")
            self.reconnect_btn.setProperty("class", "UtilBtn")
            self.reconnect_btn.setToolTip("スピーカー側から自動接続されて応答しない時に、PC側から再接続します")
            self.reconnect_btn.clicked.connect(self._do_reconnect)
            util_row.addWidget(self.reconnect_btn)

            if QSystemTrayIcon.isSystemTrayAvailable():
                self.tray_btn = QPushButton("トレイに隠す")
                self.tray_btn.setProperty("class", "UtilBtn")
                self.tray_btn.clicked.connect(self.hide)
                util_row.addWidget(self.tray_btn)

            root.addLayout(util_row)

            self.status_label = QLabel("ショートカット: [0] OFF / [1] DEEP / [2] PUNCHY / [L] ライト切替 / [R] 再取得")
            self.status_label.setWordWrap(True)
            self.status_label.setStyleSheet("color: #9CA3AF; font-size: 11px; padding-top: 1px;")
            root.addWidget(self.status_label)

        def _build_sound_tab(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(10, 10, 10, 10)
            lay.setSpacing(8)

            sec_bass = QLabel("Bass Boost (重低音モード)")
            sec_bass.setStyleSheet("color: #9CA3AF; font-weight: bold; font-size: 11.5px;")
            lay.addWidget(sec_bass)

            for level, (_slug, label, desc) in MODES.items():
                btn = QPushButton(f"[{level}]  {label}  —  {desc}")
                btn.setProperty("class", "ModeBtn")
                btn.setProperty("active", False)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _c=False, lv=level: self._set_bass_boost(lv))
                self.mode_buttons[level] = btn
                lay.addWidget(btn)

            scene_hdr = QHBoxLayout()
            sec_scene = QLabel("シーン一発切替 (Bass＋EQ＋ライト同時適用)")
            sec_scene.setStyleSheet("color: #9CA3AF; font-weight: bold; font-size: 11.5px;")
            scene_hdr.addWidget(sec_scene, 1)

            save_scene_btn = QPushButton("＋ 現在状態を保存")
            save_scene_btn.setProperty("class", "UtilBtn")
            save_scene_btn.clicked.connect(self._save_current_as_scene)
            scene_hdr.addWidget(save_scene_btn)

            self.del_scene_btn = QPushButton("削除")
            self.del_scene_btn.setProperty("class", "UtilBtn")
            self.del_scene_btn.clicked.connect(self._delete_custom_scene_dialog)
            scene_hdr.addWidget(self.del_scene_btn)
            lay.addLayout(scene_hdr)

            self.scene_grid_host = QWidget()
            self.scene_grid = QGridLayout(self.scene_grid_host)
            self.scene_grid.setContentsMargins(0, 0, 0, 0)
            self.scene_grid.setSpacing(6)
            lay.addWidget(self.scene_grid_host)
            self._rebuild_scene_buttons()

            lay.addStretch(1)
            return page

        def _build_eq_tab(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(10, 10, 10, 10)
            lay.setSpacing(8)

            # Preset chips
            preset_row = QHBoxLayout()
            preset_row.setSpacing(5)
            for cat_id in (0x06, 0x22, 0x08, 0x03, 0xC2):
                _slug, name, desc, _bands = EQ_PRESETS[cat_id]
                btn = QPushButton(name.replace("JBL ", ""))
                btn.setToolTip(f"{name}: {desc}")
                btn.setProperty("class", "ChipBtn")
                btn.setProperty("active", False)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _c=False, cid=cat_id: self._select_eq_preset(cid))
                self.eq_preset_buttons[cat_id] = btn
                preset_row.addWidget(btn)
            lay.addLayout(preset_row)

            # Frequency response curve preview
            self.eq_curve = EqCurveWidget()
            lay.addWidget(self.eq_curve)

            # 7 Vertical sliders
            sliders_frame = QFrame()
            sliders_frame.setProperty("class", "SectionCard")
            s_hbox = QHBoxLayout(sliders_frame)
            s_hbox.setContentsMargins(8, 8, 8, 8)
            s_hbox.setSpacing(4)

            self.eq_sliders.clear()
            self.eq_val_labels.clear()
            for idx, freq_lbl in enumerate(EQ_LABELS):
                col = QVBoxLayout()
                col.setSpacing(3)

                val_lbl = QLabel("0.0")
                val_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                val_lbl.setStyleSheet("color: #E5E7EB; font-size: 10.5px; font-weight: bold; background: transparent;")
                col.addWidget(val_lbl)

                sld = QSlider(Qt.Orientation.Vertical)
                # Internal units: quarter-dB (value * 0.25 dB) so 0.5 and 0.75 steps map cleanly; range -36..+24 (-9..+6) or -24..+24 (-6..+6)
                min_q = -36 if idx == 0 else -24
                sld.setRange(min_q, 24)
                sld.setSingleStep(2)
                sld.setPageStep(4)
                sld.setValue(0)
                sld.setMinimumHeight(112)
                sld.valueChanged.connect(lambda _v, i=idx: self._on_eq_slider_changed(i))
                col.addWidget(sld, 1, Qt.AlignmentFlag.AlignHCenter)

                f_lbl = QLabel(freq_lbl)
                f_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                f_lbl.setStyleSheet("color: #9CA3AF; font-size: 10.5px; background: transparent;")
                col.addWidget(f_lbl)

                self.eq_sliders.append(sld)
                self.eq_val_labels.append(val_lbl)
                s_hbox.addLayout(col, 1)

            lay.addWidget(sliders_frame, 1)

            # Saved custom EQ curves bar
            curve_row = QHBoxLayout()
            curve_row.setSpacing(6)
            self.saved_eq_combo = QComboBox()
            self._reload_saved_eq_combo()
            curve_row.addWidget(self.saved_eq_combo, 1)

            load_curve_btn = QPushButton("読込")
            load_curve_btn.setProperty("class", "UtilBtn")
            load_curve_btn.clicked.connect(self._apply_saved_eq_curve)
            curve_row.addWidget(load_curve_btn)

            save_curve_btn = QPushButton("保存")
            save_curve_btn.setProperty("class", "UtilBtn")
            save_curve_btn.clicked.connect(self._save_custom_eq_curve)
            curve_row.addWidget(save_curve_btn)

            flat_btn = QPushButton("0dBリセット")
            flat_btn.setProperty("class", "UtilBtn")
            flat_btn.clicked.connect(self._reset_custom_eq_flat)
            curve_row.addWidget(flat_btn)

            lay.addLayout(curve_row)
            return page

        def _build_light_tab(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(10, 10, 10, 10)
            lay.setSpacing(9)

            # Master Light Toggle
            top_row = QHBoxLayout()
            self.light_master_btn = QPushButton("ライトショー: OFF")
            self.light_master_btn.setProperty("class", "ChipBtn")
            self.light_master_btn.setProperty("active", False)
            self.light_master_btn.setMinimumHeight(34)
            self.light_master_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.light_master_btn.clicked.connect(self._toggle_light_master)
            top_row.addWidget(self.light_master_btn, 1)

            self.auto_color_btn = QPushButton("オートカラー (ループ)")
            self.auto_color_btn.setProperty("class", "ChipBtn")
            self.auto_color_btn.setProperty("active", True)
            self.auto_color_btn.setMinimumHeight(34)
            self.auto_color_btn.clicked.connect(lambda: self._set_light_color(255, 255, 255, static=False))
            top_row.addWidget(self.auto_color_btn)
            lay.addLayout(top_row)

            # Pattern Grid
            pat_lbl = QLabel("ライティング・パターン")
            pat_lbl.setStyleSheet("color: #9CA3AF; font-weight: bold; font-size: 11.5px;")
            lay.addWidget(pat_lbl)

            self.pattern_grid_host = QWidget()
            self.pattern_grid = QGridLayout(self.pattern_grid_host)
            self.pattern_grid.setContentsMargins(0, 0, 0, 0)
            self.pattern_grid.setSpacing(5)
            lay.addWidget(self.pattern_grid_host)
            self._rebuild_light_pattern_buttons([2, 9, 10, 11, 12, 13, 8])

            # Color Swatches + Custom Color Picker
            col_lbl = QLabel("単色カラー固定")
            col_lbl.setStyleSheet("color: #9CA3AF; font-weight: bold; font-size: 11.5px;")
            lay.addWidget(col_lbl)

            swatch_row = QHBoxLayout()
            swatch_row.setSpacing(5)
            for cname, chex in LIGHT_COLOR_PALETTE:
                r, g, b = parse_hex_color(chex)
                sw = QPushButton("")
                sw.setToolTip(f"{cname} ({chex})")
                sw.setFixedSize(28, 28)
                sw.setCursor(Qt.CursorShape.PointingHandCursor)
                sw.setStyleSheet(
                    f"QPushButton {{ background-color: {chex}; border: 2px solid #374151; border-radius: 14px; }}"
                    f"QPushButton:hover {{ border: 2px solid #FFFFFF; }}"
                )
                sw.clicked.connect(lambda _c=False, rr=r, gg=g, bb=b: self._set_light_color(rr, gg, bb, static=True))
                swatch_row.addWidget(sw)

            picker_btn = QPushButton("自由色...")
            picker_btn.setProperty("class", "UtilBtn")
            picker_btn.clicked.connect(self._open_color_picker)
            swatch_row.addWidget(picker_btn, 1)
            lay.addLayout(swatch_row)

            # 6 Light Zone Sub-Switches
            zone_card = QFrame()
            zone_card.setProperty("class", "SectionCard")
            z_lay = QVBoxLayout(zone_card)
            z_lay.setContentsMargins(10, 8, 10, 8)
            z_lay.setSpacing(5)
            z_title = QLabel("ライト要素 個別ON/OFF")
            z_title.setStyleSheet("color: #9CA3AF; font-weight: bold; font-size: 11px; background: transparent;")
            z_lay.addWidget(z_title)

            z_grid = QGridLayout()
            z_grid.setSpacing(6)
            for idx, (tok, zname) in enumerate(LIGHT_ZONE_TOKENS):
                chk = QCheckBox(zname)
                chk.setChecked(True)
                chk.toggled.connect(lambda checked, t=tok: self._on_light_zone_toggled(t, checked))
                self.light_zone_checks[tok] = chk
                z_grid.addWidget(chk, idx // 2, idx % 2)
            z_lay.addLayout(z_grid)
            lay.addWidget(zone_card)

            lay.addStretch(1)
            return page

        def _build_mic_dj_tab(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(10, 10, 10, 10)
            lay.setSpacing(9)

            # Mic / Karaoke Card
            mic_card = QFrame()
            mic_card.setProperty("class", "SectionCard")
            m_lay = QVBoxLayout(mic_card)
            m_lay.setContentsMargins(10, 8, 10, 8)
            m_lay.setSpacing(6)

            m_hdr = QHBoxLayout()
            m_title = QLabel("マイク / カラオケ設定")
            m_title.setStyleSheet("color: #9CA3AF; font-weight: bold; font-size: 11.5px; background: transparent;")
            m_hdr.addWidget(m_title, 1)

            mic_reset_btn = QPushButton("標準にリセット")
            mic_reset_btn.setProperty("class", "UtilBtn")
            mic_reset_btn.clicked.connect(self._reset_mic_defaults)
            m_hdr.addWidget(mic_reset_btn)
            m_lay.addLayout(m_hdr)

            self.mic_bass_slider, self.mic_bass_lbl = self._make_labeled_slider(m_lay, "Mic Bass", -6, 6, 0)
            self.mic_treble_slider, self.mic_treble_lbl = self._make_labeled_slider(m_lay, "Mic Treble", -6, 6, 0)
            self.mic_echo_slider, self.mic_echo_lbl = self._make_labeled_slider(m_lay, "Mic Echo", 0, 12, 2, signed=False)
            lay.addWidget(mic_card)

            # DJ Sound Effects Card
            dj_hdr = QHBoxLayout()
            dj_title = QLabel("DJ サウンドエフェクト (ワンショット再生)")
            dj_title.setStyleSheet("color: #9CA3AF; font-weight: bold; font-size: 11.5px;")
            dj_hdr.addWidget(dj_title, 1)

            stop_dj_btn = QPushButton("■ 停止")
            stop_dj_btn.setProperty("class", "UtilBtn")
            stop_dj_btn.clicked.connect(lambda: self._trigger_dj(0))
            dj_hdr.addWidget(stop_dj_btn)
            lay.addLayout(dj_hdr)

            pad_grid = QGridLayout()
            pad_grid.setSpacing(5)
            for idx, (eid, ename, ejp) in enumerate(DJ_EFFECT_PRESETS):
                btn = QPushButton(f"{ename}\n({ejp})")
                btn.setProperty("class", "PadBtn")
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _c=False, i=eid: self._trigger_dj(i))
                pad_grid.addWidget(btn, idx // 4, idx % 4)
            lay.addLayout(pad_grid)

            # Custom DJ ID & wire mode bar
            dj_opt = QHBoxLayout()
            dj_opt.setSpacing(6)
            dj_opt.addWidget(QLabel("送信形式:"))
            self.dj_mode_combo = QComboBox()
            self.dj_mode_combo.addItem("標準 (2byte)", "2byte")
            self.dj_mode_combo.addItem("短縮 (1byte)", "1byte")
            self.dj_mode_combo.addItem("TLV (0x31)", "tlv")
            cur_mode = self.cfg.get("dj_send_mode", "2byte")
            m_idx = self.dj_mode_combo.findData(cur_mode)
            if m_idx >= 0:
                self.dj_mode_combo.setCurrentIndex(m_idx)
            self.dj_mode_combo.currentIndexChanged.connect(self._on_dj_mode_changed)
            dj_opt.addWidget(self.dj_mode_combo)

            dj_opt.addWidget(QLabel("ID直接送信:"))
            self.dj_custom_spin = QSpinBox()
            self.dj_custom_spin.setRange(0, 31)
            self.dj_custom_spin.setValue(14)
            dj_opt.addWidget(self.dj_custom_spin)

            dj_test_btn = QPushButton("再生")
            dj_test_btn.setProperty("class", "UtilBtn")
            dj_test_btn.clicked.connect(lambda: self._trigger_dj(self.dj_custom_spin.value()))
            dj_opt.addWidget(dj_test_btn)
            dj_opt.addStretch(1)
            lay.addLayout(dj_opt)

            lay.addStretch(1)
            return page

        def _make_labeled_slider(
            self,
            parent_layout: QVBoxLayout,
            title: str,
            lo: int,
            hi: int,
            init: int,
            *,
            signed: bool = True,
        ) -> tuple[QSlider, QLabel]:
            row = QHBoxLayout()
            lbl = QLabel(title)
            lbl.setFixedWidth(78)
            lbl.setStyleSheet("background: transparent; color: #D1D5DB;")
            row.addWidget(lbl)

            sld = QSlider(Qt.Orientation.Horizontal)
            sld.setRange(lo, hi)
            sld.setValue(init)
            row.addWidget(sld, 1)

            val_lbl = QLabel(f"{init:+d}" if signed and init > 0 else str(init))
            val_lbl.setFixedWidth(30)
            val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            val_lbl.setStyleSheet("background: transparent; font-weight: bold; color: #F3F4F6;")
            row.addWidget(val_lbl)

            def _on_chg(v: int) -> None:
                val_lbl.setText(f"{v:+d}" if signed and v > 0 else str(v))
                if not self._updating_ui:
                    self.mic_timer.start()

            sld.valueChanged.connect(_on_chg)
            parent_layout.addLayout(row)
            return sld, val_lbl

        def _build_device_tab(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(10, 10, 10, 10)
            lay.setSpacing(9)

            # Transport card
            tr_card = QFrame()
            tr_card.setProperty("class", "SectionCard")
            tr_lay = QVBoxLayout(tr_card)
            tr_lay.setContentsMargins(10, 8, 10, 8)
            tr_lay.setSpacing(6)

            self.player_info_lbl = QLabel("再生状態: —")
            self.player_info_lbl.setStyleSheet("color: #D1D5DB; font-size: 11.5px; background: transparent;")
            tr_lay.addWidget(self.player_info_lbl)

            tr_btns = QHBoxLayout()
            for label, act_code in (
                ("⏮ 前曲", PLAY_ACTION_PREV),
                ("▶ 再生", PLAY_ACTION_PLAY),
                ("⏸ 一時停止", PLAY_ACTION_PAUSE),
                ("⏭ 次曲", PLAY_ACTION_NEXT),
            ):
                b = QPushButton(label)
                b.setProperty("class", "UtilBtn")
                b.clicked.connect(lambda _c=False, a=act_code: self._player_action(a))
                tr_btns.addWidget(b)
            tr_lay.addLayout(tr_btns)
            lay.addWidget(tr_card)

            # Hardware toggles card
            hw_card = QFrame()
            hw_card.setProperty("class", "SectionCard")
            hw_lay = QVBoxLayout(hw_card)
            hw_lay.setContentsMargins(10, 8, 10, 8)
            hw_lay.setSpacing(7)

            self.lock_panel_chk = QCheckBox("本体トップパネルをロック (物理ボタンの誤操作防止)")
            self.lock_panel_chk.toggled.connect(self._on_lock_panel_toggled)
            hw_lay.addWidget(self.lock_panel_chk)

            self.feedback_tone_chk = QCheckBox("スピーカー操作音 (起動・ボタン操作時の効果音)")
            self.feedback_tone_chk.toggled.connect(self._on_feedback_tone_toggled)
            hw_lay.addWidget(self.feedback_tone_chk)

            self.auto_reconnect_chk = QCheckBox("BT接続済みなのに応答しない時は自動でPC側から再接続する")
            self.auto_reconnect_chk.setChecked(bool(self.cfg.get("auto_reconnect", True)))
            self.auto_reconnect_chk.toggled.connect(self._on_auto_reconnect_toggled)
            hw_lay.addWidget(self.auto_reconnect_chk)

            name_row = QHBoxLayout()
            name_row.addWidget(QLabel("デバイス名:"))
            self.rename_edit = QLineEdit()
            self.rename_edit.setMaxLength(16)
            self.rename_edit.setPlaceholderText("スピーカー名 (最大16文字)")
            name_row.addWidget(self.rename_edit, 1)
            rename_btn = QPushButton("名前変更")
            rename_btn.setProperty("class", "UtilBtn")
            rename_btn.clicked.connect(self._rename_speaker)
            name_row.addWidget(rename_btn)
            hw_lay.addLayout(name_row)
            lay.addWidget(hw_card)

            # Detailed Info Card
            info_card = QFrame()
            info_card.setProperty("class", "SectionCard")
            i_lay = QVBoxLayout(info_card)
            i_lay.setContentsMargins(10, 8, 10, 8)
            self.device_details_lbl = QLabel("モデル: —\nファームウェア: —\n入力ソース: —\nシリアル / MAC: —")
            self.device_details_lbl.setStyleSheet("color: #9CA3AF; font-size: 11.5px; background: transparent;")
            self.device_details_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            i_lay.addWidget(self.device_details_lbl)
            lay.addWidget(info_card)

            # Remote Power Off
            pwr_row = QHBoxLayout()
            pwr_row.addStretch(1)
            power_btn = QPushButton("スピーカーの電源を切る")
            power_btn.setProperty("class", "DangerBtn")
            power_btn.clicked.connect(self._confirm_power_off)
            pwr_row.addWidget(power_btn)
            lay.addLayout(pwr_row)

            lay.addStretch(1)
            return page

        # -------------------------------------------------------------------
        # Dynamic Scene & Light Pattern Builders
        # -------------------------------------------------------------------

        def _rebuild_scene_buttons(self) -> None:
            while self.scene_grid.count():
                item = self.scene_grid.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.deleteLater()

            scenes = get_all_scenes(self.cfg)
            has_custom = any(not s.get("builtin") for s in scenes)
            self.del_scene_btn.setEnabled(has_custom)

            for idx, sc in enumerate(scenes):
                tag = "" if sc.get("builtin") else " ★"
                btn = QPushButton(f"{sc['name']}{tag}\n{sc.get('desc', '')}")
                btn.setProperty("class", "SceneBtn")
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _c=False, s=sc: self._apply_scene(s))
                self.scene_grid.addWidget(btn, idx // 2, idx % 2)

            self._rebuild_tray_scenes()

        def _rebuild_light_pattern_buttons(self, pattern_ids: list[int]) -> None:
            existing = list(self.light_pattern_buttons.keys())
            if existing == pattern_ids and existing:
                return
            while self.pattern_grid.count():
                item = self.pattern_grid.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.deleteLater()
            self.light_pattern_buttons.clear()

            ids = [pid for pid in pattern_ids if pid in LIGHT_PATTERNS] or list(LIGHT_PATTERNS.keys())
            for idx, pid in enumerate(ids):
                _slug, pname = LIGHT_PATTERNS[pid]
                btn = QPushButton(pname)
                btn.setProperty("class", "ChipBtn")
                btn.setProperty("active", pid == self.state.light_pattern and self.state.light_on)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _c=False, p=pid: self._set_light_pattern(p))
                self.light_pattern_buttons[pid] = btn
                self.pattern_grid.addWidget(btn, idx // 4, idx % 4)

        def _reload_saved_eq_combo(self) -> None:
            self.saved_eq_combo.clear()
            for name in self.cfg.get("saved_eq_curves", {}):
                self.saved_eq_combo.addItem(name)

        # -------------------------------------------------------------------
        # Shortcuts & System Tray
        # -------------------------------------------------------------------

        def _setup_shortcuts(self) -> None:
            for level in MODES:
                QShortcut(QKeySequence(str(level)), self, activated=lambda lv=level: self._set_bass_boost(lv))
            QShortcut(QKeySequence("R"), self, activated=lambda: self.refresh_state(silent=False))
            QShortcut(QKeySequence("L"), self, activated=self._toggle_light_master)

        def _setup_tray(self) -> None:
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return

            tray = QSystemTrayIcon(self.app_icon, self)
            tray.setToolTip("JBL PartyBox Controller")
            menu = QMenu()

            self.tray_status_act = QAction("JBL PartyBox: 確認中...", self)
            self.tray_status_act.setEnabled(False)
            menu.addAction(self.tray_status_act)

            open_act = QAction("ウインドウを表示", self)
            open_act.triggered.connect(self._restore_from_tray)
            menu.addAction(open_act)
            menu.addSeparator()

            # Scenes submenu
            self.tray_scene_menu = menu.addMenu("シーン一発切替")
            self._rebuild_tray_scenes()

            # Bass Boost submenu
            bass_menu = menu.addMenu("Bass Boost")
            b_group = QActionGroup(self)
            b_group.setExclusive(True)
            for level, (_slug, label, _desc) in MODES.items():
                act = QAction(f"{label}", self)
                act.setCheckable(True)
                act.triggered.connect(lambda _c=False, lv=level: self._set_bass_boost(lv))
                b_group.addAction(act)
                bass_menu.addAction(act)
                self.tray_bass_actions[level] = act

            # EQ Presets submenu
            eq_menu = menu.addMenu("EQプリセット")
            e_group = QActionGroup(self)
            e_group.setExclusive(True)
            for cid, (_slug, name, _desc, _bands) in EQ_PRESETS.items():
                act = QAction(name, self)
                act.setCheckable(True)
                act.triggered.connect(lambda _c=False, c=cid: self._select_eq_preset(c))
                e_group.addAction(act)
                eq_menu.addAction(act)
                self.tray_eq_actions[cid] = act

            # Lightshow quick toggle
            self.tray_light_act = QAction("ライトショー ON", self)
            self.tray_light_act.setCheckable(True)
            self.tray_light_act.triggered.connect(lambda checked: self._set_light_master(checked))
            menu.addAction(self.tray_light_act)

            menu.addSeparator()
            refresh_act = QAction("状態を再取得", self)
            refresh_act.triggered.connect(lambda: self.refresh_state(silent=False))
            menu.addAction(refresh_act)

            reconn_act = QAction("BT再接続", self)
            reconn_act.triggered.connect(self._do_reconnect)
            menu.addAction(reconn_act)

            quit_act = QAction("終了", self)
            quit_act.triggered.connect(self._quit_app)
            menu.addAction(quit_act)

            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            tray.show()
            self.tray_icon = tray

        def _rebuild_tray_scenes(self) -> None:
            if self.tray_scene_menu is None:
                return
            self.tray_scene_menu.clear()
            for sc in get_all_scenes(self.cfg):
                act = QAction(f"{sc['name']} ({sc.get('desc', '')})", self)
                act.triggered.connect(lambda _c=False, s=sc: self._apply_scene(s))
                self.tray_scene_menu.addAction(act)

        def _restore_from_tray(self) -> None:
            self.showNormal()
            self.raise_()
            self.activateWindow()
            self.refresh_state(silent=self.connected_ok)

        def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
            if reason in (
                QSystemTrayIcon.ActivationReason.Trigger,
                QSystemTrayIcon.ActivationReason.DoubleClick,
            ):
                if self.isVisible():
                    self.hide()
                else:
                    self._restore_from_tray()

        # -------------------------------------------------------------------
        # Background Task Runner
        # -------------------------------------------------------------------

        def _run_bt_task(
            self,
            task_name: str,
            busy_msg: str,
            fn: Callable[..., tuple[Optional[SpeakerState], str]],
            *,
            needs_session: bool = True,
            silent: bool = False,
            pass_progress: bool = False,
        ) -> None:
            if self.worker is not None and self.worker.isRunning():
                if not silent:
                    self._queued_task = (task_name, fn, needs_session, silent, busy_msg, pass_progress)
                return

            if not silent:
                self.refresh_btn.setEnabled(False)
                self.reconnect_btn.setEnabled(False)
                self.status_label.setStyleSheet("color: #FCD34D; font-size: 11px; padding-top: 1px;")
                self.status_label.setText(busy_msg)

            self.worker = BtTaskWorker(
                task_name,
                self.target_mac,
                fn,
                needs_session=needs_session,
                silent=silent,
                pass_progress=pass_progress,
            )
            self.worker.succeeded.connect(self._on_task_succeeded)
            self.worker.failed.connect(self._on_task_failed)
            self.worker.progress.connect(self._on_task_progress)
            self.worker.start()

        def _on_task_progress(self, msg: str) -> None:
            if msg:
                self.status_label.setStyleSheet("color: #FCD34D; font-size: 11px; padding-top: 1px;")
                self.status_label.setText(msg)

        def _on_task_succeeded(self, _task_name: str, new_state: object, msg: str) -> None:
            self.connected_ok = True
            self.refresh_btn.setEnabled(True)
            self.reconnect_btn.setEnabled(True)
            if isinstance(new_state, SpeakerState):
                self.state = new_state
                self._sync_ui_from_state()
            if msg:
                self.status_label.setStyleSheet("color: #A7F3D0; font-size: 11px; padding-top: 1px;")
                self.status_label.setText(msg)

            if self._queued_task is not None:
                q_name, q_fn, q_sess, q_silent, q_msg, q_prog = self._queued_task
                self._queued_task = None
                self._run_bt_task(q_name, q_msg, q_fn, needs_session=q_sess, silent=q_silent, pass_progress=q_prog)

        def _on_task_failed(self, err_msg: str, silent: bool, dev_obj: object = None) -> None:
            self.refresh_btn.setEnabled(True)
            self.reconnect_btn.setEnabled(True)
            if not silent:
                self.connected_ok = False
                if isinstance(dev_obj, SpeakerDevice) and dev_obj.connected:
                    self.device_label.setText(f"{dev_obj.name}  (BT接続済み・制御未応答)")
                    self.battery_badge.setText("制御未応答")
                else:
                    self.device_label.setText("未接続 または 応答なし")
                    self.battery_badge.setText("未接続")
                self.battery_badge.setStyleSheet(
                    "background-color: #351C20; border: 1px solid #7F1D1D; border-radius: 9px; padding: 3px 9px; color: #FCA5A5;"
                )
                self.status_label.setStyleSheet("color: #FCA5A5; font-size: 11px; padding-top: 1px;")
                self.status_label.setText(err_msg)
                if not self.isVisible() and self.tray_icon:
                    self.tray_icon.showMessage("JBL PartyBox エラー", err_msg, QSystemTrayIcon.MessageIcon.Warning, 4000)
            self._queued_task = None

        def _on_auto_poll(self) -> None:
            if self.worker is not None and self.worker.isRunning():
                return
            if self.vol_timer.isActive() or self.eq_timer.isActive() or self.mic_timer.isActive():
                return
            self.refresh_state(silent=True)

        # -------------------------------------------------------------------
        # State -> UI Synchronization
        # -------------------------------------------------------------------

        def _repolish(self, widget: QWidget, active: bool) -> None:
            widget.setProperty("active", active)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()

        def _sync_ui_from_state(self) -> None:
            self._updating_ui = True
            try:
                st = self.state
                disp_name = st.name or st.mac
                self.device_label.setText(f"{disp_name}  ({st.model_name})")

                # Battery badge
                bat_txt = st.battery_summary()
                if st.ac_powered:
                    self.battery_badge.setText(f"🔌 {bat_txt}")
                    self.battery_badge.setStyleSheet(
                        "background-color: #1A332A; border: 1px solid #059669; border-radius: 9px; padding: 3px 9px; color: #A7F3D0; font-weight: bold;"
                    )
                elif st.battery_percent is not None:
                    icon = "⚡" if st.charging else ("🪫" if st.battery_percent <= 20 else "🔋")
                    self.battery_badge.setText(f"{icon} {bat_txt}")
                    if st.battery_percent <= 20 and not st.charging:
                        self.battery_badge.setStyleSheet(
                            "background-color: #3B1D1D; border: 1px solid #DC2626; border-radius: 9px; padding: 3px 9px; color: #FCA5A5; font-weight: bold;"
                        )
                    else:
                        self.battery_badge.setStyleSheet(
                            "background-color: #1E293B; border: 1px solid #3B82F6; border-radius: 9px; padding: 3px 9px; color: #BFDBFE; font-weight: bold;"
                        )
                else:
                    self.battery_badge.setText("接続中")

                # Volume & Mute
                if not self.vol_slider.isSliderDown():
                    self.vol_slider.setValue(st.volume)
                self.vol_value_label.setText("ミュート" if st.muted else f"{st.volume} / {VOLUME_MAX}")
                self.mute_btn.setText("解除" if st.muted else "消音")

                # Bass Boost buttons
                for lv, btn in self.mode_buttons.items():
                    self._repolish(btn, lv == st.bass_boost)
                for lv, act in self.tray_bass_actions.items():
                    act.setChecked(lv == st.bass_boost)

                # EQ Preset buttons, Sliders, and Live Curve
                for cid, btn in self.eq_preset_buttons.items():
                    self._repolish(btn, cid == st.eq_category)
                for cid, act in self.tray_eq_actions.items():
                    act.setChecked(cid == st.eq_category)

                gains = (st.eq_custom_gains + [0.0] * 7)[:7]
                for idx, (sld, lbl) in enumerate(zip(self.eq_sliders, self.eq_val_labels)):
                    g = gains[idx]
                    if not sld.isSliderDown():
                        sld.setValue(int(round(g * 4.0)))
                    lbl.setText(f"{g:+.1f}".rstrip("0").rstrip(".") if g != 0 else "0")
                self.eq_curve.set_bands(st.active_eq_bands())

                # Lightshow
                self._rebuild_light_pattern_buttons(st.supported_patterns)
                self.light_master_btn.setText("ライトショー: ON" if st.light_on else "ライトショー: OFF")
                self._repolish(self.light_master_btn, st.light_on)
                self._repolish(self.auto_color_btn, st.light_on and not st.light_static_color)
                for pid, btn in self.light_pattern_buttons.items():
                    self._repolish(btn, st.light_on and pid == st.light_pattern)
                for tok, chk in self.light_zone_checks.items():
                    if tok in st.light_zones:
                        chk.setChecked(st.light_zones[tok])
                if self.tray_light_act:
                    self.tray_light_act.setChecked(st.light_on)

                # Mic / Karaoke
                if not self.mic_bass_slider.isSliderDown():
                    self.mic_bass_slider.setValue(st.mic_bass)
                    self.mic_bass_lbl.setText(f"{st.mic_bass:+d}" if st.mic_bass > 0 else str(st.mic_bass))
                if not self.mic_treble_slider.isSliderDown():
                    self.mic_treble_slider.setValue(st.mic_treble)
                    self.mic_treble_lbl.setText(f"{st.mic_treble:+d}" if st.mic_treble > 0 else str(st.mic_treble))
                if not self.mic_echo_slider.isSliderDown():
                    self.mic_echo_slider.setValue(st.mic_echo)
                    self.mic_echo_lbl.setText(str(st.mic_echo))

                # Device tab
                p_stat = PLAYER_STATUS_NAMES.get(st.player_status, str(st.player_status))
                track = f" — {st.song}" if st.song and st.song != "Not Playing" else ""
                self.player_info_lbl.setText(f"再生状態: {p_stat}{track}  |  入力: {st.audio_source}")
                self.lock_panel_chk.setChecked(st.lock_panel)
                self.feedback_tone_chk.setChecked(st.feedback_tone)
                if not self.rename_edit.hasFocus() and st.name:
                    self.rename_edit.setText(st.name)

                stereo_txt = f" ({st.stereo_mode})" if st.stereo_mode else ""
                self.device_details_lbl.setText(
                    f"モデル: {st.model_name} (PID: {st.product_id or '—'}){stereo_txt}\n"
                    f"電源 / バッテリー: {bat_txt}  |  ファームウェア: {st.firmware or '—'}\n"
                    f"入力ソース: {st.audio_source}  |  MAC: {st.mac or '—'}  |  S/N: {st.serial or '—'}"
                )

                # Tray summary & tooltip
                bass_title = MODES.get(st.bass_boost, ("", "OFF", ""))[1]
                eq_title = st.active_eq_name()
                light_title = "ON" if st.light_on else "OFF"
                summary = f"{disp_name} | {bat_txt} | Bass:{bass_title} | EQ:{eq_title} | Light:{light_title}"
                if self.tray_status_act:
                    self.tray_status_act.setText(summary)
                if self.tray_icon:
                    self.tray_icon.setToolTip(
                        f"{st.model_name} ({disp_name})\n"
                        f"電源: {bat_txt} / 音量: {st.volume}\n"
                        f"Bass Boost: {bass_title} / EQ: {eq_title}\n"
                        f"ライトショー: {light_title}"
                    )
            finally:
                self._updating_ui = False

        # -------------------------------------------------------------------
        # User Action Handlers
        # -------------------------------------------------------------------

        def refresh_state(self, silent: bool = False, allow_auto_reconnect: Optional[bool] = None) -> None:
            auto_cfg = bool(self.cfg.get("auto_reconnect", True))
            if allow_auto_reconnect is None:
                cooldown_ok = self._last_auto_reconnect_ts is None or (time.monotonic() - self._last_auto_reconnect_ts) >= 120.0
                # Allow automatic host-initiated reconnect only when not yet connected to control channel
                do_auto = auto_cfg and (not self.connected_ok) and (not silent or cooldown_ok)
            else:
                do_auto = bool(allow_auto_reconnect) and auto_cfg

            def _job(
                dev: SpeakerDevice,
                _session: Optional[PartyBoxSession],
                emit_progress: Callable[[str], None],
            ) -> tuple[Optional[SpeakerState], str]:
                def _on_progress(text: str) -> None:
                    self._last_auto_reconnect_ts = time.monotonic()
                    if not silent:
                        emit_progress(text)

                st, did_reconn = connect_and_get_full_state(
                    dev,
                    auto_reconnect=do_auto,
                    on_status=_on_progress,
                )
                if did_reconn:
                    self._last_auto_reconnect_ts = time.monotonic()
                bass_name = MODES.get(st.bass_boost, ("", "OFF", ""))[1]
                if did_reconn:
                    msg = f"PC側から自動再接続完了 — Bass: {bass_name} / EQ: {st.active_eq_name()} / 電源: {st.battery_summary()}"
                else:
                    msg = "" if silent else f"取得完了 — Bass: {bass_name} / EQ: {st.active_eq_name()} / 電源: {st.battery_summary()}"
                return st, msg

            self._run_bt_task(
                "refresh",
                "スピーカーの全状態を取得中...",
                _job,
                needs_session=False,
                silent=silent,
                pass_progress=True,
            )

        def _do_reconnect(self) -> None:
            def _job(dev: SpeakerDevice, _sess: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                reconnect_speaker_host_initiated(dev)
                with PartyBoxSession(dev.mac) as session:
                    st = session.get_full_state(speaker_name=dev.name)
                if not st.name:
                    st.name = dev.name
                return st, f"PC側から Bluetooth 再接続完了 — {st.model_name}"

            self._run_bt_task("reconnect", "Bluetooth を PC 側から再接続中...", _job, needs_session=False)

        def _set_bass_boost(self, level: int) -> None:
            mode_title = MODES[level][1]

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                confirmed = session.set_bass_boost(level)
                st = dataclasses.replace(self.state, bass_boost=confirmed)
                return st, f"Bass Boost を {MODES[confirmed][1]} に切り替えました"

            self._run_bt_task("bass", f"Bass Boost を {mode_title} に切り替え中...", _job)

        def _on_vol_slider_changed(self, val: int) -> None:
            if self._updating_ui:
                return
            self.vol_value_label.setText(f"{val} / {VOLUME_MAX}")
            self.vol_timer.start()

        def _commit_volume(self) -> None:
            vol = self.vol_slider.value()

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_volume(vol)
                st = dataclasses.replace(self.state, volume=vol, muted=False)
                return st, f"音量を {vol} / {VOLUME_MAX} に設定しました"

            self._run_bt_task("volume", f"音量を {vol} に変更中...", _job)

        def _toggle_mute(self) -> None:
            target = not self.state.muted

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_mute(target)
                st = dataclasses.replace(self.state, muted=target)
                return st, "スピーカーをミュートしました" if target else "ミュートを解除しました"

            self._run_bt_task("mute", "ミュート状態を切り替え中...", _job)

        def _select_eq_preset(self, category: int) -> None:
            preset_name = EQ_PRESETS[category][1]
            gains = list(self._read_eq_slider_gains())

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_eq(category, gains)
                st = dataclasses.replace(self.state, eq_category=category, eq_custom_gains=gains)
                return st, f"EQプリセットを「{preset_name}」に切り替えました"

            self._run_bt_task("eq_preset", f"EQを {preset_name} に切り替え中...", _job)

        def _read_eq_slider_gains(self) -> list[float]:
            return [
                snap_custom_band_gain(idx, sld.value() * 0.25)
                for idx, sld in enumerate(self.eq_sliders)
            ]

        def _on_eq_slider_changed(self, idx: int) -> None:
            if self._updating_ui:
                return
            g = snap_custom_band_gain(idx, self.eq_sliders[idx].value() * 0.25)
            self.eq_val_labels[idx].setText(f"{g:+.1f}".rstrip("0").rstrip(".") if g != 0 else "0")
            gains = self._read_eq_slider_gains()
            self.state.eq_category = 0xC2
            self.state.eq_custom_gains = gains
            for cid, btn in self.eq_preset_buttons.items():
                self._repolish(btn, cid == 0xC2)
            self.eq_curve.set_bands(self.state.active_eq_bands())
            self.eq_timer.start()

        def _commit_custom_eq(self) -> None:
            gains = self._read_eq_slider_gains()

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_eq(0xC2, gains)
                st = dataclasses.replace(self.state, eq_category=0xC2, eq_custom_gains=gains)
                return st, "7バンド Custom EQ をスピーカーに適用しました"

            self._run_bt_task("eq_custom", "Custom EQ を適用中...", _job)

        def _reset_custom_eq_flat(self) -> None:
            self._updating_ui = True
            for sld, lbl in zip(self.eq_sliders, self.eq_val_labels):
                sld.setValue(0)
                lbl.setText("0")
            self._updating_ui = False
            self.state.eq_category = 0xC2
            self.state.eq_custom_gains = [0.0] * 7
            self.eq_curve.set_bands(self.state.active_eq_bands())
            self._commit_custom_eq()

        def _apply_saved_eq_curve(self) -> None:
            name = self.saved_eq_combo.currentText()
            curves = self.cfg.get("saved_eq_curves", {})
            if name not in curves:
                return
            gains = [snap_custom_band_gain(i, float(v)) for i, v in enumerate((curves[name] + [0.0] * 7)[:7])]
            self._updating_ui = True
            for sld, lbl, g in zip(self.eq_sliders, self.eq_val_labels, gains):
                sld.setValue(int(round(g * 4.0)))
                lbl.setText(f"{g:+.1f}".rstrip("0").rstrip(".") if g != 0 else "0")
            self._updating_ui = False
            self.state.eq_category = 0xC2
            self.state.eq_custom_gains = gains
            self.eq_curve.set_bands(self.state.active_eq_bands())
            self._commit_custom_eq()

        def _save_custom_eq_curve(self) -> None:
            name, ok = QInputDialog.getText(self, "カスタムEQカーブの保存", "保存するEQプリセット名:")
            if not ok or not name.strip():
                return
            key = name.strip()
            self.cfg.setdefault("saved_eq_curves", {})[key] = self._read_eq_slider_gains()
            save_config(self.cfg)
            self._reload_saved_eq_combo()
            idx = self.saved_eq_combo.findText(key)
            if idx >= 0:
                self.saved_eq_combo.setCurrentIndex(idx)
            self.status_label.setText(f"カスタムEQ「{key}」を保存しました")

        def _toggle_light_master(self) -> None:
            self._set_light_master(not self.state.light_on)

        def _set_light_master(self, on: bool) -> None:
            pat = self.state.light_pattern or 2

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_light_switch(on, fallback_pattern=pat)
                st = dataclasses.replace(self.state, light_on=on)
                return st, f"ライトショーを {'ON' if on else 'OFF'} にしました"

            self._run_bt_task("light_sw", f"ライトショーを {'ON' if on else 'OFF'} に切り替え中...", _job)

        def _set_light_pattern(self, pattern_id: int) -> None:
            pname = LIGHT_PATTERNS.get(pattern_id, ("", str(pattern_id)))[1]

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_light_pattern(pattern_id)
                st = dataclasses.replace(self.state, light_on=True, light_pattern=pattern_id)
                return st, f"ライトパターンを「{pname}」に切り替えました"

            self._run_bt_task("light_pat", f"ライトパターンを {pname} に変更中...", _job)

        def _set_light_color(self, r: int, g: int, b: int, *, static: bool = True) -> None:
            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                if not self.state.light_on:
                    session.set_light_switch(True, fallback_pattern=self.state.light_pattern or 2)
                session.set_light_color(r, g, b, static=static)
                st = dataclasses.replace(
                    self.state,
                    light_on=True,
                    light_static_color=static,
                    light_rgb=(r, g, b) if static else self.state.light_rgb,
                )
                msg = f"ライトカラーを #{r:02X}{g:02X}{b:02X} に固定しました" if static else "ライトカラーをオート(ループ)に戻しました"
                return st, msg

            self._run_bt_task("light_col", "ライトカラーを変更中...", _job)

        def _open_color_picker(self) -> None:
            r, g, b = self.state.light_rgb
            chosen = QColorDialog.getColor(QColor(r, g, b), self, "ライトショーのカラーを選択")
            if chosen.isValid():
                self._set_light_color(chosen.red(), chosen.green(), chosen.blue(), static=True)

        def _on_light_zone_toggled(self, token: int, checked: bool) -> None:
            if self._updating_ui:
                return

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_light_zone(token, checked)
                zones = dict(self.state.light_zones)
                zones[token] = checked
                st = dataclasses.replace(self.state, light_zones=zones)
                return st, f"ライト要素 (0x{token:02X}) を {'ON' if checked else 'OFF'} にしました"

            self._run_bt_task("light_zone", "ライト要素を切り替え中...", _job)

        def _commit_mic(self) -> None:
            b_val = self.mic_bass_slider.value()
            t_val = self.mic_treble_slider.value()
            e_val = self.mic_echo_slider.value()

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_mic_all(b_val, t_val, e_val)
                st = dataclasses.replace(self.state, mic_bass=b_val, mic_treble=t_val, mic_echo=e_val)
                return st, f"マイク設定を適用しました (Bass:{b_val:+d} / Treble:{t_val:+d} / Echo:{e_val})"

            self._run_bt_task("mic", "マイク設定を送信中...", _job)

        def _reset_mic_defaults(self) -> None:
            self._updating_ui = True
            self.mic_bass_slider.setValue(0)
            self.mic_bass_lbl.setText("0")
            self.mic_treble_slider.setValue(0)
            self.mic_treble_lbl.setText("0")
            self.mic_echo_slider.setValue(2)
            self.mic_echo_lbl.setText("2")
            self._updating_ui = False
            self._commit_mic()

        def _on_dj_mode_changed(self) -> None:
            mode = self.dj_mode_combo.currentData()
            if mode:
                self.cfg["dj_send_mode"] = mode
                save_config(self.cfg)

        def _trigger_dj(self, effect_id: int) -> None:
            mode = self.dj_mode_combo.currentData() or "2byte"

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.trigger_dj_effect(effect_id, mode=mode)
                label = "停止" if effect_id == 0 else f"DJエフェクト #{effect_id}"
                return None, f"{label} を送信しました"

            self._run_bt_task("dj", f"DJエフェクト #{effect_id} を送信中...", _job)

        def _player_action(self, action_code: int) -> None:
            names = {
                PLAY_ACTION_PLAY: "再生",
                PLAY_ACTION_PAUSE: "一時停止",
                PLAY_ACTION_NEXT: "次の曲",
                PLAY_ACTION_PREV: "前の曲",
            }
            label = names.get(action_code, "操作")

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.player_action(action_code)
                new_p = 2 if action_code == PLAY_ACTION_PLAY else (1 if action_code == PLAY_ACTION_PAUSE else self.state.player_status)
                st = dataclasses.replace(self.state, player_status=new_p)
                return st, f"プレイヤー: {label} を送信しました"

            self._run_bt_task("player", f"{label} を送信中...", _job)

        def _on_lock_panel_toggled(self, checked: bool) -> None:
            if self._updating_ui:
                return

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_lock_panel(checked)
                st = dataclasses.replace(self.state, lock_panel=checked)
                return st, f"本体トップパネルロックを {'ON' if checked else 'OFF'} にしました"

            self._run_bt_task("lock_panel", "トップパネルロックを切り替え中...", _job)

        def _on_feedback_tone_toggled(self, checked: bool) -> None:
            if self._updating_ui:
                return

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_feedback_tone(checked)
                st = dataclasses.replace(self.state, feedback_tone=checked)
                return st, f"スピーカー操作音を {'ON' if checked else 'OFF'} にしました"

            self._run_bt_task("tone", "操作音設定を切り替え中...", _job)

        def _on_auto_reconnect_toggled(self, checked: bool) -> None:
            self.cfg["auto_reconnect"] = bool(checked)
            save_config(self.cfg)
            self.status_label.setText(
                "起動時などの自動BT再接続を ON にしました" if checked else "起動時などの自動BT再接続を OFF にしました"
            )

        def _rename_speaker(self) -> None:
            new_name = self.rename_edit.text().strip()
            if not new_name:
                return

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.set_device_name(new_name)
                st = dataclasses.replace(self.state, name=new_name[:16])
                return st, f"スピーカー名を「{new_name[:16]}」に変更しました"

            self._run_bt_task("rename", "スピーカー名を変更中...", _job)

        def _confirm_power_off(self) -> None:
            ans = QMessageBox.question(
                self,
                "スピーカー電源OFF",
                f"{self.state.name or 'スピーカー'} の電源を切りますか？\n(再度電源を入れるには本体の電源ボタンを押す必要があります)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

            def _job(_dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.power_off()
                return None, "スピーカーの電源OFFコマンドを送信しました"

            self._run_bt_task("poweroff", "電源OFFコマンドを送信中...", _job)

        # -------------------------------------------------------------------
        # Scene Presets Execution & Persistence
        # -------------------------------------------------------------------

        def _apply_scene(self, scene: dict[str, Any]) -> None:
            sname = scene.get("name", "シーン")

            def _job(dev: SpeakerDevice, session: Optional[PartyBoxSession]) -> tuple[Optional[SpeakerState], str]:
                assert session is not None
                session.apply_scene_dict(scene)
                st = session.get_full_state(speaker_name=dev.name)
                if not st.name:
                    st.name = dev.name
                return st, f"シーン「{sname}」を一括適用しました"

            self._run_bt_task("scene", f"シーン「{sname}」を適用中...", _job)

        def _save_current_as_scene(self) -> None:
            name, ok = QInputDialog.getText(self, "マイシーンの保存", "現在の設定(Bass/EQ/ライト)に付けるシーン名:")
            if not ok or not name.strip():
                return
            sname = name.strip()
            slug = f"custom_{int(time.time())}"
            st = self.state
            bass_lbl = MODES.get(st.bass_boost, ("", "OFF", ""))[1]
            eq_lbl = st.active_eq_name().replace("JBL ", "")
            light_lbl = "ライトON" if st.light_on else "ライトOFF"

            new_scene: dict[str, Any] = {
                "id": slug,
                "name": sname,
                "desc": f"Bass {bass_lbl} ＋ {eq_lbl} ＋ {light_lbl}",
                "builtin": False,
                "bass_boost": st.bass_boost,
                "eq_category": st.eq_category,
                "eq_custom_gains": list(st.eq_custom_gains),
                "light_on": st.light_on,
                "light_pattern": st.light_pattern,
                "light_static_color": st.light_static_color,
                "light_rgb": list(st.light_rgb),
            }
            self.cfg.setdefault("custom_scenes", []).append(new_scene)
            save_config(self.cfg)
            self._rebuild_scene_buttons()
            self.status_label.setText(f"マイシーン「{sname}」を保存しました")

        def _delete_custom_scene_dialog(self) -> None:
            customs = self.cfg.get("custom_scenes", [])
            if not customs:
                return
            items = [f"{s['name']} ({s['id']})" for s in customs]
            choice, ok = QInputDialog.getItem(self, "マイシーンの削除", "削除するシーンを選択:", items, 0, False)
            if not ok or not choice:
                return
            idx = items.index(choice)
            removed = customs.pop(idx)
            save_config(self.cfg)
            self._rebuild_scene_buttons()
            self.status_label.setText(f"マイシーン「{removed.get('name')}」を削除しました")

        # -------------------------------------------------------------------
        # Window Lifecycle
        # -------------------------------------------------------------------

        def _quit_app(self) -> None:
            self._quitting = True
            if self.tray_icon:
                self.tray_icon.hide()
            app = QApplication.instance()
            if app is not None:
                app.quit()

        def closeEvent(self, event: Any) -> None:
            if self.tray_icon and not self._quitting:
                event.ignore()
                self.hide()
                if not self._tray_notified:
                    self._tray_notified = True
                    self.tray_icon.showMessage(
                        "JBL PartyBox Controller",
                        "タスクトレイに常駐しています。トレイアイコンの右クリックからシーン・Bass・EQ・ライトを即座に切り替えられます。",
                        QSystemTrayIcon.MessageIcon.Information,
                        3000,
                    )
                return
            if self.tray_icon:
                self.tray_icon.hide()
            app = QApplication.instance()
            if app is not None:
                app.quit()
            event.accept()

    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    win = PartyBoxControlWindow()
    if not start_in_tray or not QSystemTrayIcon.isSystemTrayAvailable():
        win.show()
    return app.exec()


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jbl-bass",
        description="JBL PartyBox フル機能コントローラー (Bass Boost / 7バンドEQ / ライトショー / シーン / マイク / DJ / 音量 / 電源)",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "command",
        nargs="?",
        help=(
            "省略時はGUIを起動。\n"
            "Bass操作 : status | off (0) | deep (1) | punchy (2) | cycle\n"
            "情報取得 : info [--json] | battery\n"
            "シーン   : scene <night|talk|cinema|party|名前> | scenes\n"
            "EQ操作   : eq <signature|chill|energetic|vocal|custom> [g1..g7]\n"
            "ライト   : light <on|off|auto|#RRGGBB|パターン名>\n"
            "音量/再生: volume <0..32> | mute <on|off> | play | pause | next | prev\n"
            "マイク   : mic <bass -6..6> <treble -6..6> <echo 0..12>\n"
            "DJ効果音 : dj <1..12|horn|clapping|scratch|stop>\n"
            "本体設定 : lock <on|off> | tone <on|off> | poweroff"
        ),
    )
    parser.add_argument("extra", nargs="*", help="サブコマンド用の追加パラメータ")
    parser.add_argument("--mac", help="対象スピーカーの Bluetooth MAC アドレス (省略時は自動検出)")
    parser.add_argument("--gui", action="store_true", help="GUI ウインドウを起動")
    parser.add_argument("--tray", action="store_true", help="システムトレイ常駐状態で GUI を起動")
    parser.add_argument("--reconnect", action="store_true", help="PC側から Bluetooth 再接続を実行してから処理する")
    parser.add_argument("--json", action="store_true", help="info 出力を JSON 形式で表示")
    return parser


def _print_full_info(dev: SpeakerDevice, st: SpeakerState, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(dataclasses.asdict(st), ensure_ascii=False, indent=2))
        return
    bass_slug, bass_label, bass_desc = MODES.get(st.bass_boost, ("?", "?", ""))
    pat_name = LIGHT_PATTERNS.get(st.light_pattern, ("custom", f"0x{st.light_pattern:02X}"))[1]
    r, g, b = st.light_rgb
    color_mode = f"単色 #{r:02X}{g:02X}{b:02X}" if st.light_static_color else "オート(ループ)"
    print(f"スピーカー   : {st.name or dev.name} ({dev.mac})")
    print(f"モデル       : {st.model_name} (PID: {st.product_id or '?'}, FW: {st.firmware or '?'})")
    print(f"電源/電池    : {st.battery_summary()}  [入力: {st.audio_source}]")
    print(f"音量/再生    : {st.volume} / {VOLUME_MAX} {'(ミュート)' if st.muted else ''}  [{PLAYER_STATUS_NAMES.get(st.player_status, '?')}]")
    print(f"Bass Boost   : [{st.bass_boost}] {bass_label} ({bass_slug}) — {bass_desc}")
    gains_str = ", ".join(f"{lbl}:{g:+g}dB" for lbl, g in zip(EQ_LABELS, st.eq_custom_gains))
    print(f"イコライザー : {st.active_eq_name()}  (Custom保存値: {gains_str})")
    print(f"ライトショー : {'ON' if st.light_on else 'OFF'}  [パターン: {pat_name} / カラー: {color_mode}]")
    print(f"マイク設定   : Bass {st.mic_bass:+d} / Treble {st.mic_treble:+d} / Echo {st.mic_echo}")
    print(f"本体設定     : パネルロック={'ON' if st.lock_panel else 'OFF'} / 操作音={'ON' if st.feedback_tone else 'OFF'}")


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.gui or args.tray or not args.command:
        return run_gui(target_mac=args.mac, start_in_tray=args.tray)

    cmd = args.command.strip().lower()
    extra = list(args.extra)

    try:
        if cmd == "scenes":
            for sc in get_all_scenes():
                kind = "標準" if sc.get("builtin") else "保存"
                print(f"  [{kind}] {sc['id']:<10} {sc['name']} — {sc.get('desc', '')}")
            return 0

        if args.reconnect:
            dev0 = select_speaker(args.mac)
            print(f"Reconnecting to {dev0.name} ({dev0.mac})...")
            reconnect_speaker_host_initiated(dev0)

        if cmd == "status":
            dev, level = query_bass_boost(args.mac)
            slug, label, desc = MODES[level]
            print(f"{dev.name} ({dev.mac})")
            print(f"現在の Bass Boost: [{level}] {label} ({slug}) — {desc}")
            return 0

        if cmd == "info":
            dev, st = query_full_state(args.mac)
            _print_full_info(dev, st, as_json=args.json)
            return 0

        if cmd == "battery":
            dev, st = query_full_state(args.mac)
            print(f"{st.name or dev.name}: {st.battery_summary()}")
            return 0

        if cmd == "cycle":
            dev, cur = query_bass_boost(args.mac)
            nxt = (cur + 1) % 3
            dev, new_lv = change_bass_boost(nxt, dev.mac)
            slug, label, desc = MODES[new_lv]
            print(f"{dev.name}: [{cur}] {MODES[cur][1]} -> [{new_lv}] {label} ({slug}) — {desc}")
            return 0

        if cmd in MODE_ALIASES:
            target = MODE_ALIASES[cmd]
            dev, new_lv = change_bass_boost(target, args.mac)
            slug, label, desc = MODES[new_lv]
            print(f"{dev.name}: Bass Boost を [{new_lv}] {label} ({slug}) に設定しました — {desc}")
            return 0

        if cmd == "scene":
            if not extra:
                raise PartyBoxError("シーンIDまたは名前を指定してください (例: scene night / scenes で一覧表示)。")
            scene = find_scene(" ".join(extra))
            if not scene:
                raise PartyBoxError(f"シーンが見つかりません: {' '.join(extra)} (scenes で一覧を確認してください)")
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                session.apply_scene_dict(scene)
            print(f"{dev.name}: シーン「{scene['name']}」({scene.get('desc', '')}) を適用しました。")
            return 0

        if cmd == "eq":
            if not extra:
                dev, st = query_full_state(args.mac)
                print(f"現在のEQ: {st.active_eq_name()} | Custom: {st.eq_custom_gains}")
                return 0
            p_key = extra[0].lower()
            if p_key not in EQ_PRESET_ALIASES:
                raise PartyBoxError(f"不明なEQプリセット: {extra[0]} (signature | chill | energetic | vocal | custom)")
            cat = EQ_PRESET_ALIASES[p_key]
            gains: Optional[list[float]] = None
            if len(extra) > 1:
                if len(extra) - 1 != 7:
                    raise PartyBoxError("カスタムEQのゲインを指定する場合は7バンド分 (125Hz〜8kHz) の数値を指定してください。")
                gains = [snap_custom_band_gain(i, float(v)) for i, v in enumerate(extra[1:8])]
                cat = 0xC2
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                if cat == 0xC2 and gains is None:
                    st = session.get_full_state(dev.name)
                    gains = st.eq_custom_gains
                session.set_eq(cat, gains)
            print(f"{dev.name}: EQ を {EQ_PRESETS[cat][1]} に設定しました。")
            return 0

        if cmd == "light":
            if not extra:
                raise PartyBoxError("light <on|off|auto|#RRGGBB|パターン名> を指定してください。")
            arg = extra[0].lower()
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                if arg in ("on", "off"):
                    session.set_light_switch(arg == "on")
                    print(f"{dev.name}: ライトショーを {arg.upper()} にしました。")
                elif arg == "auto":
                    session.set_light_color(255, 255, 255, static=False)
                    print(f"{dev.name}: ライトカラーをオート(ループ)にしました。")
                elif arg.startswith("#") or len(arg) == 6 and all(c in "0123456789abcdef" for c in arg):
                    r, g, b = parse_hex_color(arg)
                    session.set_light_switch(True)
                    session.set_light_color(r, g, b, static=True)
                    print(f"{dev.name}: ライトカラーを #{r:02X}{g:02X}{b:02X} に設定しました。")
                else:
                    matched_pid = next((pid for pid, (slug, name) in LIGHT_PATTERNS.items() if arg in (slug, name.lower())), None)
                    if matched_pid is None:
                        names = ", ".join(slug for slug, _ in LIGHT_PATTERNS.values())
                        raise PartyBoxError(f"不明なライト指定: {extra[0]} (on | off | auto | #RRGGBB | {names})")
                    session.set_light_pattern(matched_pid)
                    print(f"{dev.name}: ライトパターンを {LIGHT_PATTERNS[matched_pid][1]} に設定しました。")
            return 0

        if cmd == "volume":
            if not extra:
                dev, st = query_full_state(args.mac)
                print(f"{dev.name}: 音量 {st.volume} / {VOLUME_MAX}")
                return 0
            vol = max(0, min(VOLUME_MAX, int(extra[0])))
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                session.set_volume(vol)
            print(f"{dev.name}: 音量を {vol} / {VOLUME_MAX} に設定しました。")
            return 0

        if cmd == "mute":
            on = True if not extra else extra[0].lower() in ("1", "on", "true", "yes")
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                session.set_mute(on)
            print(f"{dev.name}: ミュートを {'ON' if on else 'OFF'} にしました。")
            return 0

        if cmd in ("play", "pause", "next", "prev"):
            act_map = {
                "play": PLAY_ACTION_PLAY,
                "pause": PLAY_ACTION_PAUSE,
                "next": PLAY_ACTION_NEXT,
                "prev": PLAY_ACTION_PREV,
            }
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                session.player_action(act_map[cmd])
            print(f"{dev.name}: {cmd} を送信しました。")
            return 0

        if cmd == "mic":
            if len(extra) != 3:
                raise PartyBoxError("mic <bass -6..6> <treble -6..6> <echo 0..12> の3つを指定してください。")
            b_v, t_v, e_v = int(extra[0]), int(extra[1]), int(extra[2])
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                session.set_mic_all(b_v, t_v, e_v)
            print(f"{dev.name}: マイク設定を Bass={b_v:+d}, Treble={t_v:+d}, Echo={e_v} に設定しました。")
            return 0

        if cmd == "dj":
            if not extra:
                raise PartyBoxError("dj <1..12|horn|clapping|scratch|stop> を指定してください。")
            key = extra[0].lower()
            if key in ("stop", "0", "off"):
                eid = 0
            elif key.isdigit():
                eid = int(key)
            else:
                found = next((i for i, name, _jp in DJ_EFFECT_PRESETS if name.lower().startswith(key)), None)
                if found is None:
                    raise PartyBoxError(f"不明なDJエフェクト: {extra[0]}")
                eid = found
            cfg = load_config()
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                session.trigger_dj_effect(eid, mode=cfg.get("dj_send_mode", "2byte"))
            print(f"{dev.name}: DJエフェクト #{eid} を送信しました。")
            return 0

        if cmd in ("lock", "tone"):
            if not extra or extra[0].lower() not in ("on", "off", "1", "0"):
                raise PartyBoxError(f"{cmd} <on|off> を指定してください。")
            on = extra[0].lower() in ("on", "1")
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                if cmd == "lock":
                    session.set_lock_panel(on)
                else:
                    session.set_feedback_tone(on)
            print(f"{dev.name}: {cmd} を {'ON' if on else 'OFF'} に設定しました。")
            return 0

        if cmd == "poweroff":
            dev = _require_connected_device(args.mac)
            with PartyBoxSession(dev.mac) as session:
                session.power_off()
            print(f"{dev.name}: 電源OFFコマンドを送信しました。")
            return 0

        parser.print_help()
        return 2
    except (PartyBoxError, ValueError) as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
