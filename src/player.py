"""libmpv video player embedded in a ``Gtk.GLArea`` via mpv's render API.

mpv never opens its own window (``vo=libmpv``); instead GTK hands us a GL
framebuffer on every ``render`` signal and mpv draws the frame into it. That
keeps the video a normal widget we can overlay OSD/browser panels on top of.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import re

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, GObject, Gtk  # noqa: E402

import mpv  # noqa: E402

log = logging.getLogger(__name__)

GL_DRAW_FRAMEBUFFER_BINDING = 0x8CA6


# --------------------------------------------------------------------------- #
# GL symbol lookup: GTK4 uses EGL on Wayland (and on X11 by default); fall back
# to GLX for older X11 setups.
# --------------------------------------------------------------------------- #

def _load_proc_address():
    for name, fn_name in (("EGL", "eglGetProcAddress"), ("GL", "glXGetProcAddress")):
        path = ctypes.util.find_library(name)
        if not path:
            continue
        try:
            lib = ctypes.CDLL(path)
            fn = getattr(lib, fn_name)
        except (OSError, AttributeError):
            continue
        fn.restype = ctypes.c_void_p
        fn.argtypes = [ctypes.c_char_p]
        log.debug("GL proc address via %s (%s)", fn_name, path)
        return fn
    raise RuntimeError("Neither libEGL nor libGL found — cannot embed mpv")


_get_proc = _load_proc_address()


def _mpv_get_proc_address(_ctx, name):
    return _get_proc(name) or 0


_glGetIntegerv = ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.POINTER(ctypes.c_int))(
    _get_proc(b"glGetIntegerv"))


def _stream_options(url: str) -> tuple[str, dict]:
    """Per-stream headers from the playlist (``url|User-Agent=…``) → mpv per-file options."""
    from . import parsers
    url, headers = parsers.split_stream_headers(url)
    opts: dict = {}
    extra = []
    for name, value in headers.items():
        low = name.lower()
        if low == "user-agent":
            opts["user_agent"] = value
        elif low in ("referer", "referrer"):
            opts["referrer"] = value
        else:
            extra.append(f"{name}: {value}".replace(",", r"\,"))
    if extra:
        opts["http_header_fields"] = ",".join(extra)
    return url, opts


class Player(Gtk.GLArea):
    """Video widget. Signals: ``playback-started``, ``playback-error(str)``, ``eof``."""

    __gsignals__ = {
        "playback-started": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "playback-error": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "eof": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # A stream's codec has no working decoder (e.g. H.264 on Fedora's ffmpeg-free).
        "codec-missing": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self):
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_auto_render(False)  # we redraw only when mpv says a frame is ready
        self.set_has_depth_buffer(False)
        self.set_has_stencil_buffer(False)
        self.set_can_focus(False)  # D-pad focus belongs to the UI overlays

        self.mpv = mpv.MPV(
            vo="libmpv",
            # "copy" hwdec decodes on the GPU but hands mpv normal frames, so it doesn't
            # depend on zero-copy GL interop (VAAPI/dmabuf into GTK's context), which
            # can give black video with working audio. XLAB_HWDEC overrides (e.g. "no").
            hwdec=os.environ.get("XLAB_HWDEC", "auto-copy-safe"),
            keep_open="yes",
            user_agent="Lavf/60.16.100",
            # IPTV-friendly defaults
            cache="yes",
            demuxer_max_bytes="64MiB",
            network_timeout=15,
            stream_lavf_o="reconnect=1,reconnect_streamed=1,reconnect_delay_max=5",
            osc="no",
            input_default_bindings="no",
            input_vo_keyboard="no",
            ytdl="no",
            log_handler=self._on_mpv_log,
            loglevel="warn",
        )
        self._ctx: mpv.MpvRenderContext | None = None
        self._proc_fn = mpv.MpvGlGetProcAddressFn(_mpv_get_proc_address)
        self.current_url: str | None = None

        self.mpv.observe_property("idle-active", self._on_idle)
        # keep_open=yes parks on the last frame instead of ending the file, so the end of
        # a movie shows up as eof-reached rather than an end-file(EOF) event.
        self.mpv.observe_property("eof-reached", self._on_eof_reached)
        self.mpv.event_callback("file-loaded")(self._on_file_loaded)
        self.mpv.event_callback("end-file")(self._on_end_file)

        self.connect("realize", self._on_realize)
        self.connect("unrealize", self._on_unrealize)
        self.connect("render", self._on_render)

    # -- GL plumbing -------------------------------------------------------- #

    def _on_realize(self, _area):
        self.make_current()
        if self.get_error():
            log.error("GLArea error: %s", self.get_error().message)
            return
        self._ctx = mpv.MpvRenderContext(
            self.mpv, "opengl",
            opengl_init_params={"get_proc_address": self._proc_fn},
        )
        # Called from an mpv thread: hop to the GTK main loop before touching GL.
        self._ctx.update_cb = lambda: GLib.idle_add(self._queue_frame)
        log.info("libmpv render context ready (GL %s)", ".".join(map(str, self.get_context().get_version())))

    def _queue_frame(self):
        self.queue_render()
        return GLib.SOURCE_REMOVE

    def _on_unrealize(self, _area):
        if self._ctx is not None:
            self.make_current()
            self._ctx.free()
            self._ctx = None

    def _on_render(self, _area, _gl_ctx):
        if self._ctx is None:
            return False
        fbo = ctypes.c_int(0)
        _glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, ctypes.byref(fbo))
        scale = self.get_scale_factor()
        w, h = self.get_width() * scale, self.get_height() * scale
        self._ctx.render(flip_y=True, opengl_fbo={"w": w, "h": h, "fbo": fbo.value})
        return True

    # -- mpv callbacks (mpv threads) --------------------------------------- #

    def _emit(self, name, *args):
        self.emit(name, *args)
        return GLib.SOURCE_REMOVE

    def _on_end_file(self, event):
        data = event.data
        reason = getattr(data, "reason", None)
        err = getattr(data, "error", 0)
        if reason == mpv.MpvEventEndFile.ERROR or (err and err < 0):
            msg = mpv._mpv_error_string(err).decode("utf-8", "replace") if err else "playback failed"
            GLib.idle_add(self._emit, "playback-error", msg)
        elif reason == mpv.MpvEventEndFile.EOF:
            GLib.idle_add(self._emit, "eof")

    def _on_file_loaded(self, _event):
        GLib.idle_add(self._emit, "playback-started")
        GLib.timeout_add(1500, self._log_video_state)

    def _log_video_state(self):
        vp = self._prop("video-params") or {}
        log.info("video: %sx%s codec=%s hwdec=%s renderer=%s widget=%sx%s",
                 vp.get("w"), vp.get("h"), self._prop("video-codec"), self._prop("hwdec-current"),
                 os.environ.get("GSK_RENDERER", "default"), self.get_width(), self.get_height())
        return GLib.SOURCE_REMOVE

    def _on_eof_reached(self, _name, value):
        if value:
            GLib.idle_add(self._emit, "eof")

    def _on_idle(self, _name, idle):
        if idle:
            GLib.idle_add(self._queue_frame)  # clear last frame

    _DECODER_FAIL = re.compile(r"Failed to initialize a decoder for codec '([^']+)'")

    def _on_mpv_log(self, level, prefix, text):
        m = self._DECODER_FAIL.search(text)
        if m:
            GLib.idle_add(self._emit, "codec-missing", m.group(1))
        log.log(logging.ERROR if level in ("fatal", "error") else logging.WARNING,
                "mpv[%s] %s", prefix, text.rstrip())

    # -- public API ---------------------------------------------------------- #

    def play(self, url: str, start: float | None = None, ytdl: bool = False) -> None:
        """Play ``url``, optionally from ``start`` seconds (VOD resume). ``ytdl``: let mpv
        resolve a web page (YouTube trailer) through yt-dlp."""
        log.info("play %s%s", url, f" @ {start:.0f}s" if start else "")
        try:
            self.mpv["ytdl"] = bool(ytdl)
        except (mpv.ShutdownError, RuntimeError, AttributeError, TypeError):
            pass
        self.current_url = url
        self.mpv.pause = False
        url, opts = _stream_options(url)
        if start:
            opts["start"] = f"{start:.1f}"
        self.mpv.loadfile(url, "replace", **opts)

    # -- position (VOD / catch-up) ------------------------------------------- #

    def _prop(self, name):
        try:
            return self.mpv._get_property(name)
        except (mpv.ShutdownError, RuntimeError, AttributeError, TypeError):
            return None

    def time_pos(self) -> float | None:
        return self._prop("time-pos")

    def duration(self) -> float | None:
        return self._prop("duration")

    def is_paused(self) -> bool:
        return bool(self._prop("pause"))

    def seek(self, seconds: float) -> None:
        try:
            self.mpv.seek(seconds, reference="relative", precision="keyframes")
        except (SystemError, RuntimeError) as e:   # not seekable / nothing loaded
            log.debug("seek failed: %s", e)

    # -- Picture-in-Picture --------------------------------------------------- #

    def set_pip(self, rect: tuple[int, int, int, int] | None) -> None:
        """Shrink into ``(width, height, margin_top, margin_end)`` at the top right, or fill (``None``).

        The widget is only re-allocated — never re-parented or unrealized — so
        mpv's render context and the running stream are untouched.
        """
        if rect is None:
            self.set_halign(Gtk.Align.FILL)
            self.set_valign(Gtk.Align.FILL)
            self.set_size_request(-1, -1)
            self.set_margin_top(0)
            self.set_margin_end(0)
        else:
            w, h, top, end = rect
            self.set_halign(Gtk.Align.END)
            self.set_valign(Gtk.Align.START)
            self.set_size_request(w, h)
            self.set_margin_top(top)
            self.set_margin_end(end)

    def set_user_agent(self, ua: str) -> None:
        try:
            self.mpv["user-agent"] = ua
        except (mpv.ShutdownError, RuntimeError, AttributeError, TypeError) as e:
            log.warning("could not set user agent: %s", e)

    def apply_settings(self, hwdec: str | None = None, buffer_mb: int | None = None,
                       audio_delay_ms: int | None = None, timeshift_min: int | None = None,
                       passthrough: str | None = None, audio_channels: str | None = None) -> None:
        """Change decoder / buffer / A-V sync on the fly (takes effect on the next stream
        for the buffer, immediately for the others)."""
        try:
            if hwdec:
                self.mpv["hwdec"] = os.environ.get("XLAB_HWDEC", hwdec)
            if buffer_mb:
                self.mpv["demuxer-max-bytes"] = f"{int(buffer_mb)}MiB"
                self.mpv["demuxer-readahead-secs"] = max(5, min(60, int(buffer_mb) // 4))
            if audio_delay_ms is not None:
                self.mpv["audio-delay"] = audio_delay_ms / 1000.0
            if timeshift_min is not None:
                self._set_timeshift(int(timeshift_min))
            if passthrough is not None:
                # Bitstream to an AV receiver / soundbar over HDMI or S/PDIF instead of decoding.
                self.mpv["audio-spdif"] = {"off": "", "basic": "ac3,eac3,dts",
                                           "all": "ac3,eac3,dts,dts-hd,truehd"}.get(passthrough, "")
            if audio_channels is not None:
                self.mpv["audio-channels"] = "stereo" if audio_channels == "stereo" else "auto-safe"
        except (mpv.ShutdownError, RuntimeError, AttributeError, TypeError) as e:
            log.warning("could not apply player settings: %s", e)

    # -- timeshift ------------------------------------------------------------ #

    def _set_timeshift(self, minutes: int) -> None:
        """Keep the last ``minutes`` of a live stream in an on-disk cache so it can be
        paused and rewound (takes effect from the next channel)."""
        self.timeshift_min = minutes
        if minutes > 0:
            cache_home = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
            cache_dir = os.path.join(cache_home, "xstreamlab", "timeshift")
            os.makedirs(cache_dir, exist_ok=True)
            self.mpv["demuxer-cache-dir"] = cache_dir
            self.mpv["cache-on-disk"] = True
            # ~45 MB per minute covers 1080p IPTV (≈6 Mbit/s) with headroom.
            self.mpv["demuxer-max-back-bytes"] = f"{minutes * 45}MiB"
            self.mpv["force-seekable"] = True
        else:
            self.mpv["cache-on-disk"] = False
            self.mpv["demuxer-max-back-bytes"] = "16MiB"
            self.mpv["force-seekable"] = False

    timeshift_min = 0

    def buffered_range(self) -> tuple[float, float] | None:
        """``(start, end)`` seconds of the stream held in the cache (for timeshift)."""
        state = self._prop("demuxer-cache-state") or {}
        ranges = state.get("seekable-ranges") or []
        if not ranges:
            return None
        start = min(r.get("start", 0) for r in ranges)
        end = max(r.get("end", 0) for r in ranges)
        return (start, end) if end > start else None

    def seek_absolute(self, seconds: float) -> None:
        try:
            self.mpv.seek(seconds, reference="absolute", precision="keyframes")
        except (SystemError, RuntimeError) as e:
            log.debug("seek failed: %s", e)

    def stop(self) -> None:
        self.current_url = None
        self.mpv.command("stop")

    def toggle_pause(self) -> bool:
        """Returns the new paused state."""
        self.mpv.cycle("pause")
        return bool(self.mpv.pause)

    def set_volume(self, val: float) -> float:
        val = max(0.0, min(130.0, float(val)))
        self.mpv.volume = val
        return val

    def change_volume(self, delta: float) -> float:
        return self.set_volume((self.mpv.volume or 0) + delta)

    def set_mute(self, on: bool) -> None:
        try:
            self.mpv.mute = bool(on)
        except (mpv.ShutdownError, RuntimeError, AttributeError) as e:
            log.debug("mute failed: %s", e)

    def toggle_mute(self) -> bool:
        self.mpv.cycle("mute")
        return bool(self.mpv.mute)

    def cycle_audio(self) -> str:
        self.mpv.cycle("aid")
        return self._track_label("audio", self.mpv.aid)

    def cycle_subtitles(self) -> str:
        self.mpv.cycle("sid")
        return self._track_label("sub", self.mpv.sid)

    def _track_label(self, kind: str, tid) -> str:
        if tid in (False, None, "no"):
            return "Off"
        for t in self.mpv.track_list or []:
            if t.get("type") == kind and t.get("id") == tid:
                parts = [t.get("lang"), t.get("title"), t.get("codec")]
                return " · ".join(str(p) for p in parts if p) or f"Track {tid}"
        return f"Track {tid}"

    def video_fps(self) -> float | None:
        return self._prop("container-fps") or self._prop("estimated-vf-fps")

    def get_stream_info(self) -> dict:
        """Snapshot of what is playing — safe to call any time (missing values are None)."""
        prop = self._prop

        vp = prop("video-params") or {}
        ap = prop("audio-params") or {}
        return {
            "url": self.current_url,
            "paused": prop("pause"),
            "width": vp.get("w"),
            "height": vp.get("h"),
            "fps": prop("container-fps") or prop("estimated-vf-fps"),
            "video_codec": prop("video-codec"),
            "video_format": prop("video-format"),  # short codec name, e.g. "h264"
            "hwdec": prop("hwdec-current"),
            "audio_codec": prop("audio-codec-name"),
            "audio_channels": ap.get("channel-count"),
            "samplerate": ap.get("samplerate"),
            "video_bitrate": prop("video-bitrate"),
            "audio_bitrate": prop("audio-bitrate"),
            "cache_seconds": prop("demuxer-cache-duration"),
            "volume": prop("volume"),
            "muted": prop("mute"),
            "audio_track": self._track_label("audio", prop("aid")),
            "subtitle_track": self._track_label("sub", prop("sid")),
        }

    def shutdown(self) -> None:
        self._on_unrealize(self)
        self.mpv.terminate()
