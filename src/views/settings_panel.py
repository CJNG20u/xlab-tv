"""TiviMate-style Settings: a panel that slides in from the right over the playing video.

The first page lists the sections (General, Playlists, EPG, Appearance, Playback,
Remote control, Recording & reminders); OK opens one, BACK goes back a page and
closes the panel from the first one. Rows are ordinary libadwaita rows, so the
D-pad uses GTK's own focus navigation (like the dialogs); every choice is a
ComboRow (OK opens it, ▲▼ picks, OK confirms).
"""

from __future__ import annotations

import os
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from .. import db, theme  # noqa: E402
from ..overlays.common import contains, label, set_layer_focusable  # noqa: E402
from ..recorder import default_dir as default_record_dir  # noqa: E402

HWDEC_CHOICES = (("auto-copy-safe", "Hardware (safe)"), ("auto-safe", "Hardware (direct)"),
                 ("no", "Software"))
BUFFER_CHOICES = ((32, "Small (32 MB)"), (64, "Normal (64 MB)"), (150, "Large (150 MB)"),
                  (400, "Very large (400 MB)"))
DELAY_CHOICES = tuple((ms, f"{ms:+d} ms" if ms else "0 ms") for ms in range(-1000, 1001, 100))
REFRESH_CHOICES = ((0, "Off"), (6, "Every 6 hours"), (12, "Every 12 hours"), (24, "Every day"))
LAYOUT_CHOICES = (("tivimate", "TiviMate"), ("classic", "Classic xlab-tv"))
TIMESHIFT_CHOICES = ((0, "Off"), (30, "30 minutes"), (60, "1 hour"), (120, "2 hours"))
REMINDER_CHOICES = (("ask", "Ask me"), ("switch", "Switch channel automatically"))
LOGO_CHOICES = (("missing", "Only when the playlist has none"), ("always", "Always (replace playlist logos)"),
                ("off", "Off"))
SLEEP_CHOICES = ((0, "Off"), (15, "15 minutes"), (30, "30 minutes"), (45, "45 minutes"),
                 (60, "1 hour"), (90, "1½ hours"), (120, "2 hours"))
STARTUP_CHOICES = (("last", "Last watched channel"), ("list", "Channel list"), ("guide", "TV Guide"))

SECTIONS = (
    ("general", "General", "Startup, sleep timer, hidden channels, user agent", "emblem-system-symbolic"),
    ("playlists", "Playlists", "Add, edit and refresh playlists", "view-list-symbolic"),
    ("epg", "EPG", "Guide updates and channel logos", "x-office-calendar-symbolic"),
    ("appearance", "Appearance", "Colours, font size, transparency", "applications-graphics-symbolic"),
    ("playback", "Playback", "Decoder, buffer, audio delay, timeshift", "media-playback-start-symbolic"),
    ("remote", "Remote control", "Button layout", "input-gaming-symbolic"),
    ("recording", "Recording & reminders", "Recordings, folder, reminders", "media-record-symbolic"),
)

CSS = """
.settings-panel { background-color: rgba(11, 14, 20, 0.95); border-left: 1px solid alpha(#E8ECF4, 0.08); }
.settings-panel .settings-head { padding: 26px 28px 6px 28px; }
.settings-title { font-size: 30px; font-weight: 800; }
.settings-hint { font-size: 14px; color: alpha(#E8ECF4, 0.45); padding: 6px 28px 16px 28px; }
.settings-panel preferencespage, .settings-panel navigation-view, .settings-panel scrolledwindow,
.settings-panel viewport { background: transparent; }
.settings-panel row:focus, .settings-panel row:focus-within { box-shadow: inset 0 0 0 3px #1E90FF; }
"""

PANEL_W = 640


class SettingsPanel(Gtk.Revealer):
    def __init__(self, win, on_closed):
        super().__init__(transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT, transition_duration=200,
                         halign=Gtk.Align.END, valign=Gtk.Align.FILL, reveal_child=False)
        self.win = win
        self._on_closed = on_closed
        self._open = False
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("settings-panel")
        box.set_size_request(PANEL_W, -1)
        head = Gtk.Box()
        head.add_css_class("settings-head")
        self.title = label("Settings", "settings-title", hexpand=True)
        head.append(self.title)
        box.append(head)
        box.append(label("▲▼ Move   OK Select   BACK Back", "settings-hint", ellipsize=False))
        self.nav = Adw.NavigationView(vexpand=True)
        self.nav.connect("notify::visible-page", lambda *_: self._sync_title())
        box.append(self.nav)
        self.set_child(box)
        self.connect("notify::child-revealed", self._on_revealed)
        set_layer_focusable(self, False)

    # -- open / close ------------------------------------------------------- #

    def is_open(self) -> bool:
        return self._open

    def open(self, section: str | None = None):
        self._open = True
        set_layer_focusable(self, True)
        self.nav.replace([self._root_page()])
        if section:
            self._push(section)
        self.set_reveal_child(True)
        GLib.idle_add(lambda: self.restore_focus() and False)

    def close(self):
        if not self._open:
            return
        root = self.get_root()
        if root is not None and contains(self, root.get_focus()):
            root.set_focus(None)
        self._open = False
        set_layer_focusable(self, False)
        self.set_reveal_child(False)
        self._on_closed()

    def _on_revealed(self, *_):
        if not self.get_child_revealed() and not self._open:
            self.nav.replace([Adw.NavigationPage(title="", child=Gtk.Box())])

    def back(self):
        if len(self.nav.get_navigation_stack()) > 1:
            self.nav.pop()
            GLib.idle_add(lambda: self.restore_focus() and False)
        else:
            self.close()

    def restore_focus(self) -> bool:
        if not self._open:
            return False
        page = self.nav.get_visible_page()
        return bool(page and page.child_focus(Gtk.DirectionType.TAB_FORWARD))

    def _sync_title(self):
        page = self.nav.get_visible_page()
        self.title.set_label(page.get_title() if page else "Settings")

    # -- pages -------------------------------------------------------------- #

    def _page(self, title: str) -> tuple[Adw.NavigationPage, Adw.PreferencesPage]:
        prefs = Adw.PreferencesPage()
        return Adw.NavigationPage(title=title, child=prefs), prefs

    def _root_page(self):
        page, prefs = self._page("Settings")
        group = Adw.PreferencesGroup()
        prefs.add(group)
        for key, title, sub, icon in SECTIONS:
            row = Adw.ActionRow(title=title, subtitle=sub, activatable=True)
            row.add_prefix(Gtk.Image.new_from_icon_name(icon))
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect("activated", lambda _r, k=key: self._push(k))
            group.add(row)
        return page

    def _push(self, key: str):
        title = next(t for k, t, _s, _i in SECTIONS if k == key)
        page, prefs = self._page(title)
        getattr(self, f"_build_{key}")(prefs)
        self.nav.push(page)
        GLib.idle_add(lambda: self.restore_focus() and False)

    # -- row helpers ---------------------------------------------------------- #

    def _group(self, prefs, title=None, description=None):
        g = Adw.PreferencesGroup(title=title or "", description=description or "")
        prefs.add(g)
        return g

    def _combo(self, group, title, subtitle, choices, current, on_change):
        row = Adw.ComboRow(title=title, model=Gtk.StringList.new([c[1] for c in choices]))
        if subtitle:
            row.set_subtitle(subtitle)
        values = [c[0] for c in choices]
        row.set_selected(values.index(current) if current in values else 0)
        row.connect("notify::selected", lambda r, _p: on_change(values[r.get_selected()]))
        group.add(row)
        return row

    def _button(self, group, title, subtitle, cb):
        row = Adw.ActionRow(title=title, activatable=True)
        if subtitle:
            row.set_subtitle(subtitle)
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.connect("activated", lambda *_: cb())
        group.add(row)
        return row

    def _entry(self, group, title, value, on_apply):
        row = Adw.EntryRow(title=title, show_apply_button=True)
        row.set_text(value or "")
        row.connect("apply", lambda r: on_apply(r.get_text().strip()))
        group.add(row)
        return row

    def _setting(self, key, default):
        return self.win.setting(key, default)

    def _save(self, key, value):
        db.set_setting(self.win.conn, key, value)

    def _save_player(self, key, value):
        self._save(key, value)
        self.win.apply_player_settings()

    def _save_theme(self, key, value):
        self._save(key, value)
        self.win.apply_theme()

    # -- sections -------------------------------------------------------------- #

    def _build_general(self, prefs):
        g = self._group(prefs)
        self._combo(g, "On startup, open", None, STARTUP_CHOICES, self._setting("startup", "last"),
                    lambda v: self._save("startup", v))
        win = self.win
        left = int((win.sleep_until - time.time()) // 60) + 1 if win.sleep_until else 0
        self.sleep_row = self._combo(
            g, "Sleep timer", f"Stops in about {left} min" if left > 0 else "Stop playback after a while",
            SLEEP_CHOICES, win.sleep_minutes if left > 0 else 0, self._set_sleep)
        self._button(g, "Hidden channels & groups", "Unhide what you hid", self.win.open_hidden_items)
        g2 = self._group(prefs, "Advanced",
                         "User agent sent for playlists, guides and streams. Leave empty for the default.")
        self._entry(g2, "User agent", self._setting("user_agent", ""), self._set_user_agent)

    def _build_playlists(self, prefs):
        g = self._group(prefs)
        self._button(g, "Manage playlists", "Add, edit, delete; per-playlist guide URLs and time offset",
                     self.win.open_playlist_manager)
        self._combo(g, "Update playlists & guide", "Re-download automatically in the background",
                    REFRESH_CHOICES, self._setting("auto_refresh_h", 0), self._set_refresh)
        self._button(g, "Update all now", None, self._refresh_all)

    def _build_epg(self, prefs):
        g = self._group(prefs, None, "Guide sources and time offsets are set per playlist in Manage playlists.")
        self._button(g, "Update guide now", "Re-download playlists and their guides", self._refresh_all)
        self._button(g, "Manage playlists", None, self.win.open_playlist_manager)
        g2 = self._group(prefs, "Logos", "Applied the next time playlists update")
        self._combo(g2, "Channel logos from the guide", None, LOGO_CHOICES, self._setting("epg_logos", "missing"),
                    lambda v: self._save("epg_logos", v))
        self._entry(g2, "Logo folder (e.g. ~/Pictures/logos)", self._setting("logo_dir", ""), self._set_logo_dir)

    def _build_appearance(self, prefs):
        g = self._group(prefs, "Colour scheme")
        self._combo(g, "Accent colour", "Selection, progress bars and highlights", theme.ACCENTS,
                    self._setting("accent", theme.DEFAULT_ACCENT), lambda v: self._save_theme("accent", v))
        self._combo(g, "Background", None, tuple((k, n) for k, n, _b, _p in theme.BACKGROUNDS),
                    self._setting("background", "midnight"), lambda v: self._save_theme("background", v))
        g2 = self._group(prefs, "Text & panels")
        self._combo(g2, "Font size", None, theme.FONT_SCALES, self._setting("font_scale", 1.0),
                    lambda v: self._save_theme("font_scale", v))
        self._combo(g2, "Panel transparency", "How much video shows through menus", theme.TRANSPARENCY,
                    self._setting("transparency", "normal"), lambda v: self._save_theme("transparency", v))
        self._combo(g2, "Info banner timeout", None, theme.BANNER_TIMEOUTS, self._setting("banner_s", 5),
                    lambda v: self._save_theme("banner_s", v))

    def _build_playback(self, prefs):
        g = self._group(prefs, None, "Try Software decoding if video is black or stutters")
        self._combo(g, "Video decoder", None, HWDEC_CHOICES, self._setting("hwdec", "auto-copy-safe"),
                    lambda v: self._save_player("hwdec", v))
        self._combo(g, "Buffer size", "Bigger helps unstable streams; applies on the next channel",
                    BUFFER_CHOICES, self._setting("buffer_mb", 64), lambda v: self._save_player("buffer_mb", v))
        self._combo(g, "Audio delay", "Shift audio if lips and sound are out of sync", DELAY_CHOICES,
                    self._setting("audio_delay_ms", 0), lambda v: self._save_player("audio_delay_ms", v))
        g2 = self._group(prefs, "Timeshift")
        self._combo(g2, "Timeshift", "Play/Pause on live TV pauses and lets you rewind (next channel)",
                    TIMESHIFT_CHOICES, self._setting("timeshift_min", 0),
                    lambda v: self._save_player("timeshift_min", v))

    def _build_remote(self, prefs):
        g = self._group(prefs, None,
                        "TiviMate: OK info banner · OK again channel list · ◀ TV Guide · ▼ recent & quick "
                        "actions · ▲ / CH± change channel.\nClassic: OK / ◀ channel list · ▲▼ change channel.")
        self._combo(g, "Button layout", None, LAYOUT_CHOICES, self._setting("remote_layout", "tivimate"),
                    lambda v: self._save("remote_layout", v))

    def _build_recording(self, prefs):
        g = self._group(prefs)
        self._button(g, "Recordings", "Recorded, scheduled and reminders", self.win.open_recordings)
        self._entry(g, "Recording folder (local, USB or mounted share)",
                    self._setting("record_dir", "") or default_record_dir(), self._set_rec_dir)
        g2 = self._group(prefs, "Reminders", "Hold OK on an upcoming show in the TV Guide → Remind me")
        self._combo(g2, "When a reminder is due", None, REMINDER_CHOICES, self._setting("reminder_action", "ask"),
                    lambda v: self._save("reminder_action", v))

    # -- actions --------------------------------------------------------------- #

    def _toast(self, text):
        self.win.toast(text, 3)

    def _set_sleep(self, minutes):
        self.win.set_sleep_timer(minutes)
        self.sleep_row.set_subtitle(f"Stops in {minutes} min" if minutes else "Stop playback after a while")

    def _set_refresh(self, hours):
        self._save("auto_refresh_h", hours)
        if hours:
            self.win._auto_refresh()

    def _refresh_all(self):
        pls = db.list_playlists(self.win.conn)
        if not pls:
            self._toast("No playlists yet — add one in Manage playlists")
            return
        self._toast(f"Updating {len(pls)} playlist{'s' * (len(pls) != 1)}…")
        for pl in pls:
            self.win.import_playlist(pl["id"])

    def _set_user_agent(self, text):
        self._save("user_agent", text)
        self.win.apply_player_settings()
        self._toast("User agent saved" if text else "Default user agent")

    def _set_rec_dir(self, folder: str):
        path = os.path.expanduser(folder or default_record_dir())
        try:
            os.makedirs(path, exist_ok=True)
            ok = os.access(path, os.W_OK)
        except OSError:
            ok = False
        if not ok:
            self._toast("Can't write to that folder")
            return
        self._save("record_dir", folder)
        self._toast("Recording folder saved")

    def _set_logo_dir(self, folder: str):
        if folder and not os.path.isdir(os.path.expanduser(folder)):
            self._toast("Folder not found")
            return
        self._save("logo_dir", folder)
        if folder:
            with db.transaction(self.win.conn):
                n = db.apply_logo_folder(self.win.conn, folder)
            self._toast(f"{n} channel logos from folder")
            self.win._after_edit()
