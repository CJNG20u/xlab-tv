"""Top-right channel-number entry box: digits accumulate, tune 1.5 s after the last one."""

from __future__ import annotations

from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from .common import label  # noqa: E402

DIGIT_TIMEOUT_MS = 1500
MAX_DIGITS = 4

CSS = """
.number-osd { background-color: rgba(11, 14, 20, 0.92); border: 3px solid #1E90FF;
              border-radius: 18px; padding: 12px 30px 14px 30px; margin: 40px 48px; }
.number-osd .digits { font-size: 72px; font-weight: 800; font-feature-settings: "tnum"; }
.number-osd .preview { font-size: 20px; color: alpha(#E8ECF4, 0.7); }
.number-osd .preview.missing { color: #FF6B6B; }
"""


class NumberOSD(Gtk.Revealer):
    """``resolve(n) -> channel name | None`` previews the target; ``on_commit(n)`` tunes.

    Never focusable: digits arrive through the remote handler, not GTK focus.
    """

    def __init__(self, *, resolve: Callable[[int], str | None], on_commit: Callable[[int], None]):
        super().__init__(transition_type=Gtk.RevealerTransitionType.CROSSFADE, transition_duration=120,
                         halign=Gtk.Align.END, valign=Gtk.Align.START, reveal_child=False)
        self._resolve, self._on_commit = resolve, on_commit
        self._digits = ""
        self._timer = 0
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.add_css_class("number-osd")
        self.digits = label("", "digits", xalign=1.0, ellipsize=False)
        self.preview = label("", "preview", xalign=1.0, max_width_chars=24)
        box.append(self.digits)
        box.append(self.preview)
        self.set_child(box)
        self.set_can_focus(False)
        self.set_can_target(False)

    def is_active(self) -> bool:
        return bool(self._digits)

    def push(self, d: int):
        if len(self._digits) >= MAX_DIGITS:
            self._digits = ""
        self._digits += str(d)
        n = int(self._digits)
        self.digits.set_label(self._digits)
        name = self._resolve(n)
        self.preview.set_label(name or "No such channel")
        (self.preview.remove_css_class if name else self.preview.add_css_class)("missing")
        self.set_reveal_child(True)
        self._restart()

    def _restart(self):
        if self._timer:
            GLib.source_remove(self._timer)
        self._timer = GLib.timeout_add(DIGIT_TIMEOUT_MS, self._fire)

    def _fire(self):
        self._timer = 0
        self.commit()
        return GLib.SOURCE_REMOVE

    def commit(self):
        n = int(self._digits or 0)
        self.cancel()
        if n:
            self._on_commit(n)

    def cancel(self):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        self._digits = ""
        self.set_reveal_child(False)
