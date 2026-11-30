"""
Application settings — mirrors AppSettings.cs.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from Models.models import Keybind


# Which slot to source each object kind's "blank/initialized" body template from, for
# blank_template_store.py's erase-to-blank mechanism (mirrors BlankTemplateStore.cs's
# `BlankTemplates.SourceFor`). The C# source hardcodes this as a source-code comment —
# "The user's current-blank slots (2026-07): U-EE000 EXi program, U-GG000 HD-1 program,
# U-A000 combi, Set List 127" — which which-slots-are-blank is inherently per-installation/
# per-factory-state (not a fixed protocol constant), so the Python port makes it a
# configurable AppSettings value instead of a baked-in literal. This default merely
# reproduces that same 2026-07 hint as a starting point; change it via settings.json if a
# given Kronos's actual current-blank slots differ.
DEFAULT_BLANK_TEMPLATE_SOURCE_SLOTS: Dict[str, List[int]] = {
    "program_exi": [0x4B, 0],   # U-EE:000
    "program_hd1": [0x4D, 0],   # U-GG:000
    "combi":       [0x40, 0],   # U-A:000
    "setlist":     [0, 127],    # Set List 127
}


@dataclass
class MacroDef:
    description: str = ""
    trigger_key: int = 0
    trigger_mods: int = 0
    step_delay_ms: int = 50   # matches C#'s MacroDefinition.StepDelayMs default
    steps: List[str] = field(default_factory=list)

    @property
    def step_count(self) -> int:
        return len(self.steps)

    @property
    def trigger_display(self) -> str:
        if self.trigger_key == 0:
            return "(none)"
        kb = Keybind(self.trigger_key, self.trigger_mods)
        return kb.to_display_string()

    @property
    def delay_display(self) -> str:
        return f"{self.step_delay_ms} ms"


@dataclass
class RawKeyMap:
    label: str = ""
    host_key: int = 0
    host_mods: int = 0
    raw_code: int = 0
    send_shift: bool = False

    @property
    def host_key_display(self) -> str:
        if self.host_key == 0:
            return "(none)"
        kb = Keybind(self.host_key, self.host_mods)
        return kb.to_display_string()

    @property
    def raw_display(self) -> str:
        s = f"KEY {self.raw_code}"
        if self.send_shift:
            s += " (+Shift)"
        return s


@dataclass
class AppSettings:
    # Connection
    kronos_host: str = ""
    stream_port: int = 7373
    ctrl_port:   int = 7374

    # Streaming
    pull_mode: bool = False
    max_fps:   int  = 15

    # General
    prompt_before_quitting: bool = True
    hide_data_input:        bool = False
    hide_value_input:       bool = False
    reverse_scrolling:      bool = False
    screenshot_dir:         str  = ""

    # FTP authentication (required by the stream daemon)
    ftp_username: str = ""
    ftp_password: str = ""
    ftp_port:     int = 21

    # MIDI bridge (port 9875) — SysEx tool, Set List viewer, name caching
    midi_monitor_enabled: bool = True
    surface_sync_automatically: bool = True

    # Merge Window -> Local Library duplication policy (mirrors AppSettings.cs's
    # MergePreserveDuplicatePrograms/Combis). When True, placing a staged object whose
    # content already exists somewhere in Local Library still writes a FRESH copy
    # ("preserve duplication"); when False, the existing copy is reused instead of writing
    # a duplicate (FindExistingLocalCopy). Defaults mirror the long-standing behavior:
    # Programs dedup, Combis copy as-is.
    merge_preserve_duplicate_programs: bool = False
    merge_preserve_duplicate_combis:   bool = True

    # Merge Window staging cache persistence (mirrors AppSettings.cs's MergeBehavior;
    # values are MergeCacheBehavior's enum values "temporary_memory" / "local_storage").
    # TemporaryMemory = cleared on restart, never touches disk; LocalStorage = survives a
    # crash/reboot via a full-rewrite snapshot file.
    merge_behavior: str = "local_storage"

    # VGA output
    vga_mirror_enabled:  bool = False
    screensaver_timeout: int  = 300

    # UI layout
    layout_preset: str = "Full"  # "Full" | "Focused"
    focused_data_expanded:  bool = False
    focused_value_expanded: bool = False

    # View
    zoom_default_level: float = 2.5
    zoom_window_size:   float = 1.0
    scaling_quality:    str   = "HighQuality"   # "Sharp" | "Smooth" | "HighQuality"

    # Window size/position — mirrors C#'s AppSettings.DefaultWindowSize
    # (DefaultWindowSizeMode: "LastUsed" | "Small" | "Medium" | "Large" | "Maximized")
    # applied at launch instead of the saved geometry below. window_left/top/width/
    # height/maximized are only meaningful (and only restored) when the mode is
    # "LastUsed" — mirrors MainWindow.Input.cs's OnLoaded restore block.
    default_window_size: str   = "LastUsed"
    window_left:         int   = -1
    window_top:          int   = -1
    window_width:        int   = -1
    window_height:       int   = -1
    window_maximized:    bool  = False

    # Image adjustments (applied to the streamed frame) — mirrors AppSettings.cs
    image_brightness: int   = 0     # -100..100  (0 = none)
    image_contrast:   int   = 0     # -100..100  (0 = none)
    image_gamma:      float = 1.0   # 0.4..2.5   (1.0 = none)
    image_saturation: int   = 0     # -100..100  (0 = none)
    image_sharpen:    int   = 0     # 0..100     (0 = off)

    # Debug
    debug_logging: bool = False

    # Key bindings: action name → serialized Keybind string
    keybinds: Dict[str, str] = field(default_factory=dict)

    # Macros
    macros: List[MacroDef] = field(default_factory=list)

    # Always on top
    always_on_top: bool = False

    # Login last used successfully for each recent host: host -> {"username", "password"}.
    # Kept in step with recent_hosts (pruned and cleared with it); plain text like ftp_password.
    host_credentials: Dict[str, Dict[str, str]] = field(default_factory=dict)

    # Geometry for every window other than the main one, keyed by class name:
    # {"left", "top", "width", "height", "maximized"} (C# WindowPlacements).
    window_placements: Dict[str, Dict[str, float]] = field(default_factory=dict)

    # Librarian (Settings > Librarian)
    # Full Pull of every bank as soon as the Librarian opens — pull only, never writes.
    librarian_full_sync_on_launch: bool = False
    # Treat the Local Library as the source of truth: skip the conflict pre-scan on push.
    # Does NOT bypass the staleness gate or the missing-reference / bank-type REFUSE gates.
    librarian_force_destructive_write: bool = False
    # Merge Window / Auto-Fill / Fill Sequentially keep the source PCG's bank + slot order instead of
    # sorting by name.
    librarian_preserve_placement_order: bool = True
    # Which direction the Sync button's plain click runs: "TwoWay" | "PullOnly" | "PushOnly"
    librarian_sync_mode: str = "TwoWay"
    # First bank-B slot Convert to Nautilus offers for transcribed arp patterns: one past the last one it wrote, so a
    # second conversion does not default onto the first batch's patterns. 128 = bank B is full.
    # Offline this only avoids this app's own earlier patterns, not patterns made on the instrument. A Nautilus
    # shows an empty bank-B slot as the 556-byte "InitArpPattern" body (identical in every empty slot, 2026-10-22),
    # so occupancy is readable online.
    convert_arp_next_slot: int = 43
    # A converted Combi / Set List / Song reference whose source slot is not known (Combi-only PCG, Song, unpulled
    # Program): "assume" re-points it to the other instrument's factory equivalent and says so; "keep" keeps the slot.
    convert_unknown_program_identity: str = "assume"

    # MIDI / SysEx (Settings > MIDI/SysEx)
    proactive_sysex_polling: bool = False
    sysex_poll_interval_sec: int  = 60
    sysex_reply_poll_ms:     int  = 5     # Settings > Connection: how often a dump reply is checked for (1-250 ms)
    sysex_poll_on_changes:   bool = True
    midi_output_channel:     int  = 1
    value_slider_cc:         int  = 18
    pull_names_on_change:    bool = False

    # Audio device ids ("" / None = system default)
    vu_device_id: Optional[str] = None
    sample_editor_output_device_id: str = ""

    # File Manager starting folders: local pane ("" = Desktop), instrument pane ("" = "/")
    file_manager_default_local_folder: str = ""
    file_manager_default_remote_folder: str = ""
    last_file_dir: str = ""   # where the last file/folder dialog picked something (Views/file_dialogs.py)

    # Sample Editor
    sample_undo_byte_cap_mb: int = 256
    sample_workspace_root:   str = ""
    sample_recent_files: List[str] = field(default_factory=list)
    sample_zone_create_position: str = "Right"          # "Right" | "Left"
    sample_zone_create_range:    int = 12               # 1..127
    sample_zone_original_key_position: str = "Bottom"   # "Bottom" | "Center" | "Top"

    # Recent connections (most-recent-first, capped at 10)
    recent_hosts: List[str] = field(default_factory=list)

    # Named connections managed in Settings > Connection. Each entry is a dict with keys
    # name, host, username, password, ftp_port (password in plain text, like ftp_password).
    saved_connections: List[Dict[str, object]] = field(default_factory=list)

    # Raw key mappings (host Qt key → linux keycode)
    raw_key_maps: List[RawKeyMap] = field(default_factory=list)

    # Blank-template source slots (per object kind) — see
    # DEFAULT_BLANK_TEMPLATE_SOURCE_SLOTS above. Configurable, not hardcoded, because
    # which slots are currently blank is per-installation/per-factory-state.
    blank_template_source_slots: Dict[str, List[int]] = field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_BLANK_TEMPLATE_SOURCE_SLOTS.items()})

    def get_blank_template_source(self, key: str) -> Tuple[int, int]:
        """(bank, number) to source key's blank template from — falls back to the
        documented default if the key is missing/malformed in settings.json."""
        pair = self.blank_template_source_slots.get(key) or DEFAULT_BLANK_TEMPLATE_SOURCE_SLOTS.get(key)
        if not pair or len(pair) != 2:
            return (0, 0)
        return (int(pair[0]), int(pair[1]))

    def get_keybind(self, action: str) -> Keybind:
        if action in self.keybinds:
            return Keybind.parse(self.keybinds[action])
        for a, _label, dk in get_rebindable():
            if a == action:
                return Keybind(dk)
        return Keybind.NONE

    def set_keybind(self, action: str, kb: Keybind):
        self.keybinds[action] = kb.serialize()

    def get_key_name(self, action: str) -> str:
        return self.get_keybind(action).to_display_string()

    def get_raw_map(self, qt_key: int, mods: int) -> "RawKeyMap | None":
        for rm in self.raw_key_maps:
            if rm.host_key == qt_key and rm.host_mods == mods:
                return rm
        return None

    def get_macro_for_trigger(self, qt_key: int, mods: int) -> "MacroDef | None":
        for m in self.macros:
            if m.trigger_key == qt_key and m.trigger_mods == mods and m.steps:
                return m
        return None


# (action_id, display_label, default_qt_key_int)
# Default Qt key values are filled lazily (Qt not yet imported at module load)
def _qt_key(name: str) -> int:
    from PySide6.QtCore import Qt
    return int(getattr(Qt, f"Key_{name}", 0))


REBINDABLE_DEFS: list[tuple[str, str, str]] = [
    ("Quit",          "Quit",                   "Q"),
    ("Fullscreen",    "Toggle Fullscreen",       "F"),
    ("Zoom Window",   "Toggle Zoom Window",      "Z"),
    ("Zoom In",       "Zoom In",                 "Equal"),
    ("Zoom Out",      "Zoom Out",                "Minus"),
    ("Mirror",        "Toggle VGA Mirror",       "M"),
    ("Help",          "Toggle Help",             "F1"),
    ("Calibrate",     "Toggle Calibration Mode", "C"),
    ("HideDataInput",  "Hide/Show Data Input",    ""),
    ("HideValueInput", "Hide/Show Value Input",   ""),
    ("Sample Editor",  "Sample Editor",           ""),
    ("Librarian",      "Librarian",               ""),
    ("Mode Setlist",  "Mode: Setlist",           "F2"),
    ("Mode Combi",    "Mode: Combi",             "F3"),
    ("Mode Program",  "Mode: Program",           "F4"),
    ("Mode Sequence", "Mode: Sequence",          "F5"),
    ("Mode Sampling", "Mode: Sampling",          "F6"),
    ("Mode Global",   "Mode: Global",            "F7"),
    ("Mode Disk",     "Mode: Disk",              "F8"),
    ("Bank I-A",  "Bank: I-A",   ""), ("Bank I-B",  "Bank: I-B",   ""),
    ("Bank I-C",  "Bank: I-C",   ""), ("Bank I-D",  "Bank: I-D",   ""),
    ("Bank I-E",  "Bank: I-E",   ""), ("Bank I-F",  "Bank: I-F",   ""),
    ("Bank I-G",  "Bank: I-G",   ""), ("Bank U-A",  "Bank: U-A",   ""),
    ("Bank U-B",  "Bank: U-B",   ""), ("Bank U-C",  "Bank: U-C",   ""),
    ("Bank U-D",  "Bank: U-D",   ""), ("Bank U-E",  "Bank: U-E",   ""),
    ("Bank U-F",  "Bank: U-F",   ""), ("Bank U-G",  "Bank: U-G",   ""),
    ("Bank U-AA", "Bank: U-AA",  ""), ("Bank U-BB", "Bank: U-BB",  ""),
    ("Bank U-CC", "Bank: U-CC",  ""), ("Bank U-DD", "Bank: U-DD",  ""),
    ("Bank U-EE", "Bank: U-EE",  ""), ("Bank U-FF", "Bank: U-FF",  ""),
    ("Bank U-GG", "Bank: U-GG",  ""),
    # Sequencer transport (unassigned by default) — mirrors the footer transport row;
    # "Seq Save" fires the same shared REC/WRITE press as "Seq Record" does.
    ("Seq Locate",  "Seq: Locate",       ""),
    ("Seq Rewind",  "Seq: Rewind",       ""),
    ("Seq Forward", "Seq: Fast-Forward", ""),
    ("Seq Pause",   "Seq: Pause",        ""),
    ("Seq Record",  "Seq: Record",       ""),
    ("Seq Start",   "Seq: Start/Stop",   ""),
    ("Seq Save",    "Write / Save",      ""),
    # Tap tempo (unassigned by default) — the bound key taps once per press; hold is
    # ignored (auto-repeat is filtered) so a held key can't spam phantom taps.
    ("Tap Tempo",   "Tap Tempo",         ""),
]

_REBINDABLE_CACHE: list[tuple[str, str, int]] | None = None


def get_rebindable() -> list[tuple[str, str, int]]:
    global _REBINDABLE_CACHE
    if _REBINDABLE_CACHE is None:
        from PySide6.QtCore import Qt
        result = []
        fk = {f"F{n}": int(Qt.Key_F1) + n - 1 for n in range(1, 13)}
        letters = {c: int(getattr(Qt, f"Key_{c}")) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
        named = {**fk, **letters, "": 0,
                 "Equal": int(Qt.Key_Equal), "Minus": int(Qt.Key_Minus)}
        for action, label, key_name in REBINDABLE_DEFS:
            dk = named.get(key_name, 0)
            result.append((action, label, dk))
        _REBINDABLE_CACHE = result
    return _REBINDABLE_CACHE
