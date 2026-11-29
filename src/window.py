"""10-foot TV shell: full-window video with D-pad overlays.

Layers, bottom to top (all inside one ``Gtk.Overlay``):

* :class:`Player` video, plus a splash label when nothing plays
* :class:`InfoBanner`  – Now/Next banner (bottom)
* :class:`ChannelDrawer` – rail · categories · channels (left)
* :class:`NumberOSD`   – numeric channel entry (top right)
* :class:`ChannelMenu` – long-press popup (center)
* :class:`EpgGrid`     – full-screen TV Guide; the video shrinks into its PiP slot
* :class:`VodBrowser`  – full-screen Movies / Series browser
* :class:`PlaybackOSD` – position bar while a movie, episode or catch-up plays

Playback has a *mode*: ``live`` (zapping, banner), ``catchup`` (a past programme
from the guide) or ``vod`` (movie / episode, with resume points saved every
few seconds). ``None`` means nothing has been played yet.

Every remote action goes through :meth:`XlabWindow.on_action`, which offers it
to the top-most open layer first. Exactly one layer owns focus at a time (or
none, during plain playback); a ``notify::focus-widget`` watchdog puts focus
back on the owning layer if anything ever moves it elsewhere.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import db, parsers, theme  # noqa: E402
from .overlays import CSS as OVERLAY_CSS  # noqa: E402
from .overlays import channel_drawer as drawer_mod  # noqa: E402
from .overlays.channel_drawer import (ALL, FAVORITES, GROUP_PREFIX, ChannelDrawer, ChannelMenu,  # noqa: E402
                                      MenuItem, channels_for)
from .overlays.common import LogoCache, contains, fmt_time, label, now_next, stream_stats  # noqa: E402
from .overlays.info_banner import InfoBanner  # noqa: E402
from .overlays.number_osd import NumberOSD  # noqa: E402
from .display import FrameRateMatcher  # noqa: E402
from .player import Player  # noqa: E402
from .recorder import Recorder  # noqa: E402
from .recorder import default_dir as default_record_dir  # noqa: E402
from .remote_input import Action, RemoteInput, iter_popovers  # noqa: E402
from .views import CSS as VIEWS_CSS  # noqa: E402
from .views.common import PIP_RECT, fmt_clock  # noqa: E402
from .views.epg_grid import EpgGrid  # noqa: E402
from .views.multiview import CSS as MULTIVIEW_CSS  # noqa: E402
from .views.multiview import Multiview  # noqa: E402
from .views.settings_panel import CSS as SETTINGS_CSS  # noqa: E402
from .views.settings_panel import SettingsPanel  # noqa: E402
from .views.vod_browser import MYLIST, PlaybackOSD, PlayRequest, VodBrowser  # noqa: E402

log = logging.getLogger(__name__)

CSS = """
/* ---- 10-foot TV theme ------------------------------------------------- */
window.xlab, window.xlab .background { background-color: #0B0E14; color: #E8ECF4; }
window.xlab { font-size: 20px; }

/* Every D-pad-reachable widget gets a reserved 3px border so the focus ring
   never shifts layout, plus a glow + slight zoom when it has focus. */
window.xlab button,
window.xlab row,
window.xlab flowboxchild,
window.xlab gridview > child,
window.xlab listview > row {
  border: 3px solid transparent;
  border-radius: 12px;
  transition: transform 120ms ease-out, background-color 120ms, box-shadow 120ms, opacity 120ms;
}
window.xlab button:focus,
window.xlab row:focus,
window.xlab flowboxchild:focus,
window.xlab gridview > child:focus,
window.xlab listview > row:focus,
window.xlab entry:focus-within,
window.xlab dropdown:focus-within > button {
  border: 3px solid #1E90FF;
  outline: none;
  background-color: alpha(#1E90FF, 0.22);
  box-shadow: 0 0 18px 2px alpha(#1E90FF, 0.55);
  transform: scale(1.03);
}
.splash { font-size: 22px; color: alpha(#E8ECF4, 0.5); }
""" + OVERLAY_CSS + VIEWS_CSS + SETTINGS_CSS + MULTIVIEW_CSS

PROGRESS_SAVE_S = 10
# Buttons that can be given another job on live TV (Settings > Remote control).
REMAPPABLE = ("DPAD_LEFT", "DPAD_RIGHT", "DPAD_UP", "DPAD_DOWN", "OK_SHORT", "OK_LONG")
SEEK_SHORT, SEEK_LONG, SEEK_BACK = 30, 600, -10


_css_provider: Gtk.CssProvider | None = None


def install_css(**theme_args) -> None:
    """(Re)load the app stylesheet with the appearance settings applied."""
    global _css_provider
    if _css_provider is None:
        _css_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), _css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    _css_provider.load_from_string(theme.themed_css(CSS, **theme_args))


def _key_str(key) -> str:
    return str(key)


def _key_parse(s: str | None):
    if not s:
        return None
    return int(s) if s.isdigit() else s


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #

class XlabWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, conn, enable_cec: bool = True):
        super().__init__(application=app, title="xStreamLab")
        self.add_css_class("xlab")
        self.set_default_size(1280, 720)
        self.conn = conn
        self.db_path = conn.execute("PRAGMA database_list").fetchone()[2] or None
        self.logos = LogoCache()

        self.zap_list: list = []         # channels we zap through (the category tuned from)
        self.zap_key = ALL               # category key of zap_list
        self.current = None              # sqlite Row of the playing channel
        self.current_number = 0
        self.prev: tuple[int, object] | None = None   # (channel id, category key) for recall
        self._focus_check = 0
        self._dialogs: list[Adw.Dialog] = []
        self.mode: str | None = None     # live | catchup | vod (None: nothing played yet)
        self.media: PlayRequest | None = None   # what plays in vod/catchup mode
        self._play_failed = False
        self._save_timer = 0

        self._build_ui()
        self.remote = RemoteInput(self, self.on_action, enable_cec=enable_cec)

        vol = db.get_setting(conn, "volume")
        if vol:
            self.player.set_volume(float(vol))

        self.player.connect("playback-started", self._on_playback_started)
        self.player.connect("playback-error", self._on_playback_error)
        self.player.connect("eof", self._on_eof)
        self.player.connect("codec-missing", lambda _p, codec: self.offer_codec_install(codec))
        self._codec_prompted = False
        self.connect("close-request", self._on_close)
        self.connect("notify::focus-widget", self._on_focus_moved)
        GLib.idle_add(self._auto_tune)
        GLib.timeout_add_seconds(2, self._check_codecs_at_start)
        self._sleep_timer = 0
        self._sleep_warn = 0
        self.sleep_until = 0
        self.sleep_minutes = 0
        self.unlocked = False          # parental PIN entered this session
        self.afr = FrameRateMatcher()
        self._external = None          # running external player process
        self._apply_profile_mode()
        self.apply_player_settings()
        self.apply_theme()
        GLib.timeout_add_seconds(30, self._auto_refresh)
        self.recorder = Recorder(self.conn, lambda: db.get_setting(self.conn, "record_dir"),
                                 on_change=lambda m: self.toast(m, 4))
        GLib.timeout_add_seconds(10, self._schedule_tick)
        GLib.timeout_add_seconds(15 * 60, self._auto_refresh_tick)

    # -- settings ------------------------------------------------------------ #

    def setting(self, key: str, default):
        v = db.get_setting(self.conn, key)
        if v is None:
            return default
        try:
            return type(default)(v)
        except (TypeError, ValueError):
            return default

    def apply_player_settings(self):
        ua = (db.get_setting(self.conn, "user_agent") or "").strip()
        parsers.USER_AGENT = ua or parsers.DEFAULT_USER_AGENT
        self.player.set_user_agent(parsers.USER_AGENT)
        self.player.apply_settings(
            hwdec=self.setting("hwdec", "auto-copy-safe"),
            buffer_mb=self.setting("buffer_mb", 64),
            audio_delay_ms=self.setting("audio_delay_ms", 0),
            timeshift_min=self.setting("timeshift_min", 0),
            passthrough=self.setting("passthrough", "off"),
            audio_channels=self.setting("audio_channels", "auto"),
        )

    def open_hidden_items(self):
        dlg = HiddenItemsDialog(self)
        dlg.connect("closed", lambda *_: (self._after_edit(), self.vod.reload(), self._check_focus_soon()))
        self.show_dialog(dlg)
        self._check_focus_soon()

    def open_settings(self, section: str | None = None):
        """Settings panel on the right; the video keeps playing."""
        if self._needs_pin("lock_settings"):
            self.require_pin(lambda: self.open_settings(section), "Settings are locked")
            return
        self.menu.close()
        self.drawer.close()
        self.banner.hide()
        self.settings_panel.open(section)
        self._check_focus_soon()

    def apply_theme(self):
        install_css(accent=self.setting("accent", theme.DEFAULT_ACCENT),
                    bg_key=self.setting("background", "midnight"),
                    font_scale=self.setting("font_scale", 1.0),
                    transparency=self.setting("transparency", "normal"))
        self.banner.timeout = self.setting("banner_s", 5)

    # -- exit ------------------------------------------------------------------ #

    EXIT_WINDOW_S = 2.5

    def _back_to_exit(self):
        """Android-style exit: BACK once shows a hint, BACK again within 2.5 s quits."""
        now = time.monotonic()
        if now - getattr(self, "_back_at", 0) <= self.EXIT_WINDOW_S:
            self._back_at = 0
            n = len(self.recorder.active)
            if n:
                self._confirm_exit(n)
                return
            self._exit_now()
            return
        self._back_at = now
        self.toast("Press BACK again to exit", 2)

    def _exit_now(self):
        log.info("exit by double BACK")
        self.player.stop()
        self.close()          # close-request → _on_close (saves, stops recordings, restores display)

    def _confirm_exit(self, n: int):
        """Recordings only run while the app is open: don't stop them without asking."""
        what = f"{n} recording{'s' * (n != 1)} in progress"
        dlg = Adw.AlertDialog(heading=f"{what[0].upper()}{what[1:]}",
                              body="Exiting stops recording now (what's recorded so far is kept). Exit anyway?")
        dlg.add_response("cancel", "Keep watching")
        dlg.add_response("exit", "Exit")
        dlg.set_response_appearance("exit", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")
        dlg.connect("response", lambda _d, r: r == "exit" and GLib.idle_add(lambda: self._exit_now() and False))
        self.show_dialog(dlg)

    # -- remapped buttons / external player ----------------------------------- #

    def run_mapped(self, what: str):
        """Run a remote-button action chosen in Settings > Remote control."""
        cur = self.current
        match what:
            case "channels":
                self.banner.hide()
                self.drawer.open()
            case "guide":
                self.open_guide()
            case "next":
                self.zap(1)
            case "prev":
                self.zap(-1)
            case "recall":
                self.recall()
            case "banner":
                if self.banner.is_visible():
                    self.banner.hide()
                else:
                    self._show_banner()
            case "actions":
                self._show_banner(None)
                self.banner.focus_pills()
            case "favorites":
                self.banner.hide()
                self.drawer.open_category(FAVORITES)
            case "search":
                self.banner.hide()
                self.drawer.open()
                self.drawer.enter_search()
            case "multiview":
                self.open_multiview()
            case "settings":
                self.open_settings()
            case "record" if cur is not None:
                self.record_now(cur)
            case "audio":
                self.cycle_audio()
            case "subtitles":
                self.cycle_subtitles()
            case "external" if cur is not None:
                self.open_external(cur["stream_url"], cur["name"])
            case "menu" if cur is not None:
                self.open_channel_menu(cur, self.current_number)
            case _:
                pass

    def external_player_cmd(self, url: str) -> list[str] | None:
        choice = self.setting("external_player", "off")
        url, headers = parsers.split_stream_headers(url)
        ua = next((v for k, v in headers.items() if k.lower() == "user-agent"), parsers.USER_AGENT)
        ref = next((v for k, v in headers.items() if k.lower() in ("referer", "referrer")), None)
        exe = {"vlc": "vlc", "mpv": "mpv", "celluloid": "celluloid"}.get(choice)
        if exe is None or not shutil.which(exe):
            return None
        if exe == "vlc":
            return ["vlc", "--fullscreen", "--play-and-exit", f"--http-user-agent={ua}",
                    *([f"--http-referrer={ref}"] if ref else []), url]
        if exe == "mpv":
            return ["mpv", "--fs", f"--user-agent={ua}", *([f"--referrer={ref}"] if ref else []),
                    "--force-window=immediate", url]
        return ["celluloid", url]

    def external_player_name(self) -> str | None:
        choice = self.setting("external_player", "off")
        return {"vlc": "VLC", "mpv": "mpv", "celluloid": "Celluloid"}.get(choice)

    def open_external(self, url: str, title: str, back=None):
        """Hand a stream to VLC / mpv / Celluloid; our player stops until it closes."""
        name = self.external_player_name()
        if name is None:
            self.toast("Choose an external player in Settings > Playback", 3)
            return
        if self.external_player_cmd("x") is None:
            self.toast(f"{name} isn't installed (sudo dnf install {name.lower()})", 4)
            return

        def launch(real):
            cmd = self.external_player_cmd(real)
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError as e:
                self.toast(f"Couldn't start {name}: {e.strerror}", 4)
                return
            self._external = proc
            for layer in (self.menu, self.guide, self.drawer):
                if layer.is_open():
                    layer.close()
            self.banner.hide()
            self.player.stop()
            self.splash.set_label(f"Playing “{title}” in {name} — close it to come back")
            self.splash.set_visible(True)
            GLib.child_watch_add(GLib.PRIORITY_DEFAULT, proc.pid, lambda *_: self._external_done(back))
        self.resolve_async(url, launch)

    def _external_done(self, back=None):
        self._external = None
        self.splash.set_label("Press OK to browse channels")
        self.present()
        if back is not None:
            back()
        elif self.mode in ("live", None) and self.current is not None:
            ch = self.current
            self.current = None
            key = ch["category_id"] if ch["category_id"] is not None else ALL
            self.tune(ch, None, key, channels_for(self.conn, key))
        self._check_focus_soon()

    # -- multiview ------------------------------------------------------------ #

    def _make_tile_player(self):
        p = Player()
        p.set_user_agent(parsers.USER_AGENT)
        p.apply_settings(hwdec=self.setting("hwdec", "auto-copy-safe"),
                         buffer_mb=self.setting("buffer_mb", 64),
                         audio_delay_ms=self.setting("audio_delay_ms", 0), timeshift_min=0,
                         passthrough=self.setting("passthrough", "off"),
                         audio_channels=self.setting("audio_channels", "auto"))
        return p

    def open_multiview(self, channel=None):
        """Up to four live channels at once; starts with ``channel`` (or what's playing)."""
        if self.multiview.is_open():
            if channel is not None:
                free = next((i for i, t in enumerate(self.multiview.tiles) if t.channel is None), None)
                if free is None:
                    self.toast("Multiview is full — remove a tile first", 3)
                    return
                key = channel["category_id"] if channel["category_id"] is not None else ALL
                self.multiview.set_channel(free, channel, channels_for(self.conn, key))
            return
        if self.mode in ("vod", "catchup", "recording", "timeshift", "trailer"):
            self.stop_media(reopen=False)
        for layer in (self.menu, self.guide, self.vod, self.drawer):
            if layer.is_open():
                layer.close()
        self.banner.hide()
        self.osd.hide()
        ch = channel if channel is not None else self.current
        rows = self.zap_list
        if ch is not None and channel is not None:
            key = ch["category_id"] if ch["category_id"] is not None else ALL
            rows = channels_for(self.conn, key)
        self.player.stop()
        self.splash.set_visible(False)
        self.mode = "multiview"
        self.multiview.open(ch, rows)
        self.toast("Multiview — OK on a tile to add a channel", 4)
        self._check_focus_soon()

    def close_multiview(self, channel=None):
        self.multiview.close()
        self.mode = None
        ch = channel or self.current
        if ch is not None:
            key = ch["category_id"] if ch["category_id"] is not None else ALL
            self.current = None   # force a real re-tune
            self.tune(ch, None, key, channels_for(self.conn, key))
        else:
            self.splash.set_visible(True)
        self._check_focus_soon()

    def _mv_pick(self, slot: int):
        self._mv_slot = slot
        self.drawer.open()
        self._check_focus_soon()

    def _mv_tile_menu(self, slot: int, channel):
        self._mv_slot = slot
        items = [MenuItem("Choose channel", lambda: self._mv_pick(slot))]
        if channel is not None:
            items = [MenuItem("Full screen", lambda: self.close_multiview(channel)),
                     MenuItem("Change channel", lambda: self._mv_pick(slot)),
                     MenuItem("Remove from Multiview", lambda: self.multiview.remove(slot))]
        items.append(MenuItem("Leave Multiview", lambda: self.close_multiview(self.multiview.focused_channel())))
        self.remote.after_ok_release(lambda: self.menu.open(
            channel["name"] if channel is not None else f"Tile {slot + 1}", "Multiview", items, [], None))

    # -- parental controls ---------------------------------------------------- #

    def _needs_pin(self, setting_key: str | None = None) -> bool:
        if self.unlocked or not db.has_pin(self.conn):
            return False
        restricted = bool(db.get_profile(self.conn)["restricted"])
        if setting_key == "lock_settings" and restricted:
            return True
        return bool(setting_key and self.setting(setting_key, 0))

    def require_pin(self, on_ok, reason: str = "Enter PIN", on_cancel=None):
        """Run ``on_ok`` once the parental PIN is entered (immediately if no PIN / unlocked).
        ``on_cancel`` runs on a wrong PIN or Cancel / BACK."""
        if self.unlocked or not db.has_pin(self.conn):
            on_ok()
            return

        def check(pin):
            if db.check_pin(self.conn, pin):
                self.unlocked = True
                self.toast("Unlocked until xStreamLab restarts", 2)
                GLib.idle_add(lambda: on_ok() and False)
            else:
                self.toast("Wrong PIN", 2)
                if on_cancel:
                    on_cancel()
        self.ask_pin(reason, check, on_cancel=on_cancel)

    def ask_pin(self, heading: str, on_pin, body: str = "Enter the parental PIN (number keys or keyboard)",
                on_cancel=None):
        dlg = Adw.AlertDialog(heading=heading, body=body)
        entry = Gtk.PasswordEntry(show_peek_icon=False)
        entry.set_input_purpose(Gtk.InputPurpose.PIN)
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("ok", "OK")
        dlg.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("ok")
        dlg.set_close_response("cancel")
        dlg.pin_entry = entry          # on_action feeds remote number keys into it
        done = {"v": False}

        def finish(ok):
            if done["v"]:
                return
            done["v"] = True
            if ok:
                on_pin(entry.get_text())
            elif on_cancel:
                on_cancel()

        dlg.connect("response", lambda _d, r: finish(r == "ok"))
        entry.connect("activate", lambda *_: (finish(True), dlg.close()))
        dlg.connect("closed", lambda *_: self._check_focus_soon())
        self.show_dialog(dlg)
        GLib.idle_add(lambda: entry.grab_focus() and False)

    def set_new_pin(self, then=None):
        """Ask for a new PIN twice (after the current one, if any)."""
        def first(pin):
            if not (pin.isdigit() and 4 <= len(pin) <= 8):
                self.toast("Use 4 to 8 digits", 3)
                return

            def second(again):
                if again != pin:
                    self.toast("PINs didn't match", 3)
                    return
                db.set_pin(self.conn, pin)
                self.unlocked = True
                self.toast("PIN set", 2)
                if then:
                    then()
            GLib.idle_add(lambda: self.ask_pin("Confirm new PIN", second, "Enter it again") and False)

        def start():
            self.ask_pin("New PIN", first, "4 to 8 digits")
        if db.has_pin(self.conn):
            self.unlocked = False
            self.require_pin(start, "Enter current PIN")
        else:
            start()

    def remove_pin(self):
        def go():
            db.set_pin(self.conn, None)
            self.toast("PIN removed — locks are off", 3)
        self.unlocked = False
        self.require_pin(go, "Enter PIN to remove it")

    def relock(self):
        self.unlocked = False
        self.toast("Locked again", 2)

    def toggle_category_lock(self, cat):
        def go():
            db.set_category_locked(self.conn, cat["id"], not cat["locked"])
            self.toast(("Locked: " if not cat["locked"] else "Unlocked: ") + cat["name"], 2)
            self._after_edit()
        if not db.has_pin(self.conn):
            self.toast("Set a PIN first", 2)
            self.set_new_pin(then=go)
            return
        self.require_pin(go, "Enter PIN to change locks")

    # -- profiles ------------------------------------------------------------- #

    def _apply_profile_mode(self):
        drawer_mod.RESTRICTED = bool(db.get_profile(self.conn)["restricted"])

    def open_profile_picker(self):
        self.remote.after_ok_release(self._open_profile_picker)

    def _open_profile_picker(self):
        cur = db.current_profile_id(self.conn)
        items = []
        for p in db.list_profiles(self.conn):
            text = ("✓ " if p["id"] == cur else "") + p["name"] + ("  (restricted)" if p["restricted"] else "")
            items.append(MenuItem(text, lambda p=p: self.switch_profile(p["id"])))
        items.append(MenuItem("Manage profiles…", lambda: self.open_settings("profiles")))
        self.menu.open("Profiles", f'Watching as {db.get_profile(self.conn)["name"]}', items, [], None)

    def switch_profile(self, profile_id: int):
        cur = db.get_profile(self.conn)
        if profile_id == cur["id"]:
            return

        def go():
            if self.mode == "vod":
                self.stop_media(reopen=False)
            db.switch_profile(self.conn, profile_id)
            new = db.get_profile(self.conn, profile_id)
            self._apply_profile_mode()
            if new["restricted"]:
                self.unlocked = False
            for layer in (self.guide, self.vod, self.drawer):
                if layer.is_open():
                    layer.close()
            self.zap_key = ALL
            self.reload()
            self.toast(f'Profile: {new["name"]}', 3)
            cid = db.get_setting(self.conn, "last_channel_id")
            ch = db.get_channel(self.conn, int(cid)) if cid else None
            if ch is not None and channels_for(self.conn, ALL) and \
                    ch["id"] in {c["id"] for c in channels_for(self.conn, ALL)}:
                self._auto_tune()
            elif self.current is not None and not drawer_mod._visible(self.conn, [self.current]):
                self.player.stop()
                self.current = None
                self.splash.set_label("Press OK to browse channels")
                self.splash.set_visible(True)
        if cur["restricted"] and db.has_pin(self.conn):
            self.unlocked = False
            self.require_pin(go, "Enter PIN to leave this profile")
        else:
            go()

    # -- backup / restore ----------------------------------------------------- #

    def backup_dir(self) -> str:
        return os.path.expanduser(self.setting("backup_dir", "") or os.path.join(os.path.expanduser("~"), "xstreamlab-backups"))

    def backup_now(self) -> str | None:
        name = time.strftime("xstreamlab-backup-%Y-%m-%d-%H%M") + db.BACKUP_SUFFIX
        try:
            path = db.backup_to(self.conn, os.path.join(self.backup_dir(), name))
        except (OSError, Exception) as e:  # disk full, share gone, permissions…
            log.exception("backup failed")
            self.toast(f"Backup failed: {e}", 5)
            return None
        self.toast(f"Backed up to {path}", 5)
        return str(path)

    def list_backups(self) -> list[str]:
        folder = self.backup_dir()
        try:
            files = [os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(db.BACKUP_SUFFIXES)]
        except OSError:
            return []
        return sorted(files, key=os.path.getmtime, reverse=True)

    def restore_backup(self, path: str):
        problem = db.validate_backup(path)
        if problem:
            self.toast(problem, 4)
            return
        dlg = Adw.AlertDialog(
            heading="Restore this backup?",
            body=f"{os.path.basename(path)}\n\nPlaylists, favorites, groups, profiles and settings are "
                 "replaced and xStreamLab restarts. The guide downloads again afterwards. Your current data is "
                 "kept as a .before-restore file.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("restore", "Restore & restart")
        dlg.set_response_appearance("restore", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d, r):
            if r != "restore":
                return
            db_file = self.conn.execute("PRAGMA database_list").fetchone()[2]
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            try:
                db.stage_restore(path, db_file)
            except OSError as e:
                self.toast(f"Restore failed: {e.strerror}", 4)
                return
            self.toast("Restoring… restarting xStreamLab", 3)
            GLib.timeout_add(600, lambda: self._restart() and False)
        dlg.connect("response", on_resp)
        dlg.connect("closed", lambda *_: self._check_focus_soon())
        self.show_dialog(dlg)

    # -- reminders & recordings ------------------------------------------------ #

    def _schedule_tick(self):
        try:
            self.recorder.tick()
            self._check_reminders()
        except Exception:  # never let the timer die
            log.exception("schedule tick failed")
        return GLib.SOURCE_CONTINUE

    def _check_reminders(self):
        now = int(time.time())
        db.prune_reminders(self.conn, now)
        switch = self.setting("reminder_action", "ask") == "switch"
        for r in db.due_reminders(self.conn, now):
            ch = db.get_channel(self.conn, r["channel_id"])
            if ch is None:
                db.mark_reminder(self.conn, r["id"], 2)
                continue
            if switch:
                if r["start_ts"] > now and r["notified"] == 0:
                    self.toast(f'In 1 minute: {r["title"]} — switching to {ch["name"]}', 8)
                    db.mark_reminder(self.conn, r["id"], 1)
                elif r["start_ts"] <= now:
                    db.mark_reminder(self.conn, r["id"], 2)
                    self.watch_channel(ch)
                    self.toast(f'Reminder: {r["title"]}', 4)
            elif r["notified"] == 0:
                db.mark_reminder(self.conn, r["id"], 2)
                self._reminder_dialog(r, ch)

    def _reminder_dialog(self, r, ch):
        mins = max(0, (r["start_ts"] - int(time.time()) + 59) // 60)
        when = "now" if mins == 0 else f"in {mins} minute{'s' * (mins != 1)}"
        dlg = Adw.AlertDialog(heading=r["title"], body=f'Starts {when} on {ch["name"]} '
                              f'({fmt_time(r["start_ts"])} – {fmt_time(r["end_ts"])})')
        dlg.add_response("dismiss", "Dismiss")
        dlg.add_response("watch", "Watch")
        dlg.set_response_appearance("watch", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("watch")
        dlg.set_close_response("dismiss")
        dlg.connect("response", lambda _d, resp: resp == "watch" and self.watch_channel(ch))
        dlg.connect("closed", lambda *_: self._check_focus_soon())
        self.show_dialog(dlg)

    def watch_channel(self, ch):
        """Jump to a channel from anywhere (reminders): leave movies / guide / menus."""
        if self.multiview.is_open():
            self.multiview.close()
        if self.mode in ("vod", "recording", "catchup", "timeshift", "trailer"):
            self.stop_media(reopen=False)
        for layer in (self.menu, self.guide, self.vod, self.drawer):
            if layer.is_open():
                layer.close()
        key = ch["category_id"] if ch["category_id"] is not None else ALL
        self.tune(ch, None, key, channels_for(self.conn, key))

    def toggle_reminder(self, ch, title: str, start: int, end: int):
        if db.has_reminder(self.conn, ch["id"], start):
            db.delete_reminder(self.conn, ch["id"], start)
            self.toast(f"Reminder removed: {title}", 2)
        else:
            db.add_reminder(self.conn, ch["id"], title, start, end)
            self.toast(f"Reminder set: {title} at {fmt_time(start)}", 3)
        self.guide.reload()

    def toggle_recording(self, ch, title: str, start: int, end: int):
        """Schedule (or cancel / stop) recording a programme; ``start <= now`` records now."""
        existing = db.recording_for(self.conn, ch["id"], max(start, int(time.time())))
        if existing is not None:
            self.recorder.stop(existing["id"])
            self.toast(("Recording stopped: " if existing["status"] == "recording" else "Recording cancelled: ")
                       + existing["title"], 3)
        elif not Recorder.available():
            self.toast("Recording needs ffmpeg — run xstreamlab-setup-codecs", 5)
            return
        else:
            db.add_recording(self.conn, ch, title, start, end)
            if start <= time.time() + 60:
                self.recorder.tick()
            else:
                self.toast(f"Will record {title} at {fmt_time(start)}", 3)
        self.guide.reload()

    def record_now(self, ch):
        cur, _nxt = now_next(self.conn, ch)
        now = int(time.time())
        if cur is not None:
            self.toggle_recording(ch, cur["title"], now, cur["end_ts"])
        else:
            self.toggle_recording(ch, f'{ch["name"]} {time.strftime("%H:%M")}', now, now + 3600)

    def open_recordings(self):
        dlg = RecordingsDialog(self)
        dlg.connect("closed", lambda *_: self._check_focus_soon())
        self.show_dialog(dlg)
        self._check_focus_soon()

    def _auto_refresh_tick(self):
        self._auto_refresh()
        return GLib.SOURCE_CONTINUE

    def _auto_refresh(self):
        """Re-import playlists (and guides) older than the chosen interval."""
        hours = self.setting("auto_refresh_h", 0)
        if hours > 0:
            cutoff = time.time() - hours * 3600
            for pl in db.list_playlists(self.conn):
                if (pl["last_updated"] or 0) < cutoff:
                    log.info("auto-refresh: %s", pl["name"])
                    self.import_playlist(pl["id"], quiet=True)
        return GLib.SOURCE_REMOVE

    def set_sleep_timer(self, minutes: int):
        for attr in ("_sleep_timer", "_sleep_warn"):
            if getattr(self, attr):
                GLib.source_remove(getattr(self, attr))
                setattr(self, attr, 0)
        self.sleep_until = 0
        self.sleep_minutes = 0
        if minutes <= 0:
            self.toast("Sleep timer off", 2)
            return
        self.sleep_minutes = minutes
        self.sleep_until = time.time() + minutes * 60
        self._sleep_timer = GLib.timeout_add_seconds(minutes * 60, self._sleep_fire)
        if minutes > 1:
            self._sleep_warn = GLib.timeout_add_seconds((minutes - 1) * 60, self._sleep_warning)
        self.toast(f"Sleep timer: playback stops in {minutes} min", 3)

    def _sleep_warning(self):
        self._sleep_warn = 0
        self.toast("Sleep timer: stopping in 1 minute — open Settings to cancel", 10)
        return GLib.SOURCE_REMOVE

    def _sleep_fire_mv(self):
        if self.multiview.is_open():
            self.multiview.close()

    def _sleep_fire(self):
        self._sleep_fire_mv()
        self._sleep_timer = 0
        self.sleep_until = 0
        self.sleep_minutes = 0
        if self.mode == "vod":
            self._save_progress(final=True)
        self._end_media()
        self.mode = None
        self.player.stop()
        self.splash.set_label("Sleep timer — playback stopped. Press OK to watch again")
        self.splash.set_visible(True)
        return GLib.SOURCE_REMOVE

    # -- Codecs ------------------------------------------------------------- #

    SETUP_CODECS = "/usr/bin/xstreamlab-setup-codecs"

    @staticmethod
    def _has_restricted_codecs() -> bool:
        """False on Fedora when only ffmpeg-free (no H.264/HEVC decoders) is installed."""
        if not shutil.which("rpm"):
            return True
        def installed(pkg):
            return subprocess.run(["rpm", "-q", pkg], capture_output=True).returncode == 0
        if installed("libavcodec-free") and not installed("libavcodec-freeworld"):
            return False
        return True

    def _check_codecs_at_start(self):
        try:
            if not self._has_restricted_codecs():
                self.offer_codec_install("h264")
        except OSError:
            pass
        return GLib.SOURCE_REMOVE

    def offer_codec_install(self, codec: str):
        if self._codec_prompted or not os.path.exists(self.SETUP_CODECS):
            if not os.path.exists(self.SETUP_CODECS):
                self.toast(f"No decoder for {codec} — install full FFmpeg (RPM Fusion)", 6)
            return
        self._codec_prompted = True
        dlg = Adw.AlertDialog(
            heading="Video codecs missing",
            body=(f"This system can't decode {codec.upper()} video, so channels play sound "
                  "with a black screen. Install the full FFmpeg and GPU drivers from RPM Fusion? "
                  "You'll be asked for your password."))
        dlg.add_response("later", "Not now")
        dlg.add_response("install", "Install codecs")
        dlg.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("install")
        dlg.set_close_response("later")
        dlg.connect("response", lambda _d, r: r == "install" and self._run_codec_setup())
        self.show_dialog(dlg)

    def _run_codec_setup(self):
        self.toast("Installing codecs… this can take a few minutes", 5)
        try:
            proc = Gio.Subprocess.new(["pkexec", self.SETUP_CODECS],
                                      Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as e:
            self.toast(f"Couldn't start codec install: {e.message}", 6)
            return

        def finished(p, res):
            try:
                _out, err = p.communicate_utf8_finish(res)
            except GLib.Error as e:
                self.toast(f"Codec install failed: {e.message}", 6)
                return
            if p.get_exit_status() != 0:
                last = (err or "").strip().splitlines()[-1:] or ["cancelled"]
                self.toast(f"Codec install failed: {last[0]}", 6)
                return
            dlg = Adw.AlertDialog(heading="Codecs installed",
                                  body="Restart xStreamLab to use them.")
            dlg.add_response("later", "Later")
            dlg.add_response("restart", "Restart now")
            dlg.set_response_appearance("restart", Adw.ResponseAppearance.SUGGESTED)
            dlg.set_default_response("restart")
            dlg.set_close_response("later")
            dlg.connect("response", lambda _d, r: r == "restart" and self._restart())
            self.show_dialog(dlg)

        proc.communicate_utf8_async(None, None, finished)

    def _restart(self):
        launcher = shutil.which("xstreamlab") or shutil.which("xlab-tv")
        if launcher:
            self._on_close()
            os.execv(launcher, [launcher])

    # -- UI construction ---------------------------------------------------- #

    def _build_ui(self):
        self.toasts = Adw.ToastOverlay()
        overlay = Gtk.Overlay()
        self.toasts.set_child(overlay)
        self.set_content(self.toasts)

        self.player = Player()
        overlay.set_child(self.player)

        self.splash = label("Press OK to browse channels", "splash", xalign=0.5, ellipsize=False)
        self.splash.set_halign(Gtk.Align.CENTER)
        self.splash.set_valign(Gtk.Align.CENTER)
        self.splash.set_can_target(False)
        overlay.add_overlay(self.splash)

        self._play_token = None
        self.multiview = Multiview(self.logos, make_player=self._make_tile_player, on_pick=self._mv_pick,
                                   resolve=self.resolve_async,
                                   on_exit=self.close_multiview, on_tile_menu=self._mv_tile_menu,
                                   get_volume=lambda: 0 if self.player._prop("mute")
                                   else (self.player._prop("volume") or 100),
                                   toast=lambda t: self.toast(t, 3))
        self._mv_slot = 0
        overlay.add_overlay(self.multiview)

        self.banner = InfoBanner(self.conn, self.logos, on_pill=self._on_pill,
                                 get_info=self.player.get_stream_info, on_history=self._tune_history)
        overlay.add_overlay(self.banner)

        self.drawer = ChannelDrawer(
            self.conn, self.logos,
            on_tune=self._tune_from_drawer,
            on_menu=self.open_channel_menu,
            on_nav=self._on_nav,
            get_playing=lambda: (self.current, self.zap_key),
            is_blocked=lambda: self.menu.is_open() or self.top_dialog() is not None,
            on_closed=self._check_focus_soon,
            on_media=self.open_media_item,
            on_cat_menu=self.open_category_menu,
        )
        overlay.add_overlay(self.drawer)

        self.numbers = NumberOSD(resolve=self._number_name, on_commit=self._tune_number)
        overlay.add_overlay(self.numbers)

        self.osd = PlaybackOSD(self._media_position)
        overlay.add_overlay(self.osd)

        self.guide = EpgGrid(
            self.conn, self.logos,
            get_playing=lambda: (self.current, self.mode),
            on_tune=self._tune_from_guide,
            on_fullscreen=self.close_guide,
            on_catchup=self.play_catchup,
            on_remind=self.toggle_reminder,
            on_record=self.toggle_recording,
            on_nav=self._on_nav,
            on_closed=self._on_view_closed,
            toast=lambda t: self.toast(t, 3),
        )
        overlay.add_overlay(self.guide)

        self.vod = VodBrowser(
            self.conn,
            on_play=self.play_media,
            on_trailer=self.play_trailer,
            on_nav=self._on_nav,
            on_closed=self._on_vod_closed,
            toast=lambda t: self.toast(t, 3),
        )
        overlay.add_overlay(self.vod)

        self.menu = ChannelMenu(on_closed=self._on_menu_closed)
        overlay.add_overlay(self.menu)

        self.settings_panel = SettingsPanel(self, on_closed=self._check_focus_soon)
        overlay.add_overlay(self.settings_panel)

        act = Gio.SimpleAction.new("toggle-fullscreen", None)
        act.connect("activate", lambda *_: self.toggle_fullscreen())
        self.add_action(act)

    # -- data ---------------------------------------------------------------- #

    def reload(self):
        """Playlists/channels changed (import, delete): refresh lists and the zap list."""
        if self.zap_key is not None:
            self.zap_list = channels_for(self.conn, self.zap_key)
        self.drawer.reload()
        self.guide.reload()
        self.vod.reload()

    def _refresh_current(self):
        if self.current is not None:
            self.current = db.get_channel(self.conn, self.current["id"]) or self.current

    # -- playback ------------------------------------------------------------ #

    def tune(self, channel, number: int | None = None, key=None, rows: list | None = None):
        if not self.unlocked and db.has_pin(self.conn) and db.is_channel_locked(self.conn, channel):
            self.require_pin(lambda: self._tune(channel, number, key, rows), f'{channel["name"]} is locked')
            return
        self._tune(channel, number, key, rows)

    def _tune(self, channel, number: int | None = None, key=None, rows: list | None = None):
        if not channel["stream_url"]:
            self.toast(f'{channel["name"]}: no stream URL')
            return
        old_key = self.zap_key
        if rows is not None:
            self.zap_list, self.zap_key = rows, key
        if number is None:
            ids = [c["id"] for c in self.zap_list]
            number = ids.index(channel["id"]) + 1 if channel["id"] in ids else 0
        if self.current is not None and self.current["id"] != channel["id"]:
            self.prev = (self.current["id"], old_key)
            self._push_history(self.current["id"])
        self._end_media()
        self.current = channel
        self.current_number = number
        self.mode = "live"
        self._play(channel["stream_url"])
        db.set_setting(self.conn, "last_channel_id", channel["id"])
        db.set_setting(self.conn, "last_category", _key_str(self.zap_key))
        self.drawer.set_playing(channel["id"])
        self.guide.set_playing()
        if not (self.drawer.is_open() or self.menu.is_open() or self.guide.is_open() or self.vod.is_open()):
            self._show_banner()

    # -- channel history (banner "Recently watched") ------------------------- #

    def _history_ids(self) -> list[int]:
        try:
            return [int(i) for i in json.loads(db.get_setting(self.conn, "history") or "[]")]
        except (ValueError, TypeError):
            return []

    def _push_history(self, channel_id: int):
        ids = [channel_id] + [i for i in self._history_ids() if i != channel_id]
        db.set_setting(self.conn, "history", json.dumps(ids[:20]))

    def _update_history_strip(self):
        cur = self.current["id"] if self.current is not None else None
        rows = []
        for cid in self._history_ids():
            if cid == cur:
                continue
            ch = db.get_channel(self.conn, cid)
            if ch is not None and not ch["hidden"] and ch["stream_type"] == "live":
                rows.append(ch)
        self.banner.set_history(rows)

    def _tune_history(self, ch):
        key = ch["category_id"] if ch["category_id"] is not None else ALL
        self.tune(ch, None, key, channels_for(self.conn, key))

    def _show_banner(self, timeout=None):
        if self.current is None:
            return
        self._refresh_current()
        self._update_history_strip()
        rec = db.recording_for(self.conn, self.current["id"], int(time.time()))
        self.banner.set_pill_on("record", rec is not None and rec["status"] == "recording")
        self.banner.set_pill_label("sleep", f"Sleep {self.sleep_minutes} min" if self.sleep_until else "Sleep")
        if timeout is None:
            self.banner.show(self.current, self.current_number)
        else:
            self.banner.show(self.current, self.current_number, timeout)

    def resolve_async(self, url: str, on_url, on_error=None):
        """Stalker channels get a fresh link from the portal (network) before playing."""
        if not url.startswith(parsers.STALKER_SCHEME):
            on_url(url)
            return

        def work():
            conn = db.connect(self.db_path)
            try:
                real = parsers.resolve_url(conn, url)
                GLib.idle_add(lambda: on_url(real) and False)
            except Exception as e:  # portal down, MAC refused…
                log.warning("stalker link failed: %s", e)
                GLib.idle_add(lambda e=e: (on_error or (lambda m: self.toast(m, 4)))(f"Portal: {e}") and False)
            finally:
                conn.close()
        threading.Thread(target=work, name="stalker-link", daemon=True).start()

    def _play(self, url: str, start: float | None = None):
        self._play_failed = False
        self.splash.set_visible(False)
        if url.startswith(parsers.STALKER_SCHEME):
            token = self._play_token = object()

            def go(real):
                if self._play_token is token:       # not zapped away meanwhile
                    self.player.play(real, start)

            def fail(msg):
                if self._play_token is token:
                    self._on_playback_error(self.player, msg)
            self.resolve_async(url, go, fail)
            return
        self._play_token = None
        self.player.play(url, start)

    def _tune_from_guide(self, channel, number, key, rows):
        self.tune(channel, number, key, rows)

    def _tune_from_drawer(self, channel, number, key, rows):
        self.drawer.close()
        if self.multiview.is_open():
            slot = self._mv_slot
            put = lambda: self.multiview.set_channel(slot, channel, rows)  # noqa: E731
            if not self.unlocked and db.has_pin(self.conn) and db.is_channel_locked(self.conn, channel):
                self.require_pin(put, f'{channel["name"]} is locked')
            else:
                put()
            return
        self.tune(channel, number, key, rows)

    def zap(self, step: int):
        """``+1`` = next channel (higher number), ``-1`` = previous; wraps around."""
        if not self.zap_list:
            self.zap_list = channels_for(self.conn, self.zap_key)
        if not self.zap_list:
            return
        ids = [c["id"] for c in self.zap_list]
        idx = ids.index(self.current["id"]) if self.current is not None and self.current["id"] in ids else -1
        idx = (idx + step) % len(self.zap_list)
        self.tune(self.zap_list[idx], idx + 1)

    def recall(self):
        """Last Channel Recall: jump back to the previously watched channel (and back again)."""
        ch = db.get_channel(self.conn, self.prev[0]) if self.prev else None
        if ch is None:
            self.toast("No previous channel", 2)
            return
        key = self.prev[1]
        rows = channels_for(self.conn, key)
        if ch["id"] not in [r["id"] for r in rows]:
            key, rows = ALL, channels_for(self.conn, ALL)
        self.tune(ch, None, key, rows)

    def _auto_tune(self):
        cid = db.get_setting(self.conn, "last_channel_id")
        ch = db.get_channel(self.conn, int(cid)) if cid else None
        if ch is None:
            log.info("no last channel to auto-tune")
            self.drawer.open()
            return GLib.SOURCE_REMOVE
        key = _key_parse(db.get_setting(self.conn, "last_category"))
        if key is None:
            key = ch["category_id"] if ch["category_id"] is not None else ALL
        rows = channels_for(self.conn, key)
        if ch["id"] not in [r["id"] for r in rows]:
            key, rows = ALL, channels_for(self.conn, ALL)
        log.info("auto-tune to last channel: %s", ch["name"])
        self.tune(ch, None, key, rows)
        startup = self.setting("startup", "last")
        if startup == "list":
            self.banner.hide()
            self.drawer.open()
        elif startup == "guide":
            self.open_guide()
        return GLib.SOURCE_REMOVE

    def _on_playback_started(self, _p):
        if self.banner.is_visible():
            self.banner.refresh()
        if self.setting("afr", 0) and self.afr.available():
            GLib.timeout_add(1500, self._match_frame_rate)   # fps is known once frames flow

    def _match_frame_rate(self):
        fps = self.player.video_fps()

        def work():
            label_ = self.afr.match(fps)
            if label_:
                GLib.idle_add(lambda: self.toast(f"Display {label_} for {fps:.3g} fps video", 2) and False)
        if fps:
            threading.Thread(target=work, name="afr", daemon=True).start()
        return GLib.SOURCE_REMOVE

    def _on_playback_error(self, _p, msg):
        self._play_failed = True
        if self.mode in ("vod", "catchup", "recording", "timeshift", "trailer") and self.media is not None:
            self.toast(f"{self.media.title}: {msg}")
            self.stop_media()
            return
        name = self.current["name"] if self.current is not None else "Stream"
        self.toast(f"{name}: {msg}")
        self.splash.set_label("Playback failed — press OK to pick another channel")
        self.splash.set_visible(not (self.guide.is_open() or self.vod.is_open()))
        self.guide.set_playing()

    def _on_eof(self, _p):
        if self.mode in ("vod", "catchup", "recording", "timeshift", "trailer") and self.media is not None:
            self.stop_media(finished=True)

    # -- TV Guide ------------------------------------------------------------- #

    def open_guide(self):
        if self.mode in ("vod", "recording", "timeshift", "trailer"):
            self.stop_media(reopen=False)
            self._resume_live()
        self.vod.close()
        self.banner.hide()
        self.drawer.close()
        self.menu.close()
        self.osd.hide()
        self.splash.set_visible(False)
        self.player.set_pip(PIP_RECT)
        self.guide.open(self.zap_key)
        self._check_focus_soon()

    def close_guide(self):
        """Leave the guide to full-screen playback (BACK / OK on the playing channel)."""
        self.guide.close()

    def _on_view_closed(self):
        self.player.set_pip(None)
        self.splash.set_visible(self.player.current_url is None or self._play_failed)
        if self.mode == "live" and self.current is not None and not self.vod.is_open():
            self.banner.show(self.current, self.current_number)
        self._check_focus_soon()

    # -- catch-up / movies / episodes -------------------------------------------- #

    def play_catchup(self, channel, start: int, end: int, title: str):
        url = parsers.catchup_url_for(db.get_playlist(self.conn, channel["playlist_id"]), channel, start, end)
        if url is None:
            self.toast(f'{channel["name"]}: this playlist doesn’t offer catch-up URLs')
            return
        self._end_media()
        self.current = channel
        self.mode = "catchup"
        self.media = PlayRequest(url, title, f'{channel["name"]}  ·  {fmt_time(start)} – {fmt_time(end)}  ·  catch-up',
                                 channel["id"], "", 0)
        self.drawer.set_playing(channel["id"])
        self.guide.close()
        self._play(url)
        self.osd.set_media(self.media.title, self.media.subtitle)
        self.osd.show()

    def start_timeshift(self):
        """Pause live TV; ◀▶ then rewind / skip inside the buffer, BACK jumps to live."""
        ch = self.current
        self._end_media()
        self.mode = "timeshift"
        self.media = PlayRequest(ch["stream_url"], ch["name"], "Timeshift", ch["id"], "", 0)
        self.banner.hide()
        if not self.player.is_paused():
            self.player.toggle_pause()
        self.osd.set_media(ch["name"], "Timeshift  ·  live TV is paused", live=True)
        self.osd.show()

    def play_recording(self, rec):
        if not rec["path"] or not os.path.exists(rec["path"]):
            self.toast("Recording file not found", 3)
            return
        self.guide.close()
        self.vod.close()
        self.drawer.close()
        self.banner.hide()
        self._end_media()
        self.mode = "recording"
        self.media = PlayRequest(rec["path"], rec["title"], rec["channel_name"], rec["channel_id"] or 0, "", 0)
        self.player.set_pip(None)
        self._play(rec["path"])
        self.osd.set_media(rec["title"], f'{rec["channel_name"]}  ·  '
                           + time.strftime("%a %d %b %H:%M", time.localtime(rec["start_ts"])))
        self.osd.show()

    def play_trailer(self, url: str, title: str):
        """YouTube trailer: in-app through yt-dlp if installed, otherwise the web browser."""
        if not shutil.which("yt-dlp"):
            try:
                Gio.AppInfo.launch_default_for_uri(url, None)
                self.toast("Trailer opened in your browser (install yt-dlp to play it here)", 4)
            except GLib.Error as e:
                self.toast(f"Couldn't open the trailer: {e.message}", 4)
            return
        self._end_media()
        self.mode = "trailer"
        self.media = PlayRequest(url, f"{title} — trailer", "Trailer", 0, "", 0)
        self.vod.suspend()
        self.player.set_pip(None)
        self._play_failed = False
        self.splash.set_visible(False)
        self._play_token = None
        self.player.play(url, ytdl=True)
        self.osd.set_media(self.media.title, "Trailer  ·  BACK to return")
        self.osd.show()

    def play_media(self, req: PlayRequest):
        """Play a movie / episode full screen (from the browser)."""
        if self.setting("external_vod", 0) and self.external_player_name():
            self.vod.suspend()
            self.open_external(req.url, req.title, back=lambda: self.vod.resume())
            return
        self._end_media()
        self.mode = "vod"
        self.media = req
        self.vod.suspend()
        self.player.set_pip(None)
        self._play(req.url, req.start or None)
        self.osd.set_media(req.title, req.subtitle + (f"  ·  resumed at {fmt_clock(req.start)}" if req.start else ""))
        self.osd.show()
        self._save_timer = GLib.timeout_add_seconds(PROGRESS_SAVE_S, self._save_progress)

    def _media_position(self):
        if self.mode == "timeshift":
            rng = self.player.buffered_range()
            pos = self.player.time_pos()
            if rng and pos is not None:
                return pos - rng[0], rng[1] - rng[0], self.player.is_paused()
            return None, None, self.player.is_paused()
        return self.player.time_pos(), self.player.duration(), self.player.is_paused()

    def _save_progress(self, final: bool = False) -> bool:
        """Store the resume point; returns ``True`` (timer: keep going) / ``watched`` when final."""
        req = self.media
        if req is None or self.mode != "vod":
            return False
        pos, dur = self.player.time_pos(), self.player.duration()
        if pos is not None and dur:
            watched = db.save_progress(self.conn, req.channel_id, req.episode_id, pos, dur, req.title)
            return watched if final else True
        return False if final else True

    def _end_media(self):
        """Forget the current movie/catch-up session (saving a movie's position first)."""
        if self.mode == "vod":
            self._save_progress(final=True)
        if self._save_timer:
            GLib.source_remove(self._save_timer)
            self._save_timer = 0
        self.media = None
        self.osd.hide()

    def stop_media(self, finished: bool = False, reopen: bool = True):
        """Leave vod/catch-up playback: movies go back to the browser, catch-up to the guide."""
        mode, req = self.mode, self.media
        if finished and mode == "vod" and req is not None:
            dur = self.player.duration() or 0
            db.save_progress(self.conn, req.channel_id, req.episode_id, dur, dur, req.title)
            if self._save_timer:
                GLib.source_remove(self._save_timer)
                self._save_timer = 0
            self.mode = None  # already saved as watched
        self._end_media()
        self.mode = None
        self.player.stop()
        if not reopen:
            return
        if mode == "vod":
            self.vod.resume(finished_episode=req.episode_id if finished and req and req.episode_id else None)
        elif mode == "catchup":
            self._resume_live()
            self.open_guide()
        elif mode == "timeshift":
            self._resume_live()        # BACK = jump to live again
        elif mode == "recording":
            self._resume_live()
            self.open_recordings()
        elif mode == "trailer":
            self.vod.resume()
        self._check_focus_soon()

    def _resume_live(self):
        if self.current is not None:
            self.tune(self.current, self.current_number)
        else:
            self.splash.set_label("Press OK to browse channels")

    # -- number entry ---------------------------------------------------------- #

    def _zap_rows(self) -> list:
        if not self.zap_list:
            self.zap_list = channels_for(self.conn, self.zap_key)
        return self.zap_list

    def _number_name(self, n: int) -> str | None:
        rows = self._zap_rows()
        return rows[n - 1]["name"] if 1 <= n <= len(rows) else None

    def _tune_number(self, n: int):
        rows = self._zap_rows()
        if not 1 <= n <= len(rows):
            self.toast(f"No channel {n}", 2)
            return
        self.drawer.close()
        self.menu.close()
        if self.mode == "vod":
            self.stop_media(reopen=False)
        self.tune(rows[n - 1], n, self.zap_key, rows)

    # -- channel actions ------------------------------------------------------- #

    def toggle_favorite(self, channel):
        channel = db.get_channel(self.conn, channel["id"]) or channel
        fav = not channel["is_favorite"]
        db.set_favorite(self.conn, channel["id"], fav)
        self.toast(("Added to" if fav else "Removed from") + f' Favorites: {channel["name"]}', 2)
        self._refresh_current()
        if self.zap_key == FAVORITES:
            self.zap_list = channels_for(self.conn, FAVORITES)
        updated = db.get_channel(self.conn, channel["id"])
        if updated is not None:
            self.banner.update_channel(updated)
        self.drawer.reload()

    def hide_channel(self, channel):
        db.set_channel_hidden(self.conn, channel["id"], True)
        self.toast(f'Hidden: {channel["name"]}', 2)
        self.zap_list = channels_for(self.conn, self.zap_key)
        self.drawer.reload()

    def cycle_audio(self) -> str:
        t = self.player.cycle_audio()
        self.toast(f"Audio: {t}", 2)
        return t

    def cycle_subtitles(self) -> str:
        t = self.player.cycle_subtitles()
        self.toast(f"Subtitles: {t}", 2)
        return t

    def _on_pill(self, key: str):
        if key == "guide":
            self.open_guide()
        elif key == "audio":
            self.cycle_audio()
        elif key == "subtitles":
            self.cycle_subtitles()
        elif key == "favorite" and self.current is not None:
            self.toggle_favorite(self.current)
        elif key == "record" and self.current is not None:
            self.record_now(self.current)
            rec = db.recording_for(self.conn, self.current["id"], int(time.time()))
            self.banner.set_pill_on("record", rec is not None and rec["status"] == "recording")
        elif key == "sleep":
            steps = [0, 15, 30, 60, 90, 120]
            cur = self.sleep_minutes if self.sleep_until else 0
            nxt = steps[(steps.index(cur) + 1) % len(steps)] if cur in steps else 15
            self.set_sleep_timer(nxt)
            self.banner.set_pill_label("sleep", f"Sleep {nxt} min" if nxt else "Sleep")
        elif key == "settings":
            self.banner.hide()
            self.open_settings()
        elif key == "multiview":
            self.banner.hide()
            self.open_multiview()

    def _on_nav(self, name: str):
        if name == "settings":
            self.open_settings()
        elif name == "guide":
            self.open_guide()
        elif name in ("movies", "series"):
            self.open_vod(name)
        elif name == "profiles":
            self.open_profile_picker()
        elif name == "mylist":
            self.open_vod("movies", MYLIST)
        elif name == "recordings":
            self.guide.close()
            self.vod.close()
            self.drawer.close()
            self.open_recordings()
        elif name == "live":
            self.guide.close()
            self.vod.close()
            self.drawer.close()

    def open_vod(self, kind: str, key=None):
        """Movies / Series browser. Live playback stops while browsing (resumes on BACK)."""
        if self._needs_pin("lock_vod"):
            self.require_pin(lambda: self.open_vod(kind, key), "Movies & Series are locked")
            return
        if self.mode == "vod":
            self.stop_media(reopen=False)
        self.guide.close()
        self.drawer.close()
        self.menu.close()
        self.banner.hide()
        self.osd.hide()
        self.player.set_pip(None)
        if self.mode in ("live", "catchup", "recording", "timeshift", "trailer"):
            self._end_media()
            self.mode = None
            self.player.stop()
        self.splash.set_visible(False)
        self.vod.open(kind, key)
        self._check_focus_soon()

    def open_media_item(self, row):
        """A movie / series picked from search: open its detail page."""
        self.open_vod("series" if row["stream_type"] == "series" else "movies")
        self.vod.open_item(row)
        self._check_focus_soon()

    def _on_vod_closed(self):
        if not self.guide.is_open() and self.mode is None:
            self._resume_live()
            if self.current is None:
                self.splash.set_visible(True)
        self._check_focus_soon()

    # -- long-press popup ------------------------------------------------------- #

    def open_channel_menu(self, channel, number: int = 0, page: str = "menu"):
        # Opened once OK is released so the release can't land on the fresh popup.
        self.remote.after_ok_release(lambda: self._open_channel_menu(channel, number, page))

    def _open_channel_menu(self, channel, number: int, page: str):
        channel = db.get_channel(self.conn, channel["id"]) or channel
        playing = self.current is not None and self.current["id"] == channel["id"]
        info = self.player.get_stream_info() if playing else {}
        idx = {}

        def track_item(kind: str):
            if not playing:
                return MenuItem(f"{kind.title()}: tune in to change", None, sensitive=False)
            current = info.get("audio_track" if kind == "audio" else "subtitle_track") or "Off"

            def cycle():
                t = self.cycle_audio() if kind == "audio" else self.cycle_subtitles()
                self.menu.set_item_text(idx[kind], f"{kind.title()}: {t}")
            return MenuItem(f"{kind.title()}: {current}", cycle, keep_open=True)

        items = [MenuItem("Remove from Favorites" if channel["is_favorite"] else "Add to Favorites",
                          lambda: self.toggle_favorite(channel))]
        idx["audio"] = len(items)
        items.append(track_item("audio"))
        idx["subtitles"] = len(items)
        items.append(track_item("subtitles"))
        rec = db.recording_for(self.conn, channel["id"], int(time.time()))
        items.append(MenuItem("Stop Recording" if rec is not None and rec["status"] == "recording"
                              else "Record Now", lambda: self.record_now(channel)))
        items.append(MenuItem("Watch in Multiview", lambda: self.open_multiview(channel)))
        ext = self.external_player_name()
        if ext:
            items.append(MenuItem(f"Open in {ext}", lambda: self.open_external(channel["stream_url"],
                                                                                channel["name"])))
        items.append(MenuItem("Rename Channel", lambda: self._rename_channel(channel)))
        items.append(MenuItem("Add to Group…", lambda: self._group_picker(channel)))
        gkey = self.drawer.cat_key if self.drawer.is_open() else self.zap_key
        if isinstance(gkey, str) and gkey.startswith(GROUP_PREFIX):
            gid = int(gkey[len(GROUP_PREFIX):])
            if gid in db.channel_groups(self.conn, channel["id"]):
                items += [MenuItem("Move Up in Group", lambda: self._move_in_group(gid, channel, -1)),
                          MenuItem("Move Down in Group", lambda: self._move_in_group(gid, channel, 1)),
                          MenuItem("Remove from Group", lambda: self._remove_from_group(gid, channel))]
        items += [MenuItem("Hide Channel", lambda: self.hide_channel(channel)),
                  MenuItem("Channel Info", None)]

        cur, nxt = now_next(self.conn, channel)
        cat = self.conn.execute("SELECT name FROM categories WHERE id=?",
                                (channel["category_id"],)).fetchone() if channel["category_id"] else None
        pl = db.get_playlist(self.conn, channel["playlist_id"])
        rows = [("Number", str(number) if number else "—"),
                ("Group", cat[0] if cat else "—"),
                ("Playlist", pl["name"] if pl else "—"),
                ("EPG ID", channel["epg_channel_id"] or "—"),
                ("Catch-up", f'{channel["catchup_days"]} days' if channel["catchup_days"] else "No")]
        if cur:
            rows.append(("Now", f'{fmt_time(cur["start_ts"])}–{fmt_time(cur["end_ts"])}  {cur["title"]}'))
        if nxt:
            rows.append(("Next", f'{fmt_time(nxt["start_ts"])}–{fmt_time(nxt["end_ts"])}  {nxt["title"]}'))
        if playing and stream_stats(info):
            rows.append(("Stream", stream_stats(info)))
        subtitle = f"{number}  ·  " if number else ""
        subtitle += "Now playing" if playing else (cat[0] if cat else "Channel options")

        if not self.drawer.is_open():
            self.banner.hide()
        self.menu.open(channel["name"], subtitle, items, rows,
                       cur["description"] if cur else None, page)

    # -- channel & group editing ------------------------------------------------ #

    def ask_text(self, heading: str, initial: str, on_ok, body: str | None = None,
                 ok_label: str = "Save"):
        """Small text prompt (keyboard / phone remote). ``on_ok(text)`` on Save or Enter."""
        dlg = Adw.AlertDialog(heading=heading, body=body or "")
        entry = Gtk.Entry(text=initial, activates_default=False)
        entry.select_region(0, -1)
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("ok", ok_label)
        dlg.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("ok")
        dlg.set_close_response("cancel")
        done = {"v": False}

        def finish(ok):
            if done["v"]:
                return
            done["v"] = True
            if ok:
                on_ok(entry.get_text())

        dlg.connect("response", lambda _d, r: finish(r == "ok"))
        entry.connect("activate", lambda *_: (finish(True), dlg.close()))
        dlg.connect("closed", lambda *_: self._check_focus_soon())
        self.show_dialog(dlg)
        GLib.idle_add(lambda: entry.grab_focus() and False)

    def _after_edit(self):
        """Channels / groups changed: refresh the zap list, drawer and guide in place."""
        try:
            self.zap_list = channels_for(self.conn, self.zap_key)
        except (TypeError, ValueError):
            self.zap_key, self.zap_list = ALL, channels_for(self.conn, ALL)
        self._refresh_current()
        self.drawer.reload()
        self.guide.reload()

    def _rename_channel(self, channel):
        orig = channel["orig_name"] if "orig_name" in channel.keys() else None
        body = f"Leave empty to use the playlist name ({orig})" if orig else "Leave empty to reset"

        def save(text):
            db.rename_channel(self.conn, channel["id"], text)
            self.toast("Channel renamed" if text.strip() else "Name reset", 2)
            self._after_edit()
        self.ask_text("Rename channel", channel["name"], save, body)

    def _group_picker(self, channel):
        member = set(db.channel_groups(self.conn, channel["id"]))
        items = []
        for g in db.list_groups(self.conn):
            def toggle(g=g):
                if g["id"] in member:
                    db.remove_from_group(self.conn, g["id"], channel["id"])
                    self.toast(f'Removed from {g["name"]}', 2)
                else:
                    db.add_to_group(self.conn, g["id"], channel["id"])
                    self.toast(f'Added to {g["name"]}', 2)
                self._after_edit()
            items.append(MenuItem(("✓ " if g["id"] in member else "") + g["name"], toggle))

        def new_group():
            n = len(db.list_groups(self.conn)) + 1

            def create(text):
                gid = db.create_group(self.conn, text or f"My Group {n}")
                db.add_to_group(self.conn, gid, channel["id"])
                self.toast(f'Added to {db.get_group(self.conn, gid)["name"]}', 2)
                self._after_edit()
            self.ask_text("New group", f"My Group {n}", create, ok_label="Create")
        items.append(MenuItem("＋ New group…", new_group))
        self.menu.open(channel["name"], "Add to group", items, [], None)

    def _move_in_group(self, gid, channel, step):
        if db.move_in_group(self.conn, gid, channel["id"], step):
            self._after_edit()

    def _remove_from_group(self, gid, channel):
        db.remove_from_group(self.conn, gid, channel["id"])
        self.toast("Removed from group", 2)
        self._after_edit()

    def open_category_menu(self, key, title: str):
        self.remote.after_ok_release(lambda: self._open_category_menu(key, title))

    def _open_category_menu(self, key, title: str):
        if isinstance(key, str) and key.startswith(GROUP_PREFIX):
            gid = int(key[len(GROUP_PREFIX):])
            g = db.get_group(self.conn, gid)
            if g is None:
                return

            def rename():
                self.ask_text("Rename group", g["name"],
                              lambda t: (db.rename_group(self.conn, gid, t), self._after_edit()))

            def delete():
                dlg = Adw.AlertDialog(heading=f'Delete “{g["name"]}”?',
                                      body="Only the group is removed; its channels stay in their playlists.")
                dlg.add_response("cancel", "Cancel")
                dlg.add_response("delete", "Delete")
                dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
                dlg.set_close_response("cancel")

                def on_resp(_d, r):
                    if r == "delete":
                        db.delete_group(self.conn, gid)
                        if self.zap_key == key:
                            self.zap_key = ALL
                        self._after_edit()
                dlg.connect("response", on_resp)
                dlg.connect("closed", lambda *_: self._check_focus_soon())
                self.show_dialog(dlg)

            items = [MenuItem("Rename Group", rename),
                     MenuItem("Move Up", lambda: db.move_group(self.conn, gid, -1) and self._after_edit(),
                              keep_open=True),
                     MenuItem("Move Down", lambda: db.move_group(self.conn, gid, 1) and self._after_edit(),
                              keep_open=True),
                     MenuItem("Delete Group", delete)]
            self.menu.open(title, "My group", items, [], None)
            return

        cat = self.conn.execute("SELECT * FROM categories WHERE id=?", (key,)).fetchone()
        if cat is None:
            return

        def rename():
            body = f'Leave empty to use the playlist name ({cat["orig_name"]})' if cat["orig_name"] else None
            self.ask_text("Rename group", cat["name"],
                          lambda t: (db.rename_category(self.conn, cat["id"], t), self._after_edit()), body)

        def hide():
            db.set_category_hidden(self.conn, cat["id"], True)
            self.toast(f'Hidden: {cat["name"]} — unhide it in Settings', 3)
            if self.zap_key == cat["id"]:
                self.zap_key = ALL
            self._after_edit()

        def reset_order():
            db.reset_category_order(self.conn, cat["playlist_id"], "live")
            self.toast("Group order reset", 2)
            self._after_edit()

        items = [MenuItem("Rename Group", rename),
                 MenuItem("Move Up", lambda: db.move_category(self.conn, cat["id"], -1) and self._after_edit(),
                          keep_open=True),
                 MenuItem("Move Down", lambda: db.move_category(self.conn, cat["id"], 1) and self._after_edit(),
                          keep_open=True),
                 MenuItem("Reset Group Order", reset_order),
                 MenuItem("Unlock Group" if cat["locked"] else "Lock Group (PIN)",
                          lambda: self.toggle_category_lock(cat)),
                 MenuItem("Hide Group", hide)]
        self.menu.open(title, "Group options", items, [], None)

    def _on_menu_closed(self):
        if self.drawer.is_open():
            self.drawer.poke()
            self.drawer.restore_focus()
        self._check_focus_soon()

    # -- overlays / focus -------------------------------------------------------- #

    def _focus_owner(self):
        """The layer that must hold focus right now (``None`` = plain playback)."""
        dialog = self.top_dialog()
        if dialog is not None:
            return dialog
        if self.settings_panel.is_open():
            return self.settings_panel
        for layer in (self.menu, self.vod, self.guide, self.drawer, self.multiview):
            if layer.is_open():
                return layer
        if self.banner.pills_focused():
            return self.banner
        return None

    def _on_focus_moved(self, *_):
        self._check_focus_soon()

    def _check_focus_soon(self):
        if not self._focus_check:
            self._focus_check = GLib.idle_add(self._check_focus)

    def _check_focus(self):
        self._focus_check = 0
        owner = self._focus_owner()
        focus = self.get_focus()
        if isinstance(owner, Adw.Dialog):
            # Dialogs use GTK's own arrow navigation; just make sure something in them is focused.
            root = owner.get_root()
            focus = root.get_focus() if root else None
            if not contains(owner, focus):
                owner.child_focus(Gtk.DirectionType.TAB_FORWARD)
            return GLib.SOURCE_REMOVE
        if owner is self.settings_panel:
            # ComboRow pop-ups live in their own popover surface — leave those alone.
            if focus is not None and not contains(owner, focus) and not isinstance(focus.get_root(), Gtk.Popover):
                owner.restore_focus()
            elif focus is None:
                owner.restore_focus()
            return GLib.SOURCE_REMOVE
        if owner is None:
            if focus is not None:
                log.debug("focus guard: dropping stray focus on %s", type(focus).__name__)
                self.set_focus(None)
        elif not contains(owner, focus):
            log.debug("focus guard: %s lost focus (now %s) — restoring", type(owner).__name__,
                      type(focus).__name__ if focus else None)
            owner.restore_focus()
        return GLib.SOURCE_REMOVE

    def toast(self, text: str, timeout: int = 3):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=timeout))

    def toggle_fullscreen(self):
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    # -- playlist import (shared by the Playlist Manager and auto-refresh) ----- #

    def import_playlist(self, playlist_id: int, on_done=None, quiet: bool = False):
        """Re-download a playlist (and its guide) in a background thread."""
        win = self

        def work():
            # Own connection: sqlite connections aren't safe to share across threads mid-transaction.
            conn = db.connect(win.db_path)
            try:
                pl = db.get_playlist(conn, playlist_id)
                if pl["type"] == "stalker":
                    parsers._stalker_clients.pop(playlist_id, None)   # fresh login after edits
                    n = parsers.import_stalker(conn, playlist_id,
                                               parsers.StalkerClient(pl["url"], pl["username"] or ""))
                    msg = f'{pl["name"]}: {n} channels'
                elif pl["type"] == "xtream":
                    client = parsers.XtreamClient(pl["url"], pl["username"], pl["password"])
                    counts = parsers.import_xtream(conn, playlist_id, client)
                    msg = f'{pl["name"]}: {counts.get("live", 0)} channels'
                else:
                    try:
                        n = parsers.import_m3u(conn, playlist_id, parsers.load_m3u(pl["url"]))
                    except parsers.PlaylistHTTPError:
                        # get.php links from Xtream panels: the panel may block M3U downloads
                        # (e.g. HTTP 884) but still serve player_api.php, which most players use.
                        login = parsers.xtream_login_from_url(pl["url"])
                        if not login:
                            raise
                        client = parsers.XtreamClient(*login)
                        client.authenticate()
                        server, user, pw = login
                        db.update_playlist(conn, playlist_id, pl["name"], "xtream", server, user, pw,
                                           pl["epg_url"])
                        n = parsers.import_xtream(conn, playlist_id, client).get("live", 0)
                        GLib.idle_add(done, f'{pl["name"]}: M3U download blocked — switched to Xtream Codes', False)
                    msg = f'{pl["name"]}: {n} channels'
                GLib.idle_add(done, msg, False)
                pl = db.get_playlist(conn, playlist_id)
                sources = db.epg_sources(pl)
                offset_s = int(pl["epg_offset_min"] or 0) * 60
                logo_mode = db.get_setting(conn, "epg_logos") or "missing"
                icons: dict[str, str] = {}
                total, failed = 0, []
                # Keep as much past guide as the longest catch-up archive (min. 1 day).
                keep_days = max(1, min(14, db.max_catchup_days(conn)))
                for src in sources:
                    try:
                        total += parsers.import_xmltv(conn, src, offset_s=offset_s, icons=icons,
                                                      prune_before=int(time.time()) - keep_days * 86400)
                    except Exception as e:  # guide failures shouldn't hide the channel import
                        log.warning("EPG import failed for %s: %s", src, e)
                        failed.append(str(e))
                if logo_mode != "off" and icons:
                    with db.transaction(conn):
                        db.apply_epg_logos(conn, icons, overwrite=logo_mode == "always")
                folder = db.get_setting(conn, "logo_dir")
                if folder:
                    with db.transaction(conn):
                        db.apply_logo_folder(conn, folder)
                if sources:
                    n_ok = len(sources) - len(failed)
                    msg = f"Guide: {total} programmes" + (f" from {n_ok} sources" if len(sources) > 1 else "")
                    GLib.idle_add(done, msg, False)
                    if failed:
                        GLib.idle_add(done, f"Guide import failed ({len(failed)}/{len(sources)}): {failed[0]}", True)
            except Exception as e:
                log.exception("playlist import failed")
                GLib.idle_add(done, f"Import failed: {e}", True)
            finally:
                conn.close()

        def done(msg, error):
            if error or not quiet:
                win.toast(msg, 4)
            win.reload()
            if on_done is not None:
                on_done()
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, name="import", daemon=True).start()

    # -- Playlist Manager ----------------------------------------------------- #

    def open_playlist_manager(self):
        dlg = PlaylistManager(self)
        dlg.connect("closed", lambda *_: (self.reload(), self._check_focus_soon()))
        self.show_dialog(dlg)
        self._check_focus_soon()

    # -- remote actions ------------------------------------------------------- #

    def on_action(self, action: Action, digit: int | None) -> bool:
        dialog = self.top_dialog()
        if dialog is not None:
            if action is Action.BACK:
                self.close_top_dialog(dialog)
                return True
            entry = getattr(dialog, "pin_entry", None)
            if entry is not None and action is Action.DIGIT and digit is not None:
                entry.set_text(entry.get_text() + str(digit))
                return True
            if action in (Action.OK_SHORT, Action.OK_LONG):
                return self._activate_focus()
            return False  # arrows etc: native dialog navigation

        if self.settings_panel.is_open():
            if action is Action.BACK:
                if not self._close_popover(self.settings_panel):
                    self.settings_panel.back()
                return True
            if action in (Action.OK_SHORT, Action.OK_LONG):
                return self._activate_focus()
            if action.name.startswith("DPAD_"):
                return False  # GTK's own row navigation, like in dialogs
            return self._media_action(action, digit, digits=False) or True
        if self.menu.is_open():
            return self.menu.handle(action) or self._media_action(action, digit, digits=False) or True
        if self.vod.is_open():
            return self.vod.handle(action, digit) or self._media_action(action, digit, digits=False) or True
        if self.guide.is_open():
            return self.guide.handle(action, digit) or self._media_action(action, digit, digits=False) or True
        if self.drawer.is_open():
            if action is Action.GUIDE and not self.multiview.is_open():
                self.open_guide()
                return True
            return self.drawer.handle(action, digit) or self._media_action(action, digit) or True
        if self.multiview.is_open():
            if self.multiview.handle(action):
                return True
            handled = self._media_action(action, digit, digits=False)
            self.multiview._sync()          # volume / mute go to the tile with the sound
            return handled or True
        if self.mode in ("vod", "catchup", "recording", "timeshift", "trailer"):
            return self._playback_action(action, digit)
        if self.banner.pills_focused() and self.banner.handle(action):
            return True
        if self.numbers.is_active():
            if action is Action.OK_SHORT:
                self.numbers.commit()
                return True
            if action is Action.BACK:
                self.numbers.cancel()
                return True

        mapped = self.setting(f"remap_{action.name}", "default") if action.name in REMAPPABLE else "default"
        if mapped != "default":
            self.run_mapped(mapped)
            return True
        modern = self.setting("remote_layout", "modern") != "classic"
        match action:
            case Action.GUIDE:
                self.open_guide()
            case Action.OK_SHORT if modern:
                # Modern: OK shows the info banner, OK again opens the channel list.
                if self.banner.is_visible() or self.current is None:
                    self.banner.hide()
                    self.drawer.open()
                else:
                    self._show_banner()
            case Action.DPAD_LEFT if modern:
                self.banner.hide()
                self.open_guide()
            case Action.DPAD_DOWN if modern:
                # ▼ banner → ▼ recently watched → ▼ quick actions
                if self.banner.is_visible():
                    self.banner.focus_pills()
                else:
                    self._show_banner()
            case Action.OK_SHORT | Action.DPAD_LEFT:
                self.banner.hide()
                self.drawer.open()
            case Action.OK_LONG:
                if self.current is not None:
                    self.open_channel_menu(self.current, self.current_number)
            case Action.RECALL:
                self.recall()
            case Action.PLAY_PAUSE if self.player.timeshift_min > 0 and self.current is not None:
                self.start_timeshift()
            case Action.DPAD_UP | Action.DPAD_RIGHT | Action.CH_UP:
                self.zap(1)
            case Action.DPAD_DOWN:
                if self.banner.is_visible():
                    self.banner.focus_pills()
                else:
                    self.zap(-1)
            case Action.CH_DOWN:
                self.zap(-1)
            case Action.INFO:
                if self.banner.is_visible():
                    self.banner.hide()
                elif self.current is not None:
                    self._show_banner()
            case Action.BACK:
                if self.banner.is_visible():
                    self.banner.hide()
                else:
                    self._back_to_exit()
            case _:
                return self._media_action(action, digit)
        return True

    def _playback_action(self, action: Action, digit: int | None) -> bool:
        """Full-screen movie / episode / catch-up / recording / timeshift: seek, pause, BACK out."""
        vod = self.mode in ("vod", "recording", "trailer")
        match action:
            case Action.OK_SHORT | Action.PLAY_PAUSE:
                self.player.toggle_pause()
                self.osd.show()
            case Action.DPAD_LEFT | Action.DPAD_RIGHT:
                self.player.seek(SEEK_BACK if action is Action.DPAD_LEFT else SEEK_SHORT)
                self.osd.show()
            case Action.CH_UP | Action.CH_DOWN if vod:
                self.player.seek(SEEK_LONG if action is Action.CH_UP else -SEEK_LONG)
                self.osd.show()
            case Action.CH_UP | Action.CH_DOWN | Action.DPAD_UP | Action.DPAD_DOWN if not vod:
                self._end_media()   # zapping leaves catch-up for live TV
                self.zap(1 if action in (Action.CH_UP, Action.DPAD_UP) else -1)
            case Action.DPAD_UP | Action.DPAD_DOWN | Action.OK_LONG:
                self.osd.show()
            case Action.INFO:
                if self.osd.get_reveal_child():
                    self.osd.hide()
                else:
                    self.osd.show()
            case Action.BACK:
                self.stop_media()
            case Action.GUIDE:
                self.open_guide()   # stops a movie (saving its position) and resumes live
            case _:
                return self._media_action(action, digit)
        return True

    def _media_action(self, action: Action, digit: int | None, digits: bool = True) -> bool:
        """Keys that work the same whatever overlay is open."""
        match action:
            case Action.PLAY_PAUSE:
                self.toast("Paused" if self.player.toggle_pause() else "Playing", 1)
            case Action.VOLUME_UP | Action.VOLUME_DOWN:
                v = self.player.change_volume(5 if action is Action.VOLUME_UP else -5)
                db.set_setting(self.conn, "volume", int(v))
                self.toast(f"Volume {v:.0f}%", 1)
            case Action.MUTE:
                self.toast("Muted" if self.player.toggle_mute() else "Unmuted", 1)
            case Action.AUDIO_TRACK:
                self.cycle_audio()
            case Action.SUBTITLES:
                self.cycle_subtitles()
            case Action.DIGIT if digits and digit is not None:
                self.numbers.push(digit)
            case _:
                return False
        return True

    # -- pop-up windows ------------------------------------------------------- #

    def show_dialog(self, dlg: Adw.Dialog):
        """Track dialogs for CEC and capture keys from separate dialog roots."""
        controllers = [self.remote.attach_back_controller(dlg)]
        self._dialogs.append(dlg)

        def closed(_dlg):
            dlg.disconnect(closed_id)
            for ctl in controllers:
                ctl.get_widget().remove_controller(ctl)
            self._dialogs.remove(dlg)
            self._check_focus_soon()
        closed_id = dlg.connect("closed", closed)
        dlg.present(self)
        # libadwaita parents the dialog content during presentation. Each
        # dropdown's native surface delivers keys to its own controllers.
        controllers.extend(self.remote.attach_back_controller(p) for p in iter_popovers(dlg))
        log.debug("dialog opened: %s", type(dlg).__name__)

    def top_dialog(self) -> Adw.Dialog | None:
        """Return the active dialog, including dialogs with a separate root."""
        d = self.get_visible_dialog()
        if d is not None:
            return d
        return next((d for d in reversed(self._dialogs) if d.get_mapped()), None)

    def _close_popover(self, owner: Gtk.Widget) -> bool:
        """Close a mapped drop-down owned by the active dialog or panel."""
        # A popover may be open while focus is on its anchor or elsewhere.
        popover = next((p for p in iter_popovers(owner) if p.get_mapped()), None)
        if popover is None:
            return False
        popover.popdown()
        return True

    def close_top_dialog(self, dialog: Adw.Dialog):
        """BACK in a pop-up window: close an open drop-down first, then a sub-page,
        then the window itself (forced if it refuses)."""
        if self._close_popover(dialog):
            return
        if isinstance(dialog, Adw.PreferencesDialog) and hasattr(dialog, "pop_subpage") and dialog.pop_subpage():
            return
        if not dialog.close():
            dialog.force_close()

    def _activate_focus(self) -> bool:
        focus = self.get_focus()
        # Focus may sit on an inner widget (e.g. a row's child); walk up to something activatable.
        w = focus
        while w is not None:
            if isinstance(w, (Gtk.Button, Gtk.ListBoxRow, Gtk.FlowBoxChild, Gtk.Switch, Gtk.CheckButton,
                              Gtk.MenuButton, Gtk.DropDown)) or w.get_focusable():
                w.activate()
                return True
            w = w.get_parent()
        return False

    def _on_close(self, *_):
        self.multiview.close()
        if self.setting("afr", 0):
            self.afr.restore()
        if self.mode == "vod":
            self._save_progress(final=True)
        self.recorder.shutdown()
        self.remote.close()
        self.player.shutdown()
        return False


# --------------------------------------------------------------------------- #
# Settings dialog
# --------------------------------------------------------------------------- #

class RecordingsDialog(Adw.PreferencesDialog):
    """Recording now, scheduled, finished; plus upcoming reminders. OK on a row acts on it."""

    STATUS = {"recording": "● Recording", "scheduled": "Scheduled", "done": "Recorded",
              "failed": "Failed", "cancelled": "Cancelled"}

    def __init__(self, win: XlabWindow):
        super().__init__(title="Recordings")
        self.win = win
        self.set_search_enabled(False)
        page = Adw.PreferencesPage()
        self.add(page)
        self.g_active = Adw.PreferencesGroup(title="Recording & scheduled")
        self.g_done = Adw.PreferencesGroup(title="Recorded")
        self.g_rem = Adw.PreferencesGroup(title="Reminders")
        for g in (self.g_active, self.g_done, self.g_rem):
            page.add(g)
        self._rows: list = []
        self._fill()
        self._timer = GLib.timeout_add_seconds(10, self._tick)
        self.connect("closed", lambda *_: GLib.source_remove(self._timer))

    def _tick(self):
        self._fill()
        return GLib.SOURCE_CONTINUE

    def _fill(self):
        for g, row in self._rows:
            g.remove(row)
        self._rows.clear()
        conn = self.win.conn
        active = done = 0
        for r in db.list_recordings(conn):
            when = time.strftime("%a %d %b %H:%M", time.localtime(r["start_ts"])) + f' – {fmt_time(r["end_ts"])}'
            sub = f'{self.STATUS[r["status"]]}  ·  {r["channel_name"]}  ·  {when}'
            if r["status"] == "failed" and r["error"]:
                sub += f'  ·  {r["error"]}'
            if r["status"] in ("recording", "scheduled"):
                active += 1
                label_ = "Stop" if r["status"] == "recording" else "Cancel"
                self._add(self.g_active, r["title"], sub, [(label_, lambda r=r: self._stop(r))])
            else:
                done += 1
                buttons = []
                if r["status"] == "done" and r["path"] and os.path.exists(r["path"]):
                    size = os.path.getsize(r["path"]) / 1e9
                    sub += f"  ·  {size:.1f} GB"
                    buttons.append(("Play", lambda r=r: self._play(r)))
                buttons.append(("Delete", lambda r=r: self._delete(r)))
                self._add(self.g_done, r["title"], sub, buttons)
        if not active:
            self._add(self.g_active, "Nothing recording", "Hold OK on a channel → Record Now, "
                      "or on a show in the TV Guide → Record", [])
        if not done:
            self._add(self.g_done, "No recordings yet", None, [])
        rems = db.list_reminders(conn)
        for r in rems:
            when = time.strftime("%a %d %b %H:%M", time.localtime(r["start_ts"]))
            self._add(self.g_rem, r["title"], f'{r["channel_name"]}  ·  {when}',
                      [("Remove", lambda r=r: (db.delete_reminder(conn, r["channel_id"], r["start_ts"]),
                                               self._fill()))])
        if not rems:
            self._add(self.g_rem, "No reminders", "Hold OK on an upcoming show in the TV Guide → Remind me", [])

    def _add(self, group, title, subtitle, buttons):
        row = Adw.ActionRow(title=GLib.markup_escape_text(title))
        if subtitle:
            row.set_subtitle(GLib.markup_escape_text(subtitle))
        for i, (text, cb) in enumerate(buttons):
            b = Gtk.Button(label=text, valign=Gtk.Align.CENTER)
            if text == "Delete":
                b.add_css_class("destructive-action")
            b.connect("clicked", lambda *_, cb=cb: cb())
            row.add_suffix(b)
            if i == 0:
                row.set_activatable_widget(b)
        group.add(row)
        self._rows.append((group, row))

    def _stop(self, r):
        self.win.recorder.stop(r["id"])
        self._fill()

    def _play(self, r):
        self.close()
        GLib.idle_add(lambda: self.win.play_recording(r) and False)

    def _delete(self, r):
        has_file = bool(r["path"] and os.path.exists(r["path"]))
        dlg = Adw.AlertDialog(heading=f'Delete “{r["title"]}”?',
                              body="The video file is deleted from disk. This can't be undone." if has_file
                              else "The entry is removed from the list.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d, resp):
            if resp != "delete":
                return
            if has_file:
                try:
                    os.remove(r["path"])
                except OSError as e:
                    self.add_toast(Adw.Toast(title=f"Couldn't delete: {e.strerror}", timeout=3))
                    return
            db.delete_recording(self.win.conn, r["id"])
            self._fill()
        dlg.connect("response", on_resp)
        self.show_dialog(dlg)


class HiddenItemsDialog(Adw.PreferencesDialog):
    """Everything hidden with "Hide Channel" / "Hide Group"; OK on a row unhides it."""

    KIND = {"live": "Live TV", "vod": "Movies", "series": "Series"}

    def __init__(self, win: XlabWindow):
        super().__init__(title="Hidden channels & groups")
        self.win = win
        self.set_search_enabled(False)
        page = Adw.PreferencesPage()
        self.add(page)
        self.groups = Adw.PreferencesGroup(title="Hidden groups")
        self.chans = Adw.PreferencesGroup(title="Hidden channels")
        page.add(self.groups)
        page.add(self.chans)
        self._rows: list = []
        self._fill()

    def _fill(self):
        for group, row in self._rows:
            group.remove(row)
        self._rows.clear()
        conn = self.win.conn
        cats = db.list_hidden_categories(conn)
        chans = db.list_hidden_channels(conn)
        for c in cats:
            self._add(self.groups, c["name"], self.KIND.get(c["type"], c["type"]),
                      lambda c=c: db.set_category_hidden(conn, c["id"], False))
        for c in chans:
            sub = self.KIND.get(c["stream_type"], "")
            if c["category_name"]:
                sub += f' · {c["category_name"]}'
            self._add(self.chans, c["name"], sub, lambda c=c: db.set_channel_hidden(conn, c["id"], False))
        if not cats:
            self._add(self.groups, "No hidden groups", "Hold OK on a group in the channel list to hide it", None)
        if not chans:
            self._add(self.chans, "No hidden channels", "Hold OK on a channel to hide it", None)

    def _add(self, group, title, subtitle, unhide):
        row = Adw.ActionRow(title=GLib.markup_escape_text(title), subtitle=GLib.markup_escape_text(subtitle))
        if unhide is not None:
            btn = Gtk.Button(label="Unhide", valign=Gtk.Align.CENTER)
            btn.connect("clicked", lambda *_: self._unhide(unhide, title))
            row.add_suffix(btn)
            row.set_activatable_widget(btn)
        group.add(row)
        self._rows.append((group, row))

    def _unhide(self, fn, title):
        fn()
        self.add_toast(Adw.Toast(title=f"Unhidden: {GLib.markup_escape_text(title)}", timeout=2))
        self._fill()


# --------------------------------------------------------------------------- #
# Playlist Manager dialog
# --------------------------------------------------------------------------- #

EPG_OFFSET_CHOICES = tuple((m, "No offset" if m == 0 else f"{m / 60:+g} h") for m in range(-720, 721, 30))


PLAYLIST_TYPES = ("xtream", "m3u", "stalker")


class PlaylistManager(Adw.PreferencesDialog):
    def __init__(self, win: XlabWindow):
        super().__init__(title="Playlist Manager")
        self.win = win
        self.set_search_enabled(False)
        page = Adw.PreferencesPage()
        self.add(page)

        self.list_group = Adw.PreferencesGroup(title="Playlists")
        page.add(self.list_group)
        self._rows: list = []
        self._editing: int | None = None  # playlist id being edited, None = adding

        add = Adw.PreferencesGroup(title="Add Playlist",
                                   description="Xtream Codes login or an M3U/M3U8 URL or file path")
        self.form_group = add
        page.add(add)
        self.type_row = Adw.ComboRow(title="Type", model=Gtk.StringList.new(
            ["Xtream Codes", "M3U", "Stalker portal (MAC)"]))
        self.type_row.connect("notify::selected", lambda *_: self._sync_type())
        self.name_row = Adw.EntryRow(title="Name")
        self.url_row = Adw.EntryRow(title="Server URL")
        self.user_row = Adw.EntryRow(title="Username")
        self.pass_row = Adw.PasswordEntryRow(title="Password")
        self.epg_row = Adw.EntryRow(title="Extra EPG URLs (optional, separate with spaces)")
        self.offset_row = Adw.ComboRow(title="Guide time offset",
                                       subtitle="Shift this playlist's guide if shows start at the wrong time",
                                       model=Gtk.StringList.new([c[1] for c in EPG_OFFSET_CHOICES]))
        self._offsets = [c[0] for c in EPG_OFFSET_CHOICES]
        self.offset_row.set_selected(self._offsets.index(0))
        for r in (self.type_row, self.name_row, self.url_row, self.user_row, self.pass_row, self.epg_row,
                  self.offset_row):
            add.add(r)
        self.add_btn = Gtk.Button(label="Add & Import", halign=Gtk.Align.END, margin_top=12)
        self.add_btn.add_css_class("suggested-action")
        self.add_btn.add_css_class("pill")
        self.add_btn.connect("clicked", self._on_add)
        self.cancel_btn = Gtk.Button(label="Cancel", margin_top=12, visible=False)
        self.cancel_btn.add_css_class("pill")
        self.cancel_btn.connect("clicked", lambda *_: self._end_edit())
        btns = Gtk.Box(spacing=12, halign=Gtk.Align.END)
        btns.append(self.cancel_btn)
        btns.append(self.add_btn)
        add.add(btns)

        self._sync_type()
        self._refresh()

    def _type(self) -> str:
        return PLAYLIST_TYPES[min(self.type_row.get_selected(), len(PLAYLIST_TYPES) - 1)]

    def _sync_type(self):
        t = self._type()
        self.url_row.set_title({"xtream": "Server URL", "m3u": "Playlist URL or path",
                                "stalker": "Portal URL (e.g. http://host:8080/c/)"}[t])
        self.user_row.set_title("MAC address (00:1A:79:…)" if t == "stalker" else "Username")
        self.user_row.set_visible(t in ("xtream", "stalker"))
        self.pass_row.set_visible(t == "xtream")

    def _refresh(self):
        for r in self._rows:
            self.list_group.remove(r)
        self._rows.clear()
        playlists = db.list_playlists(self.win.conn)
        if not playlists:
            r = Adw.ActionRow(title="No playlists yet", subtitle="Add one below")
            self.list_group.add(r)
            self._rows.append(r)
        for pl in playlists:
            updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(pl["last_updated"])) \
                if pl["last_updated"] else "never"
            row = Adw.ActionRow(title=GLib.markup_escape_text(pl["name"]),
                                subtitle=f'{pl["type"].upper()} · updated {updated}')
            refresh = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER,
                                 tooltip_text="Refresh")
            refresh.connect("clicked", lambda _b, pid=pl["id"]: self._import(pid))
            edit = Gtk.Button(icon_name="document-edit-symbolic", valign=Gtk.Align.CENTER,
                              tooltip_text="Edit")
            edit.connect("clicked", lambda _b, p=pl: self._begin_edit(p))
            delete = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Delete")
            delete.add_css_class("destructive-action")
            delete.connect("clicked", lambda _b, p=pl: self._confirm_delete(p))
            row.add_suffix(edit)
            row.add_suffix(refresh)
            row.add_suffix(delete)
            self.list_group.add(row)
            self._rows.append(row)

    def _begin_edit(self, pl):
        self._editing = pl["id"]
        self.type_row.set_selected(PLAYLIST_TYPES.index(pl["type"]) if pl["type"] in PLAYLIST_TYPES else 1)
        self.name_row.set_text(pl["name"] or "")
        self.url_row.set_text(pl["url"] or "")
        self.user_row.set_text(pl["username"] or "")
        self.pass_row.set_text(pl["password"] or "")
        self.epg_row.set_text(pl["epg_url"] or "")
        off = pl["epg_offset_min"] or 0
        self.offset_row.set_selected(self._offsets.index(off) if off in self._offsets else self._offsets.index(0))
        self.form_group.set_title(f'Edit “{pl["name"]}”')
        self.add_btn.set_label("Save & Re-import")
        self.cancel_btn.set_visible(True)
        self._sync_type()
        self.name_row.grab_focus()

    def _end_edit(self):
        self._editing = None
        for r in (self.name_row, self.url_row, self.user_row, self.pass_row, self.epg_row):
            r.set_text("")
        self.offset_row.set_selected(self._offsets.index(0))
        self.form_group.set_title("Add Playlist")
        self.add_btn.set_label("Add & Import")
        self.cancel_btn.set_visible(False)

    def _on_add(self, _btn):
        t = self._type()
        xtream = t == "xtream"
        name = self.name_row.get_text().strip()
        url = self.url_row.get_text().strip()
        user, pw = self.user_row.get_text().strip(), self.pass_row.get_text()
        epg = self.epg_row.get_text().strip() or None
        if not url or (xtream and not (user and pw)):
            self.add_toast(Adw.Toast(title="URL" + (", username and password" if xtream else "") + " required"))
            return
        if t == "stalker":
            mac = parsers.normalize_mac(user)
            if not mac:
                self.add_toast(Adw.Toast(title="MAC address looks like 00:1A:79:12:34:56"))
                return
            user, pw = mac, None
        args = (name or url, t, url, user if t != "m3u" else None, pw if xtream else None, epg,
                self._offsets[self.offset_row.get_selected()])
        if self._editing is not None:
            pid = self._editing
            db.update_playlist(self.win.conn, pid, *args)
        else:
            pid = db.add_playlist(self.win.conn, *args)
        self._end_edit()
        self._refresh()
        self._import(pid)

    def _confirm_delete(self, pl):
        dlg = Adw.AlertDialog(heading=f'Delete “{pl["name"]}”?',
                              body="Its channels, favourites and hidden settings are removed.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_response(_d, resp):
            if resp == "delete":
                db.delete_playlist(self.win.conn, pl["id"])
                self._refresh()
                self.win.reload()
        dlg.connect("response", on_response)
        self.show_dialog(dlg)

    def _import(self, playlist_id: int):
        self.add_toast(Adw.Toast(title="Importing… this can take a minute", timeout=2))
        self.win.import_playlist(playlist_id,
                                 on_done=lambda: self.get_root() is not None and self._refresh())
