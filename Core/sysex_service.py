"""
SysExService — port of Networking/SysExService.cs + ISysExService.cs.

Orchestrates the MIDI bridge transport for one connected Kronos: passively
decodes the live stream (Bank Digest, Object Dump names, Mode Change, Bank
Select + Program Change identity — all zero extra SysEx traffic), persists a
program/combi name cache + a per-bank "already dumped" ledger, and exposes the
user-triggered bulk operations (Sync Names, Set List dump / sweep).

Live-stream decode (mode-change 0x4E, Bank-Select+PC) gives a flash-free identity the
instant it changes. On top of that, as in C#, a perf-metadata loop re-queries the current
performance (func 0x32 -> 0x33) whenever it is woken — by `refresh_now()` / a bank-storage push /
(optionally) an undecodable Program Change, all coalesced behind a 300 ms debounce — and, when
"Proactive SysEx Polling" is on, on a fixed interval regardless of MIDI activity. The optional
per-change name pull (`pull_names_on_change`) fetches just the current object's name (func 0x72),
debounced so a wheel scroll pulls only where it lands.

Not ported: USB-direct transport (no daemon link), and the storage-change counters
(`StorageChangeCountFor`) the C# Librarian's post-write step 3b reads — tracked in CLAUDE.md.
"""
from __future__ import annotations

import collections
import contextlib
import itertools
import logging
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from PySide6.QtCore import QObject, Signal

import Core.bank_names as bank_names
import Core.kronos_sysex as ksx
import Data.librarian_sysex as lsx
import Data.nautilus_sysex as nsx
import Models.storage
from Data.librarian_sysex import ObjectDump
from Core.midi_bridge import MidiBridgeClient
from Tools.setlist_data import SetListData, SetListSyncResult, MAX_COUNT
from Tools.sysex_dump_collector import SysExDumpCollector


# Coalescing window for the perf-metadata refresh after a Program/Bank change: a Bank Select is
# CC0 + CC32 + PC in a burst; the debounce collapses them into one query.
PERF_REFRESH_DEBOUNCE_S = 0.300
# Settle window for the optional per-change name pull: a wheel/INC scroll fires many program
# changes; only the one it lands on is pulled.
NAME_PULL_DEBOUNCE_S = 0.150
# Query timeout for the perf-id request (C# PerfMetadataLoop uses 1200 ms).
PERF_QUERY_TIMEOUT_S = 1.2


class DumpGate:
    """Pauses refresh_now() (this port's one-shot stand-in for the C# func-33
    poll loop) while a bulk dump/write is in flight, so it can't steal one of
    the dump's 0x73/0x24 replies off the shared bridge stream. Port of
    Networking/DumpGate.cs. A plain bool `_dumping` (the prior state here) is
    racy in two ways:
      1. Overlap — two dumps can be in flight at once (Sync Names, a Set List
         sweep, a Librarian write, all triggered independently). A bool lets
         whichever finishes FIRST un-pause the loop while the other is still
         mid-dump. A refcount instead stays paused until the LAST one ends.
      2. Transport switch — if the bridge is torn down and rebuilt mid-dump
         (reconnect), the orphaned old dump's End() must not un-pause the NEW
         generation. Each dump captures an epoch at begin(); end() is a no-op
         once new_generation() has moved the epoch on.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._epoch = 0
        self._depth = 0
        self._background = False
        self._background_uncertain = False

    def begin(self) -> int:
        with self._condition:
            while self._background:
                self._condition.wait()
            self._depth += 1
            return self._epoch

    def try_begin_background(self) -> Optional[int]:
        with self._condition:
            if self._depth or self._background_uncertain:
                return None
            self._depth = 1
            self._background = True
            return self._epoch

    def end_background(self, epoch: int) -> None:
        with self._condition:
            if epoch == self._epoch and self._background:
                self._depth -= 1
                self._background = False
                self._condition.notify_all()

    def mark_background_uncertain(self, epoch: int) -> None:
        with self._lock:
            if epoch == self._epoch:
                self._background_uncertain = True

    @property
    def background_uncertain(self) -> bool:
        with self._lock:
            return self._background_uncertain

    def end(self, epoch: int) -> None:
        with self._lock:
            if epoch == self._epoch:
                self._depth -= 1

    def new_generation(self) -> None:
        with self._condition:
            self._epoch += 1
            self._depth = 0
            self._background = False
            self._background_uncertain = False
            self._condition.notify_all()

    @property
    def active(self) -> bool:
        with self._lock:
            return self._depth > 0


# Body sizes (bytes) an object type can have on a Kronos / Nautilus: Program HD-1 / EXi, Combi, Song Timbre Set, Drum Kit,
# Wave Sequence, Nautilus Arp Pattern. Types not listed are not size-checked.
#   (kept per family in _BODY_SIZES_BY_FAMILY below; this name is the union, for callers that do not know the family)
_KNOWN_BODY_SIZES = {0: {3706, 4960, 3700, 4954}, 1: {7810, 5640}, 2: {7810, 5640}, 4: {38424}, 5: {2216}, 0x19: {556}}

#: The same, per instrument family: a Nautilus body is 6 bytes shorter than a Kronos one (Program) or much shorter (Combi /
#: Song Timbre Set), so a dump of the other family's size is a wrong or damaged reply, not valid content.
_BODY_SIZES_BY_FAMILY = {
    False: {0: {3706, 4960}, 1: {7810}, 2: {7810}, 4: {38424}, 5: {2216}},
    True: {0: {3700, 4954}, 1: {5640}, 2: {5640}, 4: {38424}, 5: {2216}, 0x19: {556}},
}

_NO_REPLY = object()  # sentinel: distinct from any real reply value (0, False, b"", ...)

log = logging.getLogger(__name__)

from Core.latest_wins_writer import LatestWinsWriter, next_version   # noqa: E402,F401 - re-exported


# The name cache and dumped-bank ledger are each one JSON file shared by every host, so
# all their reads and writes go through this single writer.
_CACHE_IO = LatestWinsWriter("SysExCacheIO")


class _Session:
    """Name cache + dumped-bank ledger of one start() (one instrument connection).
    Everything scheduled for a session captures it, so work left over from a previous
    connection can never touch the next one's caches."""

    def __init__(self, key: str, loaded: bool = False):
        self.key = key
        self.names: Dict[Tuple[int, int, int], str] = {}
        self.dumped: Set[Tuple[int, int]] = set()
        self.loaded = threading.Event()
        if loaded:
            self.loaded.set()
        # (type, bank) invalidated by a Bank Digest before the disk caches were merged in.
        self.invalidated: Set[Tuple[int, int]] = set()
        self.dirty_names = False
        self.dirty_dumped = False
        self.closed = False
        self.persist_timer: Optional[threading.Timer] = None
        self.listener: Optional[Callable[[bytes], None]] = None


def _await_reply(bridge: Optional[MidiBridgeClient], send: Callable[[], bool],
                  match: Callable[[bytes], Optional[object]], timeout_s: float):
    """Subscribe, send, wait up to timeout_s for the first raw message where
    match() returns non-None, then unsubscribe. Returns the matched value, or
    the _NO_REPLY sentinel on send failure or timeout. Port of the scaffold in
    MidiTransportReplyExtensions.cs — that file exists because a naive generic
    `default(T)` timeout return once yielded reply-code 0 (a genuine success
    code) for a Store Bank that never actually replied. Python's None already
    isn't 0/False, but callers here use `is None`, not truthiness, precisely so
    a real reply of 0/False/b"" is never mistaken for "no reply"."""
    if bridge is None or not bridge.is_connected:
        return _NO_REPLY
    result = [_NO_REPLY]
    done = threading.Event()

    def on_msg(m: bytes):
        if result[0] is _NO_REPLY:
            v = match(m)
            if v is not None:
                result[0] = v
                done.set()

    bridge.add_raw_listener(on_msg)
    try:
        if not send():
            return _NO_REPLY
        done.wait(timeout_s)
        return result[0]
    finally:
        bridge.remove_raw_listener(on_msg)


class SysExService(QObject):
    performance_changed = Signal(str)   # human-readable "BANK:NNN Name"
    mode_changed = Signal(int)          # STATE-equivalent mode (1-7)
    available_changed = Signal(bool)    # SysEx capability probe result
    # Footer MIDI indicators — stable signals the UI connects to ONCE (the
    # bridge is rebuilt on every reconnect; these outlive it).
    rx_activity = Signal()              # a MIDI message was received
    tx_activity = Signal()              # a MIDI message was sent
    link_changed = Signal(bool)         # bridge TCP connection state
    value_slider_changed = Signal(int)  # incoming CC# == value_slider_cc (0-127)
    drum_track_changed = Signal(int, bool, int, int)  # object, value, transport and performance epochs
    karma_changed = Signal(int, bool, int, int)
    karma_latch_changed = Signal(int, bool, int, int)
    control_assign_changed = Signal(int, int, int, int)
    master_volume_changed = Signal(int, int, int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._bridge: Optional[MidiBridgeClient] = None
        self._dump: Optional[SysExDumpCollector] = None
        self._tx_slot = None
        self._dump_gate = DumpGate()
        # Kronos (4-byte Exclusive Header) framing until told otherwise — see
        # set_device_family(). Reset to this default on every start()/stop(),
        # matching C#'s SysExService.SetDeviceFamily/Start/Stop: a reconnect
        # may be to a genuinely different instrument, so a stale family guess
        # is never carried over.
        self._codec = lsx

        self._state_mode = 0
        self._bank_msb = 0
        self._bank_lsb = 0
        self._have_bank_context = False
        self._last_bank_id: Optional[ksx.BankId] = None
        self._performance_epoch = 0
        self._last_rx_emit = 0.0        # throttle rx_activity (coalesce dump floods)

        # Guards every _Session's names/dumped/flags. The current session is replaced by start().
        self._names_lock = threading.Lock()
        self._sess = _Session("", loaded=True)

        self._performance_display = ""
        self._is_available = False
        # {Program bank: is_exi} from func 0x61 (queried, or pushed by the instrument on a change /
        # PCG load). Empty until first heard; cleared on start()/stop() (a reconnect may be another unit).
        self._bank_types: Dict[int, bool] = {}

        # Settings (apply_midi_settings / properties). Defaults match AppSettings.
        self.value_slider_cc = 18
        self.pull_names_on_change = False
        self._proactive_poll = False
        self._poll_interval_s = 60
        self._reply_poll_s = 0.005   # collector reply check tick; set_reply_poll_ms
        self._poll_on_changes = True
        # Perf loop: woken by _wake; _loop_gen invalidates a loop from a previous start();
        # epochs implement non-throwing debounces (a later call supersedes an earlier one).
        self._wake = threading.Event()
        self._loop_gen = 0
        self._refresh_epoch = 0
        self._name_pull_epoch = 0
        self._epoch_lock = threading.Lock()

    # ── Settings ─────────────────────────────────────────────────────────────

    def set_reply_poll_ms(self, ms: int) -> None:
        """Dump reply check interval (Settings > Connection), clamped to 1-250 ms; applies to the live collector too."""
        self._reply_poll_s = max(1, min(250, int(ms))) / 1000.0
        if self._dump is not None:
            self._dump.poll_s = self._reply_poll_s

    def apply_midi_settings(self, proactive_poll: bool, poll_interval_s: int, poll_on_changes: bool) -> None:
        """Port of ApplyMidiSettings (the Monitor-MIDI on/off half lives in the caller, which
        starts/stops this service). Wakes the loop if proactive polling was just enabled."""
        self._proactive_poll = bool(proactive_poll)
        self._poll_interval_s = max(1, int(poll_interval_s))
        self._poll_on_changes = bool(poll_on_changes)
        if self._proactive_poll:
            self._wake.set()

    # ── Lifecycle ────────────────────────────────────────────────────────────

    # Current session's caches (kept as attributes for callers and tests that use them).
    @property
    def _stream_names(self) -> Dict[Tuple[int, int, int], str]:
        return self._sess.names

    @property
    def _dumped_banks(self) -> Set[Tuple[int, int]]:
        return self._sess.dumped

    @property
    def _cache_key(self) -> str:
        return self._sess.key

    @_cache_key.setter
    def _cache_key(self, key: str) -> None:
        self._sess.key = key

    def start(self, host: str, port: int = 9875):
        """Non-blocking: the name cache and dumped-bank ledger are read on the cache I/O
        thread (after any write still queued by the previous stop()) and merged in when
        they arrive; the service is usable meanwhile."""
        self.stop()

        self._performance_display = ""
        self._is_available = False
        self._bank_types = {}
        self._state_mode = 0
        self._bank_msb = self._bank_lsb = 0
        self._have_bank_context = False
        self._last_bank_id = None

        sess = _Session(host)
        with self._names_lock:
            self._sess = sess
        _CACHE_IO.call(lambda s=sess: self._load_session_caches(s))

        def listener(raw: bytes, s=sess):
            self._on_raw_message(raw, s)
        sess.listener = listener

        self._bridge = MidiBridgeClient(host, port)
        self._bridge.add_raw_listener(listener)
        self._bridge.connection_changed.connect(self._on_connection_changed)
        self._tx_slot = lambda _n: self.tx_activity.emit()
        self._bridge.message_sent.connect(self._tx_slot)
        self._bridge.start()
        self._dump = SysExDumpCollector(self._bridge, self._codec)
        self._dump.poll_s = self._reply_poll_s

        threading.Thread(target=self._probe, daemon=True, name="SysExProbe").start()
        self._loop_gen += 1
        self._wake.clear()
        threading.Thread(target=self._perf_loop, args=(self._loop_gen,), daemon=True,
                         name="SysExPerfLoop").start()

    def stop(self):
        """Non-blocking: signals everything to stop, queues the final cache writes on the
        cache I/O thread and lets the bridge thread end in the background."""
        # New transport generation: any dump/write still in flight against the
        # outgoing bridge is now orphaned — its later end() must be a no-op so it
        # can't un-pause the next connection's refresh_now() (see DumpGate).
        self._dump_gate.new_generation()
        # Retire the perf loop and supersede any debounced refresh / name pull from the outgoing
        # connection (an already-waiting timer then no-ops when it fires).
        self._loop_gen += 1
        with self._epoch_lock:
            self._refresh_epoch += 1
            self._name_pull_epoch += 1
        self._wake.set()
        self._bank_types = {}
        sess = self._sess
        with self._names_lock:
            timer, sess.persist_timer = sess.persist_timer, None
            was_closed, sess.closed = sess.closed, True    # no further changes or timed writes
        if timer is not None:
            timer.cancel()
        if not was_closed:
            # Final writes (only if something changed). If the disk caches have not been
            # merged in yet, the pending load job writes them once it has merged.
            self._persist_names(sess, final=True)
            self._persist_dumped(sess, final=True)
        bridge, self._bridge = self._bridge, None
        if bridge is not None:
            for cb in (sess.listener, self._on_raw_message):
                if cb is not None:
                    bridge.remove_raw_listener(cb)
            for sig, slot in (("connection_changed", self._on_connection_changed),
                              ("message_sent", self._tx_slot)):
                if slot is None:
                    continue
                try:
                    getattr(bridge, sig).disconnect(slot)
                except (AttributeError, RuntimeError, TypeError):
                    pass
            bridge.dispose()
        self._tx_slot = None
        self._dump = None
        # A reconnect may be to a genuinely different instrument (host change,
        # or the same host now running a different family) — don't carry over
        # a stale family guess. set_device_family() re-asserts the real one
        # once the daemon's MODEL reply is back.
        self._codec = lsx
        bank_names.set_active(False)
        self._is_available = False
        self._performance_display = ""

    def set_device_family(self, is_nautilus: bool) -> None:
        """Selects Kronos (4-byte Exclusive Header) vs Nautilus (6-byte) SysEx
        wire framing for the hardware round-trip-verified primitive slice this
        service is codec-aware for (object dump request/write/parse, store
        bank, dump bank, bank digest request/parse, reply parse — see
        Data/nautilus_sysex.py's own docstring for the exact list). Port of
        C#'s SysExService.SetDeviceFamily; called from
        Views/main_window.py's _apply_device_family_ui() — the same single
        hook every other device-family-gated UI branch runs through — with
        the same `_is_nautilus` bool already used everywhere else there,
        rather than importing Core.device_family's enum into this module for
        one caller.

        A no-op if the family hasn't actually changed (the common case: this
        gets called on every connect, most of which just reconfirm what's
        already set). Live-stream mode/performance/name decode (
        _on_raw_message) stays Kronos-only regardless of this setting — a
        real, documented gap on Nautilus matching C#'s own scoping decision
        (see that method's own comment)."""
        codec = nsx if is_nautilus else lsx
        if codec is self._codec:
            return
        self._codec = codec
        bank_names.set_active(is_nautilus)
        if self._bridge is not None:
            self._dump = SysExDumpCollector(self._bridge, self._codec)
            self._dump.poll_s = self._reply_poll_s

    @property
    def is_nautilus(self) -> bool:
        return self._codec is nsx

    @property
    def bridge(self) -> Optional[MidiBridgeClient]:
        return self._bridge

    @property
    def can_dump(self) -> bool:
        return self._dump is not None and self._bridge is not None and self._bridge.is_connected

    @property
    def is_available(self) -> bool:
        return self._is_available

    @property
    def performance_display(self) -> str:
        return self._performance_display

    # ── Probe ────────────────────────────────────────────────────────────────

    def _probe(self):
        bridge = self._bridge
        if bridge is None:
            return
        deadline = time.monotonic() + 5.0
        while not bridge.is_connected and time.monotonic() < deadline:
            time.sleep(0.1)
        if not bridge.is_connected:
            return

        resp = self._query(ksx.mode_request_hex(), 0x42, timeout_s=3.0)
        capable = resp is not None
        self._is_available = capable
        self.available_changed.emit(capable)
        if capable:
            md = ksx.parse_mode_data(resp)
            if md is not None:
                sm = md.to_state_mode()
                if sm > 0:
                    self._state_mode = sm
                    self.mode_changed.emit(sm)

    def _query(self, request_hex: str, expect_func: int, timeout_s: float) -> Optional[bytes]:
        """Blocking request/response over the bridge, matched on the Korg reply
        header F0 42 3g 68 <func>. Used only for the one-shot probe/refresh."""
        bridge = self._bridge
        req = ksx.hex_to_bytes(request_hex)
        if req is None:
            return None

        def match(m: bytes) -> Optional[bytes]:
            if (len(m) >= 5 and m[0] == 0xF0 and m[1] == 0x42 and (m[2] & 0xF0) == 0x30
                    and m[3] == 0x68 and m[4] == expect_func):
                return m
            return None

        result = _await_reply(bridge, lambda: bridge.send_bytes(req), match, timeout_s)
        return None if result is _NO_REPLY else result

    def _on_connection_changed(self, connected: bool):
        self.link_changed.emit(connected)
        if not connected:
            self._is_available = False
            self.available_changed.emit(False)

    # ── Perf-metadata refresh (func 0x32 -> 0x33) ───────────────────────────

    def refresh_now(self):
        """Ask for a fresh performance identity: debounced (300 ms) so a burst collapses into one
        query, then handled by the perf loop. Port of RefreshNow / DeferredRefreshAsync."""
        with self._epoch_lock:
            self._refresh_epoch += 1
            epoch = self._refresh_epoch

        def fire():
            if epoch == self._refresh_epoch:     # a later call superseded this one
                self._wake.set()

        t = threading.Timer(PERF_REFRESH_DEBOUNCE_S, fire)
        t.daemon = True
        t.start()

    def _perf_loop(self, gen: int) -> None:
        """Port of PerfMetadataLoop. Parks until the capability probe says SysEx works, then runs
        one query per wake-up; between queries it sleeps for the proactive interval, or (proactive
        off) indefinitely until refresh_now()/apply_midi_settings() wakes it."""
        while gen == self._loop_gen and not self._is_available:
            time.sleep(0.5)
        while gen == self._loop_gen:
            self._wake.clear()          # a wake arriving DURING the query re-triggers, not lost
            if self._is_available and self._dump_gate.active:
                self._wake.wait(0.1)
                continue
            if self._is_available:
                try:
                    self._refresh_once()
                except Exception:       # a poll error must never kill the loop
                    pass
            timeout = self._poll_interval_s if self._proactive_poll else None
            self._wake.wait(timeout)

    def _refresh_once(self) -> None:
        resp = self._query(ksx.perf_id_request_hex(), 0x33, timeout_s=PERF_QUERY_TIMEOUT_S)
        if resp is None:
            self._set_performance_display("")
            return
        info = ksx.parse_performance_id(resp)
        if info is None:
            self._set_performance_display("")
            return

        bid = ksx.from_func33(info.type, info.bank, info.number)
        if bid is not None:
            self._last_bank_id = bid
            with self._names_lock:
                name = self._stream_names.get((bid.type, bid.obj_bank, bid.number))
            display = bid.display if not name else f"{bid.display} {name}"
        else:
            display = info.to_display_string()
        self._set_performance_display(display)

    def _set_performance_display(self, display: str):
        if display != self._performance_display:
            self._performance_display = display
            self.performance_changed.emit(display)

    # ── Live stream decode ───────────────────────────────────────────────────

    def _on_raw_message(self, raw: bytes, sess: Optional[_Session] = None):
        """Called synchronously on the bridge's network thread. `sess` is the session the
        bridge was started for; a message still in flight from a stopped bridge is dropped."""
        if not raw:
            return
        if sess is None:
            sess = self._sess
        elif sess is not self._sess:
            return
        if sess.closed:
            return
        # Throttle to ~25 Hz so a bank dump doesn't queue thousands of GUI events
        # (the footer flash only needs to be refreshed, not per-message).
        now = time.monotonic()
        if now - self._last_rx_emit > 0.04:
            self._last_rx_emit = now
            self.rx_activity.emit()   # queued → footer RX flash on the GUI thread
        status = raw[0]

        if (not self.is_nautilus and len(raw) == 14 and raw[:2] == b"\xf0\x42"
                and raw[2] & 0xF0 == 0x30 and raw[3:5] == b"\x68\x6e"
                and raw[5] in (0, 1) and raw[6:10] == b"\x00\x00\x0a\x00"
                and raw[10:12] == b"\x00\x00" and raw[12] in (0, 1)
                and raw[13] == 0xF7):
            self.drum_track_changed.emit(raw[5], bool(raw[12]), self._loop_gen, self._performance_epoch)
            return

        if (not self.is_nautilus and len(raw) == 14 and raw[:2] == b"\xf0\x42"
                and raw[2] & 0xF0 == 0x30 and raw[3:5] == b"\x68\x6d"
                and raw[5] in (0, 2) and raw[6:8] == b"\x00\x00"
                and raw[8] in (3, 4) and raw[9] == 0
                and raw[10:12] == b"\x00\x00" and raw[12] in (0, 1)
                and raw[13] == 0xF7):
            signal = self.karma_latch_changed if raw[8] == 3 else self.karma_changed
            signal.emit(0 if raw[5] == 0 else 1, bool(raw[12]), self._loop_gen, self._performance_epoch)
            return

        if (not self.is_nautilus and len(raw) == 14 and raw[:2] == b"\xf0\x42"
                and raw[2] & 0xF0 == 0x30 and raw[3:5] == b"\x68\x43"
                and raw[5] in (26, 27) and raw[6:10] == b"\x00\x00\x03\x00"
                and raw[10:12] == b"\x00\x00" and raw[12] <= 7
                and raw[13] == 0xF7):
            self.control_assign_changed.emit(raw[5] - 26, raw[12], self._loop_gen, self._performance_epoch)
            return

        if (not self.is_nautilus and len(raw) == 14 and raw[:2] == b"\xf0\x42"
                and raw[2] & 0xF0 == 0x30 and raw[3:5] == b"\x68\x43"
                and raw[5] in (7, 24) and raw[6:12] == b"\x00\x00\x0c\x00\x00\x00"
                and raw[12] <= 127 and raw[13] == 0xF7):
            self.master_volume_changed.emit(0 if raw[5] == 7 else 1, raw[12], self._loop_gen,
                                            self._performance_epoch)
            return

        # Program Bank Types (func 0x61): pushed whenever a bank is reformatted or a PCG is loaded.
        # Codec-aware, so it works for either family (the decode below is Kronos-only).
        if status == 0xF0:
            bt = self._codec.parse_program_bank_types(raw)
            if bt is not None:
                self._bank_types = bt
                return

        # Bank Digest (func 0x38): pushed on any bank-storage change.
        if (status == 0xF0 and len(raw) >= 7 and raw[1] == 0x42 and (raw[2] & 0xF0) == 0x30
                and raw[3] == 0x68 and raw[4] == 0x38):
            dig_obj, dig_bank = raw[5], raw[6]
            if dig_obj in (0x00, 0x01):
                t = 1 if dig_obj == 0x00 else 0
                with self._names_lock:
                    stale = [k for k in sess.names if k[0] == t and k[1] == dig_bank]
                    for k in stale:
                        del sess.names[k]
                    was_dumped = (t, dig_bank) in sess.dumped
                    sess.dumped.discard((t, dig_bank))
                    if not sess.loaded.is_set():
                        sess.invalidated.add((t, dig_bank))   # also drop it from the disk copy
                        sess.dirty_names = sess.dirty_dumped = True
                    else:
                        sess.dirty_names = sess.dirty_names or bool(stale)
                        sess.dirty_dumped = sess.dirty_dumped or was_dumped
                self._persist_dumped(sess)
                self._persist_names(sess)
            self.refresh_now()
            return

        # Object Dump (func 0x73): passively capture program/combi names.
        if (status == 0xF0 and len(raw) >= 11 and raw[1] == 0x42 and (raw[2] & 0xF0) == 0x30
                and raw[3] == 0x68 and raw[4] == 0x73):
            obj = raw[5]
            if obj in (0x00, 0x13, 0x01, 0x12):
                type_ = 1 if obj in (0x00, 0x13) else 0
                obj_bank = raw[6]
                idx, nm = ksx.parse_name_object_dump(raw)
                if idx >= 0 and nm:
                    key = (type_, obj_bank, idx)
                    with self._names_lock:
                        changed = sess.names.get(key) != nm
                        if changed:
                            sess.names[key] = nm
                            sess.dirty_names = True
                    if changed:
                        self._schedule_persist(sess)
                        if (self._last_bank_id is not None and self._last_bank_id.type == type_
                                and self._last_bank_id.obj_bank == obj_bank
                                and self._last_bank_id.number == idx):
                            self._set_stream_perf_display(self._last_bank_id, nm)
            return

        # Mode Change (func 0x4E): F0 42 3g 68 4E 0m F7.
        if (status == 0xF0 and len(raw) >= 7 and raw[1] == 0x42 and (raw[2] & 0xF0) == 0x30
                and raw[3] == 0x68 and raw[4] == 0x4E):
            md = ksx.SysExModeData(raw[5] & 0x0F, 0, 0, 0)
            sm = md.to_state_mode()
            if sm > 0:
                self._state_mode = sm
                self.mode_changed.emit(sm)
            return

        hi = status & 0xF0

        # Control Change: Bank Select MSB/LSB feeds the next Program Change decode.
        if hi == 0xB0 and len(raw) >= 3:
            cc, val = raw[1] & 0x7F, raw[2] & 0x7F
            # Bank Select (MSB/LSB) always takes priority — a misconfigured value_slider_cc must
            # never shadow program-change follow.
            if cc == 0:
                self._bank_msb, self._have_bank_context = val, True
            elif cc == 32:
                self._bank_lsb, self._have_bank_context = val, True
            elif cc == self.value_slider_cc:
                self.value_slider_changed.emit(val)
            return

        # Program Change: resolve identity from Bank Select + PC, zero extra SysEx.
        if hi == 0xC0 and len(raw) >= 2:
            self._performance_epoch += 1
            pc = raw[1] & 0x7F
            bid = ksx.decode_bank(self._state_mode, self._bank_msb, self._bank_lsb, pc) \
                if self._have_bank_context else None

            if bid is None and self._last_bank_id is not None and self._state_mode in (2, 3):
                last = self._last_bank_id
                if last.type == (0 if self._state_mode == 2 else 1):
                    bid = ksx.BankId(last.type, last.label, last.obj_bank, pc)

            if bid is not None:
                self._last_bank_id = bid
                with self._names_lock:
                    name = sess.names.get((bid.type, bid.obj_bank, bid.number))
                self._set_stream_perf_display(bid, name)
                # Optional per-change name pull: fetch just this object's name when we don't have it.
                if self.pull_names_on_change and not (name or "").strip():
                    self._schedule_name_pull(bid)
                return
            if self._poll_on_changes:
                self.refresh_now()
            return

    def _schedule_name_pull(self, bid: ksx.BankId) -> None:
        with self._epoch_lock:
            self._name_pull_epoch += 1
            epoch = self._name_pull_epoch
        t = threading.Timer(NAME_PULL_DEBOUNCE_S, self._name_pull_after_settle, args=(bid, epoch))
        t.daemon = True
        t.start()

    def _name_pull_after_settle(self, bid: ksx.BankId, epoch: int) -> None:
        if epoch != self._name_pull_epoch:          # a later call superseded this one
            return
        if self._dump_gate.active:                  # never inject into a bulk sweep's 0x73 stream
            return
        bridge, dump = self._bridge, self._dump
        if bridge is None or dump is None or not bridge.is_connected:
            return
        with self._names_lock:                      # a passive dump may have filled it meanwhile
            if (bid.type, bid.obj_bank, bid.number) in self._stream_names:
                return
        req = ksx.hex_to_bytes(dump.object_dump_request(ksx.name_object(bid.type), bid.obj_bank, bid.number))
        if req is not None:
            bridge.send_bytes(req)                  # the 0x73 reply is captured passively by _on_raw_message

    def _set_stream_perf_display(self, bid: ksx.BankId, name: Optional[str]):
        display = bid.display if not name else f"{bid.display} {name}"
        self._set_performance_display(display)

    # ── Name cache persistence ──────────────────────────────────────────────

    # Every write of name_cache.json / dumped_banks.json goes through _CACHE_IO with a version
    # taken together with its snapshot, so writes land in snapshot order (newest wins) and in
    # FIFO order with the cache loads of a following start().

    def _may_persist(self, sess: _Session, final: bool) -> bool:   # under self._names_lock
        if not sess.key or not sess.loaded.is_set():
            return False      # before the merge, a snapshot would replace the whole cached list
        return final or (sess is self._sess and not sess.closed)

    def _persist_names(self, sess: Optional[_Session] = None, final: bool = False,
                       inline: bool = False) -> None:
        sess = self._sess if sess is None else sess
        with self._names_lock:
            if not sess.dirty_names or not self._may_persist(sess, final):
                return
            snapshot = [ksx.CachedName(t, b, n, name) for (t, b, n), name in sess.names.items()]
            sess.dirty_names = False
            version = next_version()
        key = sess.key
        job = lambda: Models.storage.save_names(key, snapshot)  # noqa: E731
        if inline:
            _CACHE_IO.run_inline(("names", key), version, job)
        else:
            _CACHE_IO.submit(("names", key), version, job)

    def _persist_dumped(self, sess: Optional[_Session] = None, final: bool = False,
                        inline: bool = False) -> None:
        sess = self._sess if sess is None else sess
        with self._names_lock:
            if not sess.dirty_dumped or not self._may_persist(sess, final):
                return
            snapshot = set(sess.dumped)
            sess.dirty_dumped = False
            version = next_version()
        key = sess.key
        job = lambda: Models.storage.save_dumped_banks(key, snapshot)  # noqa: E731
        if inline:
            _CACHE_IO.run_inline(("dumped", key), version, job)
        else:
            _CACHE_IO.submit(("dumped", key), version, job)

    def _schedule_persist(self, sess: Optional[_Session] = None, delay_s: float = 2.0):
        sess = self._sess if sess is None else sess
        t = threading.Timer(delay_s, self._persist_names, args=(sess,))
        t.daemon = True
        with self._names_lock:
            if sess.closed:
                return
            old, sess.persist_timer = sess.persist_timer, t
        if old is not None:
            old.cancel()
        t.start()

    def _load_session_caches(self, sess: _Session) -> None:
        """Runs on the cache I/O thread: reads this host's caches, merges them under what
        the session has captured meanwhile (live names win; banks a Bank Digest invalidated
        meanwhile are dropped), then writes back if the session changed anything."""
        try:
            disk_names = Models.storage.load_names(sess.key)
            disk_dumped = Models.storage.load_dumped_banks(sess.key)
        except Exception:                          # noqa: BLE001 - loaders already log
            disk_names, disk_dumped = [], set()
        with self._names_lock:
            inv = sess.invalidated
            for n in disk_names:
                k = (n.type, n.bank, n.number)
                if k not in sess.names and (n.type, n.bank) not in inv:
                    sess.names[k] = n.name
            sess.dumped.update(b for b in disk_dumped if b not in inv)
            sess.invalidated = set()
            sess.loaded.set()
            final = sess.closed
        # Inline: a following start() for the same host has its load queued behind this job.
        self._persist_names(sess, final=final, inline=True)
        self._persist_dumped(sess, final=final, inline=True)
        bid = self._last_bank_id
        if sess is self._sess and not final and bid is not None and self._performance_display == bid.display:
            with self._names_lock:
                name = sess.names.get((bid.type, bid.obj_bank, bid.number))
            if name:
                self._set_stream_perf_display(bid, name)

    def flush(self, timeout_s: float = 5.0) -> bool:
        """Wait (bounded) for queued cache writes and stopped bridge threads; for exit and
        tests. Never needed for correctness while the application keeps running."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        ok = _CACHE_IO.flush(timeout_s)
        from Core.midi_bridge import join_retired
        return join_retired(max(0.0, deadline - time.monotonic())) and ok

    def _snapshot_dumped(self) -> Set[Tuple[int, int]]:
        with self._names_lock:
            return set(self._sess.dumped)

    def current_name_count(self) -> int:
        with self._names_lock:
            return len(self._stream_names)

    def cached_bank_names(self, type_: int, bank: int) -> Dict[int, str]:
        """{number: name} for one bank's cached names — the Python mirror of
        ISysExService.CachedBankNames, which feeds the Local pane's read-only
        GM/g browse rows (names come from the shared name sweep; bodies are
        never pulled for read-only banks). Empty dict = nothing known yet,
        which simply means no GM rows appear."""
        with self._names_lock:
            return {n: name for (t, b, n), name in self._stream_names.items()
                    if t == type_ and b == bank}

    # ── Sync Names (user-triggered bulk name sweep) ─────────────────────────

    def sync_names(self, progress: Optional[Callable[[int, int, int], None]] = None,
                    cancel_event: Optional[threading.Event] = None) -> int:
        """Blocking — call from a worker thread. progress(done, total, names)."""
        if cancel_event is None:
            cancel_event = threading.Event()
        dump = self._dump
        if dump is None or not self.can_dump:
            return self.current_name_count()

        sess = self._sess
        # The ledger is read from disk in the background after start(); without it every bank
        # would be swept again. Blocking here is fine: this runs on a worker thread.
        sess.loaded.wait(10.0)
        all_banks = ksx.all_name_banks()
        total = len(all_banks)
        with self._names_lock:
            todo = [b for b in all_banks if b not in sess.dumped]
        if not todo:
            return self.current_name_count()

        gate_epoch = self._dump_gate.begin()   # pause refresh_now() for the whole sweep
        try:
            for type_, obj_bank in todo:
                if cancel_event.is_set():
                    break
                name_obj = ksx.name_object(type_)
                done_ok = False

                if obj_bank < 0x40:
                    req = dump.dump_bank_request(name_obj, obj_bank)
                    msgs = dump.collect(req, name_obj, expected_count=None,
                                        idle_ms=600, no_response_ms=1200,
                                        stall_ms=3000, overall_ms=30000)
                    done_ok = len(msgs) > 0
                else:
                    def per_obj_progress(_c):
                        with self._names_lock:
                            nd = len(sess.dumped)
                        if progress:
                            progress(nd, total, self.current_name_count())

                    replied, converged = dump.collect_per_object_names(
                        name_obj, obj_bank, 128, per_obj_progress, cancel_event)
                    done_ok = converged and len(replied) > 0

                if done_ok:
                    with self._names_lock:
                        if not sess.closed:          # a reconnect ended this sweep's session
                            sess.dumped.add((type_, obj_bank))
                            sess.dirty_dumped = True

                with self._names_lock:
                    now_done = len(sess.dumped)
                if progress:
                    progress(now_done, total, self.current_name_count())
        finally:
            self._dump_gate.end(gate_epoch)
            self._persist_dumped(sess)
            self._persist_names(sess)
        return self.current_name_count()

    # ── Set List dumps ──────────────────────────────────────────────────────

    def dump_set_list(self, number: int) -> Optional[SetListData]:
        """Blocking — call from a worker thread."""
        dump = self._dump
        if dump is None or not self.can_dump:
            return None
        gate_epoch = self._dump_gate.begin()
        try:
            return self._dump_one_set_list(dump, number)
        finally:
            self._dump_gate.end(gate_epoch)
            self.refresh_now()

    def dump_all_set_lists(self, progress: Optional[Callable[[int, int, int], None]] = None,
                            cancel_event: Optional[threading.Event] = None) -> SetListSyncResult:
        """Blocking — call from a worker thread. progress(done, total, found)."""
        if cancel_event is None:
            cancel_event = threading.Event()
        found: Dict[int, SetListData] = {}
        empty: List[int] = []

        dump = self._dump
        if dump is None or not self.can_dump:
            return SetListSyncResult(found, empty, 0, cancel_event.is_set())

        total = MAX_COUNT
        attempted = 0
        gate_epoch = self._dump_gate.begin()
        try:
            for n in range(total):
                if cancel_event.is_set():
                    break
                attempted += 1
                data = self._dump_one_set_list(dump, n)
                if data is not None:
                    if data.is_empty:
                        empty.append(n)
                    else:
                        found[n] = data
                if progress:
                    progress(attempted, total, len(found))
        finally:
            self._dump_gate.end(gate_epoch)
            self.refresh_now()
        return SetListSyncResult(found, empty, attempted, cancel_event.is_set())

    def _dump_one_set_list(self, dump: SysExDumpCollector, number: int) -> Optional[SetListData]:
        req = dump.object_dump_request(0x0D, 0, number)
        msgs = dump.collect(req, 0x0D, expected_count=1, no_response_ms=10000)
        if not msgs:
            return None
        return SetListData.from_object_dump(msgs[0])

    # ── Raw send ─────────────────────────────────────────────────────────────

    def send_midi(self, hex_bytes: str) -> bool:
        bridge = self._bridge
        b = ksx.hex_to_bytes(hex_bytes)
        return bridge is not None and b is not None and bridge.send_bytes(b)

    def read_drum_track(self, obj: int, timeout_s: float = 2.0) -> Optional[bool]:
        state = self.read_surface_state(obj, timeout_s)
        return None if state is None else state[0]

    def read_surface_state(self, obj: int, timeout_s: float = 2.0):
        """Read surface state from a complete Kronos edit buffer."""
        if obj not in (0, 1) or self.is_nautilus:
            return None
        bridge = self._bridge
        if bridge is None or not bridge.is_connected:
            return None
        epoch = self._dump_gate.try_begin_background()
        if epoch is None:
            return None
        attempted = False
        result = _NO_REPLY
        try:
            def match(raw):
                if (len(raw) < 8 or raw[:2] != b"\xf0\x42"
                        or raw[2] & 0xF0 != 0x30
                        or raw[3:6] != bytes((0x68, 0x75, obj))
                        or raw[-1] != 0xF7):
                    return None
                body = ksx.decode_8to7(raw, 7, len(raw) - 8)
                if len(body) not in _BODY_SIZES_BY_FAMILY[False][obj]:
                    return None
                return (bool(body[1295] & 0x10), bool(body[1306] & 0x80),
                        body[1252] & 0x07, bool(body[1306] & 0x40),
                        body[1188] if body[1188] <= 127 else None)

            request = bytes((0xF0, 0x42, 0x30, 0x68, 0x74, obj, 0xF7))
            def send():
                nonlocal attempted
                attempted = True
                return bridge.send_bytes(request)

            result = _await_reply(bridge, send, match, timeout_s)
            return None if result is _NO_REPLY or bridge is not self._bridge else result
        finally:
            if attempted and result is _NO_REPLY:
                self._dump_gate.mark_background_uncertain(epoch)
                log.error("Drum Track snapshot did not complete; reconnect before SysEx writes.")
            self._dump_gate.end_background(epoch)

    def set_surface_master(self, obj: int, value: int, bridge, generation: int,
                           performance_epoch: int, is_current) -> str:
        """Send a transient edit-buffer parameter change without interleaving a dump."""
        if obj not in (0, 1) or not 0 <= value <= 127:
            return "invalid"
        epoch = self._dump_gate.try_begin_background()
        if epoch is None:
            return "unavailable" if self._dump_gate.background_uncertain else "busy"
        try:
            def valid():
                return (not self.is_nautilus and self._bridge is bridge and bridge.is_connected
                        and self._loop_gen == generation and self._performance_epoch == performance_epoch
                        and is_current())

            if not valid():
                return "invalid"
            message = bytes((0xF0, 0x42, 0x30, 0x68, 0x43, 7 if obj == 0 else 24,
                             0, 0, 12, 0, 0, 0, value, 0xF7))
            try:
                sent = bridge.send_bytes(message, guard=valid)
            except Exception:
                self._dump_gate.mark_background_uncertain(epoch)
                raise
            if sent is None:
                return "invalid"
            if not sent:
                self._dump_gate.mark_background_uncertain(epoch)
            return "sent" if sent else "failed"
        finally:
            self._dump_gate.end_background(epoch)

    # ── Librarian primitives (satisfy librarian_model.MoveExecutor) ──────────
    # All of these BLOCK on the bridge and must be called from a worker thread.
    # Writes/stores are serialized against their func-0x24 Reply so a rejection
    # (wrong bank type, protected, overflow) is caught before the next step.

    def dump_object(self, obj: int, bank: int, index: int,
                    no_response_ms: int = 10000) -> Optional[bytes]:
        """Fetch one full object (raw func-0x73 message) from a specific slot."""
        epoch = self._dump_gate.begin()
        try:
            dump = self._dump
            if dump is None or not self.can_dump:
                return None
            req = dump.object_dump_request(obj, bank, index)
            msgs = dump.collect(req, obj, expected_count=1, no_response_ms=no_response_ms,
                                expect_bank=bank, expect_index=index)
            return msgs[0] if msgs else None
        finally:
            self._dump_gate.end(epoch)

    def dump_object_parsed(self, obj: int, bank: int, index: int,
                           **kw) -> Optional[ObjectDump]:
        # A dump whose body is not a size this object type can have lost bytes on the way (a Kronos Drum Kit once
        # arrived as 8166 bytes instead of 38424, with its F7 intact): ask again, then give up rather than return it.
        sizes = _BODY_SIZES_BY_FAMILY[bool(self.is_nautilus)].get(obj)
        for _ in range(3):
            raw = self.dump_object(obj, bank, index, **kw)
            parsed = self._codec.parse_object_dump(raw) if raw else None
            if parsed is None or sizes is None or len(parsed.body) in sizes:
                return parsed
        return None

    @contextlib.contextmanager
    def hold_dump_gate(self):
        """Pauses the perf loop and the per-change name pull for a multi-step write sequence (e.g. a conversion
        push), so none of their requests or replies interleave with it; refreshes once afterwards."""
        epoch = self._dump_gate.begin()
        try:
            yield
        finally:
            self._dump_gate.end(epoch)
            self.refresh_now()

    def _send_expect_reply(self, data: bytes, timeout_s: float) -> Optional[int]:
        """Send raw bytes, wait for the next func-0x24 Reply, return its code
        (0 = OK — a real reply value the sentinel in _await_reply keeps distinct
        from "no reply"). None on timeout / no link.

        HW-VERIFY: replies are matched by function only (the next 0x24 of any operation). Holding the dump gate
        keeps THIS app's own requests from interleaving, but a Reply caused by another client or by the front
        panel during a write burst cannot be told apart. Check on the unit that a panel Store mid-push does not
        produce a false OK, and whether a Reply carries anything (an object address) to correlate on."""
        def match(m: bytes) -> Optional[int]:
            return self._codec.parse_reply(m)

        epoch = self._dump_gate.begin()
        try:
            if self._dump_gate.background_uncertain:
                log.error("SysEx write refused: reconnect after incomplete Drum Track snapshot.")
                return None
            bridge = self._bridge
            result = _await_reply(bridge, lambda: bridge is not None and bridge.send_bytes(data),
                                  match, timeout_s)
            return None if result is _NO_REPLY else result
        finally:
            self._dump_gate.end(epoch)

    def write_object(self, op, timeout_s: float = 6.0) -> int:
        """Send a re-addressed func-0x73 Object Dump (volatile). Returns the
        Reply code (0 OK); -1 on timeout."""
        msg = self._codec.object_dump_write(op.obj, op.bank, op.index, op.version, op.body)
        code = self._send_expect_reply(msg, timeout_s)
        return -1 if code is None else code

    def store_bank(self, obj: int, bank: int, timeout_s: float = 20.0) -> int:
        """Commit a bank to non-volatile storage (func 0x76). Returns Reply code
        (0 OK); -1 on timeout. Longer timeout — flash commit can be slow."""
        msg = self._codec.store_bank_request(obj, bank)
        code = self._send_expect_reply(msg, timeout_s)
        return -1 if code is None else code

    def change_program_bank_type(self, bank: int, is_exi: bool, timeout_s: float = 30.0) -> int:
        """Send a func-0x7C Change Program Bank Type (REFORMATS AND ERASES the given Program
        bank if its type actually changes; a no-op reply otherwise). Returns the Reply code
        (0 OK); -1 on timeout. Longer default timeout than store_bank's — a whole-bank
        reformat is a bigger flash operation than committing a bank's already-written
        contents. Backs changeset_sync.py's WriteBankTypeChange (see librarian_shell_window.py's
        _write_bank_type_change adapter)."""
        msg = lsx.change_program_bank_type_request(bank, is_exi)
        code = self._send_expect_reply(msg, timeout_s)
        return -1 if code is None else code

    def bank_digest(self, obj: int, bank: int, timeout_s: float = 5.0) -> Optional[bytes]:
        """Request (func 0x37) and return the 20-byte SHA-1 storage digest for a
        bank (func 0x38 reply), matched on obj+bank. None on timeout."""
        bridge = self._bridge

        def match(m: bytes) -> Optional[bytes]:
            bd = self._codec.parse_bank_digest(m)
            if bd is not None and bd.obj == obj and bd.bank == bank:
                return bd.sha1
            return None

        result = _await_reply(
            bridge, lambda: bridge is not None and bridge.send_bytes(self._codec.bank_digest_request(obj, bank)),
            match, timeout_s)
        return None if result is _NO_REPLY else result

    def program_bank_types(self, timeout_s: float = 5.0) -> Optional[Dict[int, bool]]:
        """Request (func 0x60) and return {Program bank: is_exi} for every Program bank from the
        0x61 reply, also caching it (see cached_bank_types). None on timeout."""
        bridge = self._bridge
        result = _await_reply(
            bridge, lambda: bridge is not None and bridge.send_bytes(self._codec.program_bank_types_request()),
            self._codec.parse_program_bank_types, timeout_s)
        if result is _NO_REPLY:
            return None
        self._bank_types = result
        return dict(result)

    def cached_bank_types(self) -> Dict[int, bool]:
        """Last {Program bank: is_exi} heard from the instrument; empty if never."""
        return dict(self._bank_types)

    def backup_objects(self, ops, path: str) -> None:
        """Serialize the given object pre-images to a .syx file as func-0x73
        Object Dumps. Restore = replay this file's messages, then Store the
        affected banks. Written to a sibling temp file, flushed and fsynced, then moved into place, so a failure
        part-way (disk full, dropped SMB share) never leaves a truncated file under the real name."""
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "wb") as f:
                for op in ops:
                    f.write(self._codec.object_dump_write(op.obj, op.bank, op.index,
                                                           op.version, op.body))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def backup_bank_to_syx(self, obj: int, bank: int, path: str,
                           slot_count: int = 128,
                           progress: Optional[Callable[[int, int, int], None]] = None,
                           cancel_event: Optional[threading.Event] = None) -> int:
        """Full per-slot func-0x72 sweep of one bank into a .syx (for the paranoid
        pre-spike snapshot / an explicit 'Backup bank' action). Note: func 0x77's
        whole-bank enum is preset-only, so USER banks REQUIRE this per-slot path.
        Blocking — worker thread only. Returns number of objects saved."""
        dump = self._dump
        if dump is None or not self.can_dump:
            return 0
        saved = 0
        # Same as backup_objects: a sibling temp file, flushed and fsynced, then moved into
        # place, so a failure part-way never leaves a truncated backup under the real name.
        # A cancelled sweep still keeps what it dumped (as before), just written atomically.
        tmp = f"{path}.tmp"
        gate_epoch = self._dump_gate.begin()
        try:
            with open(tmp, "wb") as f:
                for i in range(slot_count):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    raw = self.dump_object(obj, bank, i, no_response_ms=4000)
                    if raw:
                        f.write(raw)
                        saved += 1
                    if progress:
                        progress(i + 1, slot_count, saved)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        finally:
            self._dump_gate.end(gate_epoch)
        return saved

    def send_raw(self, data: bytes) -> None:
        """Fire-and-forget raw bytes (e.g. live 0x43 edit-buffer preview)."""
        bridge = self._bridge
        if bridge is not None:
            bridge.send_bytes(data)

    def current_performance_loc(self):
        """Best-effort current performance as a librarian_model.ObjLoc, for the
        live dual-write path. None if unknown."""
        bid = self._last_bank_id
        if bid is None:
            return None
        from Data.librarian_model import ObjLoc
        from Data.librarian_sysex import OBJ_COMBI, OBJ_PROGRAM
        obj_type = OBJ_PROGRAM if bid.type == 1 else OBJ_COMBI
        return ObjLoc(obj_type, bid.obj_bank, bid.number)
