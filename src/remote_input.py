"""Unified TV-remote input: keyboard, USB/BT IR/RF air-mouse remotes and HDMI-CEC.

All sources are normalised into :class:`Action` values and delivered to one
handler ``handler(action, digit) -> bool``. Returning ``False`` lets the key
continue to GTK, so arrow keys keep GTK's native focus navigation unless the
app explicitly claims them (e.g. channel zapping while the video is fullscreen).

OK/Select is special: the press is always swallowed so we can time it. Release
before ``LONG_PRESS_MS`` → ``OK_SHORT``; still held at ``LONG_PRESS_MS`` →
``OK_LONG`` (fired while held, like TiviMate's context menu), and the eventual
release is ignored.
"""

from __future__ import annotations

import enum
import logging
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

log = logging.getLogger(__name__)

LONG_PRESS_MS = 550


class Action(enum.Enum):
    DPAD_UP = "DPAD_UP"
    DPAD_DOWN = "DPAD_DOWN"
    DPAD_LEFT = "DPAD_LEFT"
    DPAD_RIGHT = "DPAD_RIGHT"
    OK_SHORT = "OK_SHORT"
    OK_LONG = "OK_LONG"
    BACK = "BACK"
    CH_UP = "CH_UP"
    CH_DOWN = "CH_DOWN"
    INFO = "INFO"
    GUIDE = "GUIDE"
    PLAY_PAUSE = "PLAY_PAUSE"
    VOLUME_UP = "VOLUME_UP"
    VOLUME_DOWN = "VOLUME_DOWN"
    MUTE = "MUTE"
    AUDIO_TRACK = "AUDIO_TRACK"
    SUBTITLES = "SUBTITLES"
    DIGIT = "DIGIT"
    RECALL = "RECALL"      # last-channel recall (was D-pad Right)


def _keyvals(*names: str) -> list[int]:
    """Resolve key names, silently skipping ones this GDK build doesn't define."""
    out = []
    for n in names:
        kv = Gdk.keyval_from_name(n)
        if kv and kv != Gdk.KEY_VoidSymbol:
            out.append(kv)
    return out


OK_KEYS = set(_keyvals("Return", "KP_Enter", "Select", "ISO_Enter", "XF86Select"))

KEYMAP: dict[int, Action] = {}
for _action, _names in {
    Action.DPAD_UP: ("Up", "KP_Up"),
    Action.DPAD_DOWN: ("Down", "KP_Down"),
    Action.DPAD_LEFT: ("Left", "KP_Left"),
    Action.DPAD_RIGHT: ("Right", "KP_Right"),
    Action.BACK: ("Escape", "BackSpace", "XF86Back"),
    Action.CH_UP: ("Page_Up", "KP_Page_Up", "XF86ChannelUp"),
    Action.CH_DOWN: ("Page_Down", "KP_Page_Down", "XF86ChannelDown"),
    Action.INFO: ("i", "I", "XF86Info", "Menu"),
    Action.GUIDE: ("g", "G", "XF86Guide", "XF86EPG"),
    Action.PLAY_PAUSE: ("space", "XF86AudioPlay", "XF86AudioPause"),
    Action.VOLUME_UP: ("XF86AudioRaiseVolume", "plus", "KP_Add", "equal"),
    Action.VOLUME_DOWN: ("XF86AudioLowerVolume", "minus", "KP_Subtract"),
    Action.MUTE: ("XF86AudioMute", "m", "M"),
    Action.AUDIO_TRACK: ("a", "A", "XF86AudioNext"),
    Action.SUBTITLES: ("s", "S", "XF86Subtitle"),
    Action.RECALL: ("r", "R", "XF86AudioPrev", "XF86History"),
}.items():
    for _kv in _keyvals(*_names):
        KEYMAP[_kv] = _action

DIGIT_KEYS: dict[int, int] = {}
for _d in range(10):
    for _kv in _keyvals(str(_d), f"KP_{_d}"):
        DIGIT_KEYS[_kv] = _d

# BACK keys that leave a text field too (closing its pop-up): Escape and remote "Back".
BACK_ALWAYS = set(_keyvals("Escape", "XF86Back"))

# Keys that mean something to a focused text entry: leave those alone there.
TEXT_SAFE_ACTIONS = {Action.DPAD_UP, Action.DPAD_DOWN, Action.CH_UP, Action.CH_DOWN,
                     Action.VOLUME_UP, Action.VOLUME_DOWN, Action.MUTE}

Handler = Callable[[Action, int | None], bool]


class RemoteInput:
    """Attach to a window; call :meth:`close` on shutdown to stop CEC."""

    def __init__(self, window: Gtk.Window, handler: Handler, enable_cec: bool = True):
        self.window = window
        self.handler = handler
        self._ok_timer: int | None = None
        self._ok_held = False
        self._ok_long_fired = False
        self._ok_source = ""
        self._ok_last_t = 0
        self._after_release: list[Callable[[], None]] = []

        ctl = Gtk.EventControllerKey()
        ctl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        ctl.connect("key-pressed", self._on_key_pressed)
        ctl.connect("key-released", self._on_key_released)
        window.add_controller(ctl)
        # If focus leaves mid-press the release never arrives: don't leave OK stuck.
        window.connect("notify::is-active", lambda w, _p: w.is_active() or self._reset_ok())

        self.cec = CecListener(self) if enable_cec else None
        if self.cec:
            self.cec.start()

    # -- dispatch ------------------------------------------------------------ #

    def _dispatch(self, action: Action, digit: int | None = None, source: str = "kbd") -> bool:
        log.info("remote %-5s %s%s", source, action.value, f" {digit}" if digit is not None else "")
        try:
            return bool(self.handler(action, digit))
        except Exception:  # never let a UI bug kill input handling
            log.exception("action handler failed for %s", action)
            return True

    def _back_closes(self, keyval) -> bool:
        """BACK pressed while typing: Escape / remote Back always closes the pop-up;
        Backspace only once the field is empty (otherwise it deletes a character)."""
        if keyval in BACK_ALWAYS:
            return True
        w = self.window.get_focus()
        return isinstance(w, Gtk.Text) and not w.get_text()

    def _focus_is_text(self) -> bool:
        w = self.window.get_focus()
        while w is not None:
            if isinstance(w, (Gtk.Text, Gtk.TextView)):
                return True
            w = w.get_parent()
        return False

    # -- keyboard / HID remotes --------------------------------------------- #

    def _on_key_pressed(self, _ctl, keyval, _keycode, state):
        # Leave real shortcuts (Ctrl+P, Ctrl+Q, Alt+…) to the application.
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK):
            return False
        in_text = self._focus_is_text()
        log.debug("key-press %s state=%s", Gdk.keyval_name(keyval), int(state))

        if keyval in OK_KEYS:
            if in_text:
                return False  # let Enter activate the entry
            self.ok_pressed("kbd", _ctl.get_current_event_time())
            return True

        if keyval in DIGIT_KEYS:
            if in_text:
                return False
            return self._dispatch(Action.DIGIT, DIGIT_KEYS[keyval])

        action = KEYMAP.get(keyval)
        if action is None:
            return False
        if action is Action.BACK and in_text and self._back_closes(keyval):
            return self._dispatch(action)
        if in_text and action not in TEXT_SAFE_ACTIONS:
            # Typing 'i', 's', space, backspace… into a search/URL field.
            # Escape still falls through to GTK, which closes the dialog.
            return False
        return self._dispatch(action)

    def _on_key_released(self, _ctl, keyval, _keycode, _state):
        log.debug("key-release %s", Gdk.keyval_name(keyval))
        if keyval in OK_KEYS:
            self.ok_released("kbd")

    # -- OK long-press state machine (shared by keyboard and CEC) ----------- #

    STALE_REPEAT_MS = 250  # auto-repeat arrives every ~30ms; a bigger gap means we missed a release

    def ok_pressed(self, source: str, t: int | None = None) -> None:
        if self._ok_held:
            if t and self._ok_last_t and t - self._ok_last_t > self.STALE_REPEAT_MS:
                log.debug("OK release was lost; treating as a new press")
                self._reset_ok()
            else:
                if t:
                    self._ok_last_t = t
                return  # key auto-repeat while held
        self._ok_last_t = t or 0
        self._ok_held = True
        self._ok_long_fired = False
        self._ok_source = source
        self._ok_timer = GLib.timeout_add(LONG_PRESS_MS, self._on_ok_long)

    def _on_ok_long(self):
        self._ok_timer = None
        if self._ok_held:
            self._ok_long_fired = True
            self._dispatch(Action.OK_LONG, source=self._ok_source)
        return GLib.SOURCE_REMOVE

    def ok_released(self, source: str) -> None:
        if not self._ok_held:
            return
        self._ok_held = False
        if self._ok_timer is not None:
            GLib.source_remove(self._ok_timer)
            self._ok_timer = None
        if not self._ok_long_fired:
            self._dispatch(Action.OK_SHORT, source=source)
        # Run deferred UI (e.g. the long-press menu) once this release is fully handled,
        # so the release can't land on — and activate — a freshly opened dialog.
        for cb in self._after_release:
            GLib.idle_add(lambda cb=cb: cb() and False)
        self._after_release.clear()

    def after_ok_release(self, cb: Callable[[], None]) -> None:
        """Run ``cb`` when OK is let go (immediately if it already is)."""
        if self._ok_held:
            self._after_release.append(cb)
        else:
            GLib.idle_add(lambda: cb() and False)

    def _reset_ok(self) -> None:
        if self._ok_timer is not None:
            GLib.source_remove(self._ok_timer)
            self._ok_timer = None
        self._ok_held = False
        self._after_release.clear()

    def close(self) -> None:
        if self.cec:
            self.cec.stop()


# --------------------------------------------------------------------------- #
# HDMI-CEC via cec-client
# --------------------------------------------------------------------------- #

# libcec's names for user-control codes, as printed in "key pressed: <name> (<hex>)".
CEC_KEYMAP: dict[str, Action] = {
    "up": Action.DPAD_UP, "down": Action.DPAD_DOWN,
    "left": Action.DPAD_LEFT, "right": Action.DPAD_RIGHT,
    "exit": Action.BACK, "back": Action.BACK, "clear": Action.BACK, "root menu": Action.BACK,
    "channel up": Action.CH_UP, "channel down": Action.CH_DOWN,
    "display information": Action.INFO, "contents menu": Action.INFO, "setup menu": Action.INFO,
    "electronic program guide": Action.GUIDE, "epg": Action.GUIDE,
    "play": Action.PLAY_PAUSE, "pause": Action.PLAY_PAUSE,
    "pause-play function": Action.PLAY_PAUSE, "play function": Action.PLAY_PAUSE,
    "volume up": Action.VOLUME_UP, "volume down": Action.VOLUME_DOWN, "mute": Action.MUTE,
    "select sound presentation": Action.AUDIO_TRACK, "f2 (red)": Action.AUDIO_TRACK,
    "f3 (green)": Action.SUBTITLES,
    "previous channel": Action.RECALL, "f4 (yellow)": Action.RECALL,
}
CEC_OK = {"select", "enter"}
_CEC_KEY_RE = re.compile(r"key (pressed|released): (.+?) \(([0-9a-f]+)\)", re.I)


class CecListener:
    """Runs ``cec-client`` in monitor mode and feeds key events to :class:`RemoteInput`.

    Silently does nothing when there is no ``/dev/cec*`` device or no ``cec-client``.
    """

    def __init__(self, remote: RemoteInput, device: str = "/dev/cec0"):
        self.remote = remote
        self.device = device
        self.proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False

    def available(self) -> bool:
        if not os.path.exists(self.device):
            log.info("CEC: %s not present — HDMI-CEC remote disabled", self.device)
            return False
        if not shutil.which("cec-client"):
            log.info("CEC: cec-client not installed (pacman -S libcec) — HDMI-CEC remote disabled")
            return False
        return True

    def start(self) -> None:
        if not self.available():
            return
        cmd = ["cec-client", "-d", "16", "-t", "p", "-o", "xStreamLab", self.device]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, text=True, bufsize=1)
        except OSError as e:
            log.warning("CEC: could not start cec-client: %s", e)
            return
        self._thread = threading.Thread(target=self._reader, name="cec-client", daemon=True)
        self._thread.start()
        log.info("CEC: listening on %s", self.device)

    def _reader(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            m = _CEC_KEY_RE.search(line)
            if m:
                GLib.idle_add(self._handle, m.group(1).lower(), m.group(2).strip().lower())
        if not self._stopping:
            log.warning("CEC: cec-client exited (code %s)", self.proc.poll())

    def _handle(self, kind: str, name: str):
        r = self.remote
        if name in CEC_OK:
            (r.ok_pressed if kind == "pressed" else r.ok_released)("cec")
        elif kind == "pressed":
            if name.isdigit() or name.startswith("number "):
                r._dispatch(Action.DIGIT, int(name.split()[-1]), source="cec")
            elif name in CEC_KEYMAP:
                action = CEC_KEYMAP[name]
                if not r._dispatch(action, source="cec") and action.name.startswith("DPAD_"):
                    # Nothing claimed the arrow: emulate GTK's own focus move.
                    direction = {
                        Action.DPAD_UP: Gtk.DirectionType.UP, Action.DPAD_DOWN: Gtk.DirectionType.DOWN,
                        Action.DPAD_LEFT: Gtk.DirectionType.LEFT, Action.DPAD_RIGHT: Gtk.DirectionType.RIGHT,
                    }[action]
                    r.window.child_focus(direction)
            else:
                log.debug("CEC: unmapped key %r", name)
        return GLib.SOURCE_REMOVE

    def stop(self) -> None:
        self._stopping = True
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write("q\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired, ValueError):
                self.proc.kill()
