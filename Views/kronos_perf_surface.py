"""Kronos performance surface using the application's control session."""
from __future__ import annotations

import math
import sys
import threading

from PySide6.QtCore import QEvent, QPointF, QRectF, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsScene, QGraphicsView, QLabel, QPushButton, QSlider, QWidget,
)

from Views.nautilus_perf_surface import BUTTON_STYLE, PerformanceKnob
from Core.button_codes import btn, btn_down, btn_up
from Utils import settings_gear


class _UnlabelledKnob(PerformanceKnob):
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        cx, cy = self.width() / 2, self.height() / 2
        radius = (min(self.width(), self.height()) / 2 - 4) * 0.65
        painter.setPen(QPen(QColor(180, 180, 180), 2))
        painter.setBrush(QBrush(QColor(40, 40, 40)))
        painter.drawEllipse(QPointF(cx, cy), radius, radius)
        angle = math.radians(self._min_angle + self.value() / self.VALUE_CHANGED * self._range)
        painter.setPen(QPen(QColor(190, 190, 190), 2))
        painter.drawLine(
            QPointF(cx, cy),
            QPointF(cx + radius * 0.85 * math.cos(angle - math.pi / 2),
                    cy + radius * 0.85 * math.sin(angle - math.pi / 2)),
        )


class _StatusButton(QPushButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.indicator_active = False

    def set_indicator(self, active, known=True):
        description = ("On" if active else "Off") if known else "State unavailable"
        self.setToolTip(description)
        self.setAccessibleDescription(description)
        if self.indicator_active != active:
            self.indicator_active = active
            self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.indicator_active:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 1, 1)
        painter.setClipPath(path)
        gradient = QLinearGradient(0, 0, 0, 4)
        gradient.setColorAt(0, QColor("#ffffff"))
        gradient.setColorAt(0.55, QColor("#f0fbff"))
        gradient.setColorAt(1, QColor("#80ceff"))
        painter.fillRect(QRectF(0, 0, self.width(), 4), gradient)


class KronosPerfSurface(QGraphicsView):
    """Resizable surface; coordinates are logical pixels."""

    _drum_read_finished = Signal(object, object, object)
    _master_send_finished = Signal(object, object, object)

    def __init__(self, main_window=None):
        super().__init__(main_window)
        self.setWindowFlag(Qt.Window)
        self._mw = main_window
        self._session = None
        self._reset_session = None
        self.drum_track_enabled = None
        self.karma_enabled = None
        self.karma_latch_enabled = None
        self.control_assign = None
        self.master_volume = None
        self._drum_context = None
        self._drum_revision = 0
        self._state_revisions = {"drum": 0, "karma": 0, "assign": 0, "latch": 0, "master": 0}
        self._drum_reading = False
        self._drum_read_manual = False
        self._manual_sync_pending = False
        self._sync_notice = None
        self._master_pending = None
        self._master_sending = False
        self._master_timer = QTimer(self)
        self._master_timer.setSingleShot(True)
        self._master_timer.timeout.connect(self._flush_master)
        self._master_send_finished.connect(self._finish_master_send)
        self._drum_timer = QTimer(self)
        self._drum_timer.setInterval(1000)
        self._drum_timer.timeout.connect(self._monitor_drum_track)
        self._drum_read_finished.connect(self._finish_drum_read)
        if main_window is not None:
            main_window._sysex_service.drum_track_changed.connect(self._on_drum_track_changed)
            main_window._sysex_service.karma_changed.connect(self._on_karma_changed)
            main_window._sysex_service.karma_latch_changed.connect(self._on_karma_latch_changed)
            main_window._sysex_service.control_assign_changed.connect(self._on_control_assign_changed)
            main_window._sysex_service.master_volume_changed.connect(self._on_master_volume_changed)
            main_window._sysex_service.link_changed.connect(self._on_midi_link_changed)
        self.setWindowTitle("Kronos Performance Surface")
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QColor("#1e1e1e"))

        width, height = 1416, 510
        scene_left, scene_width = 175, 967
        panel = QWidget()
        panel.setFixedSize(width, height)
        panel.setStyleSheet("QWidget { background: #1e1e1e; }")
        self._scene = QGraphicsScene(self)
        self._scene.setSceneRect(scene_left, 0, scene_width, height)
        self.setScene(self._scene)

        self._settings_gear = settings_gear.make_gear_button("Surface Control", panel)
        self._settings_gear.setGeometry(1104, 5, 28, 28)
        self._settings_gear.setAccessibleName("Surface Control settings")
        self._settings_gear.setStyleSheet(
            "QToolButton { font-size: 16px; color: white; background: transparent; padding: 0; }"
        )
        self._sync_button = QPushButton("Sync State", panel)
        self._sync_button.setGeometry(185, 7, 90, 24)
        self._sync_button.setStyleSheet(
            BUTTON_STYLE + "QPushButton:disabled { color: #777; border-color: #333; background: #222; }"
        )
        self._sync_button.setToolTip("Read the current control surface state from the instrument.")
        self._sync_button.setEnabled(False)
        self._sync_button.clicked.connect(self._sync_state)
        self._sync_auto_applied = self._auto_sync()
        self._sync_button.setVisible(not self._sync_auto_applied)

        self.knobs = []
        self.main_buttons = [[], []]
        self.left_buttons = [[], []]
        self.right_buttons = []
        self.sliders = []
        self.knob_labels = [[], []]
        self.mode_labels = []
        self.slider_labels = []
        self.right_labels = []
        self.left_labels = [[], []]

        def button(x, y, w, name):
            control = _StatusButton(panel)
            control.setGeometry(x, y, w, 16)
            control.setAccessibleName(name)
            control.setStyleSheet(BUTTON_STYLE.replace("border-radius: 4px;", "border-radius: 1px;"))
            return control

        def label(text, x, y, w, color, alignment):
            control = QLabel(text, panel)
            control.setGeometry(x, y, w, 14)
            control.setAlignment(alignment | Qt.AlignVCenter)
            control.setStyleSheet(
                f"background: transparent; color: {color}; font: bold 11px Arial;"
            )
            return control

        main_x, pitch = 353, 83
        knob_names = (
            ("PAN", "EQ TRIM", "LOW EQ", "MID FREQ", "MID GAIN", "HIGH EQ", "FX SEND 1", "FX SEND 2"),
            ("CUTOFF", "RESONANCE", "EG INT", "EG RELEASE", "USER 1", "USER 2", "USER 3", "USER 4"),
        )
        for i in range(8):
            x = main_x + i * pitch
            for row in range(2):
                self.knob_labels[row].append(
                    label(knob_names[row][i], x + 23, 19 + row * 14, 82,
                          "#ffffff" if row == 0 else "#aaaaaa", Qt.AlignHCenter)
                )
            knob = _UnlabelledKnob(parent=panel)
            knob.setFixedHeight(74)
            knob.move(x + 34, 47)
            knob.setAccessibleName(f"Knob {i + 1}")
            self.knobs.append(knob)
            for row in range(2):
                self.main_buttons[row].append(
                    button(x + 23, 150 + row * 45, 82, f"Main button {row + 1}, {i + 1}")
                )

        for row, texts in enumerate((
            ("MIX PLAY/MUTE", "KARMA SCENES"),
            ("MIX SELECT", "KARMA SWITCHES"),
            ("MIX VOLUMES", "KARMA CONTROLS"),
        )):
            self.mode_labels.append((
                label(texts[0], 0, 134 + row * 45,
                      104, "#ffffff", Qt.AlignLeft),
                label(texts[1], 0, 134 + row * 45,
                      104, "#aaaaaa", Qt.AlignLeft),
            ))
        for row in self.mode_labels:
            for control in row:
                control.ensurePolished()
        widths = [max(control.fontMetrics().horizontalAdvance(control.text())
                      for control in column) for column in zip(*self.mode_labels)]
        fifth_start = main_x + 23 + 4 * pitch
        grey_x = fifth_start
        for white, grey in self.mode_labels:
            white.setGeometry(grey_x - widths[0] - 4, white.y(), widths[0], white.height())
            grey.setGeometry(grey_x, grey.y(), widths[1], grey.height())

        for column, x in enumerate((243, 303)):
            for row in range(5):
                if column == 0 and row == 3:
                    continue
                self.left_buttons[column].append(
                    button(x + 7, 150 + row * 45, 34, f"Left button {column + 1}, {row + 1}")
                )

        def left_label(text, center, y, color):
            multiline = "\n" in text
            control = label(text, center - 30, y - (24 if multiline else 16),
                            60, color, Qt.AlignHCenter)
            if multiline:
                control.setFixedHeight(22)
                control.setStyleSheet(
                    f"background: transparent; color: {color}; font: bold 9px Arial;"
                )
            return control

        heading = label("CONTROL\nASSIGN", 327 - 41, 96, 82, "#ffffff", Qt.AlignHCenter)
        heading.setFixedHeight(26)
        self.control_assign_label = heading
        self.karma_label = label("KARMA", 195, 151, 50, "#ffffff", Qt.AlignHCenter)
        left_text = (
            (("ON/OFF", "#aaaaaa"), ("LATCH", "#aaaaaa"),
             ("MODULE\nCONTROL", "#aaaaaa"), ("LINKED", "#ffffff"),
             ("DRUM\nTRACK", "#ffffff")),
            (("TIMBRE/\nTRACK", "#ffffff"), ("AUDIO", "#ffffff"),
             ("EXT", "#ffffff"), ("RT KNOBS/\nKARMA", "#aaaaaa"),
             ("TONE ADJ/\nEQ", "#ffffff")),
        )
        for column, center in enumerate((267, 327)):
            for row, (text, color) in enumerate(left_text[column]):
                y = 150 + row * 45
                if column == 0 and row == 3:
                    control = label(text, center - 30, y + 1, 60, color, Qt.AlignHCenter)
                else:
                    control = left_label(text, center, y, color)
                    button_index = row - 1 if column == 0 and row > 3 else row
                    target = self.left_buttons[column][button_index]
                    target.setAccessibleName(text.replace("\n", " "))
                    control.setBuddy(target)
                self.left_labels[column].append(control)

        right_x = main_x + 8 * pitch + 40
        for row in range(3):
            self.right_buttons.append(button(right_x + 7, 105 + row * 45, 34, f"Right button {row + 1}"))
            text = ("MIXER\nKNOBS", "RESET\nCONTROLS", "SOLO")[row]
            control = label(text, right_x - 17, 82 + row * 45, 82, "#ffffff", Qt.AlignHCenter)
            self.right_buttons[-1].setAccessibleName(text.replace("\n", " "))
            control.setBuddy(self.right_buttons[-1])
            if row < 2:
                control.setFixedHeight(22)
                control.setStyleSheet("background: transparent; color: #ffffff; font: bold 9px Arial;")
            else:
                control.move(control.x(), 181)
            self.right_labels.append(control)

        slider_style = """
            QSlider { background: transparent; }
            QSlider::groove:vertical { background: #111; border: 1px solid #555; width: 6px; }
            QSlider::handle:vertical {
                background: #555; border: 1px solid #aaa; border-radius: 3px;
                height: 18px; margin: 0 -21px;
            }
            QSlider::handle:vertical:hover { border: 1px solid #00aacc; }
            QSlider::groove:vertical:disabled { background: #090909; border: 1px solid #303030; }
            QSlider::handle:vertical:disabled { background: #303030; border: 1px solid #555; }
        """
        for i in range(9):
            center = main_x + i * pitch + 64 if i < 8 else right_x + 24
            slider = QSlider(Qt.Vertical, panel)
            slider.setGeometry(center - 24, 240, 48, 230)
            slider.setRange(0, 127)
            slider.setValue(0)
            slider.setAccessibleName(f"Slider {i + 1}")
            slider.setStyleSheet(slider_style)
            self.sliders.append(slider)
            self.slider_labels.append(
                label(f"{i + 1}/{i + 9}" if i < 8 else "MASTER",
                      center - 41, 474, 82, "#ffffff", Qt.AlignHCenter)
            )

        # HW-VERIFY: On a Kronos, check faders, knobs, buttons, and held RESET with a control.
        for i, knob in enumerate(self.knobs, 1):
            knob.setToolTip("Local position; not synchronized from the instrument.")
            knob.changed.connect(lambda value, n=i: self._send(f"KNOB {n} {value}"))
        for i, slider in enumerate(self.sliders[:8], 1):
            slider.setToolTip("Local position; not synchronized from the instrument.")
            slider.valueChanged.connect(lambda value, n=i: self._send(f"SLIDER {n} {value}"))
        self.sliders[8].setAccessibleName("Master Volume")
        self.sliders[8].valueChanged.connect(self._change_master)
        self.sliders[8].sliderReleased.connect(self._refresh_master)
        self._refresh_master()

        for row, prefix in zip(self.main_buttons, ("MP", "MS")):
            for i, control in enumerate(row, 1):
                control.clicked.connect(lambda checked=False, name=f"{prefix}{i}": self._send(btn(name)))
        for controls, names in (
            (self.left_buttons[0], ("KARMA_ONOFF", "KARMA_LATCH", "MODULE_CONTROL", "DRUM_TRACK")),
            (self.left_buttons[1], ("TIMBRE_TRACK", "AUDIO_TRACK", "EXT_TRACK", "RTKNOBS_KARMA", "TONE_ADJUST")),
        ):
            for control, name in zip(controls, names):
                control.clicked.connect(lambda checked=False, name=name: self._send(btn(name)))
        self.right_buttons[0].clicked.connect(lambda: self._send(btn("MIX_KNOBS")))
        self.right_buttons[1].setToolTip("Hold while moving a control to reset it.")
        self.right_buttons[1].pressed.connect(self._reset_down)
        self.right_buttons[1].released.connect(self._reset_up)
        self.right_buttons[2].clicked.connect(lambda: self._send(btn("SOLO")))

        self._scene.addWidget(panel)
        self.resize(scene_width, height)

    def bind_session(self):
        self._session = (self._mw._receiver, self._mw._host) if self._mw else None
        self._reset_drum_track()

    def _auto_sync(self):
        settings = getattr(self._mw, "_settings", None)
        return getattr(settings, "surface_sync_automatically", True)

    def apply_sync_setting(self):
        auto = self._auto_sync()
        self._sync_button.setVisible(not auto)
        if auto != self._sync_auto_applied:
            self._manual_sync_pending = False
            self._sync_auto_applied = auto
        self._monitor_drum_track()
        self._refresh_sync_button()

    def _sync_state(self):
        self._monitor_drum_track()
        if self._drum_context is not None and not self._drum_reading:
            self._manual_sync_pending = True
            self._monitor_drum_track()

    def _refresh_sync_button(self):
        if not hasattr(self, "_sync_button"):
            return
        svc = self._mw._sysex_service if self._mw else None
        uncertain = svc is not None and svc._dump_gate.background_uncertain
        busy = self._manual_sync_pending or self._drum_reading
        self._sync_button.setEnabled(self._drum_context is not None and not uncertain and not busy)
        self._sync_button.setText("Waiting..." if self._manual_sync_pending else
                                  "Syncing..." if self._drum_reading else "Sync State")
        if uncertain:
            tooltip = "Reconnect after an incomplete SysEx operation."
        elif self._drum_context is None:
            tooltip = "Connect with MIDI monitoring enabled and select Program or Combi."
        elif self._manual_sync_pending:
            tooltip = "Waiting for another SysEx operation to finish."
        elif self._drum_reading:
            tooltip = "Reading the current control surface state."
        else:
            tooltip = "Read the current control surface state from the instrument."
        self._sync_button.setToolTip(tooltip)

    def _reset_drum_track(self):
        self._drum_context = None
        self._drum_revision += 1
        self.drum_track_enabled = None
        self.karma_enabled = None
        self.karma_latch_enabled = None
        self.control_assign = None
        self.master_volume = None
        self._manual_sync_pending = False
        self._master_pending = None
        self._master_timer.stop()
        self._refresh_indicators()
        self._refresh_master()
        self._refresh_sync_button()

    def _refresh_master(self):
        if not hasattr(self, "sliders") or len(self.sliders) < 9:
            return
        slider = self.sliders[8]
        svc = self._mw._sysex_service if self._mw else None
        enabled = (self.master_volume is not None and self._drum_context is not None
                   and svc is not None and not svc._dump_gate.background_uncertain)
        slider.setEnabled(enabled)
        if enabled:
            tooltip = "Master Volume (current edit buffer; not stored)."
        elif svc is not None and svc._dump_gate.background_uncertain:
            tooltip = "Master Volume unavailable after an incomplete SysEx operation; reconnect."
        else:
            tooltip = "Master Volume unavailable until the current state is read."
        slider.setToolTip(tooltip)
        self.slider_labels[8].setStyleSheet(
            f"background: transparent; color: {'#ffffff' if enabled else '#777777'}; font: bold 11px Arial;"
        )
        if enabled and not slider.isSliderDown() and self._master_pending is None and not self._master_sending:
            with QSignalBlocker(slider):
                slider.setValue(self.master_volume)

    def _refresh_indicators(self):
        if not hasattr(self, "left_buttons") or len(self.left_buttons[0]) < 4:
            return
        self.left_buttons[0][0].set_indicator(self.karma_enabled is True, self.karma_enabled is not None)
        self.left_buttons[0][1].set_indicator(self.karma_latch_enabled is True, self.karma_latch_enabled is not None)
        self.left_buttons[0][3].set_indicator(self.drum_track_enabled is True, self.drum_track_enabled is not None)
        selected = {0: 0, 1: 0, 7: 1, 4: 2, 5: 3, 6: 4}.get(self.control_assign)
        for i, button in enumerate(self.left_buttons[1]):
            button.set_indicator(i == selected, selected is not None)

    def _monitor_drum_track(self):
        mw = self._mw
        if not self.isVisible() or mw is None:
            return
        svc = mw._sysex_service
        mode = mw._current_mode
        if (self._session != (mw._receiver, mw._host) or not mw._receiver or not mw._host
                or mw._is_nautilus or mw._daemon_booting or mode not in (2, 3)
                or not svc.can_dump):
            if self._drum_context is not None:
                self._reset_drum_track()
            return
        obj = 0 if mode == 3 else 1
        context = (self._session, mode, svc.bridge, svc._loop_gen,
                   svc._performance_epoch, svc._last_bank_id, svc.performance_display)
        if context != self._drum_context:
            canceled = self._manual_sync_pending
            self._reset_drum_track()
            self._drum_context = context
            if canceled:
                self._sync_notice = "sync canceled after performance change; retry"
                self.setWindowTitle(f"Kronos Performance Surface - {self._sync_notice}")
        self._refresh_sync_button()
        if self._drum_reading or (not self._auto_sync() and not self._manual_sync_pending):
            return
        if (not self._manual_sync_pending
                and all(value is not None for value in (self.drum_track_enabled, self.karma_enabled,
                                                       self.control_assign, self.karma_latch_enabled,
                                                       self.master_volume))):
            return
        if svc._dump_gate.background_uncertain:
            self._manual_sync_pending = False
            self._refresh_sync_button()
            return
        if svc._dump_gate.active:
            self._refresh_sync_button()
            return
        self._drum_read_manual = self._manual_sync_pending
        self._manual_sync_pending = False
        self._drum_reading = True
        self._refresh_sync_button()
        revision = (self._drum_revision, self._state_revisions.copy())

        def read():
            try:
                value = svc.read_surface_state(obj)
            except Exception:
                value = None
            try:
                self._drum_read_finished.emit(context, revision, value)
            except RuntimeError:
                pass

        threading.Thread(target=read, daemon=True, name="DrumTrackState").start()

    def _finish_drum_read(self, context, revision, value):
        self._monitor_drum_track()
        self._drum_reading = False
        if (self.isVisible() and context == self._drum_context
                and revision[0] == self._drum_revision):
            svc = self._mw._sysex_service
            if value is None and self._drum_read_manual and svc._dump_gate.active \
                    and not svc._dump_gate.background_uncertain:
                self._manual_sync_pending = True
            states = value if value is not None else (None,) * 5
            for key, attr, state in zip(("drum", "karma", "assign", "latch", "master"),
                                        ("drum_track_enabled", "karma_enabled", "control_assign",
                                         "karma_latch_enabled", "master_volume"), states):
                if revision[1][key] == self._state_revisions[key]:
                    setattr(self, attr, state)
            if value is None and not self._manual_sync_pending:
                self._sync_notice = "sync failed; " + (
                    "reconnect" if svc._dump_gate.background_uncertain else "retry")
                self.setWindowTitle(f"Kronos Performance Surface - {self._sync_notice}")
            elif value is not None:
                self._sync_notice = None
                self.setWindowTitle("Kronos Performance Surface")
            self._refresh_indicators()
            self._refresh_master()
        self._refresh_sync_button()

    def _on_drum_track_changed(self, obj, enabled, generation, epoch):
        self._on_surface_state(obj, "drum", "drum_track_enabled", enabled, generation, epoch)

    def _on_karma_changed(self, obj, enabled, generation, epoch):
        self._on_surface_state(obj, "karma", "karma_enabled", enabled, generation, epoch)

    def _on_karma_latch_changed(self, obj, enabled, generation, epoch):
        self._on_surface_state(obj, "latch", "karma_latch_enabled", enabled, generation, epoch)

    def _on_control_assign_changed(self, obj, value, generation, epoch):
        self._on_surface_state(obj, "assign", "control_assign", value, generation, epoch)

    def _on_master_volume_changed(self, obj, value, generation, epoch):
        self._on_surface_state(obj, "master", "master_volume", value, generation, epoch)

    def _on_midi_link_changed(self, connected):
        self._reset_drum_track()
        if connected:
            self._monitor_drum_track()

    def _on_surface_state(self, obj, key, attr, value, generation, epoch):
        mw = self._mw
        if (not self.isVisible() or mw is None or self._session != (mw._receiver, mw._host)
                or not mw._receiver or mw._is_nautilus or mw._daemon_booting
                or not mw._sysex_service.can_dump
                or generation != mw._sysex_service._loop_gen
                or epoch != mw._sysex_service._performance_epoch
                or mw._current_mode != (3 if obj == 0 else 2)):
            return
        self._monitor_drum_track()
        self._state_revisions[key] += 1
        setattr(self, attr, value)
        self._refresh_indicators()
        self._refresh_master()

    def _master_context_current(self, context):
        mw = self._mw
        if mw is None or self._drum_context != context:
            return False
        svc = mw._sysex_service
        return (self._session == (mw._receiver, mw._host) and bool(mw._receiver and mw._host)
                and not mw._is_nautilus and not mw._daemon_booting
                and context == (self._session, mw._current_mode, svc.bridge, svc._loop_gen,
                                svc._performance_epoch, svc._last_bank_id, svc.performance_display))

    def _change_master(self, value):
        self._monitor_drum_track()
        context = self._drum_context
        if self.master_volume is None or context is None or not self._master_context_current(context):
            return
        self._state_revisions["master"] += 1
        self.master_volume = value
        self._master_pending = (context, value)
        if not self._master_sending and not self._master_timer.isActive():
            self._master_timer.start(25)

    def _flush_master(self):
        self._monitor_drum_track()
        if self._master_sending or self._master_pending is None:
            return
        context, value = self._master_pending
        if not self._master_context_current(context):
            self._master_pending = None
            return
        self._master_pending = None
        self._master_sending = True
        svc = self._mw._sysex_service
        obj = 0 if context[1] == 3 else 1

        def send():
            try:
                status = svc.set_surface_master(obj, value, context[2], context[3], context[4],
                                                lambda: self._master_context_current(context))
            except Exception:
                status = "failed"
            try:
                self._master_send_finished.emit(context, value, status)
            except RuntimeError:
                pass

        threading.Thread(target=send, daemon=True, name="MasterVolumeSend").start()

    def _finish_master_send(self, context, value, status):
        self._master_sending = False
        if not self._master_context_current(context):
            self._monitor_drum_track()
            if self._master_pending is not None:
                self._master_timer.start(25)
            self._refresh_master()
            return
        if status == "busy":
            if self._master_pending is None:
                self._master_pending = (context, value)
            self._master_timer.start(50)
        elif status != "sent":
            self._reset_drum_track()
            message = "Master Volume send uncertain; reconnect" if status in ("failed", "unavailable") \
                else "Master Volume not sent"
            self.setWindowTitle(f"Kronos Performance Surface - {message}")
        elif self._master_pending is not None:
            self._master_timer.start(25)
        self._refresh_master()

    def _send(self, command):
        mw = self._mw
        if (mw is None or self._session is None or mw._receiver is None
                or self._session != (mw._receiver, mw._host) or not mw._host):
            self.setWindowTitle("Kronos Performance Surface - command not sent: not connected")
            return False
        if mw._is_nautilus:
            self.setWindowTitle("Kronos Performance Surface - command not sent: wrong instrument")
            return False
        if mw._daemon_booting:
            self.setWindowTitle("Kronos Performance Surface - command not sent: instrument booting")
            return False
        self.setWindowTitle("Kronos Performance Surface" +
                            (f" - {self._sync_notice}" if self._sync_notice else ""))
        mw._ctrl_send(command)
        return True

    def _reset_down(self):
        if self._reset_session is None and self._send(btn_down("RESET")):
            self._reset_session = (self._mw._ctrl, self._mw._host,
                                   self._mw._ctrl_port, self._mw._receiver)

    def _reset_up(self):
        session, self._reset_session = self._reset_session, None
        if session is not None:
            client, host, port, receiver = session
            if (self._mw._receiver is receiver and self._mw._host == host
                    and self._mw._ctrl_port == port and self._mw._ctrl is client):
                client.send(host, port, btn_up("RESET"))
        self.right_buttons[1].setDown(False)

    def event(self, event):
        if event.type() == QEvent.Show and hasattr(self, "_drum_timer"):
            self._drum_timer.start()
            QTimer.singleShot(0, self._monitor_drum_track)
        if event.type() in (QEvent.WindowDeactivate, QEvent.Hide, QEvent.Close):
            if getattr(self, "_reset_session", None) is not None:
                self._reset_up()
        if event.type() in (QEvent.Hide, QEvent.Close) and hasattr(self, "_drum_timer"):
            self._drum_timer.stop()
            self._reset_drum_track()
        return super().event(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        rect = self.sceneRect()
        scale = min(1.0, self.viewport().width() / rect.width(),
                    self.viewport().height() / rect.height())
        self.resetTransform()
        self.scale(scale, scale)


if __name__ == "__main__":
    app = QApplication.instance() or QApplication(sys.argv)
    window = KronosPerfSurface()
    available = app.primaryScreen().availableGeometry()
    window.resize(min(window.width(), available.width()), min(window.height(), available.height()))
    window.show()
    sys.exit(app.exec())
