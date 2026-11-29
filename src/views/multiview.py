"""Multiview: up to four live channels at once in a 2×2 grid, sound from the highlighted one.

Each tile is its own :class:`~src.player.Player` (own libmpv instance), created
when the tile first gets a channel and destroyed when Multiview closes — so it
costs nothing while unused. Note every tile is a separate connection to the
provider.

D-pad::

    ◀▶▲▼   move between tiles (the highlighted tile's audio plays)
    OK      pick a channel for the tile (opens the channel list)
    CH±     previous / next channel in the tile's group
    Hold OK tile options: full screen, remove
    BACK    leave Multiview — the highlighted channel goes full screen
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from ..overlays.common import LogoCache, label, logo_picture  # noqa: E402
from ..remote_input import Action  # noqa: E402

log = logging.getLogger(__name__)

TILES = 4
COLS = 2

CSS = """
.multiview { background-color: #000000; }
.mv-tile { border: 3px solid transparent; background-color: #0B0E14; }
.mv-tile.focused { border-color: #1E90FF; }
.mv-label { background-color: rgba(11, 14, 20, 0.80); border-radius: 10px; padding: 6px 12px; margin: 12px; }
.mv-name { font-size: 18px; font-weight: 700; }
.mv-empty { font-size: 20px; color: alpha(#E8ECF4, 0.5); }
.mv-audio { color: #1E90FF; }
.mv-hint { font-size: 14px; color: alpha(#E8ECF4, 0.55); background-color: rgba(11, 14, 20, 0.80);
           border-radius: 10px; padding: 6px 14px; margin: 14px; }
"""


class _Tile:
    def __init__(self, logos: LogoCache):
        self.channel = None
        self.rows: list = []
        self.player = None
        self.frame = Gtk.Overlay(hexpand=True, vexpand=True)
        self.frame.add_css_class("mv-tile")
        self.empty = label("OK  Add channel", "mv-empty", xalign=0.5, ellipsize=False)
        self.empty.set_halign(Gtk.Align.CENTER)
        self.empty.set_valign(Gtk.Align.CENTER)
        self.frame.set_child(self.empty)
        box = Gtk.Box(spacing=8, halign=Gtk.Align.START, valign=Gtk.Align.START)
        box.add_css_class("mv-label")
        self.logo = logo_picture(40, 24)
        self.name = label("", "mv-name", max_width_chars=24)
        self.audio = Gtk.Image(icon_name="audio-volume-high-symbolic")
        self.audio.add_css_class("mv-audio")
        for w in (self.logo, self.name, self.audio):
            box.append(w)
        box.set_can_target(False)
        self.label_box = box
        box.set_visible(False)
        self.frame.add_overlay(box)
        self.logos = logos


class Multiview(Gtk.Revealer):
    """Callbacks: ``make_player() -> Player`` (configured like the main one),
    ``on_pick(slot)`` open the channel list for a tile, ``on_exit(channel | None)``,
    ``on_tile_menu(slot, channel)``, ``get_volume() -> float``."""

    def __init__(self, logos: LogoCache, *, make_player: Callable, on_pick: Callable[[int], None],
                 on_exit: Callable, on_tile_menu: Callable, get_volume: Callable[[], float],
                 toast: Callable[[str], None], resolve: Callable | None = None):
        super().__init__(transition_type=Gtk.RevealerTransitionType.CROSSFADE, transition_duration=150,
                         halign=Gtk.Align.FILL, valign=Gtk.Align.FILL, reveal_child=False)
        self._make_player, self._on_pick, self._on_exit = make_player, on_pick, on_exit
        self._on_tile_menu, self._get_volume, self._toast = on_tile_menu, get_volume, toast
        # (stored url, on_url) — turns Stalker references into real links
        self._resolve = resolve or (lambda url, cb, *_: cb(url))
        self._open = False
        self.focus = 0
        root = Gtk.Overlay()
        root.add_css_class("multiview")
        grid = Gtk.Grid(row_homogeneous=True, column_homogeneous=True, hexpand=True, vexpand=True)
        self.tiles = [_Tile(logos) for _ in range(TILES)]
        for i, t in enumerate(self.tiles):
            grid.attach(t.frame, i % COLS, i // COLS, 1, 1)
        root.set_child(grid)
        hint = label("◀▶▲▼ Tile (its sound plays)   OK Channel   CH± Zap   Hold OK Options   BACK Full screen",
                     "mv-hint", ellipsize=False)
        hint.set_halign(Gtk.Align.CENTER)
        hint.set_valign(Gtk.Align.END)
        hint.set_can_target(False)
        self.hint = hint
        root.add_overlay(hint)
        self.set_child(root)
        self.set_can_focus(False)

    # -- open / close ------------------------------------------------------- #

    def is_open(self) -> bool:
        return self._open

    def open(self, channel=None, rows: list | None = None):
        self._open = True
        self.set_reveal_child(True)
        self.focus = 0
        if channel is not None:
            self.set_channel(0, channel, rows or [channel])
        self._sync()
        GLib.timeout_add_seconds(6, self._hide_hint)

    def _hide_hint(self):
        self.hint.set_visible(False)
        return GLib.SOURCE_REMOVE

    def close(self):
        if not self._open:
            return
        self._open = False
        self.set_reveal_child(False)
        for t in self.tiles:
            self._clear(t)
        self.hint.set_visible(True)

    def restore_focus(self) -> bool:
        return True   # tiles aren't focusable; the window routes the remote here

    # -- tiles --------------------------------------------------------------------- #

    def focused_channel(self):
        return self.tiles[self.focus].channel

    def channels(self) -> list:
        return [t.channel for t in self.tiles if t.channel is not None]

    def set_channel(self, slot: int, channel, rows: list):
        t = self.tiles[slot]
        if not channel["stream_url"]:
            self._toast(f'{channel["name"]}: no stream URL')
            return
        if t.player is None:
            t.player = self._make_player()
            t.player.set_can_target(False)
            t.player.connect("playback-error", lambda _p, msg, t=t: self._toast(
                f'{t.channel["name"] if t.channel else "Tile"}: {msg}'))
            t.frame.set_child(t.player)
        t.channel, t.rows = channel, rows
        want = channel["id"]

        def go(url, t=t):
            if t.player is not None and t.channel is not None and t.channel["id"] == want:
                t.player.play(url)
        self._resolve(channel["stream_url"], go, self._toast)
        t.name.set_label(channel["name"])
        t.logos.set_picture(t.logo, channel["logo_url"])
        t.label_box.set_visible(True)
        self._sync()

    def _clear(self, t: _Tile):
        if t.player is not None:
            try:
                t.player.stop()
                t.player.shutdown()
            except Exception:  # mpv already gone
                log.debug("tile player shutdown failed", exc_info=True)
            t.frame.set_child(t.empty)
            t.player = None
        t.channel, t.rows = None, []
        t.label_box.set_visible(False)

    def remove(self, slot: int):
        self._clear(self.tiles[slot])
        self._sync()

    def zap(self, step: int):
        t = self.tiles[self.focus]
        if t.channel is None or not t.rows:
            return
        ids = [r["id"] for r in t.rows]
        i = ids.index(t.channel["id"]) if t.channel["id"] in ids else -1
        self.set_channel(self.focus, t.rows[(i + step) % len(t.rows)], t.rows)

    def _sync(self):
        """Highlight the focused tile and give it the sound."""
        vol = self._get_volume()
        for i, t in enumerate(self.tiles):
            on = i == self.focus
            (t.frame.add_css_class if on else t.frame.remove_css_class)("focused")
            t.audio.set_visible(on and t.channel is not None)
            if t.player is not None:
                t.player.set_mute(not on)
                if on:
                    t.player.set_volume(vol)

    # -- remote ------------------------------------------------------------------- #

    def handle(self, a: Action) -> bool:
        if a in (Action.DPAD_LEFT, Action.DPAD_RIGHT, Action.DPAD_UP, Action.DPAD_DOWN):
            r, c = divmod(self.focus, COLS)
            if a is Action.DPAD_LEFT:
                c = max(0, c - 1)
            elif a is Action.DPAD_RIGHT:
                c = min(COLS - 1, c + 1)
            elif a is Action.DPAD_UP:
                r = max(0, r - 1)
            else:
                r = min(TILES // COLS - 1, r + 1)
            self.focus = r * COLS + c
            self._sync()
        elif a is Action.OK_SHORT:
            self._on_pick(self.focus)
        elif a is Action.OK_LONG:
            self._on_tile_menu(self.focus, self.tiles[self.focus].channel)
        elif a in (Action.CH_UP, Action.CH_DOWN):
            self.zap(1 if a is Action.CH_UP else -1)
        elif a is Action.BACK:
            self._on_exit(self.focused_channel())
        else:
            return False
        return True
