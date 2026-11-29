"""Bottom Now/Next banner shown on zap or INFO, with D-pad action pills (▼ to reach them)."""

from __future__ import annotations

import time
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from ..remote_input import Action  # noqa: E402
from .common import (LogoCache, contains, fmt_time, label, logo_picture, now_next,  # noqa: E402
                     progress, set_layer_focusable, stream_stats)

BANNER_S = 5          # visible after a zap / INFO
PILLS_IDLE_S = 10     # while the pills have focus, hide after this much inactivity

PILLS = (("guide", "Guide", "x-office-calendar-symbolic"),
         ("record", "Record", "media-record-symbolic"),
         ("audio", "Audio", "audio-speakers-symbolic"),
         ("subtitles", "Subtitles", "media-view-subtitles-symbolic"),
         ("favorite", "Favorite", "non-starred-symbolic"),
         ("multiview", "Multiview", "view-grid-symbolic"),
         ("sleep", "Sleep", "preferences-system-time-symbolic"),
         ("settings", "Settings", "emblem-system-symbolic"))
HISTORY_MAX = 10

CSS = """
.banner { background-image: linear-gradient(to top, rgba(11,14,20,0.96), rgba(11,14,20,0.86));
          border-radius: 20px; padding: 22px 30px 18px 30px; margin: 0 48px 36px 48px; }
.banner-num { font-size: 46px; font-weight: 800; color: #1E90FF; font-feature-settings: "tnum"; }
.banner-logo { background-color: alpha(#ffffff, 0.06); border-radius: 12px; padding: 6px; }
.banner-name { font-size: 34px; font-weight: 800; }
.banner-clock { font-size: 30px; font-weight: 700; font-feature-settings: "tnum"; }
.banner-tag { font-size: 13px; font-weight: 800; letter-spacing: 1px; border-radius: 6px;
              padding: 2px 8px; background-color: alpha(#ffffff, 0.12); }
.banner-tag.now { background-color: #1E90FF; color: #ffffff; }
.banner-time { font-size: 19px; color: alpha(#E8ECF4, 0.6); font-feature-settings: "tnum"; }
.banner-now { font-size: 23px; font-weight: 600; }
.banner-next { font-size: 19px; color: alpha(#E8ECF4, 0.65); }
.banner-left { font-size: 17px; color: alpha(#E8ECF4, 0.55); font-feature-settings: "tnum"; }
.banner-stats { font-size: 15px; color: alpha(#E8ECF4, 0.5); font-family: monospace; }
.banner-hint { font-size: 14px; color: alpha(#E8ECF4, 0.4); }
progressbar.banner-progress trough { min-height: 6px; background-color: alpha(#ffffff, 0.12); }
progressbar.banner-progress progress { min-height: 6px; background-color: #1E90FF; }
.banner-pills button { border-radius: 999px; padding: 6px 18px; background-color: alpha(#ffffff, 0.08); }
.banner-pills button label { font-size: 17px; }
.banner-pills.idle { opacity: 0.6; }
.banner .fav-star { color: #FFC83D; }
.banner-history button { border-radius: 12px; padding: 6px 12px; background-color: alpha(#ffffff, 0.06); }
.banner-history .hist-name { font-size: 15px; }
.banner-history-title { font-size: 13px; font-weight: 800; letter-spacing: 2px; color: alpha(#E8ECF4, 0.5); }
.banner-pills button.on { background-color: alpha(#E5484D, 0.85); }
"""


class InfoBanner(Gtk.Revealer):
    """``on_pill(name)`` is called for ``guide`` / ``audio`` / ``subtitles`` / ``favorite``.

    ``get_info()`` returns the player's stream-info dict (polled while visible).
    """

    def __init__(self, conn, logos: LogoCache, *, on_pill: Callable[[str], None],
                 get_info: Callable[[], dict], on_history: Callable | None = None):
        super().__init__(transition_type=Gtk.RevealerTransitionType.SLIDE_UP, transition_duration=180,
                         valign=Gtk.Align.END, halign=Gtk.Align.FILL, reveal_child=False)
        self.conn, self.logos = conn, logos
        self._on_pill, self._get_info = on_pill, get_info
        self.channel = None
        self._hide_timer = 0
        self._tick_timer = 0
        self._pill_pos = 0
        self._pills_focused = False
        self._zone: str | None = None          # None | "history" | "pills"
        self._on_history = on_history
        self._history: list = []               # channel rows, most recent first
        self._hist_buttons: list[Gtk.Button] = []
        self._hist_pos = 0
        self._build()
        set_layer_focusable(self, False)

    def _build(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.add_css_class("banner")
        top = Gtk.Box(spacing=24)
        self.num = label("", "banner-num", ellipsize=False)
        self.num.set_valign(Gtk.Align.CENTER)
        top.append(self.num)
        frame = Gtk.Box(valign=Gtk.Align.CENTER)
        frame.add_css_class("banner-logo")
        self.logo = logo_picture(128, 76)
        frame.append(self.logo)
        top.append(frame)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True)
        head = Gtk.Box(spacing=12)
        self.name = label("", "banner-name", hexpand=False)
        self.star = Gtk.Image(icon_name="starred-symbolic", pixel_size=26)
        self.star.add_css_class("fav-star")
        spacer = Gtk.Box(hexpand=True)
        self.clock = label("", "banner-clock", ellipsize=False)
        for w in (self.name, self.star, spacer, self.clock):
            head.append(w)
        info.append(head)

        now_row = Gtk.Box(spacing=12)
        tag = label("NOW", "banner-tag now", ellipsize=False)
        tag.set_valign(Gtk.Align.CENTER)
        self.now_time = label("", "banner-time", ellipsize=False)
        self.now_title = label("", "banner-now", hexpand=True)
        self.left = label("", "banner-left", ellipsize=False)
        for w in (tag, self.now_time, self.now_title, self.left):
            now_row.append(w)
        info.append(now_row)
        self.bar = Gtk.ProgressBar()
        self.bar.add_css_class("banner-progress")
        info.append(self.bar)

        self.next_row = Gtk.Box(spacing=12)
        tag = label("NEXT", "banner-tag", ellipsize=False)
        tag.set_valign(Gtk.Align.CENTER)
        self.next_time = label("", "banner-time", ellipsize=False)
        self.next_title = label("", "banner-next", hexpand=True)
        for w in (tag, self.next_time, self.next_title):
            self.next_row.append(w)
        info.append(self.next_row)
        top.append(info)
        root.append(top)

        # Recently watched (▼ once), quick actions (▼ again)
        self.history_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.history_box.append(label("RECENTLY WATCHED", "banner-history-title", ellipsize=False))
        self.history_row = Gtk.Box(spacing=10)
        self.history_row.add_css_class("banner-history")
        self.history_box.append(self.history_row)
        self.history_box.set_visible(False)
        root.append(self.history_box)

        bottom = Gtk.Box(spacing=16)
        self.pills_box = Gtk.Box(spacing=12)
        self.pills_box.add_css_class("banner-pills")
        self.pills: list[tuple[str, Gtk.Button, Gtk.Label, Gtk.Image]] = []
        for key, text, icon in PILLS:
            box = Gtk.Box(spacing=8)
            img = Gtk.Image.new_from_icon_name(icon)
            lbl = label(text, ellipsize=False)
            box.append(img)
            box.append(lbl)
            b = Gtk.Button(child=box)
            b.connect("clicked", lambda _b, k=key: self._press(k))
            self.pills_box.append(b)
            self.pills.append((key, b, lbl, img))
        bottom.append(self.pills_box)
        self.hint = label("▼ Recent & options", "banner-hint", ellipsize=False)
        self.hint.set_valign(Gtk.Align.CENTER)
        bottom.append(self.hint)
        bottom.append(Gtk.Box(hexpand=True))
        self.stats = label("", "banner-stats", ellipsize=False)
        self.stats.set_valign(Gtk.Align.CENTER)
        bottom.append(self.stats)
        root.append(bottom)
        self.set_child(root)
        self._set_pills_focused(False)

    # -- visibility ---------------------------------------------------------- #

    def is_visible(self) -> bool:
        return self.get_reveal_child()

    def pills_focused(self) -> bool:
        return self._pills_focused

    timeout = BANNER_S    # seconds visible after a zap (Settings > Appearance)

    def show(self, channel, number: int, timeout: int | None = -1):
        """Show (or refresh) the banner for ``channel``; ``timeout=None`` keeps it up."""
        if timeout == -1:
            timeout = self.timeout
        changed = self.channel is None or channel["id"] != self.channel["id"]
        self.channel = channel
        self.num.set_label(str(number) if number else "")
        self.num.set_visible(bool(number))
        self.name.set_label(channel["name"])
        self.logos.set_picture(self.logo, channel["logo_url"])
        if changed:
            self.stats.set_label("")
        self.refresh()
        self.set_reveal_child(True)
        if not self._tick_timer:
            self._tick_timer = GLib.timeout_add_seconds(1, self._tick)
        self._arm(timeout)

    def update_channel(self, channel):
        """The channel row changed (e.g. favorite toggled) — refresh without re-arming."""
        if self.channel is not None and channel["id"] == self.channel["id"]:
            self.channel = channel
            self.refresh()

    def _arm(self, timeout):
        if self._hide_timer:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = 0
        if timeout:
            self._hide_timer = GLib.timeout_add_seconds(timeout, self._timeout)

    def _timeout(self):
        self._hide_timer = 0
        self.hide()
        return GLib.SOURCE_REMOVE

    def hide(self):
        self._arm(None)
        if self._tick_timer:
            GLib.source_remove(self._tick_timer)
            self._tick_timer = 0
        self._set_pills_focused(False)
        self.set_reveal_child(False)

    def _tick(self):
        if not self.get_reveal_child():
            self._tick_timer = 0
            return GLib.SOURCE_REMOVE
        self.refresh()
        return GLib.SOURCE_CONTINUE

    def refresh(self):
        ch = self.channel
        if ch is None:
            return
        now = int(time.time())
        self.clock.set_label(time.strftime("%H:%M"))
        self.star.set_visible(bool(ch["is_favorite"]))
        cur, nxt = now_next(self.conn, ch, now)
        if cur:
            self.now_time.set_label(f'{fmt_time(cur["start_ts"])} – {fmt_time(cur["end_ts"])}')
            self.now_title.set_label(cur["title"])
            mins = max(0, (cur["end_ts"] - now + 59) // 60)
            self.left.set_label(f"{mins} min left")
            self.bar.set_fraction(progress(cur, now))
        else:
            self.now_time.set_label("")
            self.now_title.set_label("No programme information")
            self.left.set_label("")
        self.bar.set_visible(cur is not None)
        self.next_row.set_visible(nxt is not None)
        if nxt:
            self.next_time.set_label(f'{fmt_time(nxt["start_ts"])} – {fmt_time(nxt["end_ts"])}')
            self.next_title.set_label(nxt["title"])
        stats = stream_stats(self._get_info())
        if stats:
            self.stats.set_label(stats)
        fav = bool(ch["is_favorite"])
        for key, _b, lbl, img in self.pills:
            if key == "favorite":
                lbl.set_label("Unfavorite" if fav else "Favorite")
                img.set_from_icon_name("starred-symbolic" if fav else "non-starred-symbolic")

    def set_pill_label(self, key: str, text: str):
        for k, _b, lbl, _img in self.pills:
            if k == key:
                lbl.set_label(text)

    # -- pills / focus ------------------------------------------------------ #

    def set_history(self, channels: list):
        """Recently watched channels (most recent first, the playing one excluded)."""
        self._history = list(channels)[:HISTORY_MAX]
        for b in self._hist_buttons:
            self.history_row.remove(b)
        self._hist_buttons = []
        for ch in self._history:
            box = Gtk.Box(spacing=8)
            pic = logo_picture(48, 28)
            self.logos.set_picture(pic, ch["logo_url"])
            box.append(pic)
            box.append(label(ch["name"], "hist-name", max_width_chars=14))
            b = Gtk.Button(child=box)
            b.connect("clicked", lambda _b, c=ch: self._pick_history(c))
            self.history_row.append(b)
            self._hist_buttons.append(b)
        self._hist_pos = min(self._hist_pos, max(0, len(self._hist_buttons) - 1))

    def _pick_history(self, ch):
        self._set_zone(None)
        if self._on_history:
            self._on_history(ch)

    def set_pill_on(self, key: str, on: bool):
        for k, b, _lbl, _img in self.pills:
            if k == key:
                (b.add_css_class if on else b.remove_css_class)("on")

    def focus_pills(self):
        """▼ from plain playback: first the history strip (if any), then the action pills."""
        if not self.is_visible():
            return
        self.focus_down()

    def focus_down(self):
        if self._zone is None and self._hist_buttons:
            self._set_zone("history")
        else:
            self._set_zone("pills")
        self._arm(PILLS_IDLE_S)
        self.restore_focus()

    def _set_zone(self, zone: str | None):
        self._set_pills_focused(zone is not None)
        self._zone = zone
        self.history_box.set_visible(zone is not None and bool(self._hist_buttons))
        if zone == "pills":
            self.pills_box.remove_css_class("idle")
        elif zone == "history":
            self.pills_box.add_css_class("idle")

    def _set_pills_focused(self, on: bool):
        if not on:
            root = self.get_root()
            if root is not None and contains(self, root.get_focus()):
                root.set_focus(None)
            self._zone = None
            self.history_box.set_visible(False)
        self._pills_focused = on
        set_layer_focusable(self, on)
        self.hint.set_visible(not on)
        (self.pills_box.remove_css_class if on else self.pills_box.add_css_class)("idle")

    def restore_focus(self) -> bool:
        if not self._pills_focused:
            return False
        if self._zone == "history" and self._hist_buttons:
            self._hist_buttons[self._hist_pos].grab_focus()
        else:
            self.pills[self._pill_pos][1].grab_focus()
        return True

    def handle(self, a: Action) -> bool:
        """Only called while the strips hold focus. ``False`` → window handles it (volume…)."""
        self._arm(PILLS_IDLE_S)
        hist = self._zone == "history"
        n = len(self._hist_buttons) if hist else len(self.pills)
        if a in (Action.DPAD_LEFT, Action.DPAD_RIGHT):
            step = -1 if a is Action.DPAD_LEFT else 1
            if hist:
                self._hist_pos = max(0, min(n - 1, self._hist_pos + step))
            else:
                self._pill_pos = max(0, min(n - 1, self._pill_pos + step))
            self.restore_focus()
        elif a in (Action.OK_SHORT, Action.OK_LONG):
            if hist:
                self._pick_history(self._history[self._hist_pos])
            else:
                self._press(self.pills[self._pill_pos][0])
        elif a is Action.DPAD_DOWN:
            if hist:
                self._set_zone("pills")
                self.restore_focus()
        elif a is Action.DPAD_UP:
            if not hist and self._hist_buttons:
                self._set_zone("history")
                self.restore_focus()
            else:
                self._set_zone(None)
                self._arm(self.timeout)
        elif a is Action.BACK:
            self._set_zone(None)
            self._arm(self.timeout)
        else:
            return False
        return True

    def _press(self, key: str):
        self._arm(PILLS_IDLE_S if self._pills_focused else self.timeout)
        self._on_pill(key)
