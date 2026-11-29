"""Full-screen multi-hour TV Guide (EPG grid) with a live picture-in-picture preview.

Layout::

    ┌ header: focused programme · time · status · synopsis ──────┬─ PiP (live) ┐
    ├ [rail][categories] │ Today │ 19:00 │ 19:30 │ 20:00 │ 20:30 ─┴─────────────┤
    │                    │ 1 BBC │ EastEnders ┃  │ The News at Ten           │
    │                    │ 2 CNN │ Newsroom   ┃  Connect the World          │
    └ hints ─────────────────────────────────────────────────────────────────┘

The PiP is the real :class:`Player` widget shrunk into the top-right corner
(the window does that); the header leaves a transparent slot of exactly that
size so the video shows through.

D-pad model (the guide owns every arrow key while open)::

    rail ◀─▶ categories ◀─ (◀ at a row's first block) ─ grid ─▶ next block

* ▲▼ move between channels keeping the *time cursor*: the new row focuses the
  programme airing at the same time (or its first reachable one).
* ◀▶ step block by block; empty EPG time is cut into 30-minute slots. A row's
  first reachable block is the live one, or for catch-up channels the oldest
  programme still inside the archive. ◀ beyond it focuses the categories.
* OK on a live show tunes it (in the PiP); OK again goes full screen. OK on a
  past show of a catch-up channel plays the Xtream timeshift stream. Hold OK
  for the full synopsis.

Only the visible rows and the visible two hours are turned into widgets
(:class:`GuideCanvas` lays them out by time), so thousands of channels and a
week of guide data stay cheap.
"""

from __future__ import annotations

import bisect
import logging
import time
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gio, GLib, Graphene, Gsk, Gtk  # noqa: E402

from .. import db  # noqa: E402
from ..overlays.channel_drawer import (ALL, CategoryItem, CategoryRowWidget, channels_for,  # noqa: E402
                                       live_category_items)
from ..overlays.common import (LogoCache, contains, fmt_time, focus_list_item, label,  # noqa: E402
                               logo_picture, set_layer_focusable)
from ..remote_input import Action  # noqa: E402
from .common import PIP_RECT, ActionPopup, NavBar, PopupAction, fmt_day  # noqa: E402

log = logging.getLogger(__name__)

SLOT = 1800                  # 30-minute ruler slots / empty-guide steps
SPAN = 4 * SLOT              # visible time window (2 hours)
ROW_H = 78
RULER_H = 44
CHAN_W = 290
AHEAD_MIN = 12 * 3600        # rows without guide data still get this many empty slots ahead
FETCH_AHEAD = 8 * 86400
MERGE_GAP = 300              # gaps shorter than this are absorbed by the previous programme
CATEGORY_DEBOUNCE_MS = 140

CSS = """
.epg-info { padding: 22px 8px 12px 36px; }
.epg-kicker { font-size: 15px; font-weight: 700; letter-spacing: 2px; color: alpha(#E8ECF4, 0.55); }
.epg-title { font-size: 34px; font-weight: 800; }
.epg-meta { font-size: 18px; color: alpha(#E8ECF4, 0.72); font-feature-settings: "tnum"; }
.epg-channel { font-size: 18px; font-weight: 700; color: alpha(#E8ECF4, 0.85); }
.epg-desc { font-size: 17px; color: alpha(#E8ECF4, 0.72); }
.epg-chip { font-size: 13px; font-weight: 800; letter-spacing: 1px; border-radius: 6px;
            padding: 2px 8px; background-color: alpha(#ffffff, 0.12); }
.epg-chip.live { background-color: #E5484D; color: #ffffff; }
.epg-chip.catchup { background-color: #1E90FF; color: #ffffff; }

.epg-body { border-top: 1px solid alpha(#E8ECF4, 0.08); }
.epg-cats { padding: 10px 12px 0 12px; border-right: 1px solid alpha(#E8ECF4, 0.07); }
listview.epg-cat-list { background: transparent; }
listview.epg-cat-list > row { padding: 4px 12px; margin: 2px 4px; min-height: 50px; }
listview.epg-cat-list > row:selected { background-color: alpha(#ffffff, 0.06); }

.epg-ruler { background-color: alpha(#ffffff, 0.035); border-bottom: 1px solid alpha(#E8ECF4, 0.08); }
.epg-ruler-label { font-size: 16px; color: alpha(#E8ECF4, 0.62); padding-left: 10px;
                   border-left: 1px solid alpha(#E8ECF4, 0.12); font-feature-settings: "tnum"; }
.epg-corner { font-size: 16px; font-weight: 700; padding-left: 16px; }
.epg-chan { padding: 0 12px; background-color: #10141C; border-bottom: 1px solid alpha(#E8ECF4, 0.05); }
.epg-chan.focus-row { background-color: #15253A; }
.epg-chan-num { font-size: 16px; color: alpha(#E8ECF4, 0.5); font-feature-settings: "tnum"; }
.epg-chan-name { font-size: 18px; font-weight: 700; }
.epg-chan.playing .epg-chan-name, .epg-chan.playing .epg-chan-num { color: #1E90FF; }
.epg-chan .catchup-badge { color: alpha(#E8ECF4, 0.5); }

window.xlab button.epg-prog { margin: 3px 2px; padding: 4px 10px; border-radius: 8px;
                              background-color: alpha(#ffffff, 0.06); }
window.xlab button.epg-prog:focus { transform: none; opacity: 1; }
window.xlab button.epg-prog.live { background-color: alpha(#1E90FF, 0.17); }
window.xlab button.epg-prog.past { opacity: 0.5; }
window.xlab button.epg-prog.past.catchup { opacity: 0.78; }
window.xlab button.epg-prog.gap { background-color: alpha(#ffffff, 0.025); }
.epg-prog-title { font-size: 18px; font-weight: 600; }
.epg-prog-time { font-size: 14px; color: alpha(#E8ECF4, 0.55); font-feature-settings: "tnum"; }
.epg-now-line { background-color: #E5484D; min-width: 3px; }
.epg-now-tag { background-color: #E5484D; color: #ffffff; font-size: 13px; font-weight: 800;
               border-radius: 5px; padding: 1px 6px; }
"""


def floor_slot(ts: float) -> int:
    """Round down to a local-time half hour."""
    ts = int(ts)
    return ts - (ts + time.localtime(ts).tm_gmtoff) % SLOT


# --------------------------------------------------------------------------- #
# Guide data: one channel's timeline as contiguous blocks
# --------------------------------------------------------------------------- #

class Block:
    __slots__ = ("start", "end", "prog")

    def __init__(self, start: int, end: int, prog=None):
        self.start, self.end, self.prog = start, end, prog   # prog=None: no guide data

    @property
    def title(self) -> str:
        return self.prog["title"] if self.prog is not None else "No information"

    @property
    def description(self) -> str | None:
        return self.prog["description"] if self.prog is not None else None

    @property
    def real_start(self) -> int:
        return self.prog["start_ts"] if self.prog is not None else self.start

    @property
    def real_end(self) -> int:
        return self.prog["end_ts"] if self.prog is not None else self.end

    def is_live(self, now: float) -> bool:
        return self.start <= now < self.end


class GuideRow:
    def __init__(self, channel, blocks: list[Block]):
        self.channel = channel
        self.blocks = blocks
        self._starts = [b.start for b in blocks]

    @property
    def catchup_days(self) -> int:
        return int(self.channel["catchup_days"] or 0)

    def bound(self, now: float) -> float:
        """Earliest reachable time: the archive start for catch-up channels, else *now*."""
        return now - self.catchup_days * 86400 if self.catchup_days else now

    def view_floor(self, now: float) -> int:
        return floor_slot(self.bound(now))

    def first_focusable(self, now: float) -> int:
        bound = self.bound(now)
        for i, b in enumerate(self.blocks):
            if b.end > bound:
                return i
        return max(0, len(self.blocks) - 1)

    def index_at(self, t: float) -> int:
        i = bisect.bisect_right(self._starts, t) - 1
        return max(0, min(len(self.blocks) - 1, i))

    def in_archive(self, block: Block, now: float) -> bool:
        return bool(self.catchup_days) and block.start >= now - self.catchup_days * 86400 - 60


def build_row(conn, channel, lo: int, now: float) -> GuideRow:
    """Blocks covering ``[lo, …)`` with no holes: programmes plus 30-minute "no info" slots."""
    hi_min = floor_slot(now) + AHEAD_MIN
    progs = (db.programs_for_channel(conn, channel["epg_channel_id"], lo, int(now) + FETCH_AHEAD)
             if channel["epg_channel_id"] else [])
    blocks: list[Block] = []
    t = lo

    def gaps(until: int):
        nonlocal t
        while t < until:
            end = min(until, floor_slot(t) + SLOT)
            blocks.append(Block(t, end))
            t = end

    for p in progs:
        start, end = max(p["start_ts"], t), p["end_ts"]
        if end <= t:
            continue  # overlapping/duplicate guide entry
        if start - t < MERGE_GAP and blocks and blocks[-1].prog is not None:
            blocks[-1].end = start  # absorb a tiny hole (EPG rounding) instead of a sliver block
            t = start
        gaps(start)
        blocks.append(Block(start, end, p))
        t = end
    gaps(max(t, hi_min))
    return GuideRow(channel, blocks)


# --------------------------------------------------------------------------- #
# Canvas: positions channel cells and programme blocks by time
# --------------------------------------------------------------------------- #

def _place(child: Gtk.Widget, x: float, y: float, w: int, h: int) -> None:
    min_w = child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
    min_h = child.measure(Gtk.Orientation.VERTICAL, max(w, min_w))[0]
    p = Graphene.Point()
    p.init(x, y)
    child.allocate(max(w, min_w), max(h, min_h), -1, Gsk.Transform.new().translate(p))


class GuideCanvas(Gtk.Widget):
    """Dumb layout widget: the guide hands it widgets plus their times; it places them."""

    def __init__(self, on_rows_changed: Callable[[int], None]):
        super().__init__()
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self._on_rows_changed = on_rows_changed
        self.n_rows = 0
        self.view_start = floor_slot(time.time())
        self.now = time.time()
        self._rows: list[tuple[Gtk.Widget, list[tuple[Gtk.Widget, int, int]]]] = []

        self.ruler_bg = Gtk.Box()
        self.ruler_bg.add_css_class("epg-ruler")
        self.ruler_bg.set_parent(self)
        self.corner = label("", "epg-corner", ellipsize=False)
        self.corner.set_parent(self)
        self.ruler = []
        for _ in range(SPAN // SLOT + 1):
            lbl = label("", "epg-ruler-label")
            lbl.set_parent(self)
            self.ruler.append(lbl)
        self.empty = label("", "view-empty", xalign=0.5, ellipsize=False, wrap=True,
                           justify=Gtk.Justification.CENTER)
        self.empty.set_parent(self)
        self.now_line = Gtk.Box(can_target=False)
        self.now_line.add_css_class("epg-now-line")
        self.now_line.set_parent(self)
        self.now_tag = label("NOW", "epg-now-tag", ellipsize=False, can_target=False)
        self.now_tag.set_parent(self)

    def do_measure(self, orientation, _for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            return CHAN_W + 200, CHAN_W + 200, -1, -1
        return RULER_H + ROW_H, RULER_H + ROW_H * 8, -1, -1

    def set_content(self, view_start: int, now: float,
                    rows: list[tuple[Gtk.Widget, list[tuple[Gtk.Widget, int, int]]]], empty: str = ""):
        for cell, blocks in self._rows:
            for w in [cell] + [b for b, _s, _e in blocks]:
                if w.get_parent() is self:
                    w.unparent()
        self.view_start, self.now = view_start, now
        self._rows = rows
        before = self.empty  # keep cells/blocks below the now line and above the ruler
        for cell, blocks in rows:
            for w in [cell] + [b for b, _s, _e in blocks]:
                w.insert_before(self, before)
        self.corner.set_label(fmt_day(view_start, int(now)))
        for i, lbl in enumerate(self.ruler):
            lbl.set_label(fmt_time(view_start + i * SLOT))
        self.empty.set_label(empty)
        self.empty.set_visible(bool(empty))
        self.queue_allocate()

    def do_size_allocate(self, width, height, _baseline):
        n = max(1, (height - RULER_H) // ROW_H)
        if n != self.n_rows:
            self.n_rows = n
            GLib.idle_add(lambda: self._on_rows_changed(n) and False)
        vs = self.view_start
        ve = vs + SPAN
        pps = max(1, width - CHAN_W) / SPAN

        def x_of(t):
            return CHAN_W + round((t - vs) * pps)

        _place(self.ruler_bg, 0, 0, width, RULER_H)
        _place(self.corner, 0, 0, CHAN_W, RULER_H)
        slot_w = round(SLOT * pps)
        for i, lbl in enumerate(self.ruler):
            _place(lbl, x_of(vs + i * SLOT), 0, slot_w, RULER_H)
        _place(self.empty, CHAN_W, RULER_H, max(1, width - CHAN_W), max(1, height - RULER_H))

        for r, (cell, blocks) in enumerate(self._rows):
            y = RULER_H + r * ROW_H
            _place(cell, 0, y, CHAN_W, ROW_H)
            for btn, s, e in blocks:
                x0, x1 = x_of(max(s, vs)), x_of(min(e, ve))
                _place(btn, x0, y, max(0, x1 - x0), ROW_H)

        live = vs <= self.now < ve
        self.now_line.set_child_visible(live)
        self.now_tag.set_child_visible(live)
        if live:
            x = x_of(self.now)
            _place(self.now_line, x - 1, RULER_H - 6, 3, max(1, height - RULER_H + 6))
            tag_w = self.now_tag.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
            _place(self.now_tag, x - tag_w // 2, (RULER_H - 22) // 2, tag_w, 22)


# --------------------------------------------------------------------------- #
# The guide
# --------------------------------------------------------------------------- #

class EpgGrid(Gtk.Revealer):
    """Callbacks:

    ``get_playing() -> (channel | None, mode)`` – mode is "live", "catchup", "vod" or None
    ``on_tune(channel, number, key, rows)``      – tune live (stays in the guide, PiP)
    ``on_fullscreen()``                          – leave the guide to full-screen playback
    ``on_catchup(channel, start, end, title)``   – play a past programme
    ``on_nav(name)``                             – nav rail item
    ``on_closed()``                              – the guide finished closing
    ``toast(text)``
    """

    def __init__(self, conn, logos: LogoCache, *, get_playing, on_tune, on_fullscreen, on_catchup,
                 on_nav, on_closed, toast, on_remind=None, on_record=None):
        super().__init__(transition_type=Gtk.RevealerTransitionType.CROSSFADE, transition_duration=150,
                         halign=Gtk.Align.FILL, valign=Gtk.Align.FILL, reveal_child=False)
        self.conn, self.logos = conn, logos
        self._get_playing, self._on_tune, self._on_fullscreen = get_playing, on_tune, on_fullscreen
        self._on_catchup, self._on_nav, self._on_closed, self._toast = on_catchup, on_nav, on_closed, toast
        # (channel, title, start, end) -> toggle a reminder / recording for a programme
        self._on_remind, self._on_record = on_remind, on_record

        self._open = False
        self.zone = "grid"           # grid | cats | rail
        self.cat_key = ALL
        self.channels: list = []     # channel rows of the current category
        self.focus_index = 0         # row (index into self.channels)
        self.focus_block = 0         # block index within that row
        self.cursor_ts = time.time() # time column kept across ▲▼
        self.view_start = floor_slot(time.time())
        self.row_offset = 0
        self.lo = floor_slot(time.time())
        self._rows: dict[int, GuideRow] = {}             # channel id -> timeline
        self._widgets: dict[int, tuple] = {}             # channel id -> (key, cell, blocks)
        self._rendered: dict[tuple[int, int], Gtk.Widget] = {}   # (row index, block index) -> button
        self._epoch = 0
        self._tick_timer = 0
        self._cat_timer = 0

        self._build()
        set_layer_focusable(self, False)

    # -- construction ------------------------------------------------------- #

    def _build(self):
        over = Gtk.Overlay()
        self.set_child(over)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        over.set_child(root)

        # Header: info panel + transparent PiP slot (the window moves the video under it).
        header = Gtk.Box()
        root.append(header)
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True)
        info.add_css_class("view-root")
        info.add_css_class("epg-info")
        top = Gtk.Box(spacing=12)
        self.kicker = label("TV GUIDE", "epg-kicker", hexpand=True)
        self.clock = label("", "view-clock", ellipsize=False)
        top.append(self.kicker)
        top.append(self.clock)
        info.append(top)
        self.title = label("", "epg-title")
        info.append(self.title)
        meta = Gtk.Box(spacing=12)
        self.chip = label("", "epg-chip", ellipsize=False)
        self.chip.set_valign(Gtk.Align.CENTER)
        self.meta = label("", "epg-meta", hexpand=True)
        meta.append(self.chip)
        meta.append(self.meta)
        info.append(meta)
        self.chan_lbl = label("", "epg-channel")
        info.append(self.chan_lbl)
        self.desc = label("", "epg-desc", wrap=True, ellipsize=True, vexpand=True, yalign=0.0)
        self.desc.set_lines(3)
        info.append(self.desc)
        header.append(info)

        w, h, top_m, end_m = PIP_RECT
        self.pip = Gtk.Box(halign=Gtk.Align.END, valign=Gtk.Align.START, can_target=False)
        self.pip.set_size_request(w, h)
        self.pip.set_margin_top(top_m)
        self.pip.set_margin_end(end_m)
        self.pip.set_margin_start(24)
        self.pip.set_margin_bottom(16)
        self.pip.add_css_class("pip-slot")
        self.pip_idle = label("No channel playing", "pip-idle", xalign=0.5, hexpand=True)
        self.pip_idle.add_css_class("view-root")
        self.pip.append(self.pip_idle)
        header.append(self.pip)

        # Body: [rail][categories] | canvas
        body = Gtk.Box(vexpand=True)
        body.add_css_class("view-root")
        body.add_css_class("epg-body")
        root.append(body)
        self.nav = NavBar("guide", self._nav)
        self.rail_rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_RIGHT,
                                     transition_duration=160, child=self.nav)
        body.append(self.rail_rev)

        self.cat_store = Gio.ListStore.new(CategoryItem)
        self.cat_sel = Gtk.SingleSelection(model=self.cat_store, autoselect=False, can_unselect=True)
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: li.set_child(CategoryRowWidget()))
        f.connect("bind", lambda _f, li: li.get_child().bind(li.get_item()))
        self.cat_view = Gtk.ListView(model=self.cat_sel, factory=f)
        self.cat_view.add_css_class("epg-cat-list")
        self.cat_view.connect("activate", lambda _v, pos: self._pointer_category(pos))
        cats = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        cats.add_css_class("epg-cats")
        cats.append(label("CATEGORIES", "epg-kicker"))
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=self.cat_view)
        sw.set_size_request(300, -1)
        cats.append(sw)
        self.cats_rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_RIGHT,
                                     transition_duration=160, child=cats)
        body.append(self.cats_rev)

        self.canvas = GuideCanvas(self._on_rows_changed)
        body.append(self.canvas)

        self.hints = label("", "view-hints", ellipsize=False)
        self.hints.add_css_class("view-root")
        root.append(self.hints)

        self.popup = ActionPopup(on_closed=self.restore_focus)
        over.add_overlay(self.popup)

    # -- open / close --------------------------------------------------------- #

    def is_open(self) -> bool:
        return self._open

    def open(self, key=None):
        now = time.time()
        if not self._open:
            self._open = True
            set_layer_focusable(self, True)
            self.set_reveal_child(True)
            self._tick_timer = GLib.timeout_add_seconds(30, self._tick)
        self._reset_cache()
        self.lo = floor_slot(now - min(14, db.max_catchup_days(self.conn)) * 86400)
        self.cat_store.splice(0, self.cat_store.get_n_items(), live_category_items(self.conn))
        playing, _mode = self._get_playing()
        self.cat_key = key if key is not None and self._find_cat(key) is not None else ALL
        self._select_cat(self.cat_key)
        self.channels = channels_for(self.conn, self.cat_key)
        idx = self._index_of(playing["id"]) if playing is not None else None
        self.focus_index = idx or 0
        self.row_offset = max(0, self.focus_index - 1)
        self.cursor_ts = now
        self.view_start = floor_slot(now)
        self.zone = "grid" if self.channels else "cats"
        self.rail_rev.set_reveal_child(False)
        self.cats_rev.set_reveal_child(self.zone == "cats")
        self._land_on_row()
        self._update_pip()
        self.render()
        self.restore_focus()

    def close(self):
        if not self._open:
            return
        self._open = False
        for attr in ("_tick_timer", "_cat_timer"):
            if getattr(self, attr):
                GLib.source_remove(getattr(self, attr))
                setattr(self, attr, 0)
        if self.popup.is_open():
            self.popup.close()
        root = self.get_root()
        if root is not None and contains(self, root.get_focus()):
            root.set_focus(None)
        set_layer_focusable(self, False)
        self.set_reveal_child(False)
        self._on_closed()

    def reload(self):
        """Playlists / guide data changed."""
        if not self._open:
            return
        self._reset_cache()
        self.cat_store.splice(0, self.cat_store.get_n_items(), live_category_items(self.conn))
        if self._find_cat(self.cat_key) is None:
            self.cat_key = ALL
        self._select_cat(self.cat_key)
        cid = self._focused_channel_id()
        self.channels = channels_for(self.conn, self.cat_key)
        idx = self._index_of(cid) if cid is not None else None
        self.focus_index = min(idx if idx is not None else self.focus_index, max(0, len(self.channels) - 1))
        if self.zone == "grid" and not self.channels:
            self.zone = "cats"
        self._land_on_row()
        self.render()
        if not self.popup.is_open():
            self.restore_focus()

    def set_playing(self):
        """The playing channel changed: refresh highlights and the PiP placeholder."""
        if self._open:
            self._epoch += 1
            self._update_pip()
            self.render()
            self.restore_focus()

    def _reset_cache(self):
        self._rows.clear()
        self._widgets.clear()
        self._epoch += 1

    def _tick(self):
        self._epoch += 1   # live/past states and the now line move with the clock
        self.render()
        if self.zone == "grid" and not self.popup.is_open():
            self.restore_focus()
        return GLib.SOURCE_CONTINUE

    def _update_pip(self):
        playing, mode = self._get_playing()
        self.pip_idle.set_visible(playing is None or mode not in ("live", "catchup"))

    # -- data helpers --------------------------------------------------------- #

    def _find_cat(self, key) -> int | None:
        for i in range(self.cat_store.get_n_items()):
            if self.cat_store.get_item(i).key == key:
                return i
        return None

    def _select_cat(self, key):
        i = self._find_cat(key)
        if i is not None:
            self.cat_sel.set_selected(i)

    def _cat_pos(self) -> int:
        p = self.cat_sel.get_selected()
        return 0 if p == Gtk.INVALID_LIST_POSITION else p

    def _index_of(self, channel_id) -> int | None:
        for i, ch in enumerate(self.channels):
            if ch["id"] == channel_id:
                return i
        return None

    def _focused_channel_id(self):
        return self.channels[self.focus_index]["id"] if 0 <= self.focus_index < len(self.channels) else None

    def row(self, index: int) -> GuideRow:
        ch = self.channels[index]
        r = self._rows.get(ch["id"])
        if r is None:
            if len(self._rows) > 400:
                self._rows.clear()
            r = self._rows[ch["id"]] = build_row(self.conn, ch, self.lo, time.time())
        return r

    def focused(self) -> tuple[GuideRow, Block] | None:
        if not self.channels:
            return None
        r = self.row(self.focus_index)
        return r, r.blocks[self.focus_block]

    # -- cursor / scrolling ----------------------------------------------------- #

    def _visible_rows(self) -> int:
        return self.canvas.n_rows or 8

    def _land_on_row(self):
        """Pick the block at the time cursor on the focused row and make it visible."""
        if not self.channels:
            return
        now = time.time()
        r = self.row(self.focus_index)
        self.focus_block = max(r.index_at(self.cursor_ts), r.first_focusable(now))
        b = r.blocks[self.focus_block]
        if b.end <= self.view_start or b.start >= self.view_start + SPAN:
            self.view_start = max(floor_slot(b.start), r.view_floor(now), self.lo)
        self._keep_start_visible(b)
        self._keep_row_visible()

    def _keep_start_visible(self, b: Block):
        while b.start + min(b.end - b.start, SLOT) > self.view_start + SPAN:
            self.view_start += SLOT

    def _keep_row_visible(self):
        n = self._visible_rows()
        total = len(self.channels)
        margin = 1 if n > 3 else 0
        if self.focus_index < self.row_offset + margin:
            self.row_offset = self.focus_index - margin
        elif self.focus_index > self.row_offset + n - 1 - margin:
            self.row_offset = self.focus_index - n + 1 + margin
        self.row_offset = max(0, min(self.row_offset, max(0, total - n)))

    def _on_rows_changed(self, _n: int):
        if self._open:
            self._keep_row_visible()
            self.render()
            if not self.popup.is_open():
                self.restore_focus()

    def move_row(self, step: int):
        if not self.channels:
            return
        self.focus_index = max(0, min(len(self.channels) - 1, self.focus_index + step))
        self._land_on_row()
        self.render()

    def move_block(self, step: int) -> bool:
        """``False`` when ◀ runs off the row's first reachable block."""
        now = time.time()
        r = self.row(self.focus_index)
        i = self.focus_block + step
        if step < 0 and i < r.first_focusable(now):
            return False
        if not 0 <= i < len(r.blocks):
            return True
        b = r.blocks[i]
        self.focus_block = i
        if step < 0:
            target = max(floor_slot(b.start), r.view_floor(now), self.lo)
            if target < self.view_start:
                self.view_start = target
        else:
            self._keep_start_visible(b)
        self.cursor_ts = max(b.start, self.view_start)
        self.render()
        return True

    # -- rendering ------------------------------------------------------------- #

    def render(self):
        if not self._open:
            return
        now = time.time()
        playing, mode = self._get_playing()
        playing_id = playing["id"] if playing is not None and mode in ("live", "catchup") else None
        n = self._visible_rows()
        rows = []
        self._rendered = {}
        for idx in range(self.row_offset, min(len(self.channels), self.row_offset + n)):
            cell, blocks = self._row_widgets(idx, now, playing_id)
            (cell.add_css_class if idx == self.focus_index and self.zone == "grid"
             else cell.remove_css_class)("focus-row")
            rows.append((cell, [(btn, s, e) for btn, s, e, _i in blocks]))
            for btn, _s, _e, bi in blocks:
                self._rendered[(idx, bi)] = btn
        if not self.channels:
            empty = ("No channels in this category" if db.list_playlists(self.conn)
                     else "No playlists yet\n\nPress ◀ twice → Settings to add one")
        else:
            empty = ""
        self.canvas.set_content(self.view_start, now, rows, empty)
        self.clock.set_label(time.strftime("%a %d %b  %H:%M"))
        self._update_header(now)
        self._update_hints()

    def _row_widgets(self, idx: int, now: float, playing_id):
        ch = self.channels[idx]
        key = (self.view_start, self._epoch, idx + 1)
        cached = self._widgets.get(ch["id"])
        if cached is not None and cached[0] == key:
            return cached[1], cached[2]
        r = self.row(idx)
        cell = self._make_cell(ch, idx + 1, ch["id"] == playing_id)
        vs, ve = self.view_start, self.view_start + SPAN
        blocks = []
        lo_i = r.index_at(vs)
        for bi in range(lo_i, len(r.blocks)):
            b = r.blocks[bi]
            if b.start >= ve:
                break
            if b.end <= vs:
                continue
            blocks.append((self._make_block(r, b, idx, bi, now), b.start, b.end, bi))
        if len(self._widgets) > 120:
            self._widgets.clear()
        self._widgets[ch["id"]] = (key, cell, blocks)
        return cell, blocks

    def _make_cell(self, ch, number: int, playing: bool) -> Gtk.Widget:
        cell = Gtk.Box(spacing=10)
        cell.add_css_class("epg-chan")
        if playing:
            cell.add_css_class("playing")
        num = label(str(number), "epg-chan-num", xalign=1.0, ellipsize=False)
        num.set_size_request(40, -1)
        cell.append(num)
        logo = logo_picture(64, 38)
        logo.set_valign(Gtk.Align.CENTER)
        self.logos.set_picture(logo, ch["logo_url"])
        cell.append(logo)
        name = label(ch["name"], "epg-chan-name", hexpand=True)
        cell.append(name)
        if ch["catchup_days"]:
            badge = Gtk.Image.new_from_icon_name("document-open-recent-symbolic")
            badge.add_css_class("catchup-badge")
            badge.set_tooltip_text(f'{ch["catchup_days"]}-day catch-up')
            cell.append(badge)
        return cell

    def _make_block(self, r: GuideRow, b: Block, idx: int, bi: int, now: float) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        clipped = b.start < self.view_start
        title = ("‹ " if clipped else "") + b.title
        if b.end <= now and r.in_archive(b, now):
            title = "↺ " + title
        box.append(label(title, "epg-prog-title"))
        if b.prog is not None:
            box.append(label(f"{fmt_time(b.real_start)} – {fmt_time(b.real_end)}", "epg-prog-time"))
        btn = Gtk.Button(child=box)
        btn.add_css_class("epg-prog")
        btn.add_css_class("live" if b.is_live(now) else "past" if b.end <= now else "future")
        if b.prog is None:
            btn.add_css_class("gap")
        if r.catchup_days:
            btn.add_css_class("catchup")
        btn.connect("clicked", lambda _b, i=idx, j=bi: self._pointer_block(i, j))
        return btn

    def _update_header(self, now: float):
        f = self.focused()
        if f is None or self.zone == "rail":
            item = self.cat_store.get_item(self._cat_pos()) if self.cat_store.get_n_items() else None
            self.title.set_label(item.title if item is not None else "TV Guide")
            self.chip.set_visible(False)
            self.meta.set_label(f"{len(self.channels)} channels" if self.channels else "")
            self.chan_lbl.set_label("")
            self.desc.set_label("")
            return
        r, b = f
        self.title.set_label(b.title)
        s, e = b.real_start, b.real_end
        mins = max(1, round((e - s) / 60))
        meta = f"{fmt_day(s, int(now))}  {fmt_time(s)} – {fmt_time(e)}  ·  {mins} min"
        if b.is_live(now):
            chip, css = "LIVE", "live"
            meta += f"  ·  {max(0, int(e - now + 59) // 60)} min left"
        elif b.end <= now:
            chip, css = ("CATCH-UP", "catchup") if r.in_archive(b, now) else ("ENDED", "")
        else:
            chip, css = "UPCOMING", ""
            meta += f"  ·  starts in {_fmt_wait(s - now)}"
        self.chip.set_label(chip)
        self.chip.set_css_classes(["epg-chip"] + ([css] if css else []))
        self.chip.set_visible(True)
        self.meta.set_label(meta)
        self.chan_lbl.set_label(f'{self.focus_index + 1}   {r.channel["name"]}')
        self.desc.set_label(b.description or "")

    def _update_hints(self):
        hints = {
            "grid": "▲▼ Channel   ◀▶ Time   OK Watch   Hold OK Synopsis   ◀ at start: Categories   BACK Live TV",
            "cats": "▲▼ Category   ▶ / OK Guide   ◀ Menu   BACK Live TV",
            "rail": "▲▼ Select   OK Open   ▶ Categories   BACK Live TV",
        }
        self.hints.set_label(hints[self.zone])

    # -- focus -------------------------------------------------------------------- #

    def restore_focus(self) -> bool:
        if not self._open:
            return False
        if self.popup.is_open():
            return self.popup.restore_focus()
        if self.zone == "grid" and self.channels:
            btn = self._rendered.get((self.focus_index, self.focus_block))
            if btn is None:
                self._land_on_row()
                self.render()
                btn = self._rendered.get((self.focus_index, self.focus_block))
            if btn is not None:
                btn.grab_focus()
        elif self.zone == "rail":
            self.nav.restore_focus()
        else:
            self.zone = "cats"
            if self.cat_store.get_n_items():
                focus_list_item(self.cat_view, self._cat_pos())
        return True

    def _go(self, zone: str):
        self.zone = zone
        self.rail_rev.set_reveal_child(zone == "rail")
        self.cats_rev.set_reveal_child(zone in ("cats", "rail"))
        self.render()
        self.restore_focus()

    # -- input ----------------------------------------------------------------------- #

    def handle(self, a: Action, digit: int | None = None) -> bool:
        """Owns all navigation while open; ``False`` only for volume/mute/tracks."""
        if self.popup.is_open():
            return self.popup.handle(a)
        if a in (Action.BACK, Action.GUIDE):
            self._on_fullscreen()
            return True
        return getattr(self, f"_handle_{self.zone}")(a)

    def _handle_grid(self, a: Action) -> bool:
        if a in (Action.DPAD_UP, Action.DPAD_DOWN):
            self.move_row(-1 if a is Action.DPAD_UP else 1)
        elif a in (Action.CH_UP, Action.CH_DOWN):
            self.move_row((-1 if a is Action.CH_UP else 1) * max(1, self._visible_rows() - 1))
        elif a in (Action.DPAD_LEFT, Action.DPAD_RIGHT):
            if not self.channels or not self.move_block(-1 if a is Action.DPAD_LEFT else 1):
                self._go("cats")
                return True
        elif a is Action.OK_SHORT:
            self._activate()
            return True
        elif a in (Action.OK_LONG, Action.INFO):
            self._synopsis()
            return True
        elif a is Action.DIGIT:
            return True
        else:
            return False
        self.restore_focus()
        return True

    def _handle_cats(self, a: Action) -> bool:
        n = self.cat_store.get_n_items()
        if a in (Action.DPAD_UP, Action.DPAD_DOWN, Action.CH_UP, Action.CH_DOWN):
            step = {Action.DPAD_UP: -1, Action.DPAD_DOWN: 1, Action.CH_UP: -8, Action.CH_DOWN: 8}[a]
            pos = max(0, min(n - 1, self._cat_pos() + step))
            if n and pos != self._cat_pos():
                self.cat_sel.set_selected(pos)
                self.restore_focus()
                self._schedule_category(self.cat_store.get_item(pos).key)
        elif a in (Action.DPAD_RIGHT, Action.OK_SHORT, Action.OK_LONG):
            self._flush_category()
            if self.channels:
                self._go("grid")
        elif a is Action.DPAD_LEFT:
            self._go("rail")
        elif a in (Action.INFO, Action.DIGIT):
            pass
        else:
            return False
        return True

    def _handle_rail(self, a: Action) -> bool:
        if a in (Action.DPAD_UP, Action.DPAD_DOWN):
            self.nav.move(-1 if a is Action.DPAD_UP else 1)
        elif a is Action.DPAD_RIGHT:
            self._go("cats")
        elif a in (Action.OK_SHORT, Action.OK_LONG):
            self.nav.activate_current()
        elif a in (Action.DPAD_LEFT, Action.CH_UP, Action.CH_DOWN, Action.INFO, Action.DIGIT):
            pass
        else:
            return False
        return True

    def _nav(self, key: str):
        if key == "guide":
            self._go("cats")
        else:
            self._on_nav(key)

    # -- categories ------------------------------------------------------------------- #

    def _schedule_category(self, key):
        if self._cat_timer:
            GLib.source_remove(self._cat_timer)

        def fire():
            self._cat_timer = 0
            self._show_category(key)
            return GLib.SOURCE_REMOVE
        self._cat_timer = GLib.timeout_add(CATEGORY_DEBOUNCE_MS, fire)

    def _flush_category(self):
        if self._cat_timer:
            GLib.source_remove(self._cat_timer)
            self._cat_timer = 0
            self._show_category(self.cat_store.get_item(self._cat_pos()).key)

    def _show_category(self, key):
        self.cat_key = key
        self.channels = channels_for(self.conn, key)
        playing, _mode = self._get_playing()
        idx = self._index_of(playing["id"]) if playing is not None else None
        self.focus_index = idx or 0
        self.row_offset = max(0, self.focus_index - 1)
        self._land_on_row()
        self.render()

    def _pointer_category(self, pos: int):  # mouse/touch fallback
        self.cat_sel.set_selected(pos)
        self._show_category(self.cat_store.get_item(pos).key)
        self._go("cats")

    # -- actions ---------------------------------------------------------------------- #

    def _pointer_block(self, idx: int, bi: int):  # mouse/touch fallback
        self.focus_index, self.focus_block = idx, bi
        self.zone = "grid"
        self._activate()

    def _activate(self):
        f = self.focused()
        if f is None:
            return
        r, b = f
        now = time.time()
        ch = r.channel
        if b.is_live(now):
            playing, mode = self._get_playing()
            if playing is not None and playing["id"] == ch["id"] and mode == "live":
                self._on_fullscreen()
            else:
                self._tune(ch)
        elif b.end <= now:
            self._catchup(r, b, now)
        else:
            self._toast(f'“{b.title}” starts {fmt_day(b.real_start, int(now)).lower()} at '
                        f'{fmt_time(b.real_start)} — hold OK for details')

    def _tune(self, ch):
        self._on_tune(ch, self.focus_index + 1, self.cat_key, self.channels)

    def _catchup(self, r: GuideRow, b: Block, now: float):
        ch = r.channel
        if not r.catchup_days:
            self._toast(f'Catch-up isn’t available on {ch["name"]}')
        elif not r.in_archive(b, now):
            self._toast(f'Older than {ch["name"]}’s {r.catchup_days}-day archive')
        else:
            self._on_catchup(ch, b.real_start, b.real_end, b.title)

    def _synopsis(self):
        f = self.focused()
        if f is None:
            return
        r, b = f
        now = time.time()
        ch = r.channel
        s, e = b.real_start, b.real_end
        sub = (f'{self.focus_index + 1}  ·  {ch["name"]}  ·  {fmt_day(s, int(now))} '
               f'{fmt_time(s)} – {fmt_time(e)}  ·  {max(1, round((e - s) / 60))} min')
        actions = []
        if b.is_live(now):
            actions.append(PopupAction("Watch live", lambda: self._tune(ch), "media-playback-start-symbolic"))
        else:
            if b.end <= now and r.in_archive(b, now):
                actions.append(PopupAction("Play from start (catch-up)", lambda: self._catchup(r, b, time.time()),
                                           "document-open-recent-symbolic"))
            actions.append(PopupAction(f'Watch {ch["name"]} live', lambda: self._tune(ch),
                                       "video-display-symbolic"))
        title = b.title
        if b.real_start > now and self._on_remind is not None:
            has = db.has_reminder(self.conn, ch["id"], int(s))
            actions.append(PopupAction("Remove reminder" if has else "Remind me",
                                       lambda: self._on_remind(ch, title, int(s), int(e)),
                                       "alarm-symbolic"))
        if e > now and self._on_record is not None:
            rec = db.recording_for(self.conn, ch["id"], int(max(s, now)))
            label_ = ("Stop recording" if rec["status"] == "recording" else "Cancel recording") if rec \
                else ("Record" if b.real_start > now else "Record now")
            actions.append(PopupAction(label_, lambda: self._on_record(ch, title, int(s), int(e)),
                                       "media-record-symbolic"))
        actions.append(PopupAction("Close", None, "window-close-symbolic"))
        self.popup.open(b.title, sub, b.description or "No description available.", actions)


def _fmt_wait(seconds: float) -> str:
    m = max(1, int(seconds + 59) // 60)
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min" if h < 24 else f"{h // 24} d {h % 24} h"
