"""Kronos surface snapshots, live states and button indicators."""
import os
import sys
import threading
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from Core.kronos_sysex import encode_7to8
from Core.midi_bridge import MidiBridgeClient
from Core.sysex_service import DumpGate, SysExService
from Models.app_settings import AppSettings
from Views.kronos_perf_surface import KronosPerfSurface


class Bridge:
    is_connected = True

    def __init__(self):
        self.listeners = []
        self.enabled = False
        self.karma = False
        self.latch = False
        self.assign = 0
        self.master = 72
        self.sent = []
        self.pause = None
        self.short = False

    def add_raw_listener(self, callback):
        self.listeners.append(callback)

    def remove_raw_listener(self, callback):
        self.listeners.remove(callback)

    def send_bytes(self, request, guard=None):
        if guard is not None and not guard():
            return None
        self.sent.append(request)
        if request[4] == 0x43:
            return True
        obj = request[5]
        body = bytearray(7810 if obj else 4960)
        body[1188] = self.master
        body[1295] = 0x10 if self.enabled else 0
        body[1306] = (0x80 if self.karma else 0) | (0x40 if self.latch else 0)
        body[1252] = self.assign
        if self.short:
            body = body[:1400]
        reply = bytes((0xF0, 0x42, 0x30, 0x68, 0x75, obj, 3 if obj else 5))
        reply += encode_7to8(body) + b"\xf7"
        if self.pause:
            self.pause.wait(2)
        for callback in list(self.listeners):
            callback(reply)
        return True


def event(obj, value):
    return bytes((0xF0, 0x42, 0x30, 0x68, 0x6E, obj, 0, 0, 10, 0, 0, 0, value, 0xF7))


def karma_event(obj, value):
    return bytes((0xF0, 0x42, 0x30, 0x68, 0x6D, 0 if obj == 0 else 2, 0, 0, 4, 0, 0, 0, value, 0xF7))


def latch_event(obj, value):
    return bytes((0xF0, 0x42, 0x30, 0x68, 0x6D, 0 if obj == 0 else 2, 0, 0, 3, 0, 0, 0, value, 0xF7))


def assign_event(obj, value):
    return bytes((0xF0, 0x42, 0x30, 0x68, 0x43, 26 + obj, 0, 0, 3, 0, 0, 0, value, 0xF7))


def master_event(obj, value):
    return bytes((0xF0, 0x42, 0x30, 0x68, 0x43, 7 if obj == 0 else 24,
                  0, 0, 12, 0, 0, 0, value, 0xF7))


app = QApplication.instance() or QApplication([])


def wait_until(predicate):
    for _ in range(100):
        if predicate():
            return
        QTest.qWait(20)
    raise AssertionError("timed out waiting for state")


service = SysExService()
bridge = Bridge()
service._bridge = bridge
service._dump = object()
service._loop_gen = 1
bridge.listeners.append(service._on_raw_message)

assert service.read_drum_track(0, 0.1) is False
bridge.enabled = True
bridge.karma = True
bridge.latch = True
bridge.assign = 7
assert service.read_surface_state(1, 0.1) == (True, True, 7, True, 72)
assert service.read_drum_track(1, 0.1) is True
bridge.karma = False
bridge.latch = False
bridge.assign = 0
bridge.short = True
assert service.read_drum_track(0, 0.01) is None
bridge.short = False
before = len(bridge.sent)
assert service._send_expect_reply(b"\xf0\x42\x30\x68\x76\xf7", 0.01) is None
assert len(bridge.sent) == before
assert service.read_drum_track(0, 0.01) is None and len(bridge.sent) == before
service._dump_gate.new_generation()
token = service._dump_gate.begin()
before = len(bridge.sent)
assert service.read_drum_track(0, 0.01) is None and len(bridge.sent) == before
service._dump_gate.end(token)

bridge.short = True
bridge.pause = threading.Event()
before = len(bridge.sent)
reader = threading.Thread(target=lambda: service.read_drum_track(0, 0.1))
reader.start()
deadline = time.monotonic() + 2
while len(bridge.sent) == before and time.monotonic() < deadline:
    time.sleep(0.01)
assert len(bridge.sent) == before + 1
write_result = []
writer = threading.Thread(target=lambda: write_result.append(
    service._send_expect_reply(b"\xf0\x42\x30\x68\x76\xf7", 0.1)))
writer.start()
time.sleep(0.05)
assert len(bridge.sent) == before + 1
bridge.pause.set()
reader.join(2)
writer.join(2)
assert write_result == [None] and len(bridge.sent) == before + 1
bridge.pause = None
bridge.short = False
service._dump_gate.new_generation()

before = len(bridge.sent)
assert service.set_surface_master(0, 64, bridge, 0, service._performance_epoch, lambda: True) == "invalid"
assert service.set_surface_master(0, 64, bridge, 1, service._performance_epoch, lambda: False) == "invalid"
assert len(bridge.sent) == before
send_bytes = bridge.send_bytes
bridge.send_bytes = lambda request, guard=None: False
assert service.set_surface_master(0, 64, bridge, 1, service._performance_epoch, lambda: True) == "failed"
assert service._dump_gate.background_uncertain
assert service.set_surface_master(0, 64, bridge, 1, service._performance_epoch, lambda: True) == "unavailable"
bridge.send_bytes = send_bytes
service._dump_gate.new_generation()

client = MidiBridgeClient("unused")


class Socket:
    def __init__(self):
        self.sent = []

    def sendall(self, data):
        self.sent.append(data)


sock = Socket()
client._sock = sock
guard_ok = [True]
results = []
client._send_lock.acquire()
sender = threading.Thread(target=lambda: results.append(
    client.send_bytes(b"\xf0\xf7", guard=lambda: guard_ok[0])))
sender.start()
guard_ok[0] = False
client._send_lock.release()
sender.join(2)
assert results == [None] and not sock.sent


def replace_socket():
    client._sock = Socket()
    return True


assert client.send_bytes(b"\xf0\xf7", guard=replace_socket) is None and not sock.sent


class SwapSocket(Socket):
    def sendall(self, data):
        super().sendall(data)
        client._sock = Socket()


sock = SwapSocket()
client._sock = sock
service._bridge = client
assert service.set_surface_master(0, 64, client, 1, service._performance_epoch, lambda: True) == "failed"
assert sock.sent == [master_event(0, 64)] and service._dump_gate.background_uncertain
service._dump_gate.new_generation()
service._bridge = bridge
client._sock = None

gate = DumpGate()
token = gate.try_begin_background()
started = threading.Event()
finished = threading.Event()


def foreground():
    started.set()
    epoch = gate.begin()
    finished.set()
    gate.end(epoch)


worker = threading.Thread(target=foreground)
worker.start()
assert started.wait(1) and not finished.wait(0.05)
gate.end_background(token)
assert finished.wait(1)
worker.join()


class Main(QWidget):
    def __init__(self):
        super().__init__()
        self._sysex_service = service
        self._receiver = object()
        self._host = "instrument"
        self._is_nautilus = False
        self._daemon_booting = False
        self._current_mode = 3
        self._settings = AppSettings()

    def _ctrl_send(self, command):
        pass


main = Main()
surface = KronosPerfSurface(main)
surface.bind_session()
bridge.enabled = False
surface.show()
wait_until(lambda: surface.drum_track_enabled is False and not surface._drum_reading)
assert surface.drum_track_enabled is False
assert surface.karma_enabled is False and surface.control_assign == 0
assert surface.karma_latch_enabled is False
assert surface.master_volume == 72 and surface.sliders[8].value() == 72
assert surface.sliders[8].isEnabled()
assert not any(m[4] == 0x43 for m in bridge.sent)
assert surface.left_buttons[1][0].indicator_active
assert not surface.left_buttons[0][0].indicator_active
assert not surface.left_buttons[0][1].indicator_active
assert not surface.left_buttons[0][3].indicator_active

off = surface.left_buttons[0][0].grab().toImage().pixelColor(17, 1)
service._on_raw_message(karma_event(0, 1))
app.processEvents()
assert surface.karma_enabled is True and surface.left_buttons[0][0].indicator_active
on = surface.left_buttons[0][0].grab().toImage().pixelColor(17, 1)
assert on.red() > 200 and on.blue() > 200 and on.lightness() > off.lightness()
service._on_raw_message(karma_event(0, 0))
app.processEvents()
assert not surface.left_buttons[0][0].indicator_active

service._on_raw_message(latch_event(0, 1))
app.processEvents()
assert surface.karma_latch_enabled is True and surface.left_buttons[0][1].indicator_active
service._on_raw_message(latch_event(1, 0))
app.processEvents()
assert surface.karma_latch_enabled is True
service._on_raw_message(latch_event(0, 0))
app.processEvents()
assert surface.karma_latch_enabled is False and not surface.left_buttons[0][1].indicator_active

for value, selected in ((0, 0), (1, 0), (7, 1), (4, 2), (5, 3), (6, 4), (2, None)):
    service._on_raw_message(assign_event(0, value))
    app.processEvents()
    assert [b.indicator_active for b in surface.left_buttons[1]] == [i == selected for i in range(5)]
    if selected is None:
        assert all(b.toolTip() == "State unavailable" for b in surface.left_buttons[1])

service._on_raw_message(event(0, 1))
app.processEvents()
assert surface.drum_track_enabled is True
assert surface.left_buttons[0][3].indicator_active
service._on_raw_message(event(1, 0))
app.processEvents()
assert surface.drum_track_enabled is True
service._on_raw_message(event(0, 0))
app.processEvents()
assert surface.drum_track_enabled is False
assert not surface.left_buttons[0][3].indicator_active

before = len(bridge.sent)
service._on_raw_message(master_event(0, 42))
service._on_raw_message(master_event(1, 99))
app.processEvents()
assert surface.master_volume == 42 and surface.sliders[8].value() == 42
assert len(bridge.sent) == before
surface.sliders[8].setSliderDown(True)
service._on_raw_message(master_event(0, 41))
app.processEvents()
assert surface.sliders[8].value() == 42
surface.sliders[8].setSliderDown(False)
assert surface.sliders[8].value() == 41 and len(bridge.sent) == before
surface.sliders[8].setValue(43)
surface.sliders[8].setValue(44)
wait_until(lambda: not surface._master_sending and surface._master_pending is None
           and any(m == master_event(0, 44) for m in bridge.sent[before:]))
assert [m for m in bridge.sent[before:] if m[4] == 0x43] == [master_event(0, 44)]

# Writes wait for the dump gate and latest pending value wins.
token = service._dump_gate.begin()
before = len(bridge.sent)
surface.sliders[8].setValue(50)
QTest.qWait(100)
surface.sliders[8].setValue(51)
assert len(bridge.sent) == before
service._dump_gate.end(token)
wait_until(lambda: any(m == master_event(0, 51) for m in bridge.sent[before:]))
assert master_event(0, 50) not in bridge.sent[before:]

# A queued change must not follow a newly selected Program.
token = service._dump_gate.begin()
before = len(bridge.sent)
surface.sliders[8].setValue(52)
QTest.qWait(100)
service._on_raw_message(bytes((0xC0, 1)))
surface._monitor_drum_track()
service._dump_gate.end(token)
QTest.qWait(120)
assert master_event(0, 52) not in bridge.sent[before:]

# Reloading the same Program may change its Drum Track without a new name.
bridge.enabled = True
service._on_raw_message(bytes((0xC0, 0)))
surface._monitor_drum_track()
wait_until(lambda: surface.drum_track_enabled is True and not surface._drum_reading)
service._on_raw_message(event(0, 0))
app.processEvents()

# An old snapshot must not override a notification received while it was in flight.
surface._reset_drum_track()
bridge.pause = threading.Event()
bridge.enabled = False
surface._monitor_drum_track()
QTest.qWait(50)
service._on_raw_message(event(0, 1))
service._on_raw_message(karma_event(0, 1))
service._on_raw_message(latch_event(0, 1))
service._on_raw_message(assign_event(0, 7))
service._on_raw_message(master_event(0, 101))
app.processEvents()
assert surface.drum_track_enabled is True
bridge.pause.set()
wait_until(lambda: not surface._drum_reading)
assert surface.drum_track_enabled is True
assert surface.karma_enabled is True and surface.control_assign == 7
assert surface.karma_latch_enabled is True and surface.left_buttons[0][1].indicator_active
assert surface.master_volume == 101 and surface.sliders[8].value() == 101
bridge.pause = None

main._current_mode = 2
bridge.enabled = True
surface._monitor_drum_track()
wait_until(lambda: surface.drum_track_enabled is True and not surface._drum_reading)
assert surface.drum_track_enabled is True
service._on_raw_message(event(1, 0))
service._on_raw_message(karma_event(1, 1))
service._on_raw_message(latch_event(1, 1))
service._on_raw_message(assign_event(1, 4))
service._on_raw_message(master_event(1, 63))
app.processEvents()
assert surface.drum_track_enabled is False
assert surface.karma_enabled is True and surface.left_buttons[1][2].indicator_active
assert surface.karma_latch_enabled is True and surface.left_buttons[0][1].indicator_active
assert surface.master_volume == 63 and surface.sliders[8].value() == 63
before = len(bridge.sent)
surface.sliders[8].setValue(64)
wait_until(lambda: master_event(1, 64) in bridge.sent[before:])
service.link_changed.emit(False)
assert surface.master_volume is None and not surface.sliders[8].isEnabled()
bridge.master = 79
service.link_changed.emit(True)
wait_until(lambda: surface.master_volume == 79 and not surface._drum_reading)
assert surface.sliders[8].value() == 79

# Manual mode stops snapshots, keeps live updates, and refreshes on demand.
assert not surface._sync_button.isVisible()
main._settings.surface_sync_automatically = False
surface.apply_sync_setting()
assert surface._sync_button.isVisible()
before = len(bridge.sent)
service._on_raw_message(bytes((0xC0, 3)))
surface._monitor_drum_track()
QTest.qWait(1100)
assert len(bridge.sent) == before and surface.master_volume is None
service._on_raw_message(master_event(1, 37))
app.processEvents()
assert surface.master_volume == 37 and len(bridge.sent) == before
bridge.master = 68
surface._sync_button.click()
wait_until(lambda: surface.master_volume == 68 and not surface._drum_reading)
assert len(bridge.sent) == before + 1 and bridge.sent[-1][4] == 0x74
before = len(bridge.sent)
bridge.master = 73
surface._sync_button.click()
wait_until(lambda: surface.master_volume == 73 and not surface._drum_reading)
assert len(bridge.sent) == before + 1

# A notification queued before a patch change cannot populate its successor.
def queued_old_notification():
    service._on_raw_message(master_event(1, 111))
    service._on_raw_message(bytes((0xC0, 9)))


worker = threading.Thread(target=queued_old_notification)
worker.start()
worker.join()
surface._monitor_drum_track()
app.processEvents()
assert surface.master_volume is None and not surface.sliders[8].isEnabled()
surface._sync_button.click()
wait_until(lambda: surface.master_volume == 73 and not surface._drum_reading)

# A manual request waits for the gate.
token = service._dump_gate.begin()
before = len(bridge.sent)
surface._sync_button.click()
QTest.qWait(1100)
assert len(bridge.sent) == before and surface._manual_sync_pending
surface.apply_sync_setting()
assert surface._manual_sync_pending
service._dump_gate.end(token)
wait_until(lambda: len(bridge.sent) == before + 1 and not surface._drum_reading)

# A queued request does not follow a patch change.
token = service._dump_gate.begin()
before = len(bridge.sent)
surface._sync_button.click()
QTest.qWait(100)
service._on_raw_message(bytes((0xC0, 4)))
surface._monitor_drum_track()
service._dump_gate.end(token)
QTest.qWait(1100)
assert len(bridge.sent) == before and not surface._manual_sync_pending
assert "sync canceled" in surface.windowTitle().lower()
surface._sync_button.click()
wait_until(lambda: surface.master_volume == 73 and not surface._drum_reading)
assert surface.windowTitle() == "Kronos Performance Surface"
bridge.short = True
surface._sync_button.click()
QTest.qWait(2400)
wait_until(lambda: not surface._drum_reading)
assert service._dump_gate.background_uncertain
assert surface.master_volume is None and surface.karma_enabled is None, (
    surface.master_volume, surface.karma_enabled, surface._drum_reading,
    surface._drum_context, surface.windowTitle())
assert not surface.sliders[8].isEnabled() and not surface._sync_button.isEnabled()
assert "reconnect" in surface._sync_button.toolTip().lower()
assert "sync failed" in surface.windowTitle().lower()
surface.main_buttons[0][0].click()
assert "sync failed" in surface.windowTitle().lower()
bridge.short = False
service._dump_gate.new_generation()
main._settings.surface_sync_automatically = True
surface.apply_sync_setting()
wait_until(lambda: surface.master_volume == 73 and not surface._drum_reading)
assert not surface._sync_button.isVisible()
assert surface.windowTitle() == "Kronos Performance Surface"
surface.close()
assert surface.drum_track_enabled is None
assert surface.master_volume is None and not surface.sliders[8].isEnabled()
assert not any(button.indicator_active for column in surface.left_buttons for button in column)
assert surface.left_buttons[0][0].toolTip() == "State unavailable"
service._on_raw_message(event(1, 1))
app.processEvents()
assert surface.drum_track_enabled is None

print("Drum Track monitoring OK")
