"""Pieces shared by the full-screen views (TV Guide, Movies/Series): nav bar, popup, helpers."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from ..overlays.common import contains, label, set_layer_focusable  # noqa: E402
from ..remote_input import Action  # noqa: E402

# Live picture-in-picture slot, top right: (width, height, margin_top, margin_end).
PIP_RECT = (480, 270, 24, 32)

NAV_ITEMS = (
    ("live", "Live TV", "video-display-symbolic"),
    ("guide", "TV Guide", "x-office-calendar-symbolic"),
    ("movies", "Movies", "video-x-generic-symbolic"),
    ("series", "Series", "view-grid-symbolic"),
    ("mylist", "My List", "starred-symbolic"),
    ("recordings", "Recordings", "media-record-symbolic"),
    ("profiles", "Profiles", "avatar-default-symbolic"),
    ("settings", "Settings", "emblem-system-symbolic"),
)

CSS = """
.view-root { background-color: #0B0E14; }
.view-hints { font-size: 14px; color: alpha(#E8ECF4, 0.45); padding: 8px 32px 12px 32px; }
.view-clock { font-size: 26px; font-weight: 700; font-feature-settings: "tnum"; }
.view-title { font-size: 30px; font-weight: 800; }
.view-empty { font-size: 20px; color: alpha(#E8ECF4, 0.5); }

.pip-slot { box-shadow: 0 0 0 2px alpha(#E8ECF4, 0.18), 0 8px 32px rgba(0,0,0,0.5); border-radius: 4px; }
.pip-slot .pip-idle { font-size: 16px; color: alpha(#E8ECF4, 0.45); }

.nav-bar button { padding: 8px 16px; }
.nav-bar button label { font-size: 18px; }
.nav-bar.vertical { padding: 8px 10px 8px 18px; border-right: 1px solid alpha(#E8ECF4, 0.07); }
.nav-bar.vertical button { min-width: 170px; }
.nav-bar button.current label, .nav-bar button.current image { color: #1E90FF; }

.action-popup { background-color: rgba(16, 20, 28, 0.98); border-radius: 18px; padding: 24px 26px;
                border: 1px solid alpha(#E8ECF4, 0.12); box-shadow: 0 12px 48px rgba(0,0,0,0.7); }
.action-popup .popup-title { font-size: 26px; font-weight: 800; }
.action-popup .popup-sub { font-size: 16px; color: alpha(#E8ECF4, 0.6); }
.action-popup .popup-body { font-size: 18px; color: alpha(#E8ECF4, 0.82); }
.action-popup button { padding: 10px 18px; }
.action-popup button label { font-size: 19px; }
"""


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #

def fmt_clock(seconds: float | None) -> str:
    """``754`` -> ``12:34``; ``6300`` -> ``1:45:00``."""
    s = max(0, int(seconds or 0))
    h, m, sec = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def fmt_day(ts: int, now: int | None = None) -> str:
    """``Today`` / ``Yesterday`` / ``Tomorrow`` / ``Sat 30 Nov``."""
    now = int(time.time()) if now is None else now
    days = (date.fromtimestamp(ts) - date.fromtimestamp(now)).days
    return {0: "Today", -1: "Yesterday", 1: "Tomorrow"}.get(days) or time.strftime("%a %d %b", time.localtime(ts))


def clear_box(box: Gtk.Box) -> None:
    while (c := box.get_first_child()) is not None:
        box.remove(c)


def icon_button(text: str, icon: str | None = None, css: str = "flat") -> Gtk.Button:
    box = Gtk.Box(spacing=12)
    if icon:
        box.append(Gtk.Image.new_from_icon_name(icon))
    lbl = label(text, ellipsize=False)
    box.append(lbl)
    b = Gtk.Button(child=box)
    b._label = lbl
    for c in css.split():
        b.add_css_class(c)
    return b


def center_in_scroller(adj: Gtk.Adjustment, index: int, count: int) -> None:
    """Scroll so equal-height row ``index`` (of ``count``) sits in the middle of the viewport."""
    if count <= 0:
        return
    span = adj.get_upper() - adj.get_lower()
    row_h = span / count
    page = adj.get_page_size()
    target = adj.get_lower() + row_h * (index + 0.5) - page / 2
    adj.set_value(max(adj.get_lower(), min(adj.get_upper() - page, target)))


# --------------------------------------------------------------------------- #
# Nav bar (Live TV · TV Guide · Movies · Series · Settings)
# --------------------------------------------------------------------------- #

class NavBar(Gtk.Box):
    """A row or column of view buttons. Focus is moved by :meth:`move`, never by GTK."""

    def __init__(self, current: str, on_nav: Callable[[str], None],
                 orientation: Gtk.Orientation = Gtk.Orientation.VERTICAL):
        super().__init__(orientation=orientation, spacing=6)
        self.add_css_class("nav-bar")
        self.add_css_class("vertical" if orientation == Gtk.Orientation.VERTICAL else "horizontal")
        self._on_nav = on_nav
        self.buttons: list[tuple[str, Gtk.Button]] = []
        for key, text, icon in NAV_ITEMS:
            b = icon_button(text, icon)
            b.connect("clicked", lambda _b, k=key: self._on_nav(k))
            self.append(b)
            self.buttons.append((key, b))
        self.pos = 0
        self.set_current(current)

    def set_current(self, key: str):
        for i, (k, b) in enumerate(self.buttons):
            if k == key:
                b.add_css_class("current")
                self.pos = i
            else:
                b.remove_css_class("current")

    def move(self, step: int):
        self.pos = max(0, min(len(self.buttons) - 1, self.pos + step))
        self.restore_focus()

    def restore_focus(self):
        self.buttons[self.pos][1].grab_focus()

    def activate_current(self):
        self._on_nav(self.buttons[self.pos][0])


# --------------------------------------------------------------------------- #
# Centered popup: title, subtitle, wrapped text, then a vertical list of actions
# --------------------------------------------------------------------------- #

class PopupAction:
    def __init__(self, text: str, callback: Callable[[], None] | None, icon: str | None = None):
        self.text, self.callback, self.icon = text, callback, icon


class ActionPopup(Gtk.Revealer):
    """Synopsis / options popup. ``▲▼`` choose, ``OK`` runs, ``BACK``/``◀`` closes.

    A ``None`` callback just closes the popup ("Close" buttons).
    """

    def __init__(self, on_closed: Callable[[], None], width: int = 720):
        super().__init__(transition_type=Gtk.RevealerTransitionType.CROSSFADE, transition_duration=140,
                         halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, reveal_child=False)
        self._on_closed = on_closed
        self._open = False
        self._pos = 0
        self._actions: list[PopupAction] = []
        self._buttons: list[Gtk.Button] = []
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.add_css_class("action-popup")
        box.set_size_request(width, -1)
        self.title = label("", "popup-title", wrap=True, ellipsize=False)
        self.sub = label("", "popup-sub", wrap=True, ellipsize=False)
        self.body = label("", "popup-body", wrap=True, ellipsize=True, max_width_chars=70)
        self.body.set_lines(12)
        self.body.set_margin_top(8)
        self.buttons_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=14)
        for w in (self.title, self.sub, self.body, self.buttons_box):
            box.append(w)
        self.set_child(box)
        set_layer_focusable(self, False)

    def is_open(self) -> bool:
        return self._open

    def open(self, title: str, subtitle: str, body: str | None, actions: list[PopupAction]):
        self._actions = actions or [PopupAction("Close", None)]
        self.title.set_label(title)
        self.sub.set_label(subtitle)
        self.sub.set_visible(bool(subtitle))
        self.body.set_label(body or "")
        self.body.set_visible(bool(body))
        clear_box(self.buttons_box)
        self._buttons = []
        for i, a in enumerate(self._actions):
            b = icon_button(a.text, a.icon)
            b.connect("clicked", lambda _b, i=i: self._run(i))
            self.buttons_box.append(b)
            self._buttons.append(b)
        self._pos = 0
        self._open = True
        set_layer_focusable(self, True)
        self.set_reveal_child(True)
        self.restore_focus()

    def close(self):
        if not self._open:
            return
        self._open = False
        root = self.get_root()
        if root is not None and contains(self, root.get_focus()):
            root.set_focus(None)
        set_layer_focusable(self, False)
        self.set_reveal_child(False)
        self._on_closed()

    def restore_focus(self) -> bool:
        if not self._open:
            return False
        self._buttons[self._pos].grab_focus()
        return True

    def _run(self, i: int):
        cb = self._actions[i].callback
        self.close()
        if cb is not None:
            GLib.idle_add(lambda: cb() and False)

    def handle(self, a: Action) -> bool:
        """Owns every key while open (returns ``False`` only for volume/mute etc.)."""
        if a in (Action.DPAD_UP, Action.DPAD_DOWN):
            self._pos = max(0, min(len(self._buttons) - 1, self._pos + (-1 if a is Action.DPAD_UP else 1)))
            self.restore_focus()
        elif a is Action.OK_SHORT:
            self._run(self._pos)
        elif a in (Action.BACK, Action.DPAD_LEFT, Action.OK_LONG, Action.INFO):
            self.close()
        elif a in (Action.DPAD_RIGHT, Action.CH_UP, Action.CH_DOWN, Action.GUIDE, Action.DIGIT):
            pass
        else:
            return False
        return True
