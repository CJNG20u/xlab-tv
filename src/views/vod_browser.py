"""Movies (VOD) and Series browser: category ribbon, poster wall, detail page with resume.

D-pad model (the browser owns every arrow key while open)::

    nav bar   Live TV · TV Guide · Movies · Series · Settings      ▲ from the ribbon
    ribbon    Continue Watching · All · Action · Comedy …          ◀▶ category, ▼ posters
    posters   GridView; the focused card is kept centred           ◀▶▲▼, ▲ on row 1 → ribbon
    detail    [Resume] [Play from start] [Mark watched]            ◀▶, ▼ seasons
              Season 1 · Season 2 …                                ◀▶ season, ▼ episodes
              episode list                                         ▲▼, ▲ on the first → seasons

OK opens a poster / plays; hold OK for options; BACK steps out (detail →
posters → Live TV). Resume points live in ``watch_progress`` (see ``db``) and
are written by the window while a movie or episode plays.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, GObject, Gtk  # noqa: E402

from .. import db, parsers  # noqa: E402
from ..overlays import channel_drawer as _cd  # noqa: E402  (restricted-profile filter)
from ..overlays.common import (LogoCache, contains, focus_list_item, label,  # noqa: E402
                               set_layer_focusable)
from ..remote_input import Action  # noqa: E402
from .common import (ActionPopup, NavBar, PopupAction, center_in_scroller, clear_box,  # noqa: E402
                     fmt_clock, icon_button)

log = logging.getLogger(__name__)

POSTER_W, POSTER_H = 184, 276
CARD_SLOT = 216               # horizontal space per poster column (card + spacing)
PAGE_ROWS = 3                 # CH_UP / CH_DOWN jump
CATEGORY_DEBOUNCE_MS = 160
CONTINUE = "__continue__"
MYLIST = "__mylist__"
ALL = "__all__"
KINDS = {"movies": ("vod", "Movies"), "series": ("series", "Series")}

CSS = """
.vod-top { padding: 18px 32px 0 32px; }
.vod-heading { padding: 8px 40px 0 40px; }
.vod-count { font-size: 17px; color: alpha(#E8ECF4, 0.5); }
.vod-ribbon { padding: 6px 32px 6px 32px; }
.vod-ribbon button { border-radius: 999px; padding: 6px 18px; background-color: alpha(#ffffff, 0.06); }
.vod-ribbon button label { font-size: 17px; }
.vod-ribbon button.current { background-color: alpha(#1E90FF, 0.30); }
gridview.vod-grid { background: transparent; padding: 16px 24px 24px 24px; }
gridview.vod-grid > child { padding: 8px; margin: 4px; }
window.xlab gridview.vod-grid > child:focus { transform: scale(1.05); }
.poster-frame { background-color: alpha(#ffffff, 0.05); border-radius: 10px; }
.poster-frame picture { border-radius: 10px; }
.poster-icon { color: alpha(#E8ECF4, 0.2); }
.poster-title { font-size: 16px; font-weight: 600; }
.poster-badge { background-color: #1E90FF; color: #ffffff; border-radius: 999px; padding: 2px 4px; margin: 6px; }
progressbar.poster-progress { margin: 0 8px 8px 8px; }
progressbar.poster-progress trough, progressbar.ep-progress trough { min-height: 5px; background-color: alpha(#000000, 0.5); }
progressbar.poster-progress progress, progressbar.ep-progress progress { min-height: 5px; background-color: #1E90FF; }

.vod-detail { padding: 24px 48px 12px 48px; }
.detail-backdrop { opacity: 0.45; }
.detail-shade { background-image: linear-gradient(to right, rgba(11,14,20,0.97) 30%, rgba(11,14,20,0.55) 75%, rgba(11,14,20,0.35)),
                                  linear-gradient(to top, rgba(11,14,20,0.95), rgba(11,14,20,0.0) 45%); }
.detail-rating { font-size: 18px; font-weight: 800; color: #0B0E14; background-color: #F5C518;
                 border-radius: 8px; padding: 2px 10px; }
.detail-people { font-size: 16px; color: alpha(#E8ECF4, 0.62); }
.detail-title { font-size: 40px; font-weight: 800; }
.detail-meta { font-size: 18px; color: alpha(#E8ECF4, 0.65); }
.detail-plot { font-size: 18px; color: alpha(#E8ECF4, 0.82); }
.detail-status { font-size: 16px; color: alpha(#E8ECF4, 0.5); }
.detail-actions button { padding: 10px 22px; border-radius: 999px; background-color: alpha(#ffffff, 0.08); }
.detail-actions button label { font-size: 19px; font-weight: 600; }
.detail-actions button.suggested { background-color: alpha(#1E90FF, 0.35); }
.season-tabs button { padding: 6px 18px; border-radius: 10px; }
.season-tabs button label { font-size: 18px; }
.season-tabs button.current { background-color: alpha(#1E90FF, 0.30); }
.season-tabs.dim, .ep-list.dim { opacity: 0.6; }
listview.ep-list { background: transparent; }
listview.ep-list > row { padding: 8px 14px; margin: 2px 0; min-height: 64px; }
.ep-num { font-size: 20px; font-weight: 800; color: alpha(#E8ECF4, 0.5); font-feature-settings: "tnum"; }
.ep-title { font-size: 19px; font-weight: 700; }
.ep-meta { font-size: 15px; color: alpha(#E8ECF4, 0.6); }
.ep-watched { color: #1E90FF; }

.play-osd { background-image: linear-gradient(to top, rgba(11,14,20,0.96), rgba(11,14,20,0.80));
            border-radius: 20px; padding: 20px 30px; margin: 0 48px 36px 48px; }
.play-osd .osd-title { font-size: 28px; font-weight: 800; }
.play-osd .osd-sub { font-size: 17px; color: alpha(#E8ECF4, 0.6); }
.play-osd .osd-time { font-size: 18px; font-feature-settings: "tnum"; color: alpha(#E8ECF4, 0.8); }
.play-osd .osd-hint { font-size: 14px; color: alpha(#E8ECF4, 0.45); }
progressbar.osd-progress trough { min-height: 6px; background-color: alpha(#ffffff, 0.14); }
progressbar.osd-progress progress { min-height: 6px; background-color: #1E90FF; }
"""


@dataclass
class PlayRequest:
    url: str
    title: str
    subtitle: str
    channel_id: int
    episode_id: str          # "" for movies
    start: float             # resume position (0 = from the beginning)


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #

class MediaItem(GObject.Object):
    def __init__(self, row, progress: float = 0.0, watched: bool = False):
        super().__init__()
        self.row, self.progress, self.watched = row, progress, watched


class EpisodeItem(GObject.Object):
    def __init__(self, ep: dict, season: str, progress_row):
        super().__init__()
        self.ep, self.season, self.progress_row = ep, season, progress_row

    @property
    def episode_id(self) -> str:
        return str(self.ep.get("id"))

    @property
    def number(self) -> str:
        return str(self.ep.get("episode_num") or "")

    @property
    def title(self) -> str:
        return self.ep.get("title") or f"Episode {self.number}"

    @property
    def info(self) -> dict:
        info = self.ep.get("info")
        return info if isinstance(info, dict) else {}

    @property
    def duration(self) -> float:
        return episode_duration(self.ep)


def episode_duration(ep: dict) -> float:
    info = ep.get("info") if isinstance(ep.get("info"), dict) else {}
    secs = info.get("duration_secs")
    if secs:
        try:
            return float(secs)
        except (TypeError, ValueError):
            pass
    m = re.match(r"^(\d+):(\d{2}):(\d{2})$", str(info.get("duration") or ""))
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else 0.0


def _first(v):
    if isinstance(v, list):
        return next((x for x in v if x), None)
    return v or None


def _rating(meta: dict) -> str:
    """``"7.8"`` from rating / rating_5based / rating_imdb (``""`` if none)."""
    for key in ("rating", "rating_imdb"):
        try:
            r = float(str(meta.get(key) or "").replace(",", "."))
        except ValueError:
            continue
        if r > 0:
            return f"{r:.1f}".rstrip("0").rstrip(".") if r < 10 else "10"
    try:
        r5 = float(meta.get("rating_5based") or 0)
    except (TypeError, ValueError):
        r5 = 0
    return f"{r5 * 2:.1f}" if r5 > 0 else ""


def _trailer_url(v) -> str | None:
    """Panels give a YouTube id (``dQw4w9WgXcQ``) or a full URL."""
    v = (str(v).strip() if v else "")
    if not v:
        return None
    if re.match(r"^https?://", v):
        return v
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", v):
        return f"https://www.youtube.com/watch?v={v}"
    return None


def parse_seasons(info: dict) -> list[tuple[str, list[dict]]]:
    """``get_series_info`` → ``[(season_number, [episode, …]), …]`` in order."""
    eps = info.get("episodes") or {}
    if isinstance(eps, list):   # some panels: a list of per-season lists
        groups: dict[str, list] = {}
        for group in eps:
            for ep in group if isinstance(group, list) else [group]:
                groups.setdefault(str(ep.get("season") or 1), []).append(ep)
        eps = groups
    out = []
    for season, items in eps.items():
        items = sorted((e for e in items if isinstance(e, dict)),
                       key=lambda e: parsers._int(e.get("episode_num"), 0))
        if items:
            out.append((str(season), items))
    out.sort(key=lambda s: parsers._int(s[0], 0))
    return out


def next_up(seasons: list[tuple[str, list[dict]]], progress: dict) -> tuple[str, dict, float] | None:
    """The episode to offer on the series Play/Resume button: ``(season, episode, resume_at)``."""
    flat = [(s, e) for s, eps in seasons for e in eps]
    if not flat:
        return None
    started = [(progress[str(e.get("id"))]["updated_at"], s, e) for s, e in flat
               if db.resume_position(progress.get(str(e.get("id")))) > 0]
    if started:
        _t, s, e = max(started, key=lambda x: x[0])
        return s, e, db.resume_position(progress[str(e.get("id"))])
    watched = [(progress[str(e.get("id"))]["updated_at"], i) for i, (_s, e) in enumerate(flat)
               if progress.get(str(e.get("id"))) is not None and progress[str(e.get("id"))]["watched"]]
    if watched:
        _t, i = max(watched)
        if i + 1 < len(flat):
            s, e = flat[i + 1]
            return s, e, 0.0
    s, e = flat[0]
    return s, e, 0.0


# --------------------------------------------------------------------------- #
# Widgets
# --------------------------------------------------------------------------- #

class PosterCard(Gtk.Box):
    def __init__(self, posters: LogoCache):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER)
        self.posters = posters
        frame = Gtk.Overlay()
        frame.add_css_class("poster-frame")
        frame.set_size_request(POSTER_W, POSTER_H)
        icon = Gtk.Image(icon_name="video-x-generic-symbolic", pixel_size=64)
        icon.add_css_class("poster-icon")
        frame.set_child(icon)
        self.pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
        self.pic.set_size_request(POSTER_W, POSTER_H)
        frame.add_overlay(self.pic)
        self.bar = Gtk.ProgressBar(valign=Gtk.Align.END)
        self.bar.add_css_class("poster-progress")
        frame.add_overlay(self.bar)
        self.badge = Gtk.Image(icon_name="object-select-symbolic", halign=Gtk.Align.END,
                               valign=Gtk.Align.START)
        self.badge.add_css_class("poster-badge")
        frame.add_overlay(self.badge)
        self.append(frame)
        self.title = label("", "poster-title", xalign=0.5, max_width_chars=16)
        self.title.set_size_request(POSTER_W, -1)
        self.append(self.title)

    def bind(self, item: MediaItem):
        self.title.set_label(item.row["name"])
        self.posters.set_picture(self.pic, item.row["logo_url"])
        self.bar.set_visible(0 < item.progress < 1)
        self.bar.set_fraction(item.progress)
        self.badge.set_visible(item.watched)

    def unbind(self):
        self.posters.set_picture(self.pic, None)


class EpisodeRow(Gtk.Box):
    def __init__(self):
        super().__init__(spacing=16)
        self.num = label("", "ep-num", xalign=1.0, ellipsize=False)
        self.num.set_size_request(44, -1)
        self.append(self.num)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True, valign=Gtk.Align.CENTER)
        self.title = label("", "ep-title")
        self.meta = label("", "ep-meta")
        self.bar = Gtk.ProgressBar()
        self.bar.add_css_class("ep-progress")
        for w in (self.title, self.meta, self.bar):
            text.append(w)
        self.append(text)
        self.check = Gtk.Image(icon_name="object-select-symbolic", valign=Gtk.Align.CENTER)
        self.check.add_css_class("ep-watched")
        self.append(self.check)

    def bind(self, item: EpisodeItem):
        self.num.set_label(item.number)
        self.title.set_label(item.title)
        bits = []
        if item.duration:
            bits.append(f"{round(item.duration / 60)} min")
        pr = item.progress_row
        resume = db.resume_position(pr)
        if resume:
            bits.append(f"resume at {fmt_clock(resume)}")
        plot = item.info.get("plot")
        if plot:
            bits.append(plot)
        self.meta.set_label("  ·  ".join(bits))
        dur = item.duration or (pr["duration"] if pr is not None else 0)
        self.bar.set_visible(bool(resume and dur))
        self.bar.set_fraction(min(1.0, resume / dur) if resume and dur else 0)
        self.check.set_visible(pr is not None and bool(pr["watched"]))


# --------------------------------------------------------------------------- #
# Browser
# --------------------------------------------------------------------------- #

class VodBrowser(Gtk.Revealer):
    """Callbacks: ``on_play(PlayRequest)``, ``on_nav(name)``, ``on_closed()``, ``toast(text)``."""

    def __init__(self, conn, *, on_play, on_nav, on_closed, toast, on_trailer=None):
        super().__init__(transition_type=Gtk.RevealerTransitionType.CROSSFADE, transition_duration=150,
                         halign=Gtk.Align.FILL, valign=Gtk.Align.FILL, reveal_child=False)
        self.conn = conn
        self.posters = LogoCache("posters", POSTER_H * 2)
        self._on_play, self._on_nav, self._on_closed, self._toast = on_play, on_nav, on_closed, toast
        self._on_trailer = on_trailer or (lambda url, title: toast("Trailers aren't available here"))
        self.backdrops = LogoCache("backdrops", 720)
        self._open = False
        self.kind = "movies"
        self.zone = "grid"           # nav | ribbon | grid | actions | seasons | episodes
        self.cat_key = None
        self._ribbon_pos = 0
        self._grid_pos = 0
        self._cols = 0
        self._cat_timer = 0
        self._token = 0              # invalidates in-flight detail loads
        self._detail = None          # MediaItem shown on the detail page
        self._seasons: list[tuple[str, list[dict]]] = []
        self._season_pos = 0
        self._ep_pos = 0
        self._action_pos = 0
        self._actions: list[tuple[Gtk.Button, Callable[[], None]]] = []
        self._season_buttons: list[Gtk.Button] = []
        self._ribbon: list[tuple[object, Gtk.Button]] = []
        self._info_cache: dict[int, dict] = {}
        self._build()
        set_layer_focusable(self, False)

    # -- construction ---------------------------------------------------------- #

    def _build(self):
        over = Gtk.Overlay()
        self.set_child(over)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.add_css_class("view-root")
        over.set_child(root)

        top = Gtk.Box(spacing=16)
        top.add_css_class("vod-top")
        self.nav = NavBar("movies", self._nav, Gtk.Orientation.HORIZONTAL)
        top.append(self.nav)
        top.append(Gtk.Box(hexpand=True))
        self.clock = label("", "view-clock", ellipsize=False)
        top.append(self.clock)
        root.append(top)

        head = Gtk.Box(spacing=16)
        head.add_css_class("vod-heading")
        self.heading = label("", "view-title")
        self.count = label("", "vod-count", ellipsize=False)
        self.count.set_valign(Gtk.Align.BASELINE_CENTER)
        head.append(self.heading)
        head.append(self.count)
        root.append(head)

        self.ribbon_box = Gtk.Box(spacing=10)
        self.ribbon_box.add_css_class("vod-ribbon")
        self.ribbon_vp = Gtk.Viewport(child=self.ribbon_box, scroll_to_focus=False)
        self.ribbon_sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
                                            vscrollbar_policy=Gtk.PolicyType.NEVER, child=self.ribbon_vp)
        root.append(self.ribbon_sw)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        root.append(self.stack)

        # Poster wall
        self.store = Gio.ListStore.new(MediaItem)
        self.sel = Gtk.SingleSelection(model=self.store, autoselect=False, can_unselect=True)
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: li.set_child(PosterCard(self.posters)))
        f.connect("bind", lambda _f, li: li.get_child().bind(li.get_item()))
        f.connect("unbind", lambda _f, li: li.get_child().unbind())
        self.grid = Gtk.GridView(model=self.sel, factory=f, min_columns=4, max_columns=4)
        self.grid.add_css_class("vod-grid")
        self.grid.connect("activate", lambda _g, pos: self._pointer_open(pos))
        self.grid_sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True,
                                          child=self.grid)
        self.empty = label("", "view-empty", xalign=0.5, ellipsize=False, wrap=True,
                           justify=Gtk.Justification.CENTER, vexpand=True)
        self.grid_stack = Gtk.Stack()
        self.grid_stack.add_named(self.grid_sw, "grid")
        self.grid_stack.add_named(self.empty, "empty")
        self.stack.add_named(self.grid_stack, "grid")
        self.stack.add_named(self._build_detail(), "detail")

        self.hints = label("", "view-hints", ellipsize=False)
        root.append(self.hints)

        self.popup = ActionPopup(on_closed=self.restore_focus)
        over.add_overlay(self.popup)

    def _build_detail(self) -> Gtk.Widget:
        # Backdrop art (faded) behind everything, shaded so text stays readable.
        root = Gtk.Overlay()
        self.d_backdrop = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True, hexpand=True, vexpand=True)
        self.d_backdrop.add_css_class("detail-backdrop")
        root.set_child(self.d_backdrop)
        shade = Gtk.Box(hexpand=True, vexpand=True)
        shade.add_css_class("detail-shade")
        shade.set_can_target(False)
        root.add_overlay(shade)
        box = Gtk.Box(spacing=40)
        box.add_css_class("vod-detail")
        root.add_overlay(box)
        frame = Gtk.Overlay(valign=Gtk.Align.START)
        frame.add_css_class("poster-frame")
        frame.set_size_request(300, 450)
        icon = Gtk.Image(icon_name="video-x-generic-symbolic", pixel_size=96)
        icon.add_css_class("poster-icon")
        frame.set_child(icon)
        self.d_pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
        self.d_pic.set_size_request(300, 450)
        frame.add_overlay(self.d_pic)
        box.append(frame)

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, hexpand=True)
        self.d_title = label("", "detail-title", wrap=True, ellipsize=False)
        meta_row = Gtk.Box(spacing=14)
        self.d_rating = label("", "detail-rating", ellipsize=False)
        self.d_rating.set_valign(Gtk.Align.CENTER)
        self.d_meta = label("", "detail-meta", wrap=True, ellipsize=False, hexpand=True)
        meta_row.append(self.d_rating)
        meta_row.append(self.d_meta)
        self.d_people = label("", "detail-people", wrap=True, ellipsize=True)
        self.d_people.set_lines(2)
        self.d_plot = label("", "detail-plot", wrap=True, ellipsize=True)
        self.d_plot.set_lines(5)
        self.d_actions = Gtk.Box(spacing=12, margin_top=8)
        self.d_actions.add_css_class("detail-actions")
        self.d_status = label("", "detail-status")
        for w in (self.d_title, meta_row, self.d_plot, self.d_people, self.d_actions, self.d_status):
            col.append(w)

        self.season_box = Gtk.Box(spacing=8)
        self.season_box.add_css_class("season-tabs")
        self.season_vp = Gtk.Viewport(child=self.season_box, scroll_to_focus=False)
        self.season_sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
                                            vscrollbar_policy=Gtk.PolicyType.NEVER, child=self.season_vp,
                                            margin_top=10)
        col.append(self.season_sw)
        self.ep_store = Gio.ListStore.new(EpisodeItem)
        self.ep_sel = Gtk.SingleSelection(model=self.ep_store, autoselect=False, can_unselect=True)
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: li.set_child(EpisodeRow()))
        f.connect("bind", lambda _f, li: li.get_child().bind(li.get_item()))
        self.ep_view = Gtk.ListView(model=self.ep_sel, factory=f)
        self.ep_view.add_css_class("ep-list")
        self.ep_view.connect("activate", lambda _v, pos: self._pointer_episode(pos))
        self.ep_sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True,
                                        child=self.ep_view)
        col.append(self.ep_sw)
        box.append(col)
        return root

    # -- open / close ------------------------------------------------------------ #

    def is_open(self) -> bool:
        return self._open

    @property
    def stream_type(self) -> str:
        return KINDS[self.kind][0]

    def open(self, kind: str, key=None):
        """Show the poster wall for ``"movies"`` or ``"series"`` (``key``: start category,
        e.g. ``MYLIST``)."""
        self.kind = kind
        self.nav.set_current(kind)
        self._show(True)
        self._detail = None
        self._token += 1
        self.stack.set_visible_child_name("grid")
        self._load_ribbon()
        keys = [k for k, _b in self._ribbon]
        self._ribbon_pos = keys.index(key) if key in keys else 0
        self._apply_category(self._ribbon[self._ribbon_pos][0] if self._ribbon else ALL)
        self.zone = "grid" if self.store.get_n_items() else "ribbon"
        self._focus_soon()

    def open_item(self, row):
        """Open the detail page of one movie / series (e.g. picked from search)."""
        self.open("series" if row["stream_type"] == "series" else "movies")
        self._open_detail(self._media_item(row))

    def resume(self, finished_episode: str | None = None):
        """Back from playback: show the same page again with fresh progress."""
        self._show(True)
        self._sync_ribbon()
        self._refresh_progress()
        if self._detail is not None:
            self._render_detail_actions()
            if self._seasons:
                self._load_episodes(keep_pos=True)
                if finished_episode is not None:
                    for i in range(self.ep_store.get_n_items()):
                        if self.ep_store.get_item(i).episode_id == finished_episode:
                            self._ep_pos = min(i + 1, self.ep_store.get_n_items() - 1)
                            self.zone = "episodes"
        self._focus_soon()

    def _show(self, on: bool):
        self._open = on
        set_layer_focusable(self, on)
        self.set_reveal_child(on)
        self.clock.set_label(time.strftime("%H:%M"))

    def suspend(self):
        """Hide for playback but keep every position."""
        if not self._open:
            return
        if self.popup.is_open():
            self.popup.close()
        root = self.get_root()
        if root is not None and contains(self, root.get_focus()):
            root.set_focus(None)
        self._show(False)

    def close(self):
        if not self._open:
            return
        if self._cat_timer:
            GLib.source_remove(self._cat_timer)
            self._cat_timer = 0
        self.suspend()
        self._detail = None
        self._token += 1
        self._on_closed()

    def reload(self):
        if self._open and self._detail is None:
            self.open(self.kind)

    def _focus_soon(self):
        self.restore_focus()
        # Grid children are created on the first layout: focus again once they exist.
        GLib.idle_add(lambda: self._open and not self.popup.is_open() and self.restore_focus() and False)

    # -- ribbon / categories ------------------------------------------------------- #

    def _load_ribbon(self):
        clear_box(self.ribbon_box)
        self._ribbon = []
        st = self.stream_type
        counts = db.media_category_counts(self.conn, st)
        entries = []
        if db.continue_watching(self.conn, st, limit=1):
            entries.append((CONTINUE, "Continue Watching"))
        entries.append((ALL, f"All  {sum(counts.values())}"))
        playlists = db.list_playlists(self.conn)
        locked = db.locked_category_ids(self.conn) if _cd.RESTRICTED else set()
        for pl in playlists:
            if _cd.RESTRICTED and pl["locked"]:
                continue
            for cat in db.list_categories(self.conn, pl["id"], st):
                if cat["id"] in locked:
                    continue
                n = counts.get(cat["id"], 0)
                if n:
                    entries.append((cat["id"], f'{cat["name"]}  {n}'))
        # Last, so Movies / Series open on Continue Watching or All, never an empty list.
        entries.append((MYLIST, f"★ My List  {len(self._my_list())}"))
        for key, text in entries:
            b = Gtk.Button(label=text)
            b.connect("clicked", lambda _b, k=key: self._pointer_category(k))
            self.ribbon_box.append(b)
            self._ribbon.append((key, b))
        self._has_playlists = bool(playlists)

    def _sync_ribbon(self):
        """Add / drop "Continue Watching" when resume points appear or vanish."""
        has = bool(self._ribbon) and self._ribbon[0][0] == CONTINUE
        if has == bool(db.continue_watching(self.conn, self.stream_type, limit=1)):
            return
        focused = self._ribbon[self._ribbon_pos][0] if self._ribbon else None
        self._load_ribbon()
        keys = [k for k, _b in self._ribbon]
        self._ribbon_pos = keys.index(focused) if focused in keys else 0
        for k, b in self._ribbon:
            (b.add_css_class if k == self.cat_key else b.remove_css_class)("current")

    def _apply_category(self, key):
        self.cat_key = key
        for k, b in self._ribbon:
            (b.add_css_class if k == key else b.remove_css_class)("current")
        st = self.stream_type
        if key == CONTINUE:
            rows = db.continue_watching(self.conn, st)
            name = "Continue Watching"
        elif key == MYLIST:
            rows = self._my_list()
            name = "My List"
        else:
            rows = _cd._visible(self.conn, db.list_media(self.conn, st, None if key == ALL else key))
            name = "All " + KINDS[self.kind][1] if key == ALL else next(
                (b.get_label().rsplit("  ", 1)[0] for k, b in self._ribbon if k == key), "")
        self.store.splice(0, self.store.get_n_items(), [self._media_item(r) for r in rows])
        self.heading.set_label(name)
        n = len(rows)
        self.count.set_label(f"{n} title{'s' * (n != 1)}")
        self._grid_pos = 0
        if n:
            self.grid_stack.set_visible_child_name("grid")
            self.grid_sw.get_vadjustment().set_value(0)
        else:
            what = KINDS[self.kind][1].lower()
            self.empty.set_label(
                f"Nothing in My List yet\n\nHold OK on a poster → Add to My List" if key == MYLIST else
                f"No {what} in this category" if self._has_playlists else
                                 f"No {what} yet\n\nAdd an Xtream Codes playlist under Settings (▲ then ▶)")
            self.grid_stack.set_visible_child_name("empty")
        self._update_hints()

    def _my_list(self) -> list:
        st = self.stream_type
        return [r for r in db.list_favorites(self.conn) if r["stream_type"] == st]

    def _toggle_my_list(self, row):
        row = db.get_channel(self.conn, row["id"]) or row
        on = not row["is_favorite"]
        db.set_favorite(self.conn, row["id"], on)
        self._toast(("Added to" if on else "Removed from") + f' My List: {row["name"]}')
        focused = self._ribbon[self._ribbon_pos][0] if self._ribbon else None
        self._load_ribbon()
        keys = [k for k, _b in self._ribbon]
        self._ribbon_pos = keys.index(focused) if focused in keys else 0
        for k, b in self._ribbon:
            (b.add_css_class if k == self.cat_key else b.remove_css_class)("current")
        if self.cat_key == MYLIST and self.stack.get_visible_child_name() == "grid":
            pos = self._grid_pos
            self._apply_category(MYLIST)
            self._grid_pos = min(pos, max(0, self.store.get_n_items() - 1))
            self._focus_soon()
        if self._detail is not None and self._detail.row["id"] == row["id"]:
            self._detail.row = db.get_channel(self.conn, row["id"]) or self._detail.row
            self._render_detail_actions()
            self.restore_focus()

    def _media_item(self, row) -> MediaItem:
        if row["stream_type"] == "vod":
            pr = db.get_progress(self.conn, row["id"], "")
            pos = db.resume_position(pr)
            frac = pos / pr["duration"] if pos and pr["duration"] else 0.0
            return MediaItem(row, frac, bool(pr and pr["watched"]))
        return MediaItem(row)

    def _refresh_progress(self):
        for i in range(self.store.get_n_items()):
            it = self.store.get_item(i)
            fresh = self._media_item(it.row)
            if (fresh.progress, fresh.watched) != (it.progress, it.watched):
                self.store.splice(i, 1, [fresh])

    def _schedule_category(self, key):
        if self._cat_timer:
            GLib.source_remove(self._cat_timer)

        def fire():
            self._cat_timer = 0
            self._apply_category(key)
            return GLib.SOURCE_REMOVE
        self._cat_timer = GLib.timeout_add(CATEGORY_DEBOUNCE_MS, fire)

    def _flush_category(self):
        if self._cat_timer:
            GLib.source_remove(self._cat_timer)
            self._cat_timer = 0
            self._apply_category(self._ribbon[self._ribbon_pos][0])

    def _pointer_category(self, key):  # mouse/touch fallback
        self._ribbon_pos = next((i for i, (k, _b) in enumerate(self._ribbon) if k == key), 0)
        self._apply_category(key)
        self.zone = "ribbon"
        self.restore_focus()

    # -- grid -------------------------------------------------------------------- #

    def columns(self) -> int:
        width = self.grid_sw.get_width() or ((self.get_root().get_width() if self.get_root() else 1280) - 48)
        cols = max(2, int((width - 48) // CARD_SLOT))
        if cols != self._cols:
            self._cols = cols
            self.grid.set_min_columns(cols)
            self.grid.set_max_columns(cols)
        return cols

    def _focus_grid(self):
        n = self.store.get_n_items()
        if not n:
            return
        self._grid_pos = max(0, min(n - 1, self._grid_pos))
        cols = self.columns()
        focus_list_item(self.grid, self._grid_pos)
        center_in_scroller(self.grid_sw.get_vadjustment(), self._grid_pos // cols, -(-n // cols))

    # -- focus ------------------------------------------------------------------- #

    def restore_focus(self) -> bool:
        if not self._open:
            return False
        if self.popup.is_open():
            return self.popup.restore_focus()
        z = self.zone
        if z == "grid" and self.store.get_n_items():
            self._focus_grid()
        elif z == "nav":
            self.nav.restore_focus()
        elif z == "actions" and self._actions:
            self._action_pos = max(0, min(self._action_pos, len(self._actions) - 1))
            self._actions[self._action_pos][0].grab_focus()
        elif z == "seasons" and self._season_buttons:
            b = self._season_buttons[self._season_pos]
            b.grab_focus()
            self.season_vp.scroll_to(b, None)
        elif z == "episodes" and self.ep_store.get_n_items():
            self._ep_pos = max(0, min(self._ep_pos, self.ep_store.get_n_items() - 1))
            focus_list_item(self.ep_view, self._ep_pos)
        elif self._detail is not None:
            self.zone = "actions"
            if self._actions:
                self._actions[0][0].grab_focus()
        elif self._ribbon:
            self.zone = "ribbon"
            self._ribbon_pos = max(0, min(self._ribbon_pos, len(self._ribbon) - 1))
            b = self._ribbon[self._ribbon_pos][1]
            b.grab_focus()
            self.ribbon_vp.scroll_to(b, None)
        else:
            self.zone = "nav"
            self.nav.restore_focus()
        if self._detail is not None:
            self.season_box.set_css_classes(["season-tabs"] + (["dim"] if self.zone != "seasons" else []))
            self.ep_view.set_css_classes(["ep-list"] + (["dim"] if self.zone != "episodes" else []))
        self._update_hints()
        return True

    def _go(self, zone: str):
        self.zone = zone
        self.restore_focus()

    def _update_hints(self):
        hints = {
            "nav": "◀▶ Select   OK Open   ▼ Categories   BACK Live TV",
            "ribbon": "◀▶ Category   ▼ Posters   ▲ Menu   BACK Live TV",
            "grid": "◀▶▲▼ Browse   OK Details   Hold OK Options   BACK Live TV",
            "actions": "◀▶ Select   OK Play   ▼ Episodes   BACK Back",
            "seasons": "◀▶ Season   ▼ Episodes   ▲ Play   BACK Back",
            "episodes": "▲▼ Episode   OK Play   Hold OK Options   BACK Back",
        }
        self.hints.set_label(hints.get(self.zone, ""))

    # -- input ------------------------------------------------------------------- #

    def handle(self, a: Action, digit: int | None = None) -> bool:
        if self.popup.is_open():
            return self.popup.handle(a)
        return getattr(self, f"_handle_{self.zone}")(a)

    def _handle_nav(self, a: Action) -> bool:
        if a in (Action.DPAD_LEFT, Action.DPAD_RIGHT):
            self.nav.move(-1 if a is Action.DPAD_LEFT else 1)
        elif a in (Action.OK_SHORT, Action.OK_LONG):
            self.nav.activate_current()
        elif a is Action.DPAD_DOWN:
            if self._ribbon:
                self._go("ribbon")
        elif a is Action.BACK:
            self.close()
        elif a in (Action.DPAD_UP, Action.CH_UP, Action.CH_DOWN, Action.INFO, Action.GUIDE, Action.DIGIT):
            pass
        else:
            return False
        return True

    def _handle_ribbon(self, a: Action) -> bool:
        n = len(self._ribbon)
        if a in (Action.DPAD_LEFT, Action.DPAD_RIGHT):
            pos = max(0, min(n - 1, self._ribbon_pos + (-1 if a is Action.DPAD_LEFT else 1)))
            if pos != self._ribbon_pos:
                self._ribbon_pos = pos
                self.restore_focus()
                self._schedule_category(self._ribbon[pos][0])
        elif a in (Action.DPAD_DOWN, Action.OK_SHORT, Action.OK_LONG):
            self._flush_category()
            if self.store.get_n_items():
                self._go("grid")
        elif a is Action.DPAD_UP:
            self.nav.set_current(self.kind)
            self._go("nav")
        elif a is Action.BACK:
            self.close()
        elif a in (Action.CH_UP, Action.CH_DOWN, Action.INFO, Action.GUIDE, Action.DIGIT):
            pass
        else:
            return False
        return True

    def _handle_grid(self, a: Action) -> bool:
        n = self.store.get_n_items()
        cols = self.columns()
        p = self._grid_pos
        if a is Action.DPAD_LEFT:
            p = max(0, p - 1) if p % cols else p
        elif a is Action.DPAD_RIGHT:
            p = p + 1 if p % cols < cols - 1 and p + 1 < n else p
        elif a is Action.DPAD_UP:
            if p < cols:
                self._go("ribbon")
                return True
            p -= cols
        elif a is Action.DPAD_DOWN:
            if p + cols < n:
                p += cols
            elif p // cols < (n - 1) // cols:
                p = n - 1   # partial last row: land on its last card
        elif a in (Action.CH_UP, Action.CH_DOWN):
            step = cols * PAGE_ROWS
            p = max(p % cols, p - step) if a is Action.CH_UP else min(n - 1, p + step)
        elif a is Action.OK_SHORT:
            self._open_detail(self.store.get_item(p))
            return True
        elif a in (Action.OK_LONG, Action.INFO):
            self._item_options(self.store.get_item(p))
            return True
        elif a is Action.BACK:
            self.close()
            return True
        elif a in (Action.GUIDE, Action.DIGIT):
            return True
        else:
            return False
        self._grid_pos = p
        self.restore_focus()
        return True

    def _handle_actions(self, a: Action) -> bool:
        if a in (Action.DPAD_LEFT, Action.DPAD_RIGHT):
            self._action_pos = max(0, min(len(self._actions) - 1,
                                          self._action_pos + (-1 if a is Action.DPAD_LEFT else 1)))
            self.restore_focus()
        elif a is Action.DPAD_DOWN:
            if self._season_buttons:
                self._go("seasons")
        elif a in (Action.OK_SHORT, Action.OK_LONG):
            if self._actions:
                self._actions[self._action_pos][1]()
        elif a is Action.BACK:
            self._close_detail()
        elif a in (Action.DPAD_UP, Action.CH_UP, Action.CH_DOWN, Action.INFO, Action.GUIDE, Action.DIGIT):
            pass
        else:
            return False
        return True

    def _handle_seasons(self, a: Action) -> bool:
        if a in (Action.DPAD_LEFT, Action.DPAD_RIGHT):
            pos = max(0, min(len(self._season_buttons) - 1,
                             self._season_pos + (-1 if a is Action.DPAD_LEFT else 1)))
            if pos != self._season_pos:
                self._season_pos = pos
                self._ep_pos = 0
                self._load_episodes()
            self.restore_focus()
        elif a in (Action.DPAD_DOWN, Action.OK_SHORT, Action.OK_LONG):
            if self.ep_store.get_n_items():
                self._go("episodes")
        elif a is Action.DPAD_UP:
            self._go("actions")
        elif a is Action.BACK:
            self._close_detail()
        elif a in (Action.CH_UP, Action.CH_DOWN, Action.INFO, Action.GUIDE, Action.DIGIT):
            pass
        else:
            return False
        return True

    def _handle_episodes(self, a: Action) -> bool:
        n = self.ep_store.get_n_items()
        if a in (Action.DPAD_UP, Action.DPAD_DOWN, Action.CH_UP, Action.CH_DOWN):
            if a is Action.DPAD_UP and self._ep_pos == 0:
                self._go("seasons")
                return True
            step = {Action.DPAD_UP: -1, Action.DPAD_DOWN: 1, Action.CH_UP: -6, Action.CH_DOWN: 6}[a]
            self._ep_pos = max(0, min(n - 1, self._ep_pos + step))
            self.restore_focus()
        elif a is Action.OK_SHORT:
            self._play_episode(self.ep_store.get_item(self._ep_pos))
        elif a in (Action.OK_LONG, Action.INFO):
            self._episode_options(self.ep_store.get_item(self._ep_pos))
        elif a is Action.BACK:
            self._close_detail()
        elif a in (Action.DPAD_LEFT, Action.DPAD_RIGHT, Action.GUIDE, Action.DIGIT):
            pass
        else:
            return False
        return True

    def _nav(self, key: str):
        if key in KINDS:
            if key != self.kind or self._detail is not None:
                self.open(key)
            else:
                self._go("ribbon" if self._ribbon else "nav")
        else:
            self._on_nav(key)

    # -- detail page ----------------------------------------------------------------- #

    def _pointer_open(self, pos: int):  # mouse/touch fallback
        self._grid_pos = pos
        self._open_detail(self.store.get_item(pos))

    def _open_detail(self, item: MediaItem):
        self._detail = item
        self._token += 1
        token = self._token
        row = item.row
        self.d_title.set_label(row["name"])
        self.d_meta.set_label("")
        self.d_plot.set_label("")
        self.d_people.set_label("")
        self.d_rating.set_visible(False)
        self.d_backdrop.set_paintable(None)
        self._trailer = None
        self.posters.set_picture(self.d_pic, row["logo_url"])
        self._seasons = []
        self._season_buttons = []
        clear_box(self.season_box)
        self.ep_store.remove_all()
        series = row["stream_type"] == "series"
        self.season_sw.set_visible(series)
        self.ep_sw.set_visible(series)
        self._action_pos = 0
        self._season_pos = 0
        self._ep_pos = 0
        self.stack.set_visible_child_name("detail")
        self.zone = "actions"
        self._render_detail_actions()
        self.restore_focus()

        cached = self._info_cache.get(row["id"])
        if cached is not None:
            self._apply_info(token, cached)
            return
        pl = db.get_playlist(self.conn, row["playlist_id"])
        client = parsers.client_for(pl)
        stalker = pl is not None and pl["type"] == "stalker"
        if client is None and not (stalker and series):
            # M3U / Stalker movies: show what the playlist told us.
            self._apply_info(token, {"info": db.channel_info(row)})
            if series:
                self.d_status.set_label("Episodes need an Xtream Codes or Stalker playlist")
            return
        self._apply_info(token, {"info": db.channel_info(row)}, loading=True)
        self.d_status.set_label("Loading episodes…" if series else "Loading details…")

        def work():
            try:
                info = (parsers.stalker_series_info(pl, row) if stalker else
                        client.get_series_info(row["external_id"]) if series
                        else client.get_vod_info(row["external_id"]))
                err = None
            except Exception as e:  # network / panel errors: show them, keep the page usable
                log.warning("info for %s failed: %s", row["name"], e)
                info, err = {}, str(e)
            GLib.idle_add(self._info_loaded, token, row["id"], info if isinstance(info, dict) else {}, err)

        threading.Thread(target=work, name="vod-info", daemon=True).start()

    def _info_loaded(self, token, channel_id, info, err):
        if err is None:
            self._info_cache[channel_id] = info
        if token == self._token:
            self._apply_info(token, info, err)
        return GLib.SOURCE_REMOVE

    def _apply_info(self, token, info: dict, err: str | None = None, loading: bool = False):
        meta = info.get("info") if isinstance(info.get("info"), dict) else {}
        if self._detail is None:
            return
        meta = {**db.channel_info(self._detail.row), **{k: v for k, v in meta.items() if v not in (None, "", [])}}
        bits = [str(meta.get(k)) for k in ("releasedate", "releaseDate", "year", "genre") if meta.get(k)]
        rating = _rating(meta)
        self.d_rating.set_label(f"★ {rating}")
        self.d_rating.set_visible(bool(rating))
        dur = meta.get("duration") or ""
        if dur:
            bits.append(str(dur))
        self.d_meta.set_label("  ·  ".join(dict.fromkeys(bits)))
        self.d_plot.set_label(meta.get("plot") or meta.get("description") or "")
        cover = meta.get("cover_big") or meta.get("movie_image") or meta.get("cover")
        if cover and not self._detail.row["logo_url"]:
            self.posters.set_picture(self.d_pic, cover)
        people = []
        if meta.get("director"):
            people.append(f'Director: {meta["director"]}')
        cast = meta.get("cast") or meta.get("actors")
        if cast:
            names = [c.strip() for c in str(cast).split(",") if c.strip()]
            people.append("Cast: " + ", ".join(names[:6]) + ("…" if len(names) > 6 else ""))
        self.d_people.set_label("   ·   ".join(people))
        self.d_people.set_visible(bool(people))
        backdrop = _first(meta.get("backdrop_path")) or cover or self._detail.row["logo_url"]
        if backdrop:
            self.backdrops.set_picture(self.d_backdrop, backdrop)
        self._trailer = _trailer_url(meta.get("youtube_trailer") or meta.get("trailer"))
        if loading:
            self._render_detail_actions()
            return
        if self._detail.row["stream_type"] == "series":
            self._seasons = parse_seasons(info)
            clear_box(self.season_box)
            self._season_buttons = []
            for i, (s, eps) in enumerate(self._seasons):
                b = Gtk.Button(label=f"Season {s}  ·  {len(eps)}")
                b.connect("clicked", lambda _b, i=i: self._pointer_season(i))
                self.season_box.append(b)
                self._season_buttons.append(b)
            up = next_up(self._seasons, db.series_progress(self.conn, self._detail.row["id"]))
            if up is not None:
                self._season_pos = next(i for i, (s, _e) in enumerate(self._seasons) if s == up[0])
            self._load_episodes()
            if up is not None:
                self._ep_pos = next((i for i in range(self.ep_store.get_n_items())
                                     if self.ep_store.get_item(i).episode_id == str(up[1].get("id"))), 0)
            self.d_status.set_label(err and f"Couldn’t load episodes: {err}" or
                                    ("" if self._seasons else "No episodes listed"))
        else:
            self.d_status.set_label(err and f"Couldn’t load details: {err}" or "")
        self._render_detail_actions()
        if self.zone in ("actions", "seasons", "episodes") and not self.popup.is_open():
            self.restore_focus()

    def _load_episodes(self, keep_pos: bool = False):
        if not self._seasons:
            return
        progress = db.series_progress(self.conn, self._detail.row["id"])
        season, eps = self._seasons[self._season_pos]
        self.ep_store.splice(0, self.ep_store.get_n_items(),
                             [EpisodeItem(e, season, progress.get(str(e.get("id")))) for e in eps])
        for i, b in enumerate(self._season_buttons):
            (b.add_css_class if i == self._season_pos else b.remove_css_class)("current")
        if not keep_pos:
            self._ep_pos = 0

    def _render_detail_actions(self):
        item = self._detail
        if item is None:
            return
        clear_box(self.d_actions)
        acts: list[tuple[str, str, Callable[[], None]]] = []
        row = item.row
        if row["stream_type"] == "vod":
            pr = db.get_progress(self.conn, row["id"], "")
            resume = db.resume_position(pr)
            if resume:
                acts.append((f"Resume  {fmt_clock(resume)}", "media-playback-start-symbolic",
                             lambda: self._play_movie(resume)))
                acts.append(("Play from start", "media-skip-backward-symbolic", lambda: self._play_movie(0)))
            else:
                acts.append(("Play", "media-playback-start-symbolic", lambda: self._play_movie(0)))
            watched = bool(pr and pr["watched"])
            acts.append(("Mark unwatched" if watched else "Mark watched", "object-select-symbolic",
                         lambda: self._set_movie_watched(not watched)))
        else:
            up = next_up(self._seasons, db.series_progress(self.conn, row["id"])) if self._seasons else None
            if up is None:
                loading = "Loading" in self.d_status.get_label()
                acts.append(("Play", "media-playback-start-symbolic",
                             lambda: self._toast("Episodes are still loading" if loading
                                                 else "No episodes to play")))
            else:
                s, ep, resume = up
                tag = f'S{s} E{ep.get("episode_num") or "?"}'
                item_up = EpisodeItem(ep, s, db.get_progress(self.conn, row["id"], str(ep.get("id"))))
                if resume:
                    acts.append((f"Resume {tag}  ·  {fmt_clock(resume)}", "media-playback-start-symbolic",
                                 lambda: self._play_episode(item_up, resume)))
                    acts.append((f"Play {tag} from start", "media-skip-backward-symbolic",
                                 lambda: self._play_episode(item_up, 0)))
                else:
                    acts.append((f"Play {tag}", "media-playback-start-symbolic",
                                 lambda: self._play_episode(item_up, 0)))
        if getattr(self, "_trailer", None):
            acts.append(("Trailer", "media-playback-start-symbolic",
                         lambda: self._on_trailer(self._trailer, row["name"])))
        fav = bool((db.get_channel(self.conn, row["id"]) or row)["is_favorite"])
        acts.append(("Remove from My List" if fav else "Add to My List",
                     "starred-symbolic" if fav else "non-starred-symbolic",
                     lambda: self._toggle_my_list(row)))
        self._actions = []
        for i, (text, icon, cb) in enumerate(acts):
            b = icon_button(text, icon, "suggested" if i == 0 else "flat")
            b.connect("clicked", lambda _b, cb=cb: cb())
            self.d_actions.append(b)
            self._actions.append((b, cb))
        self._action_pos = min(self._action_pos, len(self._actions) - 1)

    def _close_detail(self):
        self._detail = None
        self._token += 1
        self.stack.set_visible_child_name("grid")
        self._sync_ribbon()
        self._refresh_progress()
        self._go("grid" if self.store.get_n_items() else "ribbon")

    def _pointer_season(self, i: int):
        self._season_pos = i
        self._load_episodes()
        self._go("seasons")

    def _pointer_episode(self, pos: int):
        self._ep_pos = pos
        self.zone = "episodes"
        self._play_episode(self.ep_store.get_item(pos))

    # -- playback requests ----------------------------------------------------------- #

    def _play_movie(self, start: float):
        row = self._detail.row
        if not row["stream_url"]:
            self._toast(f'{row["name"]}: no stream URL')
            return
        self._on_play(PlayRequest(row["stream_url"], row["name"], KINDS["movies"][1],
                                  row["id"], "", start))

    def _play_episode(self, item: EpisodeItem, start: float | None = None):
        row = self._detail.row
        if start is None:
            start = db.resume_position(item.progress_row)
        url = item.ep.get("stream_url")          # Stalker episodes carry their own portal reference
        if not url:
            client = parsers.client_for(db.get_playlist(self.conn, row["playlist_id"]))
            if client is None:
                self._toast("Episodes need an Xtream Codes or Stalker playlist")
                return
            url = client.episode_url(item.episode_id, item.ep.get("container_extension") or "mp4")
        self._on_play(PlayRequest(url, f'{row["name"]}  ·  S{item.season} E{item.number}',
                                  item.title, row["id"], item.episode_id, start))

    def _set_movie_watched(self, watched: bool):
        row = self._detail.row
        db.set_watched(self.conn, row["id"], "", watched, row["name"])
        self._render_detail_actions()
        self.restore_focus()

    # -- long-press options -------------------------------------------------------- #

    def _item_options(self, item: MediaItem):
        row = item.row
        actions = [PopupAction("Open details", lambda: self._open_detail(item), "go-next-symbolic")]
        fav = bool((db.get_channel(self.conn, row["id"]) or row)["is_favorite"])
        actions.append(PopupAction("Remove from My List" if fav else "Add to My List",
                                   lambda: self._toggle_my_list(row),
                                   "starred-symbolic" if fav else "non-starred-symbolic"))
        if row["stream_type"] == "vod":
            pr = db.get_progress(self.conn, row["id"], "")
            watched = bool(pr and pr["watched"])
            actions.append(PopupAction("Mark unwatched" if watched else "Mark watched",
                                       lambda: self._toggle_item_watched(row, not watched),
                                       "object-select-symbolic"))
            if db.resume_position(pr):
                actions.append(PopupAction("Remove from Continue Watching",
                                           lambda: self._clear_item(row), "edit-clear-symbolic"))
        elif db.series_progress(self.conn, row["id"]):
            actions.append(PopupAction("Clear watch history", lambda: self._clear_item(row),
                                       "edit-clear-symbolic"))
        actions.append(PopupAction("Close", None, "window-close-symbolic"))
        self.popup.open(row["name"], KINDS[self.kind][1], None, actions)

    def _toggle_item_watched(self, row, watched: bool):
        db.set_watched(self.conn, row["id"], "", watched, row["name"])
        self._refresh_progress()
        self.restore_focus()

    def _clear_item(self, row):
        db.clear_progress(self.conn, row["id"], None)
        self._toast(f'Cleared progress: {row["name"]}')
        if self.cat_key == CONTINUE:
            self._apply_category(CONTINUE)
            if not self.store.get_n_items():
                self._sync_ribbon()
                self._ribbon_pos = 0
                self._apply_category(self._ribbon[0][0] if self._ribbon else ALL)
                self.zone = "ribbon"
        else:
            self._sync_ribbon()
            self._refresh_progress()
        self.restore_focus()

    def _episode_options(self, item: EpisodeItem):
        pr = item.progress_row
        resume = db.resume_position(pr)
        watched = pr is not None and bool(pr["watched"])
        actions = []
        if resume:
            actions.append(PopupAction(f"Resume  {fmt_clock(resume)}",
                                       lambda: self._play_episode(item, resume), "media-playback-start-symbolic"))
            actions.append(PopupAction("Play from start", lambda: self._play_episode(item, 0),
                                       "media-skip-backward-symbolic"))
        else:
            actions.append(PopupAction("Play", lambda: self._play_episode(item, 0),
                                       "media-playback-start-symbolic"))
        actions.append(PopupAction("Mark unwatched" if watched else "Mark watched",
                                   lambda: self._toggle_episode_watched(item, not watched),
                                   "object-select-symbolic"))
        actions.append(PopupAction("Close", None, "window-close-symbolic"))
        sub = f'Season {item.season}  ·  Episode {item.number}'
        if item.duration:
            sub += f"  ·  {round(item.duration / 60)} min"
        self.popup.open(item.title, sub, item.info.get("plot") or "No description available.", actions)

    def _toggle_episode_watched(self, item: EpisodeItem, watched: bool):
        db.set_watched(self.conn, self._detail.row["id"], item.episode_id, watched, item.title)
        self._load_episodes(keep_pos=True)
        self._render_detail_actions()
        self.restore_focus()


# --------------------------------------------------------------------------- #
# Playback OSD for movies, episodes and catch-up (never focusable)
# --------------------------------------------------------------------------- #

class PlaybackOSD(Gtk.Revealer):
    SHOW_S = 4

    def __init__(self, get_pos: Callable[[], tuple[float | None, float | None, bool]]):
        super().__init__(transition_type=Gtk.RevealerTransitionType.SLIDE_UP, transition_duration=160,
                         valign=Gtk.Align.END, halign=Gtk.Align.FILL, reveal_child=False)
        self._get_pos = get_pos
        self._hide = 0
        self._tick = 0
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.add_css_class("play-osd")
        top = Gtk.Box(spacing=12)
        self.title = label("", "osd-title", hexpand=True)
        self.state = Gtk.Image(pixel_size=28)
        top.append(self.title)
        top.append(self.state)
        box.append(top)
        self.sub = label("", "osd-sub")
        box.append(self.sub)
        self.bar = Gtk.ProgressBar()
        self.bar.add_css_class("osd-progress")
        box.append(self.bar)
        bottom = Gtk.Box()
        self.time = label("", "osd-time", hexpand=True)
        self.hint = label("◀ −10 s   ▶ +30 s   OK Pause   CH± ±10 min   BACK Stop", "osd-hint", ellipsize=False)
        bottom.append(self.time)
        bottom.append(self.hint)
        box.append(bottom)
        self.set_child(box)
        self.set_can_focus(False)
        self.set_can_target(False)

    HINT = "◀ −10 s   ▶ +30 s   OK Pause   CH± ±10 min   BACK Stop"
    LIVE_HINT = "◀ −10 s   ▶ +30 s   OK Pause/Play   ▲▼ Change channel   BACK Back to live"

    def set_media(self, title: str, subtitle: str, live: bool = False):
        """``live``: timeshift — the bar is the buffer and the time shows how far behind live."""
        self.live = live
        self.title.set_label(title)
        self.sub.set_label(subtitle)
        self.sub.set_visible(bool(subtitle))
        self.hint.set_label(self.LIVE_HINT if live else self.HINT)

    def show(self):
        self.refresh()
        self.set_reveal_child(True)
        if self._hide:
            GLib.source_remove(self._hide)
        self._hide = GLib.timeout_add_seconds(self.SHOW_S, self._timeout)
        if not self._tick:
            self._tick = GLib.timeout_add(500, self._on_tick)

    def hide(self):
        for attr in ("_hide", "_tick"):
            if getattr(self, attr):
                GLib.source_remove(getattr(self, attr))
                setattr(self, attr, 0)
        self.set_reveal_child(False)

    def _timeout(self):
        self._hide = 0
        _pos, _dur, paused = self._get_pos()
        if paused:   # stay up while paused
            self._hide = GLib.timeout_add_seconds(self.SHOW_S, self._timeout)
        else:
            self.hide()
        return GLib.SOURCE_REMOVE

    def _on_tick(self):
        self.refresh()
        return GLib.SOURCE_CONTINUE

    def refresh(self):
        pos, dur, paused = self._get_pos()
        self.bar.set_fraction(min(1.0, (pos or 0) / dur) if dur else 0)
        if getattr(self, "live", False):
            behind = (dur - pos) if dur and pos is not None else 0
            self.time.set_label(f"LIVE −{fmt_clock(behind)}" if behind > 3 else "LIVE")
        else:
            self.time.set_label(f"{fmt_clock(pos)} / {fmt_clock(dur)}" if dur else fmt_clock(pos))
        self.state.set_from_icon_name("media-playback-pause-symbolic" if paused
                                      else "media-playback-start-symbolic")
