"""End-to-end D-pad navigation test: drives the real window with only
Up / Down / Left / Right / Enter / long-Enter / Escape (plus ``g`` for GUIDE).

Runs headless on GTK's Broadway backend (``gtk4-broadwayd``) against a temporary
database and a fake Xtream panel that serves a short test clip (made with
``ffmpeg``) for every stream URL. After every key it checks that

* the key was claimed by the app (no fallback to GTK's own focus traversal), and
* keyboard focus sits inside the layer that owns input (or nowhere during playback).

``XLAB_SHOTS=/some/dir`` also saves a PNG of each screen.

    python3 -m unittest test_navigation -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
BROADWAY_DISPLAY = ":17"


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # mpv drops connections when it seeks or stops: not an error here


class FakePanel(BaseHTTPRequestHandler):
    media: bytes = b""
    paths: list[str] = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        FakePanel.paths.append(u.path)
        if u.path == "/player_api.php":
            q = dict(urllib.parse.parse_qsl(u.query))
            if q.get("action") == "get_series_info":
                sid = q.get("series_id")
                body = {
                    "info": {"plot": f"Series {sid} plot.", "genre": "Drama", "rating": "8"},
                    "episodes": {
                        str(s): [{"id": f"{sid}{s}{e:02d}", "episode_num": e, "season": s,
                                  "title": f"S{s} Episode {e}", "container_extension": "ts",
                                  "info": {"duration_secs": 120, "plot": f"Episode {e} plot."}}
                                 for e in range(1, 9)]
                        for s in (1, 2)
                    },
                }
            elif q.get("action") == "get_vod_info":
                body = {"info": {"plot": "A test movie.", "genre": "Action", "releasedate": "2024",
                                 "rating": "7.5", "duration": "00:02:00"}}
            else:
                body = {"user_info": {"auth": 1}}
            data = json.dumps(body).encode()
            ctype = "application/json"
        else:
            data, ctype = FakePanel.media, "video/mp2t"
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):   # real panels serve VOD with byte ranges
                lo, _, hi = rng[6:].partition("-")
                lo, hi = int(lo or 0), int(hi) if hi else len(data) - 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {lo}-{hi}/{len(data)}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(hi - lo + 1))
                self.end_headers()
                self.wfile.write(data[lo:hi + 1])
                return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def build_db(path: str, base: str):
    from src import db
    conn = db.connect(path)
    pid = db.add_playlist(conn, "Test", "xtream", base, "u", "p")
    now = int(time.time())
    start = now - now % 1800 - 2 * 86400
    with db.transaction(conn):
        live = db.sync_categories(conn, pid, "live", [("1", "News"), ("2", "Sports")])
        chans = [{"external_id": "100", "category_id": live["1"], "name": "Alpha",
                  "stream_url": f"{base}/live/u/p/100.ts", "epg_channel_id": "alpha", "catchup_days": 3},
                 {"external_id": "101", "category_id": live["1"], "name": "Bravo",
                  "stream_url": f"{base}/live/u/p/101.ts", "epg_channel_id": "bravo"},
                 {"external_id": "102", "category_id": live["1"], "name": "Charlie (no guide)",
                  "stream_url": f"{base}/live/u/p/102.ts"}]
        chans += [{"external_id": str(200 + i), "category_id": live["1" if i < 20 else "2"],
                   "name": f"Channel {i}", "stream_url": f"{base}/live/u/p/{200 + i}.ts",
                   "epg_channel_id": f"ch{i}"} for i in range(30)]
        db.sync_channels(conn, pid, "live", chans)
        progs = []
        for epg in ["alpha", "bravo"] + [f"ch{i}" for i in range(30)]:
            t, k = start, len(epg)
            while t < now + 86400:
                dur = (30, 60, 90, 45)[k % 4] * 60
                progs.append((epg, f"{epg} show {k}", f"Synopsis of {epg} show {k}.", t, t + dur))
                t, k = t + dur, k + 1
        db.insert_programs(conn, progs)
        vod = db.sync_categories(conn, pid, "vod", [("10", "Action"), ("11", "Comedy")])
        db.sync_channels(conn, pid, "vod", [
            {"external_id": str(1000 + i), "category_id": vod["10" if i < 30 else "11"],
             "name": f"Movie {i}", "stream_url": f"{base}/movie/u/p/{1000 + i}.ts"} for i in range(36)])
        ser = db.sync_categories(conn, pid, "series", [("20", "Drama")])
        db.sync_channels(conn, pid, "series", [
            {"external_id": str(i), "category_id": ser["20"], "name": f"Series {i}"} for i in range(1, 4)])
    alpha = conn.execute("SELECT id FROM channels WHERE name='Alpha'").fetchone()[0]
    db.set_setting(conn, "last_channel_id", alpha)
    conn.close()


@unittest.skipUnless(shutil.which("gtk4-broadwayd") and shutil.which("ffmpeg"),
                     "needs gtk4-broadwayd and ffmpeg")
class NavigationTest(unittest.TestCase):
    def test_remote_only_navigation(self):
        self._run_driver("--drive", "150")

    def test_dialog_back(self):
        self._run_driver("--drive-dialogs", "5")

    def _run_driver(self, mode, clip_duration):
        tmp = tempfile.mkdtemp(prefix="xlab-nav-")
        clip = os.path.join(tmp, "clip.ts")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25",
                        "-f", "lavfi", "-i", "sine=frequency=440", "-t", "150", "-c:v", "libx264",
                        "-preset", "ultrafast", "-c:a", "aac", "-f", "mpegts", clip], check=True)
        FakePanel.media = Path(clip).read_bytes()
        server = QuietServer(("127.0.0.1", 0), FakePanel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        build_db(os.path.join(tmp, "tv.db"), base)

        env = dict(os.environ, GDK_BACKEND="broadway", BROADWAY_DISPLAY=BROADWAY_DISPLAY,
                   XDG_RUNTIME_DIR=tmp, XDG_CACHE_HOME=os.path.join(tmp, "cache"),
                   XLAB_TEST_DB=os.path.join(tmp, "tv.db"), XLAB_TEST_BASE=base)
        broadway = subprocess.Popen(["gtk4-broadwayd", BROADWAY_DISPLAY], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(0.5)
            # The GTK part runs in a child so the backend and app state are fresh.
            proc = subprocess.run([sys.executable, __file__, mode], env=env, cwd=HERE,
                                  capture_output=True, text=True, timeout=240)
        finally:
            broadway.terminate()
            broadway.wait()
            server.shutdown()
            server.server_close()
        out = proc.stdout + proc.stderr
        report = [line for line in proc.stdout.splitlines() if line.startswith(("STEP", "FAIL", "PASS"))]
        print("\n".join(report))
        self.assertEqual(proc.returncode, 0, out[-6000:])
        self.assertIn("PASS", report, out[-6000:])
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Driver (runs inside the child process)
# --------------------------------------------------------------------------- #

def drive(dialogs_only=False) -> int:
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("Gsk", "4.0")
    from gi.repository import Adw, Gdk, GLib, Gsk, Gtk

    from src import db
    from src.overlays.common import contains
    from src.remote_input import CecListener
    from src.window import XlabWindow, install_css

    shots = os.environ.get("XLAB_SHOTS")
    failures: list[str] = []
    app = Adw.Application(application_id="dev.xlab.TVTest")

    class Ctl:
        @staticmethod
        def get_current_event_time():
            return int(time.monotonic() * 1000)

    def run(win):
        remote = win.remote
        win.player.mpv["ao"] = "null"
        conn = win.conn
        step_name = ["start"]

        def check(cond, msg):
            if not cond:
                failures.append(f"{step_name[0]}: {msg}")
                print(f"FAIL {step_name[0]}: {msg}", flush=True)

        def focus_ok():
            owner = win._focus_owner()
            focus = win.get_focus()
            if owner is None:
                check(focus is None, f"stray focus on {type(focus).__name__} with no layer open")
            else:
                check(contains(owner, focus),
                      f"focus {type(focus).__name__ if focus else None} outside {type(owner).__name__}")

        def press(name, claim=True, state=Gdk.ModifierType(0), widget=None):
            kv = Gdk.keyval_from_name(name)
            controller = remote.back_controller if widget is None else next(
                c for c in widget.observe_controllers() if c.get_name() == "remote-back")
            handled = controller.emit("key-pressed", kv, 0, state)
            if not handled:
                handled = remote._on_key_pressed(Ctl, kv, 0, state)
            remote._on_key_released(Ctl, kv, 0, state)
            if claim:
                check(handled, f"{name} not claimed (would fall back to GTK traversal)")
            return handled

        def ok():
            remote.ok_pressed("kbd", Ctl.get_current_event_time())
            remote.ok_released("kbd")

        def descendants(widget):
            for child in widget:
                yield child
                yield from descendants(child)

        def shot(name):
            if not shots:
                return
            w, h = win.get_width(), win.get_height()
            snap = Gtk.Snapshot()
            Gtk.WidgetPaintable(widget=win).snapshot(snap, w, h)
            node = snap.to_node()
            if node is None:   # nothing drawn since the last change: draw a frame, then retry
                win.queue_draw()
                GLib.timeout_add(150, lambda: shot(name) and False)
                return
            r = Gsk.CairoRenderer()
            r.realize_for_display(win.get_display())
            r.render_texture(node, None).save_to_png(os.path.join(shots, f"{name}.png"))
            r.unrealize()

        def step(name):
            step_name[0] = name
            print(f"STEP {name}", flush=True)

        g = win.guide
        v = win.vod

        def dialog_script():
            yield 1500
            step("auto-tune")
            check(win.mode == "live" and win.current["name"] == "Alpha", f"mode={win.mode}")

            step("Playlist Manager: Backspace edits, and BACK dismisses the dropdown first")
            win.open_playlist_manager(); yield 200
            playlist = win.top_dialog()
            playlist.name_row.grab_focus()
            playlist.name_row.set_text("Test")
            check(not press("BackSpace", claim=False), "Backspace was intercepted in the playlist entry")
            playlist.name_row.set_text("")
            check(not press("BackSpace", claim=False), "Backspace dismissed an empty text entry")
            check(not press("Escape", claim=False, state=Gdk.ModifierType.CONTROL_MASK),
                  "modified Escape was intercepted")
            check(win.top_dialog() is playlist, "editing dismissed Playlist Manager")

            cec = CecListener(remote)
            playlist.type_row.activate(); yield 200
            popover = next(w for w in descendants(playlist.type_row) if isinstance(w, Gtk.Popover))
            check(popover.get_mapped(), "playlist type dropdown did not open")
            playlist.name_row.grab_focus()
            check(popover.get_mapped() and not contains(popover, win.get_focus()),
                  "expected an open dropdown with focus elsewhere")
            cec._handle("pressed", "exit"); yield 200
            check(not popover.get_mapped() and win.top_dialog() is playlist,
                  "CEC BACK did not dismiss just the dropdown")
            playlist.type_row.activate(); yield 200
            check(popover.get_mapped(), "playlist type dropdown did not reopen")
            press("Escape", widget=popover); yield 200
            check(not popover.get_mapped() and win.top_dialog() is playlist,
                  "keyboard Escape did not dismiss just the dropdown")

            step("HID BACK dismisses only the top dialog")
            prompt = Adw.AlertDialog(heading="Confirm", close_response="cancel")
            prompt.add_response("cancel", "Cancel")
            win.show_dialog(prompt); yield 200
            press("XF86Back", widget=prompt); yield 200
            check(win.top_dialog() is playlist, "remote BACK did not return to Playlist Manager")
            press("XF86Close"); yield 200
            check(win.top_dialog() is None, "remote EXIT did not dismiss Playlist Manager")

            step("CEC BACK dismisses Recordings and Backspace works outside text")
            win.open_recordings(); yield 200
            check(win.top_dialog() is not None, "Recordings did not open")
            cec._handle("pressed", "exit")
            cec._handle("released", "exit"); yield 200
            check(win.top_dialog() is None, "CEC BACK did not dismiss Recordings")
            win.open_recordings(); yield 200
            press("BackSpace"); yield 200
            check(win.top_dialog() is None, "Backspace did not dismiss Recordings")
            check(not getattr(win, "_back_at", 0) and win.mode == "live", "dialog BACK reached live TV")

            step("Two BACK presses exit full-screen live TV")
            win.banner.hide()
            press("Escape")
            check(win.get_visible() and getattr(win, "_back_at", 0), "first BACK did not arm exit")
            press("Escape")
            check(not win.get_visible(), "second BACK did not close the window")

        def script():
            yield 1500
            step("auto-tune")
            check(win.mode == "live" and win.current["name"] == "Alpha", f"mode={win.mode}")

            # ---------------- TV Guide ----------------
            step("GUIDE opens the EPG grid with PiP")
            press("g"); yield 400
            focus_ok()
            check(g.is_open() and g.zone == "grid", f"guide open={g.is_open()} zone={g.zone}")
            check(win.player.get_halign() == Gtk.Align.END, "player not in PiP")
            r, b = g.focused()
            check(r.channel["name"] == "Alpha" and b.is_live(time.time()), "focus not on Alpha's live show")
            shot("01-guide")

            step("DOWN keeps the time column")
            cursor = g.cursor_ts
            press("Down"); yield 120
            focus_ok()
            r, b = g.focused()
            check(r.channel["name"] == "Bravo" and b.start <= max(cursor, time.time()) < b.end,
                  f"row={r.channel['name']} block={b.title}")

            step("RIGHT steps forward, UP lands on the same time")
            press("Right"); yield 80
            press("Right"); yield 80
            focus_ok()
            r, b = g.focused()
            check(b.start > time.time(), "RIGHT did not reach a future block")
            t = g.cursor_ts
            press("Up"); yield 120
            r, b = g.focused()
            check(r.channel["name"] == "Alpha" and b.start <= t < b.end, "UP lost the time column")
            focus_ok()

            step("LEFT walks back into Alpha's catch-up archive")
            for _ in range(8):
                press("Left"); yield 60
            r, b = g.focused()
            check(g.zone == "grid" and b.end <= time.time(), f"zone={g.zone} block end={b.end}")
            focus_ok()
            shot("02-guide-past")

            step("Long-OK shows the synopsis")
            remote.ok_pressed("kbd", Ctl.get_current_event_time()); yield 700
            remote.ok_released("kbd"); yield 200
            check(g.popup.is_open(), "synopsis popup not open")
            check("Synopsis of" in g.popup.body.get_label(), "no description in popup")
            focus_ok()
            shot("03-synopsis")
            press("Down"); yield 60
            press("Up"); yield 60
            focus_ok()
            press("Escape"); yield 150
            check(not g.popup.is_open() and g.is_open(), "Escape did not close only the popup")
            focus_ok()

            step("OK on a past show plays the Xtream timeshift stream")
            r, b = g.focused()
            opened_before = len(opened)
            ok(); yield 1500
            check(win.mode == "catchup" and not g.is_open(), f"mode={win.mode}")
            dur = -(-(b.real_end - b.real_start) // 60)
            stamp = time.strftime("%Y-%m-%d:%H-%M", time.gmtime(b.real_start))
            want = f"/timeshift/u/p/{dur}/{stamp}/100.ts"
            got = opened[opened_before:]
            check(want in got, f"timeshift path {want} not requested (got {got})")
            focus_ok()
            press("Right"); yield 300
            press("Left"); yield 300
            check(win.mode == "catchup", "seeking left catch-up")
            shot("04-catchup")

            step("BACK from catch-up returns to the guide, live in the PiP")
            press("Escape"); yield 600
            check(g.is_open() and win.mode == "live", f"guide={g.is_open()} mode={win.mode}")
            focus_ok()

            step("OK on a live show tunes in the PiP, OK again goes full screen")
            press("Down"); yield 100
            r, b = g.focused()
            if not b.is_live(time.time()):
                for _ in range(10):
                    press("Left"); yield 40
                    if g.zone != "grid":
                        press("Right"); yield 60
                        break
            r, b = g.focused()
            check(r.channel["name"] == "Bravo" and b.is_live(time.time()), f"not on Bravo live ({b.title})")
            ok(); yield 400
            check(win.current["name"] == "Bravo" and g.is_open(), "OK did not tune Bravo in the PiP")
            focus_ok()
            ok(); yield 400
            check(not g.is_open() and win.player.get_halign() == Gtk.Align.FILL, "second OK did not go fullscreen")
            focus_ok()

            step("LEFT past a non-catch-up row's live show focuses categories")
            press("g"); yield 400
            r, b = g.focused()
            check(r.channel["name"] == "Bravo", "guide did not open on the playing channel")
            press("Left"); yield 250
            check(g.zone == "cats", f"zone={g.zone}")
            focus_ok()
            shot("05-guide-categories")

            step("Category filter changes the grid")
            press("Down"); yield 80
            press("Down"); yield 80
            press("Down"); yield 400
            press("Right"); yield 250
            check(g.zone == "grid" and g.channels and g.channels[0]["name"].startswith("Channel"),
                  f"zone={g.zone} first={g.channels[0]['name'] if g.channels else None}")
            focus_ok()
            step("Paging down scrolls rows")
            for _ in range(8):
                press("Down"); yield 50
            check(g.row_offset > 0 or len(g.channels) <= g._visible_rows(), "rows did not scroll")
            focus_ok()

            step("LEFT ×2 reaches the nav rail, Movies opens the browser")
            for _ in range(12):
                press("Left"); yield 40
                if g.zone == "cats":
                    break
            press("Left"); yield 200
            check(g.zone == "rail", f"zone={g.zone}")
            focus_ok()
            press("Down"); yield 80   # TV Guide -> Movies
            ok(); yield 600
            check(v.is_open() and not g.is_open() and v.kind == "movies", "Movies browser not open")
            check(win.player.current_url is None, "live playback should stop while browsing")
            focus_ok()
            shot("06-movies")

            # ---------------- Movies ----------------
            step("Poster wall navigation with centring")
            check(v.zone == "grid", f"zone={v.zone}")
            cols = v.columns()
            press("Right"); yield 80
            press("Right"); yield 80
            check(v._grid_pos == 2, f"pos={v._grid_pos}")
            for _ in range(3):
                press("Down"); yield 150
            check(v._grid_pos == 2 + 3 * cols, f"pos={v._grid_pos} cols={cols}")
            adj = v.grid_sw.get_vadjustment()
            check(adj.get_value() > 0, "grid did not scroll to centre the focused poster")
            focus_ok()
            shot("07-movies-scrolled")
            for _ in range(4):
                press("Up"); yield 100
            check(v.zone == "ribbon", f"UP from row 1 should reach the ribbon (zone={v.zone})")
            focus_ok()
            press("Right"); yield 400   # All -> Action
            press("Down"); yield 250
            check(v.zone == "grid" and v.cat_key != "__all__", f"zone={v.zone} cat={v.cat_key}")
            focus_ok()

            step("Detail page, play, seek, BACK saves a resume point")
            ok(); yield 700
            check(v.zone == "actions" and v.stack.get_visible_child_name() == "detail", f"zone={v.zone}")
            check("A test movie" in v.d_plot.get_label(), "movie info not loaded")
            focus_ok()
            shot("08-movie-detail")
            movie_id = v._detail.row["id"]
            ok(); yield 1500
            check(win.mode == "vod" and not v.is_open(), f"mode={win.mode}")
            focus_ok()
            press("Right"); yield 500
            press("Right"); yield 800
            shot("09-vod-osd")
            pos = win.player.time_pos() or 0
            check(pos >= 50, f"seek did not move (pos={pos})")
            press("Escape"); yield 700
            check(v.is_open() and v.zone == "actions" and win.mode is None, f"zone={v.zone} mode={win.mode}")
            pr = db.get_progress(conn, movie_id, "")
            check(pr is not None and pr["position"] >= 30, f"progress not saved ({dict(pr) if pr else None})")
            check(v._actions and "Resume" in v._actions[0][0]._label.get_label(), "no Resume button")
            focus_ok()

            step("Resume continues from the saved point")
            ok(); yield 1800
            pos = win.player.time_pos() or 0
            check(win.mode == "vod" and pos >= 40, f"resume started at {pos}")
            press("Escape"); yield 700
            focus_ok()

            step("Long-OK options popup on a poster")
            press("Escape"); yield 300
            check(v.zone == "grid", f"zone={v.zone}")
            remote.ok_pressed("kbd", Ctl.get_current_event_time()); yield 700
            remote.ok_released("kbd"); yield 200
            check(v.popup.is_open(), "options popup not open")
            focus_ok()
            press("Down"); yield 60
            press("Escape"); yield 150
            check(not v.popup.is_open() and v.zone == "grid", "popup did not close")
            focus_ok()

            step("Continue Watching shows the movie")
            for _ in range(8):
                press("Up"); yield 60
                if v.zone == "ribbon":
                    break
            for _ in range(4):
                press("Left"); yield 60
            yield 300
            check(v.cat_key == "__continue__" and v.store.get_n_items() >= 1, f"cat={v.cat_key}")

            # ---------------- Series ----------------
            step("Nav bar → Series")
            press("Up"); yield 120
            check(v.zone == "nav", f"zone={v.zone}")
            press("Right"); yield 80
            ok(); yield 500
            check(v.kind == "series" and v.zone == "grid", f"kind={v.kind} zone={v.zone}")
            focus_ok()
            ok(); yield 900
            check(v.zone == "actions" and len(v._season_buttons) == 2, f"seasons={len(v._season_buttons)}")
            check(v._actions and "S1 E1" in v._actions[0][0]._label.get_label(), "no 'Play S1 E1'")
            shot("10-series-detail")
            focus_ok()

            step("Seasons and episodes")
            press("Down"); yield 100
            check(v.zone == "seasons", f"zone={v.zone}")
            press("Right"); yield 150
            check(v._season_pos == 1 and v.ep_store.get_item(0).season == "2", "season 2 not shown")
            press("Down"); yield 150
            check(v.zone == "episodes", f"zone={v.zone}")
            press("Down"); yield 80
            press("Down"); yield 80
            check(v._ep_pos == 2, f"ep pos={v._ep_pos}")
            focus_ok()
            shot("11-episodes")
            remote.ok_pressed("kbd", Ctl.get_current_event_time()); yield 700
            remote.ok_released("kbd"); yield 200
            check(v.popup.is_open() and "Episode 3 plot" in v.popup.body.get_label(), "episode synopsis")
            press("Escape"); yield 150
            focus_ok()
            ok(); yield 1500
            check(win.mode == "vod" and win.media.episode_id == "1203", f"episode={win.media and win.media.episode_id}")
            press("Right"); yield 500
            press("Right"); yield 800
            press("Escape"); yield 800
            check(v.is_open() and v.zone == "episodes", f"zone={v.zone}")
            ep = v.ep_store.get_item(2)
            check(db.resume_position(ep.progress_row) >= 30, "episode progress not saved")
            check("Resume S2 E3" in v._actions[0][0]._label.get_label(), "series Resume button")
            focus_ok()
            for _ in range(3):
                press("Up"); yield 80
            check(v.zone == "seasons", f"zone={v.zone}")
            press("Up"); yield 80
            check(v.zone == "actions", f"zone={v.zone}")

            step("BACK out to live TV")
            press("Escape"); yield 300
            check(v.zone == "grid", f"zone={v.zone}")
            press("Escape"); yield 700
            check(not v.is_open() and win.mode == "live" and win.current["name"] == "Bravo",
                  f"vod={v.is_open()} mode={win.mode}")
            focus_ok()

            # ---------------- Drawer rail → Guide → Settings dialog ----------------
            step("Channel drawer rail → TV Guide")
            ok(); yield 400
            check(win.drawer.is_open(), "drawer")
            press("Left"); yield 100
            press("Left"); yield 150
            check(win.drawer.zone == "rail", f"drawer zone={win.drawer.zone}")
            press("Down"); yield 80   # Search -> TV Guide
            ok(); yield 500
            check(g.is_open() and not win.drawer.is_open(), "guide from drawer rail")
            focus_ok()

            step("Guide rail → Settings dialog, navigate, Escape")
            press("Left"); yield 200
            press("Left"); yield 200
            check(g.zone == "rail", f"zone={g.zone}")
            for _ in range(3):
                press("Down"); yield 60
            ok(); yield 700
            dlg = win.get_visible_dialog()
            check(dlg is not None, "settings dialog")
            focus_ok()
            shot("12-settings")
            for name, direction in (("Down", Gtk.DirectionType.DOWN), ("Down", Gtk.DirectionType.DOWN),
                                    ("Up", Gtk.DirectionType.UP)):
                if not press(name, claim=False):
                    win.child_focus(direction)   # what GTK / the CEC path do with unclaimed arrows
                yield 80
                focus_ok()
            press("Escape"); yield 600
            check(win.get_visible_dialog() is None and g.is_open(), "Escape did not close the dialog")
            focus_ok()

            step("BACK returns to full-screen live TV")
            press("Escape"); yield 400
            check(not g.is_open() and win.mode == "live", "guide still open")
            focus_ok()

            print("PASS" if not failures else f"FAIL {len(failures)} problem(s)", flush=True)
            app.quit()

        gen = dialog_script() if dialogs_only else script()

        def tick():
            try:
                delay = next(gen)
            except StopIteration:
                if dialogs_only:
                    print("PASS" if not failures else f"FAIL {len(failures)} problem(s)", flush=True)
                    app.quit()
                return GLib.SOURCE_REMOVE
            except Exception as e:  # a crash in the script is a failure, not a hang
                import traceback
                traceback.print_exc()
                failures.append(f"{step_name[0]}: exception {e!r}")
                app.quit()
                return GLib.SOURCE_REMOVE
            GLib.timeout_add(delay, tick)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(tick)

    def on_activate(_app):
        # Broadway has no frame clock without a browser attached: animations would never finish.
        Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        install_css()
        from src import db as _db
        win = XlabWindow(app, _db.connect(os.environ["XLAB_TEST_DB"]), enable_cec=False)
        win.set_default_size(1920, 1080)
        win.present()
        run(win)

    # The fake panel runs in the parent process, so record which URL paths the player opens.
    opened: list[str] = []
    import src.player as player_mod
    orig_play = player_mod.Player.play

    def logged_play(self, url, start=None):
        opened.append(urllib.parse.urlsplit(url).path)
        return orig_play(self, url, start)
    player_mod.Player.play = logged_play

    app.connect("activate", on_activate)
    app.run([sys.argv[0]])
    if failures:
        print("\n".join(f"FAIL {f}" for f in failures))
    return 1 if failures else 0


if __name__ == "__main__" and ("--drive" in sys.argv or "--drive-dialogs" in sys.argv):
    sys.exit(drive(dialogs_only="--drive-dialogs" in sys.argv))
