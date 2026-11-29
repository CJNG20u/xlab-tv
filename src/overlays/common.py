"""Shared pieces for the live-TV overlays: widgets helpers, EPG lookups, logo cache."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango  # noqa: E402

from .. import db, parsers  # noqa: E402

log = logging.getLogger(__name__)


def label(text: str = "", css: str | None = None, xalign: float = 0.0,
          ellipsize: bool = True, **kw) -> Gtk.Label:
    lbl = Gtk.Label(label=text, xalign=xalign, **kw)
    if ellipsize:
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
    for c in (css or "").split():
        lbl.add_css_class(c)
    return lbl


def fmt_time(ts: int) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def contains(ancestor: Gtk.Widget, w: Gtk.Widget | None) -> bool:
    return w is not None and (w is ancestor or w.is_ancestor(ancestor))


# --------------------------------------------------------------------------- #
# EPG
# --------------------------------------------------------------------------- #

def now_next(conn, channel, now: int | None = None):
    """``(current, next)`` programme rows for a channel (either may be ``None``)."""
    now = int(time.time()) if now is None else now
    if channel is None or not channel["epg_channel_id"]:
        return None, None
    nn = db.now_and_next(conn, channel["epg_channel_id"], now)
    cur = nn[0] if nn and nn[0]["start_ts"] <= now else None
    nxt = (nn[1] if len(nn) > 1 else None) if cur else (nn[0] if nn else None)
    return cur, nxt


def progress(prog, now: int | None = None) -> float:
    if prog is None:
        return 0.0
    now = time.time() if now is None else now
    span = max(1, prog["end_ts"] - prog["start_ts"])
    return max(0.0, min(1.0, (now - prog["start_ts"]) / span))


def stream_stats(info: dict) -> str:
    """``1080p60 | H264 | EAC3 5.1`` from :meth:`Player.get_stream_info`."""
    parts = []
    h, fps = info.get("height"), info.get("fps")
    if h:
        parts.append(f"{h}p{round(fps)}" if fps else f"{h}p")
    vcodec = info.get("video_format") or (str(info["video_codec"]).split(" ")[0]
                                          if info.get("video_codec") else None)
    if vcodec:
        parts.append(str(vcodec).upper())
    if info.get("audio_codec"):
        layout = {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}.get(info.get("audio_channels") or 0)
        parts.append(str(info["audio_codec"]).upper() + (f" {layout}" if layout else ""))
    if info.get("hwdec") and info["hwdec"] != "no":
        parts.append(f'HW {info["hwdec"]}')
    return "  |  ".join(parts)


# --------------------------------------------------------------------------- #
# Channel logos: downloaded on a small thread pool, downscaled, cached on disk
# and in memory. Pictures are recycled by ListView, so each request carries a
# token and is only applied if the picture still wants that URL.
# --------------------------------------------------------------------------- #

LOGO_MAX_H = 96


class LogoCache:
    """``LogoCache()`` for channel logos; ``LogoCache("posters", 420)`` for VOD artwork."""

    def __init__(self, subdir: str = "logos", max_h: int = LOGO_MAX_H):
        cache_home = os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache")
        self.max_h = max_h
        self.dir = Path(cache_home) / "xstreamlab" / subdir
        self.dir.mkdir(parents=True, exist_ok=True)
        self._mem: dict[str, Gdk.Texture | None] = {}
        self._waiting: dict[str, list[Callable[[Gdk.Texture | None], None]]] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="logo")

    def set_picture(self, picture: Gtk.Picture, url: str | None) -> None:
        picture._logo_url = url  # what this (possibly recycled) widget wants now
        if not url:
            picture.set_paintable(None)
            return
        if url in self._mem:
            picture.set_paintable(self._mem[url])
            return
        picture.set_paintable(None)

        def apply(tex, pic=picture, want=url):
            if getattr(pic, "_logo_url", None) == want:
                pic.set_paintable(tex)
        self.request(url, apply)

    def request(self, url: str, cb: Callable[[Gdk.Texture | None], None]) -> None:
        with self._lock:
            first = url not in self._waiting
            self._waiting.setdefault(url, []).append(cb)
        if first:
            self._pool.submit(self._load, url)

    def _load(self, url: str) -> None:
        path = self.dir / (hashlib.sha1(url.encode()).hexdigest() + ".png")
        tex = None
        try:
            if path.exists():
                tex = Gdk.Texture.new_from_filename(str(path))
            else:
                if url.startswith("/") or url.startswith("file://"):   # logo folder
                    with open(url[7:] if url.startswith("file://") else url, "rb") as f:
                        data = f.read(4 * 1024 * 1024)
                else:
                    with parsers.http_open(url, timeout=10) as resp:
                        data = resp.read(4 * 1024 * 1024)
                loader = GdkPixbuf.PixbufLoader()
                loader.write(data)
                loader.close()
                pb = loader.get_pixbuf()
                if pb.get_height() > self.max_h:
                    w = max(1, round(pb.get_width() * self.max_h / pb.get_height()))
                    pb = pb.scale_simple(w, self.max_h, GdkPixbuf.InterpType.BILINEAR)
                ok, buf = pb.save_to_bufferv("png", [], [])
                if ok:
                    tmp = path.with_suffix(".tmp")
                    tmp.write_bytes(buf)
                    tmp.replace(path)
                    tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(buf))
        except Exception as e:  # bad URL, 404, not an image… just show no logo
            log.debug("logo %s: %s", url, e)
        GLib.idle_add(self._deliver, url, tex)

    def _deliver(self, url: str, tex) -> bool:
        self._mem[url] = tex
        with self._lock:
            cbs = self._waiting.pop(url, [])
        for cb in cbs:
            cb(tex)
        return GLib.SOURCE_REMOVE


def logo_picture(width: int, height: int, css: str = "logo") -> Gtk.Picture:
    pic = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
    pic.set_size_request(width, height)
    pic.add_css_class(css)
    return pic


# --------------------------------------------------------------------------- #
# Overlay focus discipline
# --------------------------------------------------------------------------- #

def focus_list_item(view: Gtk.ListView | Gtk.GridView, pos: int) -> None:
    """Select, scroll to and focus item ``pos`` of a list/grid view.

    ``scroll_to(FOCUS)`` only moves the view's cursor and grabs focus when the
    view already has it (GTK 4.24), so coming from elsewhere we then
    ``grab_focus()`` the view, which focuses its cursor item.
    """
    view.scroll_to(pos, Gtk.ListScrollFlags.FOCUS | Gtk.ListScrollFlags.SELECT, None)
    root = view.get_root()
    if root is None or not contains(view, root.get_focus()):
        view.grab_focus()


def set_layer_focusable(widget: Gtk.Widget, on: bool) -> None:
    """A hidden overlay must never hold or receive focus (Tab, CEC child_focus, GTK fallbacks).

    ``can_focus=False`` on the root makes the whole subtree unreachable.
    """
    widget.set_can_focus(on)
    widget.set_can_target(on)
