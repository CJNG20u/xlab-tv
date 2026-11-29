"""TiviMate-style left drawer: nav rail · categories · channels, driven only by the D-pad.

Focus model
-----------
The drawer owns every arrow key while it is open and moves focus itself
(``ListView.scroll_to(..., FOCUS)`` / ``grab_focus``) between explicit zones::

    rail  ◀─  cats  ◀─▶  chans
                          ▲
              search: entry ▲▼ on-screen keyboard ▼ results (chans)

Arrow keys are never handed to GTK's own focus traversal, so focus can't leak
out of the panel; when the drawer hides it first moves focus out and then
makes itself unfocusable, so nothing hidden can keep (or later grab) focus.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

from .. import db  # noqa: E402
from ..remote_input import Action  # noqa: E402
from .common import (LogoCache, contains, fmt_time, focus_list_item, label, logo_picture,  # noqa: E402
                     now_next, progress, set_layer_focusable)

log = logging.getLogger(__name__)

AUTOHIDE_S = 10
PAGE = 8                 # rows moved by CH_UP / CH_DOWN inside a list
CATEGORY_DEBOUNCE_MS = 140
FAVORITES = "__favorites__"
ALL = "__all__"
GROUP_PREFIX = "g:"        # custom group keys: "g:<custom_groups.id>"

NAV_ITEMS = (
    ("search", "Search", "system-search-symbolic"),
    ("profiles", "Profiles", "avatar-default-symbolic"),
    ("guide", "TV Guide", "x-office-calendar-symbolic"),
    ("movies", "Movies", "video-x-generic-symbolic"),
    ("series", "Series", "view-grid-symbolic"),
    ("mylist", "My List", "starred-symbolic"),
    ("recordings", "Recordings", "media-record-symbolic"),
    ("settings", "Settings", "emblem-system-symbolic"),
)

OSK_ROWS = ("1234567890", "abcdefghij", "klmnopqrst", "uvwxyz&-'.")
OSK_SPECIAL = (("space", "Space", 4), ("backspace", "⌫", 3), ("clear", "Clear", 3))

CSS = """
.drawer { background-color: rgba(11, 14, 20, 0.92); padding: 22px 0 18px 0; }
.drawer-col { padding: 0 14px; }
.drawer-col.cats { border-right: 1px solid alpha(#E8ECF4, 0.07); }
.drawer-col.dim { opacity: 0.55; }
.drawer-col.dim listview > row:selected { background-color: alpha(#1E90FF, 0.14); }
.drawer-title { font-size: 15px; font-weight: 700; letter-spacing: 2px; color: alpha(#E8ECF4, 0.55); }
.drawer-heading { font-size: 24px; font-weight: 800; }
.drawer-count { font-size: 15px; color: alpha(#E8ECF4, 0.5); }
.drawer-hints { font-size: 14px; color: alpha(#E8ECF4, 0.45); padding: 10px 14px 0 14px; }
.drawer-empty { font-size: 19px; color: alpha(#E8ECF4, 0.5); }

listview.drawer-list { background: transparent; }
listview.drawer-list > row { padding: 4px 12px; margin: 2px 4px; }
listview.drawer-list > row:selected { background-color: alpha(#ffffff, 0.06); }
listview.drawer-list > row:focus { transform: scale(1.02); }
listview.cat-list > row { min-height: 52px; }
listview.chan-list > row { min-height: 74px; }

.cat-name { font-size: 20px; }
.cat-sub, .cat-count { font-size: 14px; color: alpha(#E8ECF4, 0.5); font-feature-settings: "tnum"; }

.chan-row .ch-num { font-size: 18px; color: alpha(#E8ECF4, 0.5); font-feature-settings: "tnum"; }
.chan-row .ch-name { font-size: 20px; font-weight: 700; }
.chan-row .ch-now { font-size: 15px; color: alpha(#E8ECF4, 0.62); }
.chan-row.playing .ch-name, .chan-row.playing .ch-num { color: #1E90FF; }
.chan-row .playing-icon { color: #1E90FF; opacity: 0; }
.chan-row.playing .playing-icon { opacity: 1; }
.logo-frame { background-color: alpha(#ffffff, 0.05); border-radius: 8px; padding: 3px; }
progressbar.ch-progress trough { min-height: 4px; background-color: alpha(#ffffff, 0.12); }
progressbar.ch-progress progress { min-height: 4px; background-color: #1E90FF; }
.fav-star { color: #FFC83D; }

.nav-rail { padding: 0 10px 0 18px; border-right: 1px solid alpha(#E8ECF4, 0.07); }
.nav-rail button { padding: 10px 16px; min-width: 180px; }
.nav-rail button label { font-size: 20px; }
.nav-brand { font-size: 26px; font-weight: 800; margin: 0 0 18px 8px; }

.search-box { margin-bottom: 10px; }
.search-box entry { font-size: 22px; min-height: 48px; }
.osk button { min-height: 44px; min-width: 44px; padding: 0; font-size: 19px; font-weight: 600;
              background-color: alpha(#ffffff, 0.07); }

.chan-menu { background-color: rgba(16, 20, 28, 0.97); border-radius: 18px; padding: 22px;
             border: 1px solid alpha(#E8ECF4, 0.12); box-shadow: 0 12px 48px rgba(0,0,0,0.6); }
.chan-menu .menu-title { font-size: 24px; font-weight: 800; }
.chan-menu .menu-sub { font-size: 15px; color: alpha(#E8ECF4, 0.55); }
.chan-menu button { padding: 10px 18px; }
.chan-menu button label { font-size: 20px; }
.chan-menu button:disabled { opacity: 0.4; }
.chan-menu .info-key { font-size: 15px; color: alpha(#E8ECF4, 0.5); }
.chan-menu .info-val { font-size: 17px; }
.chan-menu .info-desc { font-size: 16px; color: alpha(#E8ECF4, 0.75); }
"""


# Set by the window while a restricted (kids) profile is active: locked groups and
# playlists then disappear from every list instead of asking for the PIN.
RESTRICTED = False


def _visible(conn, rows) -> list:
    if not RESTRICTED:
        return rows
    locked = db.locked_category_ids(conn)
    locked_pl = {r[0] for r in conn.execute("SELECT id FROM playlists WHERE locked=1")}
    return [r for r in rows if r["category_id"] not in locked and r["playlist_id"] not in locked_pl]


def channels_for(conn, key) -> list:
    """Live channels shown for a category key (``FAVORITES``, ``ALL`` or a category id)."""
    return _visible(conn, _channels_for(conn, key))


def _channels_for(conn, key) -> list:
    if key == FAVORITES:
        return [c for c in db.list_favorites(conn) if c["stream_type"] == "live"]
    if key == ALL or key is None:
        return db.list_live_channels(conn)
    if isinstance(key, str) and key.startswith(GROUP_PREFIX):
        return db.group_channels(conn, int(key[len(GROUP_PREFIX):]))
    return db.list_channels(conn, key)


_focus_row = focus_list_item


# --------------------------------------------------------------------------- #
# List models
# --------------------------------------------------------------------------- #

class CategoryItem(GObject.Object):
    def __init__(self, key, title: str, subtitle: str | None, count: int):
        super().__init__()
        self.key, self.title, self.subtitle, self.count = key, title, subtitle, count


class ChannelItem(GObject.Object):
    """A row in the channel list. Search results reuse it for every kind of match:
    ``kind`` is ``live`` (channel), ``program`` (a guide show on ``channel``),
    ``vod`` or ``series``; ``note`` replaces the now-playing line."""

    def __init__(self, channel, number: int, kind: str = "live", note: str | None = None):
        super().__init__()
        self.channel = channel
        self.number = number
        self.kind = kind
        self.note = note
        self._epg = (None, None)
        self._epg_until = 0

    def epg(self, conn, now: int):
        """Now/next, cached until the current programme ends (so binds stay cheap)."""
        if now >= self._epg_until:
            cur, nxt = now_next(conn, self.channel, now)
            self._epg = (cur, nxt)
            edge = cur["end_ts"] if cur else (nxt["start_ts"] if nxt else now + 600)
            self._epg_until = min(edge, now + 600)
        return self._epg


def _when(start_ts: int, end_ts: int, now: int) -> str:
    if start_ts <= now < end_ts:
        return "Now"
    day = time.localtime(start_ts)
    today = time.localtime(now)
    clock = fmt_time(start_ts)
    if day.tm_yday == today.tm_yday and day.tm_year == today.tm_year:
        return clock
    return time.strftime("%a ", day) + clock


def universal_search(conn, text: str, limit: int = 120) -> list[ChannelItem]:
    """Channels, then shows in the guide (airing now or later), then movies and series."""
    now = int(time.time())
    items: list[ChannelItem] = []
    for i, ch in enumerate(_visible(conn, db.search_channels(conn, text, limit=limit, stream_type="live")), 1):
        items.append(ChannelItem(ch, i))

    # Guide matches: show each programme on the first visible channel carrying its EPG id.
    seen: set[tuple[int, int]] = set()
    by_epg: dict[str, object] = {}
    for p in db.search_programs(conn, text, limit=limit, from_ts=now):
        epg_id = p["channel_epg_id"]
        if epg_id not in by_epg:
            by_epg[epg_id] = conn.execute(
                "SELECT * FROM channels WHERE epg_channel_id=? AND stream_type='live' AND hidden=0 "
                "ORDER BY position LIMIT 1", (epg_id,)).fetchone()
        ch = by_epg[epg_id]
        if ch is not None and not _visible(conn, [ch]):
            ch = None
        if ch is None or (ch["id"], p["start_ts"]) in seen:
            continue
        seen.add((ch["id"], p["start_ts"]))
        items.append(ChannelItem(ch, 0, "program",
                                 f'{_when(p["start_ts"], p["end_ts"], now)}  {p["title"]}  ·  {ch["name"]}'))

    for kind, label_ in (("vod", "Movie"), ("series", "Series")):
        for row in _visible(conn, db.search_channels(conn, text, limit=limit // 2, stream_type=kind)):
            items.append(ChannelItem(row, 0, kind, label_))
    return items


def live_category_items(conn) -> list[CategoryItem]:
    """Favorites, All Channels, then every visible live category (shared with the TV Guide)."""
    counts = db.live_category_counts(conn)
    playlists = db.list_playlists(conn)
    multi = len(playlists) > 1
    favs = sum(1 for c in db.list_favorites(conn) if c["stream_type"] == "live")
    items = [CategoryItem(FAVORITES, "★ Favorites", None, favs),
             CategoryItem(ALL, "All Channels", None, sum(counts.values()))]
    for g in db.list_groups(conn):
        items.append(CategoryItem(f"{GROUP_PREFIX}{g['id']}", g["name"], "My group", g["count"]))
    locked = db.locked_category_ids(conn)
    for pl in playlists:
        if RESTRICTED and pl["locked"]:
            continue
        for cat in db.list_categories(conn, pl["id"], "live"):
            if cat["id"] in locked and RESTRICTED:
                continue
            title = ("🔒 " if cat["id"] in locked else "") + cat["name"]
            items.append(CategoryItem(cat["id"], title, pl["name"] if multi else None,
                                      counts.get(cat["id"], 0)))
    return items


class CategoryRowWidget(Gtk.Box):
    def __init__(self):
        super().__init__(spacing=10)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
        self.name = label("", "cat-name")
        self.sub = label("", "cat-sub")
        text.append(self.name)
        text.append(self.sub)
        self.append(text)
        self.count = label("", "cat-count", ellipsize=False)
        self.count.set_valign(Gtk.Align.CENTER)
        self.append(self.count)

    def bind(self, item: CategoryItem):
        self.name.set_label(item.title)
        self.sub.set_label(item.subtitle or "")
        self.sub.set_visible(bool(item.subtitle))
        self.count.set_label(str(item.count))


class ChannelRowWidget(Gtk.Box):
    def __init__(self, logos: LogoCache):
        super().__init__(spacing=14)
        self.add_css_class("chan-row")
        self.logos = logos
        self.item: ChannelItem | None = None

        self.num = label("", "ch-num", xalign=1.0, ellipsize=False)
        self.num.set_size_request(52, -1)
        self.append(self.num)
        frame = Gtk.Box(valign=Gtk.Align.CENTER)
        frame.add_css_class("logo-frame")
        self.logo = logo_picture(72, 42)
        frame.append(self.logo)
        self.append(frame)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True,
                       valign=Gtk.Align.CENTER)
        self.name = label("", "ch-name")
        self.now = label("", "ch-now")
        self.bar = Gtk.ProgressBar()
        self.bar.add_css_class("ch-progress")
        for w in (self.name, self.now, self.bar):
            text.append(w)
        self.append(text)

        self.star = Gtk.Image.new_from_icon_name("starred-symbolic")
        self.star.add_css_class("fav-star")
        self.append(self.star)
        icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
        icon.add_css_class("playing-icon")
        self.append(icon)

    def bind(self, item: ChannelItem, conn, playing_id):
        self.item = item
        ch = item.channel
        self.num.set_label({"vod": "Movie", "series": "Series", "program": "Show"}.get(item.kind, str(item.number)))
        self.name.set_label(ch["name"])
        self.star.set_visible(bool(ch["is_favorite"]))
        self.logos.set_picture(self.logo, ch["logo_url"])
        self.set_playing(playing_id)
        self.refresh(conn, int(time.time()))

    def set_playing(self, playing_id):
        if self.item is not None and self.item.channel["id"] == playing_id:
            self.add_css_class("playing")
        else:
            self.remove_css_class("playing")

    def refresh(self, conn, now: int):
        if self.item is None:
            return
        if self.item.note is not None:
            self.now.set_label(self.item.note)
            self.bar.set_visible(False)
            return
        cur, _nxt = self.item.epg(conn, now)
        self.now.set_label(f'{fmt_time(cur["start_ts"])}  {cur["title"]}' if cur else "No information")
        self.bar.set_visible(cur is not None)
        self.bar.set_fraction(progress(cur, now))

    def unbind(self):
        self.item = None
        self.logos.set_picture(self.logo, None)


# --------------------------------------------------------------------------- #
# Drawer
# --------------------------------------------------------------------------- #

class ChannelDrawer(Gtk.Revealer):
    """Callbacks (all required):

    ``on_tune(channel, number, key, rows)``  – play a channel; ``rows`` becomes the zap list
    ``on_menu(channel, number, page)``       – open the long-press popup (``page`` "menu"/"info")
    ``on_nav(name)``                         – rail item other than Search was activated
    ``get_playing() -> (channel|None, key)``
    ``is_blocked() -> bool``                 – a popup/dialog sits on top: don't auto-hide
    ``on_closed()``                          – drawer finished closing (focus already moved out)
    """

    def __init__(self, conn, logos: LogoCache, *, on_tune, on_menu, on_nav, get_playing,
                 is_blocked, on_closed, on_media=None, on_cat_menu=None):
        super().__init__(transition_type=Gtk.RevealerTransitionType.SLIDE_RIGHT,
                         transition_duration=200, halign=Gtk.Align.START, valign=Gtk.Align.FILL,
                         reveal_child=False)
        self.conn = conn
        self.logos = logos
        self._on_tune, self._on_menu, self._on_nav = on_tune, on_menu, on_nav
        self._on_media = on_media     # (row) -> open a movie / series found by search
        self._on_cat_menu = on_cat_menu   # (key, title) -> group options (hold OK on a category)
        self._get_playing, self._is_blocked, self._on_closed = get_playing, is_blocked, on_closed

        self.zone = "chans"           # rail | cats | chans | osk | entry
        self.cat_key = ALL            # category whose channels are listed (outside search)
        self._chan_pos = 0
        self._rail_pos = 0
        self._osk_rc = (1, 0)
        self._searching = False
        self._open = False
        self._hide_timer = 0
        self._tick_timer = 0
        self._cat_timer = 0
        self._bound: set[ChannelRowWidget] = set()

        self._build()
        set_layer_focusable(self, False)

    # -- construction ------------------------------------------------------- #

    def _build(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.add_css_class("drawer")
        panel = Gtk.Box(vexpand=True)
        outer.append(panel)
        self.hints = label("", "drawer-hints", ellipsize=False)
        outer.append(self.hints)
        self.set_child(outer)

        # Nav rail (revealed by ◀ from the categories column)
        rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        rail.add_css_class("nav-rail")
        rail.append(label("xStreamLab", "nav-brand", ellipsize=False))
        self.rail_buttons = []
        for key, text, icon in NAV_ITEMS:
            box = Gtk.Box(spacing=14)
            box.append(Gtk.Image.new_from_icon_name(icon))
            box.append(label(text, ellipsize=False))
            b = Gtk.Button(child=box)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, k=key: self._activate_nav(k))
            rail.append(b)
            self.rail_buttons.append((key, b))
        self.rail = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_RIGHT,
                                 transition_duration=160, child=rail)
        panel.append(self.rail)

        # Categories
        self.cat_store = Gio.ListStore.new(CategoryItem)
        self.cat_sel = Gtk.SingleSelection(model=self.cat_store, autoselect=False, can_unselect=True)
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: li.set_child(CategoryRowWidget()))
        f.connect("bind", lambda _f, li: li.get_child().bind(li.get_item()))
        self.cat_view = Gtk.ListView(model=self.cat_sel, factory=f)
        self.cat_view.add_css_class("drawer-list")
        self.cat_view.add_css_class("cat-list")
        self.cat_view.connect("activate", lambda _v, pos: self._pointer_category(pos))
        self.cats_col = self._column("CATEGORIES", self.cat_view, 310)
        self.cats_col.add_css_class("cats")
        panel.append(self.cats_col)

        # Channels (+ search)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        col.add_css_class("drawer-col")
        col.set_size_request(620, -1)
        head = Gtk.Box(spacing=12)
        self.heading = label("", "drawer-heading", hexpand=True)
        self.count_lbl = label("", "drawer-count", ellipsize=False)
        self.count_lbl.set_valign(Gtk.Align.BASELINE_CENTER)
        self.clock = label("", "drawer-heading", ellipsize=False)
        for w in (self.heading, self.count_lbl, self.clock):
            head.append(w)
        col.append(head)

        self.search_rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
                                       transition_duration=160, child=self._build_search())
        col.append(self.search_rev)

        self.chan_store = Gio.ListStore.new(ChannelItem)
        self.chan_sel = Gtk.SingleSelection(model=self.chan_store, autoselect=False, can_unselect=True)
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: li.set_child(ChannelRowWidget(self.logos)))
        f.connect("bind", self._bind_channel)
        f.connect("unbind", self._unbind_channel)
        self.chan_view = Gtk.ListView(model=self.chan_sel, factory=f)
        self.chan_view.add_css_class("drawer-list")
        self.chan_view.add_css_class("chan-list")
        self.chan_view.connect("activate", lambda _v, pos: self._tune_at(pos))
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=self.chan_view)
        self.empty = label("", "drawer-empty", xalign=0.5, ellipsize=False, wrap=True,
                           justify=Gtk.Justification.CENTER, vexpand=True)
        self.chan_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.chan_stack.add_named(sw, "list")
        self.chan_stack.add_named(self.empty, "empty")
        col.append(self.chan_stack)
        self.chans_col = col
        panel.append(col)

    def _column(self, title: str, view: Gtk.ListView, width: int) -> Gtk.Box:
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        col.add_css_class("drawer-col")
        t = label(title, "drawer-title")
        t.set_margin_top(10)
        col.append(t)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=view)
        sw.set_size_request(width, -1)
        col.append(sw)
        return col

    def _build_search(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.add_css_class("search-box")
        self.entry = Gtk.SearchEntry(placeholder_text="Search channels", search_delay=180)
        self.entry.connect("search-changed", lambda *_: self._run_search())
        self.entry.connect("changed", lambda *_: self.poke())
        self.entry.connect("activate", lambda *_: self._entry_done())
        self.entry.connect("stop-search", lambda *_: self.exit_search())
        # Remote Back keys reach a focused text field untranslated (RemoteInput leaves typing
        # alone); Escape is covered by stop-search, XF86Back needs this.
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, kv, *_: kv == Gdk.KEY_Back and (self.exit_search() or True))
        self.entry.add_controller(keys)
        box.append(self.entry)

        grid = Gtk.Grid(row_spacing=6, column_spacing=6, column_homogeneous=True)
        grid.add_css_class("osk")
        self.osk: list[list[tuple[Gtk.Button, str]]] = []   # [row][col] -> (button, key); spans repeat
        for r, chars in enumerate(OSK_ROWS):
            row = []
            for c, ch in enumerate(chars):
                b = self._osk_button(ch.upper() if ch.isalpha() else ch, ch)
                grid.attach(b, c, r, 1, 1)
                row.append((b, ch))
            self.osk.append(row)
        row, c = [], 0
        for key, text, span in OSK_SPECIAL:
            b = self._osk_button(text, key)
            grid.attach(b, c, len(OSK_ROWS), span, 1)
            row.extend([(b, key)] * span)
            c += span
        self.osk.append(row)
        box.append(grid)
        return box

    def _osk_button(self, text: str, key: str) -> Gtk.Button:
        b = Gtk.Button(label=text)
        b.connect("clicked", lambda _b: self._osk_press(key))
        return b

    # -- open / close --------------------------------------------------------- #

    def is_open(self) -> bool:
        return self._open

    def open_category(self, key):
        """Open showing one category (e.g. ``FAVORITES``) instead of the playing one."""
        self.open()
        if self._find_cat(key) is None:
            return
        self.cat_key = key
        self._select_cat(key)
        self._load_channels(key)
        self._chan_pos = 0
        self.zone = "chans" if self.chan_store.get_n_items() else "cats"
        self.restore_focus()

    def open(self, zone: str = "chans"):
        if self._open:
            self.poke()
            return
        self._open = True
        set_layer_focusable(self, True)
        self.set_reveal_child(True)
        playing, key = self._get_playing()
        self._reload_categories()
        self.cat_key = key if self._find_cat(key) is not None else ALL
        self._select_cat(self.cat_key)
        self._load_channels(self.cat_key)
        pos = self._index_of(playing["id"]) if playing is not None else None
        self._chan_pos = pos if pos is not None else 0
        self.zone = zone if self.chan_store.get_n_items() else "cats"
        self._tick()
        self._tick_timer = GLib.timeout_add_seconds(30, self._tick)
        self.poke()
        self.restore_focus()
        # Rows are created lazily on the first layout; focus again once they exist.
        GLib.idle_add(lambda: self._open and self.restore_focus() and False)

    def close(self):
        if not self._open:
            return
        self._open = False
        for attr in ("_hide_timer", "_tick_timer", "_cat_timer"):
            if getattr(self, attr):
                GLib.source_remove(getattr(self, attr))
                setattr(self, attr, 0)
        root = self.get_root()
        if root is not None and contains(self, root.get_focus()):
            root.set_focus(None)          # move focus out *before* hiding
        set_layer_focusable(self, False)
        self.rail.set_reveal_child(False)
        if self._searching:
            self._searching = False
            self.search_rev.set_reveal_child(False)
            self.entry.set_text("")
        self.set_reveal_child(False)
        self._on_closed()

    def poke(self):
        """Any remote input: restart the 10 s auto-hide countdown."""
        if self._hide_timer:
            GLib.source_remove(self._hide_timer)
        self._hide_timer = GLib.timeout_add_seconds(AUTOHIDE_S, self._autohide) if self._open else 0

    def _autohide(self):
        self._hide_timer = 0
        playing, _ = self._get_playing()
        if self._is_blocked() or playing is None:  # nothing behind us yet / popup on top
            self.poke()
        else:
            log.debug("drawer auto-hide")
            self.close()
        return GLib.SOURCE_REMOVE

    def _tick(self):
        self.clock.set_label(time.strftime("%H:%M"))
        now = int(time.time())
        for w in self._bound:
            w.refresh(self.conn, now)
        return GLib.SOURCE_CONTINUE

    # -- data ------------------------------------------------------------------ #

    def _reload_categories(self):
        items = live_category_items(self.conn)
        self.cat_store.splice(0, self.cat_store.get_n_items(), items)
        self._has_playlists = bool(db.list_playlists(self.conn))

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

    def _load_channels(self, key, rows=None, heading=None, items=None):
        if items is None:
            rows = channels_for(self.conn, key) if rows is None else rows
            items = [ChannelItem(ch, i) for i, ch in enumerate(rows, 1)]
        rows = items
        self.chan_store.splice(0, self.chan_store.get_n_items(), items)
        if heading is None:
            i = self._find_cat(key)
            heading = self.cat_store.get_item(i).title if i is not None else "Channels"
        self.heading.set_label(heading)
        n = len(rows)
        noun = "result" if self._searching else "channel"
        self.count_lbl.set_label(f"{n} {noun}{'s' * (n != 1)}")
        if n:
            self.chan_stack.set_visible_child_name("list")
        else:
            if self._searching:
                q = self.entry.get_text().strip()
                self.empty.set_label(f"Nothing matches “{q}”" if q else
                                     "Search channels, shows, movies and series")
            elif not self._has_playlists:
                self.empty.set_label("No playlists yet\n\nPress ◀ twice → Settings to add one")
            elif key == FAVORITES:
                self.empty.set_label("No favorites yet\n\nHold OK on a channel to add it")
            else:
                self.empty.set_label("No channels in this category")
            self.chan_stack.set_visible_child_name("empty")
        self._chan_pos = min(self._chan_pos, max(0, n - 1))
        self._update_hints()

    def _index_of(self, channel_id) -> int | None:
        for i in range(self.chan_store.get_n_items()):
            if self.chan_store.get_item(i).channel["id"] == channel_id:
                return i
        return None

    def reload(self):
        """Data changed (import, favorite, hidden channel): refresh in place, keep positions."""
        if not self._open:
            return
        focused_id = self._focused_channel_id()
        self._reload_categories()
        if self._find_cat(self.cat_key) is None:
            self.cat_key = ALL
        self._select_cat(self.cat_key)
        if self._searching:
            self._run_search()
        else:
            self._load_channels(self.cat_key)
        if focused_id is not None:
            i = self._index_of(focused_id)
            if i is not None:
                self._chan_pos = i
        if self.zone == "chans" and not self.chan_store.get_n_items():
            self.zone = "osk" if self._searching else "cats"
        if not self._is_blocked():
            self.restore_focus()

    def _focused_channel_id(self):
        if self._chan_pos < self.chan_store.get_n_items():
            return self.chan_store.get_item(self._chan_pos).channel["id"]
        return None

    def set_playing(self, channel_id):
        for w in self._bound:
            w.set_playing(channel_id)

    def _bind_channel(self, _f, li):
        w = li.get_child()
        playing, _ = self._get_playing()
        w.bind(li.get_item(), self.conn, playing["id"] if playing is not None else None)
        self._bound.add(w)

    def _unbind_channel(self, _f, li):
        w = li.get_child()
        w.unbind()
        self._bound.discard(w)

    # -- focus ------------------------------------------------------------------ #

    def restore_focus(self) -> bool:
        """Put focus back on the current zone's item. Safe to call any time."""
        if not self._open:
            return False
        if self.zone == "chans" and self.chan_store.get_n_items():
            self._chan_pos = max(0, min(self._chan_pos, self.chan_store.get_n_items() - 1))
            _focus_row(self.chan_view, self._chan_pos)
        elif self.zone == "rail":
            self.rail_buttons[self._rail_pos][1].grab_focus()
        elif self.zone == "osk":
            r, c = self._osk_rc
            self.osk[r][c][0].grab_focus()
        elif self.zone == "entry":
            self.entry.grab_focus()
            self.entry.set_position(-1)
        else:
            self.zone = "cats"
            if self.cat_store.get_n_items():
                _focus_row(self.cat_view, self._cat_pos())
        self.cats_col.set_css_classes(["drawer-col", "cats"] + (["dim"] if self.zone in ("chans", "osk", "entry", "rail") else []))
        self.chans_col.set_css_classes(["drawer-col"] + (["dim"] if self.zone in ("cats", "rail") else []))
        self._update_hints()
        return True

    def _go(self, zone: str):
        if zone != "rail" and self.rail.get_reveal_child():
            self.rail.set_reveal_child(False)
        self.zone = zone
        self.restore_focus()

    def _update_hints(self):
        hints = {
            "chans": "▲▼ Browse   OK Watch   Hold OK Options   ◀ Categories   BACK Close",
            "cats": "▲▼ Category   ▶ Channels   Hold OK Edit group   ◀ Menu   BACK Close",
            "rail": "▲▼ Select   OK Open   ▶ Back",
            "osk": "OK Type   ▼ Results   BACK Exit search",
            "entry": "▼ Keyboard   OK Results   BACK Exit search",
        }
        self.hints.set_label(hints.get(self.zone, ""))

    # -- input -------------------------------------------------------------- #

    def handle(self, action: Action, digit: int | None = None) -> bool:
        """Returns ``False`` for keys the window should handle (volume, digits…)."""
        self.poke()
        if action is Action.GUIDE:
            self.close()
            return True
        handler = getattr(self, f"_handle_{self.zone}")
        return handler(action, digit)

    def _handle_chans(self, a: Action, _d) -> bool:
        n = self.chan_store.get_n_items()
        if a in (Action.DPAD_UP, Action.DPAD_DOWN, Action.CH_UP, Action.CH_DOWN):
            step = {Action.DPAD_UP: -1, Action.DPAD_DOWN: 1, Action.CH_UP: -PAGE, Action.CH_DOWN: PAGE}[a]
            if self._searching and a is Action.DPAD_UP and self._chan_pos == 0:
                self._osk_rc = (len(self.osk) - 1, self._osk_rc[1])
                self._go("osk")
                return True
            if n:
                self._chan_pos = max(0, min(n - 1, self._chan_pos + step))
                self.restore_focus()
        elif a is Action.DPAD_LEFT:
            self._go("cats")
        elif a is Action.OK_SHORT:
            self._tune_at(self._chan_pos)
        elif a in (Action.OK_LONG, Action.INFO):
            if n:
                item = self.chan_store.get_item(self._chan_pos)
                if item.kind in ("vod", "series"):
                    self._tune_at(self._chan_pos)   # options live on the detail page
                else:
                    self._on_menu(item.channel, item.number, "menu" if a is Action.OK_LONG else "info")
        elif a is Action.BACK:
            if self._searching:
                self.exit_search()
            else:
                self.close()
        elif a is Action.DPAD_RIGHT:
            pass
        else:
            return False
        return True

    def _handle_cats(self, a: Action, _d) -> bool:
        n = self.cat_store.get_n_items()
        if a in (Action.DPAD_UP, Action.DPAD_DOWN, Action.CH_UP, Action.CH_DOWN):
            step = {Action.DPAD_UP: -1, Action.DPAD_DOWN: 1, Action.CH_UP: -PAGE, Action.CH_DOWN: PAGE}[a]
            pos = max(0, min(n - 1, self._cat_pos() + step))
            if n and pos != self._cat_pos():
                self.cat_sel.set_selected(pos)
                self.restore_focus()
                self._schedule_category(self.cat_store.get_item(pos).key)
        elif a is Action.OK_LONG and self._on_cat_menu is not None and n:
            item = self.cat_store.get_item(self._cat_pos())
            if item.key not in (FAVORITES, ALL):
                self._on_cat_menu(item.key, item.title)
            return True
        elif a in (Action.DPAD_RIGHT, Action.OK_SHORT, Action.OK_LONG):
            self._flush_category()
            if self.chan_store.get_n_items():
                playing, _ = self._get_playing()
                pos = self._index_of(playing["id"]) if playing is not None else None
                self._chan_pos = pos if pos is not None else 0
                self._go("chans")
        elif a is Action.DPAD_LEFT:
            self.rail.set_reveal_child(True)
            self._go("rail")
        elif a is Action.BACK:
            self.close()
        else:
            return False
        return True

    def _handle_rail(self, a: Action, _d) -> bool:
        if a in (Action.DPAD_UP, Action.DPAD_DOWN):
            self._rail_pos = max(0, min(len(self.rail_buttons) - 1,
                                        self._rail_pos + (-1 if a is Action.DPAD_UP else 1)))
            self.restore_focus()
        elif a in (Action.DPAD_RIGHT, Action.BACK):
            self._go("cats")
        elif a in (Action.OK_SHORT, Action.OK_LONG):
            self._activate_nav(self.rail_buttons[self._rail_pos][0])
        elif a in (Action.DPAD_LEFT, Action.CH_UP, Action.CH_DOWN):
            pass
        else:
            return False
        return True

    def _handle_osk(self, a: Action, d) -> bool:
        r, c = self._osk_rc
        if a is Action.DPAD_UP:
            if r == 0:
                self._go("entry")
                return True
            r -= 1
        elif a is Action.DPAD_DOWN:
            if r == len(self.osk) - 1:
                if self.chan_store.get_n_items():
                    self._chan_pos = 0
                    self._go("chans")
                return True
            r += 1
        elif a in (Action.DPAD_LEFT, Action.DPAD_RIGHT):
            row = self.osk[r]
            btn = row[c][0]
            step = -1 if a is Action.DPAD_LEFT else 1
            while 0 <= c + step < len(row) and row[c + step][0] is btn:  # skip a wide key's span
                c += step
            if 0 <= c + step < len(row):
                c += step
        elif a in (Action.OK_SHORT, Action.OK_LONG):
            key = self.osk[r][c][1]
            self._osk_press("clear" if a is Action.OK_LONG and key == "backspace" else key)
            return True
        elif a is Action.DIGIT and d is not None:
            self._osk_press(str(d))
            return True
        elif a is Action.BACK:
            self.exit_search()
            return True
        elif a in (Action.CH_UP, Action.CH_DOWN):
            return True
        else:
            return False
        self._osk_rc = (r, c)
        self.restore_focus()
        return True

    def _handle_entry(self, a: Action, _d) -> bool:
        # Keyboard arrows/Enter/Escape inside the entry go to GTK (see RemoteInput); what
        # reaches us here is ▲▼ from a keyboard and *everything* from HDMI-CEC.
        if a is Action.DPAD_DOWN:
            self._go("osk")
        elif a in (Action.DPAD_LEFT, Action.DPAD_RIGHT):   # CEC: move the caret ourselves
            pos = self.entry.get_position() + (-1 if a is Action.DPAD_LEFT else 1)
            self.entry.set_position(max(0, min(len(self.entry.get_text()), pos)))
        elif a in (Action.OK_SHORT, Action.OK_LONG):
            self._entry_done()
        elif a is Action.BACK:
            self.exit_search()
        elif a in (Action.DPAD_UP, Action.CH_UP, Action.CH_DOWN):
            pass
        else:
            return False
        return True

    # -- actions ------------------------------------------------------------------ #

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
        if self._searching:
            self._leave_search_ui()
        self.cat_key = key
        self._chan_pos = 0
        self._load_channels(key)

    def _pointer_category(self, pos: int):  # mouse/touch fallback
        self.cat_sel.set_selected(pos)
        self._show_category(self.cat_store.get_item(pos).key)
        self.zone = "cats"
        self.restore_focus()

    def _tune_at(self, pos: int):
        if pos >= self.chan_store.get_n_items():
            return
        item = self.chan_store.get_item(pos)
        ch = item.channel
        if item.kind in ("vod", "series"):
            if self._on_media is not None:
                self._on_media(ch)
            return
        if self._searching:
            # Zap within the channel's own group, like TiviMate does after a search.
            key = ch["category_id"] if ch["category_id"] is not None else ALL
            rows = channels_for(self.conn, key)
        else:
            key, rows = self.cat_key, [it.channel for it in self._items()]
        ids = [r["id"] for r in rows]
        number = ids.index(ch["id"]) + 1 if ch["id"] in ids else 0
        self._on_tune(ch, number, key, rows)

    def _items(self):
        return (self.chan_store.get_item(i) for i in range(self.chan_store.get_n_items()))

    def _activate_nav(self, key: str):
        if key == "search":
            self.enter_search()
        else:
            self._on_nav(key)

    # -- search ----------------------------------------------------------------- #

    def enter_search(self):
        self.rail.set_reveal_child(False)
        if not self._searching:
            self._searching = True
            self.search_rev.set_reveal_child(True)
            self.entry.set_text("")
            self._run_search()
        self._osk_rc = (1, 0)
        self._go("osk")

    def exit_search(self):
        if not self._searching:
            return
        self._leave_search_ui()
        self._chan_pos = 0
        self._load_channels(self.cat_key)
        playing, _ = self._get_playing()
        pos = self._index_of(playing["id"]) if playing is not None else None
        if pos is not None:
            self._chan_pos = pos
        self._go("chans" if self.chan_store.get_n_items() else "cats")

    def _leave_search_ui(self):
        self._searching = False
        root = self.get_root()
        if root is not None and contains(self.search_rev, root.get_focus()):
            root.set_focus(None)  # restore_focus() right after picks the new target
        self.search_rev.set_reveal_child(False)
        self.entry.set_text("")

    def _run_search(self):
        if not self._searching:
            return
        q = self.entry.get_text().strip()
        try:
            items = universal_search(self.conn, q) if q else []
        except Exception as e:  # malformed FTS query can't happen via fts_query, but be safe
            log.warning("search failed: %s", e)
            items = []
        self._chan_pos = 0
        self._load_channels(None, heading="Search", items=items)
        if self.zone == "chans" and not items:
            self._go("osk")

    def _osk_press(self, key: str):
        self.poke()
        text = self.entry.get_text()
        if key == "space":
            text += " "
        elif key == "backspace":
            text = text[:-1]
        elif key == "clear":
            text = ""
        else:
            text += key
        self.entry.set_text(text)
        self.entry.set_position(-1)

    def _entry_done(self):
        if self.chan_store.get_n_items():
            self._chan_pos = 0
            self._go("chans")
        else:
            self._go("osk")


# --------------------------------------------------------------------------- #
# Long-press popup menu (also used from fullscreen and the info banner)
# --------------------------------------------------------------------------- #

class MenuItem:
    def __init__(self, text: str, callback: Callable[[], None] | None, sensitive: bool = True,
                 keep_open: bool = False):
        self.text, self.callback, self.sensitive, self.keep_open = text, callback, sensitive, keep_open


class ChannelMenu(Gtk.Revealer):
    """Centered D-pad popup: a list of actions plus a "Channel Info" page."""

    def __init__(self, on_closed: Callable[[], None]):
        super().__init__(transition_type=Gtk.RevealerTransitionType.CROSSFADE, transition_duration=140,
                         halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, reveal_child=False)
        self._on_closed = on_closed
        self._open = False
        self._pos = 0
        self._items: list[MenuItem] = []
        self._buttons: list[Gtk.Button] = []

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.add_css_class("chan-menu")
        box.set_size_request(520, -1)
        self.title = label("", "menu-title")
        self.sub = label("", "menu-sub")
        box.append(self.title)
        box.append(self.sub)
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT,
                               vhomogeneous=False, interpolate_size=True)
        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=12)
        self.stack.add_named(self.list_box, "menu")
        self.info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=12)
        self.stack.add_named(self.info_box, "info")
        box.append(self.stack)
        self.set_child(box)
        set_layer_focusable(self, False)

    def is_open(self) -> bool:
        return self._open

    def open(self, title: str, subtitle: str, items: list[MenuItem],
             info: list[tuple[str, str]], description: str | None, page: str = "menu"):
        self._items = items
        self._open = True
        set_layer_focusable(self, True)
        self.title.set_label(title)
        self.sub.set_label(subtitle)
        self._fill(items, info, description)
        self._pos = next((i for i, it in enumerate(items) if it.sensitive), 0)
        self.stack.set_visible_child_name(page)
        self.set_reveal_child(True)
        self.restore_focus()

    def _fill(self, items, info, description):
        for parent in (self.list_box, self.info_box):
            while (c := parent.get_first_child()) is not None:
                parent.remove(c)
        self._buttons = []
        for i, it in enumerate(items):
            b = Gtk.Button(label=it.text, sensitive=it.sensitive)
            b.get_child().set_xalign(0.0)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, i=i: self._activate(i))
            self.list_box.append(b)
            self._buttons.append(b)
        grid = Gtk.Grid(column_spacing=18, row_spacing=6)
        for r, (k, v) in enumerate(info):
            grid.attach(label(k, "info-key", ellipsize=False), 0, r, 1, 1)
            grid.attach(label(v, "info-val", hexpand=True), 1, r, 1, 1)
        self.info_box.append(grid)
        if description:
            d = label(description, "info-desc", ellipsize=False, wrap=True, max_width_chars=60)
            d.set_margin_top(8)
            self.info_box.append(d)
        # The info page needs one focusable thing so focus never falls out of the popup.
        self.info_back = Gtk.Button(label="◀ Back", halign=Gtk.Align.START, margin_top=12)
        self.info_back.add_css_class("flat")
        self.info_back.connect("clicked", lambda _b: self._show_menu())
        self.info_box.append(self.info_back)

    def set_item_text(self, index: int, text: str):
        if 0 <= index < len(self._buttons):
            self._items[index].text = text
            self._buttons[index].set_label(text)

    def restore_focus(self) -> bool:
        if not self._open:
            return False
        if self.stack.get_visible_child_name() == "info":
            self.info_back.grab_focus()
        elif self._buttons:
            self._buttons[self._pos].grab_focus()
        return True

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

    def _show_menu(self):
        if self._items:
            self.stack.set_visible_child_name("menu")
            self.restore_focus()
        else:
            self.close()

    def _activate(self, i: int):
        it = self._items[i]
        if not it.sensitive:
            return
        if it.callback is None:  # "Channel Info"
            self.stack.set_visible_child_name("info")
            self.restore_focus()
            return
        if not it.keep_open:
            self.close()
        it.callback()

    def handle(self, a: Action) -> bool:
        if self.stack.get_visible_child_name() == "info":
            if a in (Action.BACK, Action.DPAD_LEFT, Action.OK_SHORT, Action.OK_LONG, Action.INFO):
                self._show_menu()
                return True
            return a in (Action.DPAD_UP, Action.DPAD_DOWN, Action.DPAD_RIGHT)
        if a in (Action.DPAD_UP, Action.DPAD_DOWN):
            step = -1 if a is Action.DPAD_UP else 1
            p = self._pos
            while 0 <= p + step < len(self._items):
                p += step
                if self._items[p].sensitive:
                    self._pos = p
                    break
            self.restore_focus()
        elif a is Action.OK_SHORT:
            self._activate(self._pos)
        elif a in (Action.BACK, Action.DPAD_LEFT, Action.OK_LONG):
            self.close()
        elif a in (Action.DPAD_RIGHT, Action.CH_UP, Action.CH_DOWN, Action.INFO, Action.GUIDE):
            pass
        else:
            return False
        return True
