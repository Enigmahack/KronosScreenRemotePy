"""Kronos performance surface uses only the connected instrument's session."""
import logging
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from Core.stream_receiver import StreamReceiver
from Models.app_settings import AppSettings
import Models.storage
from Views.kronos_perf_surface import KronosPerfSurface
from Views.main_window import MainWindow
from Views.nautilus_perf_surface import NautilusPerfSurface
from Views.settings_window import SettingsWindow
from Views.testing_dialogs import ButtonInjectorWindow

app = QApplication.instance() or QApplication([])
with tempfile.TemporaryDirectory(prefix="kr_perf_controls_") as data:
    os.environ["KRONOS_DATA_DIR"] = data
    settings = AppSettings()
    dialog = SettingsWindow(settings, initial_tab="Surface Control")
    group = dialog._tabs.currentWidget()
    assert group.tabText(group.currentIndex()) == "Surface Control"
    assert dialog._surface_auto_sync.isChecked()
    assert dialog._surface_auto_sync.toolTip() == (
        "When this is enabled, control surface states are synchronized when changes are made automatically.")
    dialog._surface_auto_sync.setChecked(False)
    dialog.reject()
    assert settings.surface_sync_automatically
    dialog = SettingsWindow(settings, initial_tab="Surface Control")
    dialog._surface_auto_sync.setChecked(False)
    dialog._save_to_settings_no_close()
    assert not settings.surface_sync_automatically
    dialog._surface_auto_sync.setChecked(True)
    dialog._save()
    assert settings.surface_sync_automatically
    settings.surface_sync_automatically = False
    Models.storage.save_settings_async(settings)
    assert Models.storage.flush_settings()
    assert not Models.storage.load_settings().surface_sync_automatically

    remote = MainWindow(AppSettings())
    remote._host = "127.0.0.1"
    remote._receiver = StreamReceiver(remote._host, 7373, False, 15)
    remote._is_nautilus = False
    remote._daemon_booting = False
    sent = []
    remote._ctrl.send = lambda host, port, command: sent.append((host, port, command))
    remote._apply_device_family_ui()
    assert remote._act_performance_surface.isEnabled()
    remote.show_performance_surface()
    panel = remote._performance_surface
    assert isinstance(panel, KronosPerfSurface) and panel.isVisible()
    assert panel._settings_gear.isVisible() and not panel._sync_button.isVisible()
    with patch("Utils.settings_gear.open_settings") as open_settings:
        panel._settings_gear.click()
        open_settings.assert_called_once_with("Surface Control")
    remote._settings.kronos_host = remote._host
    remote._settings.surface_sync_automatically = False
    with patch.object(remote, "_apply_midi_settings"), patch.object(remote, "_save_settings_soon"):
        remote._apply_settings_side_effects(remote._settings.vga_mirror_enabled,
            remote._settings.screensaver_timeout, remote._settings.debug_logging,
            remote._settings.hide_data_input, remote._settings.hide_value_input)
    assert panel._sync_button.isVisible()
    remote._settings.surface_sync_automatically = True
    panel.apply_sync_setting()
    assert not panel._sync_button.isVisible()
    assert not panel.sliders[8].isEnabled()
    assert "unavailable" in panel.sliders[8].toolTip()
    app.processEvents()
    active_handle = panel.sliders[0].grab().toImage().pixelColor(24, 215)
    master_handle = panel.sliders[8].grab().toImage().pixelColor(24, 215)
    assert master_handle.lightness() < active_handle.lightness()
    assert not sent

    injector = ButtonInjectorWindow(remote)
    injector._assign_button(48)
    injector.assigned_button.click()
    assert [entry[2] for entry in sent] == ["BTN 48"]
    sent.clear()
    app.processEvents()
    button = panel.left_buttons[0][0]
    QTest.mouseClick(panel.viewport(), Qt.LeftButton,
                     pos=panel.mapFromScene(button.geometry().center()))
    assert [entry[2] for entry in sent] == ["BTN 48"]
    sent.clear()

    for i, knob in enumerate(panel.knobs, 1):
        knob.set_value(i)
    for i, slider in enumerate(panel.sliders[:8], 1):
        slider.setValue(i)
    assert [entry[2] for entry in sent] == (
        [f"KNOB {i} {i}" for i in range(1, 9)]
        + [f"SLIDER {i} {i}" for i in range(1, 9)]
    )
    sent.clear()
    for row in panel.main_buttons:
        for control in row:
            control.click()
    for column in panel.left_buttons:
        for control in column:
            control.click()
    panel.right_buttons[0].click()
    panel.right_buttons[2].click()
    assert [entry[2] for entry in sent] == [
        *[f"BTN {i}" for i in range(58, 74)],
        "BTN 48", "BTN 49", "BTN 47", "BTN 50",
        "BTN 53", "BTN 54", "BTN 55", "BTN 56", "BTN 57",
        "BTN 74", "BTN 76",
    ]
    assert all((host, port) == (remote._host, remote._ctrl_port) for host, port, _ in sent)
    sent.clear()
    panel.right_buttons[1].pressed.emit()
    panel.knobs[0].set_value(42)
    panel.right_buttons[1].released.emit()
    assert [entry[2] for entry in sent] == ["BTN_DOWN 75", "KNOB 1 42", "BTN_UP 75"]

    sent.clear()
    remote._daemon_booting = True
    panel.main_buttons[0][0].click()
    panel.sliders[0].setValue(10)
    panel.right_buttons[1].pressed.emit()
    assert not sent
    assert "command not sent" in panel.windowTitle() and "booting" in panel.windowTitle()
    remote._daemon_booting = False
    panel.right_buttons[1].pressed.emit()
    assert panel.windowTitle() == "Kronos Performance Surface"
    remote._daemon_booting = True
    panel.close()
    assert [entry[2] for entry in sent] == ["BTN_DOWN 75", "BTN_UP 75"]

    remote._daemon_booting = False
    remote.show_performance_surface()
    panel.right_buttons[1].pressed.emit()
    remote._is_nautilus = True
    remote._apply_device_family_ui()
    assert sent[-1][2] == "BTN_UP 75" and not panel.isVisible()
    sent.clear()
    panel.main_buttons[0][0].click()
    panel.knobs[0].set_value(43)
    assert not sent
    remote.show_performance_surface()
    assert isinstance(remote._performance_surface, NautilusPerfSurface)

    remote._is_nautilus = False
    remote._apply_device_family_ui()
    remote.show_performance_surface()
    replacement = remote._performance_surface
    assert isinstance(replacement, KronosPerfSurface) and replacement is not panel
    sent.clear()
    remote._disconnect(quiet=True)
    replacement.main_buttons[0][0].click()
    replacement.sliders[0].setValue(55)
    assert not sent
    assert "not connected" in replacement.windowTitle()
    remote._shutting_down = True
    remote._do_shutdown()
    app.processEvents()
    logging.shutdown()
print("Kronos performance controls OK")
