"""Backend tests for xlab-tv: schema, M3U, XMLTV, Xtream (against a local fake panel)."""

import gzip
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from src import db, parsers

SAMPLE_M3U = """﻿#EXTM3U url-tvg="http://example.com/guide.xml.gz" x-tvg-url="http://other/epg.xml"
#EXTINF:-1 tvg-id="bbc1.uk" tvg-name="BBC One HD" tvg-logo="http://logo/bbc1.png" group-title="UK, Entertainment" catchup-days="7",BBC One HD
#EXTVLCOPT:http-user-agent=Foo
http://stream.example.com/live/1.ts
#EXTINF:-1 tvg-id="cnn.us" tvg-logo="http://logo/cnn.png" group-title="News",CNN, International
http://stream.example.com/live/2.m3u8
#EXTINF:-1,No Attributes Channel
#EXTGRP:Misc
http://stream.example.com/live/3.ts
#EXTINF:-1 tvg-id="" group-title="News" catchup-days="abc",Café Télé
http://stream.example.com/live/4.ts
"""

NOW = int(time.time())


def _xt(ts: int) -> str:
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))


def make_xmltv(n_extra: int = 0) -> bytes:
    base = NOW - (NOW % 3600)
    progs = [
        f'<programme start="{_xt(base)}" stop="{_xt(base + 3600)}" channel="bbc1.uk">'
        "<title lang=\"en\">EastEnders</title><desc>Drama in Walford.</desc></programme>",
        f'<programme start="{_xt(base + 3600)}" stop="{_xt(base + 7200)}" channel="bbc1.uk">'
        "<title>The News at Ten</title></programme>",
        # Same instant expressed with a +0100 offset → identical UTC timestamp.
        f'<programme start="{time.strftime("%Y%m%d%H%M%S", time.gmtime(base + 3600))} +0100" '
        f'stop="{_xt(base + 3600)}" channel="cnn.us"><title>Newsroom</title></programme>',
        # Ended two days ago: must be skipped.
        f'<programme start="{_xt(NOW - 3 * 86400)}" stop="{_xt(NOW - 2 * 86400)}" channel="cnn.us">'
        "<title>Ancient Show</title></programme>",
        # Missing title: must be skipped.
        f'<programme start="{_xt(base)}" stop="{_xt(base + 60)}" channel="cnn.us"></programme>',
    ]
    for i in range(n_extra):
        s = base + i * 60
        progs.append(f'<programme start="{_xt(s)}" stop="{_xt(s + 60)}" channel="bulk.{i % 50}">'
                     f"<title>Bulk {i}</title><desc>Filler programme number {i}</desc></programme>")
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="test">'
           '<channel id="bbc1.uk"><display-name>BBC One</display-name></channel>'
           '<channel id="cnn.us"><display-name>CNN</display-name></channel>'
           + "".join(progs) + "</tv>")
    return xml.encode()


class FakeXtream(BaseHTTPRequestHandler):
    user_agents: list[str] = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        FakeXtream.user_agents.append(self.headers.get("User-Agent"))
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path != "/player_api.php":
            self.send_error(404)
            return
        if q.get("password") != "p@ss/word":
            body = {"user_info": {"auth": 0}}
        else:
            body = {
                None: {"user_info": {"auth": 1, "username": q["username"]}, "server_info": {}},
                "get_live_categories": [{"category_id": "1", "category_name": "Sports"},
                                        {"category_id": "2", "category_name": "Movies 24/7"}],
                "get_live_streams": [
                    {"stream_id": 101, "name": "Sky Sports", "stream_icon": "http://i/s.png",
                     "epg_channel_id": "sky.sports", "category_id": "1", "tv_archive": 1,
                     "tv_archive_duration": "3"},
                    {"stream_id": 102, "name": "Action 24/7", "stream_icon": "",
                     "epg_channel_id": None, "category_id": "2", "tv_archive": 0},
                ],
                "get_vod_categories": [{"category_id": "10", "category_name": "Action"}],
                "get_vod_streams": [{"stream_id": 101, "name": "Die Hard", "category_id": "10",
                                     "container_extension": "mkv", "stream_icon": "http://i/dh.jpg"}],
                "get_series_categories": [{"category_id": "20", "category_name": "Drama"}],
                "get_series": {},  # some panels return {} for empty lists
            }[q.get("action")]
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class BackendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # -- schema -------------------------------------------------------------- #

    def test_default_path_and_wal(self):
        old = os.environ.get("XDG_DATA_HOME")
        os.environ["XDG_DATA_HOME"] = self.tmp.name
        try:
            self.assertEqual(db.default_db_path(), Path(self.tmp.name) / "xstreamlab" / "xstreamlab.db")
            conn = db.connect()
            self.assertTrue((Path(self.tmp.name) / "xstreamlab" / "xstreamlab.db").exists())
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            conn.close()
        finally:
            if old is None:
                os.environ.pop("XDG_DATA_HOME")
            else:
                os.environ["XDG_DATA_HOME"] = old
        if old is None:
            self.assertEqual(db.default_db_path(),
                             Path.home() / ".local" / "share" / "xstreamlab" / "xstreamlab.db")

    def test_legacy_data_moves_to_xstreamlab(self):
        old_env = os.environ.get("XDG_DATA_HOME")
        os.environ["XDG_DATA_HOME"] = self.tmp.name
        try:
            legacy = db.connect(Path(self.tmp.name) / "xlab-tv" / "xlabtv.db")
            db.add_playlist(legacy, "Mine", "m3u", "http://x/list.m3u")
            legacy.close()
            conn = db.connect()
            self.assertEqual([p["name"] for p in db.list_playlists(conn)], ["Mine"])
            self.assertFalse((Path(self.tmp.name) / "xlab-tv" / "xlabtv.db").exists())
            conn.close()
        finally:
            if old_env is None:
                os.environ.pop("XDG_DATA_HOME")
            else:
                os.environ["XDG_DATA_HOME"] = old_env

    def test_schema(self):
        names = {r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
        for t in ("playlists", "categories", "channels", "epg_programs",
                  "channels_fts", "epg_fts", "idx_epg_channel_time"):
            self.assertIn(t, names)
        cols = lambda t: [r[1] for r in self.conn.execute(f"PRAGMA table_info({t})")]
        self.assertEqual(cols("playlists"), ["id", "name", "type", "url", "username", "password",
                                             "epg_url", "last_updated", "provider_epg_url",
                                             "epg_offset_min", "locked"])
        for c in ("id", "playlist_id", "external_id", "name", "type", "position", "hidden"):
            self.assertIn(c, cols("categories"))
        for c in ("id", "playlist_id", "category_id", "external_id", "name", "stream_url", "logo_url",
                  "epg_channel_id", "catchup_days", "is_favorite", "position", "hidden"):
            self.assertIn(c, cols("channels"))
        self.assertEqual(cols("epg_programs"),
                         ["id", "channel_epg_id", "title", "description", "start_ts", "end_ts"])
        idx_cols = [r[2] for r in self.conn.execute("PRAGMA index_info(idx_epg_channel_time)")]
        self.assertEqual(idx_cols, ["channel_epg_id", "start_ts", "end_ts"])
        sql = self.conn.execute("SELECT sql FROM sqlite_master WHERE name='channels_fts'").fetchone()[0]
        self.assertIn("fts5", sql.lower())
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            db.add_playlist(self.conn, "bad", "rtmp", "x")
        # Re-opening an existing DB is a no-op.
        db.init_schema(self.conn)

    def test_epg_query_uses_composite_index(self):
        plan = " ".join(r[3] for r in self.conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM epg_programs "
            "WHERE channel_epg_id=? AND start_ts < ? AND end_ts > ?", ("x", 1, 0)))
        self.assertTrue("idx_epg_channel_time" in plan or "uq_epg_channel_start" in plan, plan)

    # -- M3U ----------------------------------------------------------------- #

    def test_parse_m3u(self):
        pl = parsers.parse_m3u(SAMPLE_M3U)
        self.assertEqual(pl.epg_url, "http://example.com/guide.xml.gz")
        self.assertEqual(len(pl.entries), 4)
        bbc, cnn, plain, cafe = pl.entries
        self.assertEqual((bbc.name, bbc.tvg_id, bbc.tvg_name, bbc.tvg_logo, bbc.group_title,
                          bbc.catchup_days, bbc.url),
                         ("BBC One HD", "bbc1.uk", "BBC One HD", "http://logo/bbc1.png",
                          "UK, Entertainment", 7, "http://stream.example.com/live/1.ts|User-Agent=Foo"))
        self.assertEqual(cnn.name, "CNN, International")  # comma in title survives
        self.assertEqual(cnn.group_title, "News")
        self.assertIsNone(cnn.tvg_name)
        self.assertEqual((plain.name, plain.group_title, plain.tvg_id), ("No Attributes Channel", "Misc", None))
        self.assertEqual((cafe.name, cafe.tvg_id, cafe.catchup_days), ("Café Télé", None, 0))

    def test_import_m3u_and_search(self):
        pid = db.add_playlist(self.conn, "Test", "m3u", "http://example.com/list.m3u")
        n = parsers.import_m3u(self.conn, pid, parsers.parse_m3u(SAMPLE_M3U))
        self.assertEqual(n, 4)
        cats = db.list_categories(self.conn, pid)
        self.assertEqual([c["name"] for c in cats], ["UK, Entertainment", "News", "Misc"])
        news = db.list_channels(self.conn, cats[1]["id"])
        self.assertEqual([c["name"] for c in news], ["CNN, International", "Café Télé"])
        pl = db.get_playlist(self.conn, pid)
        self.assertEqual(pl["provider_epg_url"], "http://example.com/guide.xml.gz")
        self.assertEqual(db.epg_sources(pl), ["http://example.com/guide.xml.gz"])
        self.assertIsNotNone(pl["last_updated"])

        # Prefix + diacritic-insensitive search.
        self.assertEqual([r["name"] for r in db.search_channels(self.conn, "bb")], ["BBC One HD"])
        self.assertEqual([r["name"] for r in db.search_channels(self.conn, "cafe tel")], ["Café Télé"])
        self.assertEqual(db.search_channels(self.conn, 'evil" OR *'), [])  # no FTS syntax errors

        # Favorites/hidden survive a refresh; removed channels disappear (and from FTS).
        bbc = db.search_channels(self.conn, "bbc")[0]
        db.set_favorite(self.conn, bbc["id"])
        trimmed = SAMPLE_M3U.replace("BBC One HD\n", "BBC One\n", 1).split("#EXTINF:-1 tvg-id=\"\"")[0]
        parsers.import_m3u(self.conn, pid, parsers.parse_m3u(trimmed))
        favs = db.list_favorites(self.conn)
        self.assertEqual([(f["id"], f["name"]) for f in favs], [(bbc["id"], "BBC One")])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0], 3)
        self.assertEqual(db.search_channels(self.conn, "cafe"), [])
        self.assertEqual(len(db.search_channels(self.conn, "one")), 1)
        self.conn.execute("INSERT INTO channels_fts(channels_fts) VALUES ('integrity-check')")

        db.delete_playlist(self.conn, pid)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0], 0)

    # -- XMLTV --------------------------------------------------------------- #

    def test_parse_xmltv_time(self):
        self.assertEqual(parsers.parse_xmltv_time("20240101000000 +0000"), 1704067200)
        self.assertEqual(parsers.parse_xmltv_time("20240101010000 +0100"), 1704067200)
        self.assertEqual(parsers.parse_xmltv_time("20231231190000 -0500"), 1704067200)
        self.assertEqual(parsers.parse_xmltv_time("202401010000"), 1704067200)
        self.assertIsNone(parsers.parse_xmltv_time("garbage"))

    def _check_guide(self):
        base = NOW - (NOW % 3600)
        bbc = db.programs_for_channel(self.conn, "bbc1.uk", base, base + 7200)
        self.assertEqual([p["title"] for p in bbc], ["EastEnders", "The News at Ten"])
        self.assertEqual(bbc[0]["description"], "Drama in Walford.")
        self.assertEqual(bbc[0]["end_ts"] - bbc[0]["start_ts"], 3600)
        cnn = db.programs_for_channel(self.conn, "cnn.us", 0, 2**40)
        self.assertEqual([(p["title"], p["start_ts"]) for p in cnn], [("Newsroom", base)])
        self.assertEqual(db.now_and_next(self.conn, "bbc1.uk", base + 10)[0]["title"], "EastEnders")
        self.assertEqual([p["title"] for p in db.search_programs(self.conn, "walf", from_ts=0)],
                         ["EastEnders"])

    def test_import_xmltv_plain_and_gz(self):
        d = Path(self.tmp.name)
        (d / "guide.xml").write_bytes(make_xmltv())
        n = parsers.import_xmltv(self.conn, d / "guide.xml")
        self.assertEqual(n, 3)
        self._check_guide()

        # Re-import the same guide gzipped: upsert, no duplicates, FTS stays consistent.
        (d / "guide.xml.gz").write_bytes(gzip.compress(make_xmltv()))
        self.assertEqual(parsers.import_xmltv(self.conn, str(d / "guide.xml.gz")), 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM epg_programs").fetchone()[0], 3)
        self._check_guide()
        self.conn.execute("INSERT INTO epg_fts(epg_fts) VALUES ('integrity-check')")

        # Channel filter.
        self.conn.execute("DELETE FROM epg_programs")
        self.assertEqual(parsers.import_xmltv(self.conn, d / "guide.xml", channel_ids={"cnn.us"}), 1)

    def test_import_xmltv_large_is_single_transaction(self):
        d = Path(self.tmp.name)
        (d / "big.xml.gz").write_bytes(gzip.compress(make_xmltv(n_extra=20000)))
        # A failure mid-stream must roll back every batch already inserted.
        bad = gzip.compress(make_xmltv(n_extra=12000)[:-200])  # truncated → XML ParseError
        (d / "bad.xml.gz").write_bytes(bad)
        with self.assertRaises(Exception):
            parsers.import_xmltv(self.conn, d / "bad.xml.gz", batch_size=1000)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM epg_programs").fetchone()[0], 0)

        t = time.perf_counter()
        n = parsers.import_xmltv(self.conn, d / "big.xml.gz")
        elapsed = time.perf_counter() - t
        self.assertEqual(n, 20003)
        # prefix match: "1999" also hits 19990-19999
        self.assertEqual(len(db.search_programs(self.conn, "bulk 1999", from_ts=0)), 11)
        print(f"\n  imported {n} programmes from .xml.gz in {elapsed:.2f}s", end=" ")

    # -- Xtream -------------------------------------------------------------- #

    def test_xtream_urls(self):
        c = parsers.XtreamClient("example.com:8080/", "user", "p@ss/word")
        self.assertEqual(c.base, "http://example.com:8080")
        self.assertEqual(c.live_url(5), "http://example.com:8080/live/user/p%40ss%2Fword/5.ts")
        self.assertEqual(c.live_url(5, "m3u8"), "http://example.com:8080/live/user/p%40ss%2Fword/5.m3u8")
        self.assertEqual(c.vod_url(9, "mkv"), "http://example.com:8080/movie/user/p%40ss%2Fword/9.mkv")
        self.assertEqual(c.episode_url(3, "mp4"), "http://example.com:8080/series/user/p%40ss%2Fword/3.mp4")
        self.assertEqual(c.epg_url(), "http://example.com:8080/xmltv.php?username=user&password=p%40ss%2Fword")
        self.assertEqual(c.catchup_url(5, 1704067200, 60),
                         "http://example.com:8080/timeshift/user/p%40ss%2Fword/60/2024-01-01:00-00/5.ts")
        self.assertIn("action=get_live_streams", c.api_url("get_live_streams"))
        h = parsers.XtreamClient("https://h.tv/player_api.php?username=a", "u", "p", output="m3u8")
        self.assertEqual(h.live_url(1), "https://h.tv/live/u/p/1.m3u8")

    def test_xtream_import_against_fake_panel(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeXtream)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            host = f"http://127.0.0.1:{srv.server_address[1]}"
            FakeXtream.user_agents.clear()
            with self.assertRaises(parsers.XtreamError):
                parsers.XtreamClient(host, "user", "wrong").authenticate()
            client = parsers.XtreamClient(host, "user", "p@ss/word")
            self.assertEqual(client.authenticate()["user_info"]["auth"], 1)
            pid = db.add_playlist(self.conn, "XC", "xtream", host, "user", "p@ss/word")
            counts = parsers.import_xtream(self.conn, pid, client)
            self.assertEqual(counts, {"live": 2, "vod": 1, "series": 0})
            self.assertTrue(FakeXtream.user_agents)
            self.assertEqual(set(FakeXtream.user_agents), {"Lavf/60.16.100"})
        finally:
            srv.shutdown()
            srv.server_close()

        live = {r["external_id"]: r for r in self.conn.execute(
            "SELECT * FROM channels WHERE stream_type='live'")}
        self.assertEqual(live["101"]["stream_url"], f"{host}/live/user/p%40ss%2Fword/101.ts")
        self.assertEqual((live["101"]["catchup_days"], live["101"]["epg_channel_id"]), (3, "sky.sports"))
        self.assertEqual((live["102"]["catchup_days"], live["102"]["logo_url"]), (0, None))
        # Same stream_id 101 exists as both live and VOD without colliding.
        vod = self.conn.execute("SELECT * FROM channels WHERE stream_type='vod'").fetchone()
        self.assertEqual((vod["external_id"], vod["stream_url"]),
                         ("101", f"{host}/movie/user/p%40ss%2Fword/101.mkv"))
        self.assertEqual([c["name"] for c in db.list_categories(self.conn, pid, "live")],
                         ["Sports", "Movies 24/7"])
        self.assertEqual(db.get_playlist(self.conn, pid)["provider_epg_url"],
                         f"{host}/xmltv.php?username=user&password=p%40ss%2Fword")
        self.assertEqual([r["name"] for r in db.search_channels(self.conn, "die", stream_type="vod")],
                         ["Die Hard"])


class GuideAndVodLogicTest(unittest.TestCase):
    """Data rules behind the TV Guide and the Movies/Series browser (no GTK widgets needed)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "test.db")
        self.pid = db.add_playlist(self.conn, "X", "xtream", "http://example.com:8080", "user", "p@ss/word")
        with db.transaction(self.conn):
            db.sync_channels(self.conn, self.pid, "live", [
                {"external_id": "5", "name": "Archive", "stream_url": "x", "epg_channel_id": "a",
                 "catchup_days": 3},
                {"external_id": "6", "name": "Plain", "stream_url": "y", "epg_channel_id": "p"}])
            db.sync_channels(self.conn, self.pid, "vod", [{"external_id": "9", "name": "Film", "stream_url": "f"}])
            db.sync_channels(self.conn, self.pid, "series", [{"external_id": "3", "name": "Show"}])
        ch = {r["name"]: r for r in self.conn.execute("SELECT * FROM channels")}
        self.archive, self.plain, self.film, self.show = ch["Archive"], ch["Plain"], ch["Film"], ch["Show"]

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_schema_v3_migrates_v2_database(self):
        self.conn.execute("DROP TABLE watch_progress")
        self.conn.execute("PRAGMA user_version=2")
        db.init_schema(self.conn)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='watch_progress'").fetchone())

    def test_progress_resume_watched_and_continue_watching(self):
        fid = self.film["id"]
        self.assertFalse(db.save_progress(self.conn, fid, "", 600, 6000, "Film"))
        self.assertEqual(db.resume_position(db.get_progress(self.conn, fid)), 600)
        self.assertEqual([r["name"] for r in db.continue_watching(self.conn, "vod")], ["Film"])
        # Under 30 s is not worth resuming.
        db.save_progress(self.conn, fid, "", 10, 6000)
        self.assertEqual(db.resume_position(db.get_progress(self.conn, fid)), 0)
        self.assertEqual(db.continue_watching(self.conn, "vod"), [])
        # Near the end counts as watched and drops the resume point.
        self.assertTrue(db.save_progress(self.conn, fid, "", 5700, 6000))
        pr = db.get_progress(self.conn, fid)
        self.assertEqual((pr["watched"], pr["position"]), (1, 0))
        db.set_watched(self.conn, fid, "", False)
        self.assertIsNone(db.get_progress(self.conn, fid))
        # Episodes are keyed per series; progress survives a playlist refresh (ids are upserted).
        db.save_progress(self.conn, self.show["id"], "301", 900, 2400, "Pilot")
        with db.transaction(self.conn):
            db.sync_channels(self.conn, self.pid, "series", [{"external_id": "3", "name": "Show (HD)"}])
        self.assertEqual(set(db.series_progress(self.conn, self.show["id"])), {"301"})
        self.assertEqual([r["name"] for r in db.continue_watching(self.conn, "series")], ["Show (HD)"])
        # ...and disappears with the series.
        with db.transaction(self.conn):
            db.sync_channels(self.conn, self.pid, "series", [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM watch_progress").fetchone()[0], 0)

    def test_catchup_urls(self):
        pl = db.get_playlist(self.conn, self.pid)
        self.assertEqual(parsers.catchup_url_for(pl, self.archive, 1704067200, 1704067200 + 3599),
                         "http://example.com:8080/timeshift/user/p%40ss%2Fword/60/2024-01-01:00-00/5.ts")
        self.assertIsNone(parsers.catchup_url_for(pl, self.plain, 1704067200, 1704070800))
        # M3U exported from an Xtream panel: credentials come from the stream URL.
        m3u = {"type": "m3u"}
        for url in ("http://h:80/live/bob/s3cret/77.ts", "http://h:80/bob/s3cret/77"):
            ch = {"catchup_days": 2, "stream_url": url, "external_id": url}
            self.assertEqual(parsers.catchup_url_for(m3u, ch, 1704067200, 1704069000),
                             "http://h:80/timeshift/bob/s3cret/30/2024-01-01:00-00/77.ts")
        self.assertIsNone(parsers.catchup_url_for(
            m3u, {"catchup_days": 2, "stream_url": "http://cdn/x/index.m3u8", "external_id": "z"}, 0, 60))
        self.assertEqual(db.max_catchup_days(self.conn), 3)

    def test_guide_rows(self):
        from src.views.epg_grid import SLOT, build_row, floor_slot
        now = floor_slot(time.time()) + 600           # 10 min into a half hour
        lo = floor_slot(now - 86400)
        db.insert_programs(self.conn, [
            ("a", "Old", None, now - 7200, now - 3600),
            ("a", "Live", None, now - 3600 + 120, now + 1800),   # 2-min hole before it is absorbed
            ("a", "Later", None, now + 3600, now + 5400),        # 30-min hole across :00 -> 2 slot blocks
        ])
        row = build_row(self.conn, self.archive, lo, now)
        titles = [b.title for b in row.blocks]
        self.assertEqual(row.blocks[0].start, lo)
        for a, b in zip(row.blocks, row.blocks[1:]):
            self.assertEqual(a.end, b.start)             # contiguous, no overlaps
        i = titles.index("Live")
        self.assertEqual(titles[i - 1], "Old")
        self.assertEqual(titles[i + 1:i + 4], ["No information", "No information", "Later"])
        self.assertEqual(row.blocks[i + 2].start % SLOT, floor_slot(now) % SLOT)  # cut at the half hour
        self.assertTrue(all(b.end - b.start <= SLOT for b in row.blocks if b.prog is None))
        # Catch-up rows can reach back into the archive; others start at the live block.
        self.assertLess(row.blocks[row.first_focusable(now)].end, now)
        plain = build_row(self.conn, self.plain, lo, now)
        self.assertTrue(plain.blocks[plain.first_focusable(now)].is_live(now))
        self.assertGreaterEqual(plain.blocks[-1].end, floor_slot(now) + 12 * 3600)

    def test_series_parsing_and_next_up(self):
        from src.views.vod_browser import next_up, parse_seasons
        info = {"episodes": {"2": [{"id": "21", "episode_num": 1}],
                             "1": [{"id": "12", "episode_num": "2"}, {"id": "11", "episode_num": "1"}]}}
        seasons = parse_seasons(info)
        self.assertEqual([(s, [e["id"] for e in eps]) for s, eps in seasons], [("1", ["11", "12"]), ("2", ["21"])])
        self.assertEqual(parse_seasons({"episodes": [[{"id": "a", "season": 1, "episode_num": 1}]]})[0][0], "1")
        sid = self.show["id"]
        up = lambda: next_up(seasons, db.series_progress(self.conn, sid))
        self.assertEqual(up()[1]["id"], "11")                       # nothing watched: first episode
        db.set_watched(self.conn, sid, "11", True)
        self.assertEqual(up()[1]["id"], "12")                       # next after the last watched
        db.save_progress(self.conn, sid, "21", 300, 2400)
        s, ep, at = up()
        self.assertEqual((s, ep["id"], at), ("2", "21", 300))       # an unfinished one wins


if __name__ == "__main__":
    unittest.main(verbosity=2)


class BlockingPanel(BaseHTTPRequestHandler):
    """Panel that answers HTTP 884 to ffmpeg's agent and blocks get.php for everyone."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        ua = self.headers.get("User-Agent") or ""
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/get.php" or ua.startswith("Lavf"):
            self.send_response(884)
            self.end_headers()
            return
        body = b"#EXTM3U\n#EXTINF:-1 group-title=\"News\",CNN\nhttp://x/cnn.ts\n"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)


class BlockedPanelTest(unittest.TestCase):
    def setUp(self):
        parsers._host_agent.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), BlockingPanel)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.host = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_falls_back_to_player_user_agent(self):
        pl = parsers.load_m3u(self.host + "/list.m3u")
        self.assertEqual([e.name for e in pl.entries], ["CNN"])
        self.assertNotEqual(parsers._host_agent[self.host[7:]], parsers.USER_AGENT)

    def test_884_gives_readable_error(self):
        with self.assertRaises(parsers.PlaylistHTTPError) as cm:
            parsers.load_m3u(self.host + "/get.php?username=u&password=p&type=m3u_plus")
        self.assertEqual(cm.exception.status, 884)
        self.assertIn("Xtream Codes", str(cm.exception))

    def test_xtream_login_from_get_php(self):
        self.assertEqual(parsers.xtream_login_from_url("http://h:8080/get.php?username=a&password=b%2Fc&type=m3u_plus"),
                         ("http://h:8080", "a", "b/c"))
        self.assertIsNone(parsers.xtream_login_from_url("http://h/list.m3u"))


class EditPlaylistTest(unittest.TestCase):
    def test_update_playlist(self):
        with tempfile.TemporaryDirectory() as d:
            conn = db.connect(Path(d) / "t.db")
            pid = db.add_playlist(conn, "Old", "m3u", "http://a/list.m3u")
            db.update_playlist(conn, pid, "New", "xtream", "http://b:8080", "u", "p", "http://b/epg.xml")
            pl = db.get_playlist(conn, pid)
            self.assertEqual((pl["name"], pl["type"], pl["url"], pl["username"], pl["epg_url"]),
                             ("New", "xtream", "http://b:8080", "u", "http://b/epg.xml"))
            conn.close()


class EditingTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.d.name) / "t.db")
        self.pid = db.add_playlist(self.conn, "P", "m3u", "http://x/list.m3u")
        self._sync([("a", "News"), ("b", "Sports"), ("c", "Kids")])

    def tearDown(self):
        self.conn.close()
        self.d.cleanup()

    def _sync(self, cats, chans=(("1", "a", "CNN"), ("2", "b", "ESPN"), ("3", "c", "Cartoons"))):
        with db.transaction(self.conn):
            m = db.sync_categories(self.conn, self.pid, "live", cats)
            db.sync_channels(self.conn, self.pid, "live", [
                {"external_id": e, "category_id": m[c], "name": n, "stream_url": f"http://s/{e}"}
                for e, c, n in chans])

    def _cats(self):
        return [c["name"] for c in db.list_categories(self.conn, self.pid, "live")]

    def _ch(self, ext):
        return self.conn.execute("SELECT * FROM channels WHERE external_id=?", (ext,)).fetchone()

    def test_rename_survives_refresh_and_resets(self):
        db.rename_channel(self.conn, self._ch("1")["id"], "My News")
        cat = db.list_categories(self.conn, self.pid, "live")[0]
        db.rename_category(self.conn, cat["id"], "Headlines")
        self._sync([("a", "News"), ("b", "Sports"), ("c", "Kids")])
        self.assertEqual(self._ch("1")["name"], "My News")
        self.assertEqual(self._cats()[0], "Headlines")
        self.assertEqual([r["name"] for r in db.search_channels(self.conn, "my news")], ["My News"])
        db.rename_channel(self.conn, self._ch("1")["id"], "")
        db.rename_category(self.conn, cat["id"], None)
        self.assertEqual(self._ch("1")["name"], "CNN")
        self.assertEqual(self._cats()[0], "News")

    def test_move_category_survives_refresh(self):
        kids = db.list_categories(self.conn, self.pid, "live")[2]
        self.assertTrue(db.move_category(self.conn, kids["id"], -1))
        self.assertTrue(db.move_category(self.conn, kids["id"], -1))
        self.assertFalse(db.move_category(self.conn, kids["id"], -1))
        self.assertEqual(self._cats(), ["Kids", "News", "Sports"])
        self._sync([("a", "News"), ("b", "Sports"), ("c", "Kids"), ("d", "Movies")])
        self.assertEqual(self._cats(), ["Kids", "News", "Sports", "Movies"])
        self.assertEqual([c["name"] for c in db.list_live_channels(self.conn)], ["Cartoons", "CNN", "ESPN"])
        db.reset_category_order(self.conn, self.pid)
        self.assertEqual(self._cats(), ["News", "Sports", "Kids", "Movies"])

    def test_custom_groups(self):
        g = db.create_group(self.conn, "Evening")
        for ext in ("2", "1"):
            self.assertTrue(db.add_to_group(self.conn, g, self._ch(ext)["id"]))
        self.assertFalse(db.add_to_group(self.conn, g, self._ch("1")["id"]))
        self.assertEqual([c["name"] for c in db.group_channels(self.conn, g)], ["ESPN", "CNN"])
        db.move_in_group(self.conn, g, self._ch("1")["id"], -1)
        self.assertEqual([c["name"] for c in db.group_channels(self.conn, g)], ["CNN", "ESPN"])
        self.assertEqual(db.list_groups(self.conn)[0]["count"], 2)
        self._sync([("a", "News"), ("b", "Sports"), ("c", "Kids")])   # refresh keeps membership
        self.assertEqual(len(db.group_channels(self.conn, g)), 2)
        db.delete_group(self.conn, g)
        self.assertEqual(db.list_groups(self.conn), [])
        self.assertIsNotNone(self._ch("1"))

    def test_hidden_lists(self):
        db.set_channel_hidden(self.conn, self._ch("3")["id"], True)
        cat = db.list_categories(self.conn, self.pid, "live")[1]
        db.set_category_hidden(self.conn, cat["id"], True)
        self.assertEqual([c["name"] for c in db.list_hidden_channels(self.conn)], ["Cartoons"])
        self.assertEqual([c["name"] for c in db.list_hidden_categories(self.conn)], ["Sports"])

    def test_v3_database_upgrades(self):
        p = Path(self.d.name) / "old.db"
        old = sqlite3.connect(p)
        old.executescript(db.SCHEMA.split("-- User-made channel groups")[0])
        old.execute("INSERT INTO playlists (name, type, url) VALUES ('x','m3u','u')")
        old.execute("PRAGMA user_version=3")
        old.commit()
        old.close()
        conn = db.connect(p)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(channels)")}
        self.assertTrue({"custom_name", "orig_name"} <= cols)
        self.assertEqual(db.list_groups(conn), [])
        conn.close()


class GuideSourcesTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.d.name) / "t.db")

    def tearDown(self):
        self.conn.close()
        self.d.cleanup()

    def test_split_urls_and_sources(self):
        self.assertEqual(db.split_urls("http://a/x.xml, http://b/y.xml.gz;https://c/z?a=1,2\n/home/u/g.xml"),
                         ["http://a/x.xml", "http://b/y.xml.gz", "https://c/z?a=1,2", "/home/u/g.xml"])
        pid = db.add_playlist(self.conn, "P", "m3u", "u", epg_url="http://mine/g.xml http://p/g.xml",
                              epg_offset_min=-60)
        db.touch_playlist(self.conn, pid, "http://p/g.xml")
        pl = db.get_playlist(self.conn, pid)
        self.assertEqual(db.epg_sources(pl), ["http://mine/g.xml", "http://p/g.xml"])
        self.assertEqual(pl["epg_offset_min"], -60)
        db.update_playlist(self.conn, pid, "P", "m3u", "u", None, None, None)  # offset kept
        self.assertEqual(db.get_playlist(self.conn, pid)["epg_offset_min"], -60)

    def test_m3u_keeps_every_advertised_guide(self):
        pl = parsers.parse_m3u('#EXTM3U url-tvg="http://a/1.xml,http://b/2.xml"\n#EXTINF:-1,X\nhttp://s/x\n')
        self.assertEqual(db.split_urls(pl.epg_url), ["http://a/1.xml", "http://b/2.xml"])

    def test_offset_and_logos(self):
        pid = db.add_playlist(self.conn, "P", "m3u", "u")
        with db.transaction(self.conn):
            m = db.sync_categories(self.conn, pid, "live", [("n", "News")])
            db.sync_channels(self.conn, pid, "live", [
                {"external_id": "1", "category_id": m["n"], "name": "BBC One", "stream_url": "s1",
                 "epg_channel_id": "bbc1.uk"},
                {"external_id": "2", "category_id": m["n"], "name": "CNN", "stream_url": "s2",
                 "epg_channel_id": "cnn.us", "logo_url": "http://own/cnn.png"},
                {"external_id": "3", "category_id": m["n"], "name": "Sky Sports Main", "stream_url": "s3"}])
        xml = (b'<tv><channel id="bbc1.uk"><icon src="http://epg/bbc.png"/></channel>'
               b'<channel id="cnn.us"><icon src="http://epg/cnn.png"/></channel>'
               b'<programme start="20300101120000 +0000" stop="20300101130000 +0000" channel="bbc1.uk">'
               b'<title>News</title></programme></tv>')
        icons: dict = {}
        self.assertEqual(parsers.import_xmltv(self.conn, io.BytesIO(xml), offset_s=-3600, icons=icons), 1)
        start = self.conn.execute("SELECT start_ts FROM epg_programs").fetchone()[0]
        self.assertEqual(start, parsers.parse_xmltv_time("20300101110000 +0000"))
        self.assertEqual(db.apply_epg_logos(self.conn, icons), 1)          # only the missing one
        logo = lambda n: self.conn.execute("SELECT logo_url FROM channels WHERE name=?", (n,)).fetchone()[0]
        self.assertEqual((logo("BBC One"), logo("CNN")), ("http://epg/bbc.png", "http://own/cnn.png"))
        db.apply_epg_logos(self.conn, icons, overwrite=True)
        self.assertEqual(logo("CNN"), "http://epg/cnn.png")

        folder = Path(self.d.name) / "logos"
        folder.mkdir()
        (folder / "Sky Sports-Main.PNG").write_bytes(b"x")
        (folder / "bbc1.uk.svg").write_bytes(b"x")
        self.assertEqual(db.apply_logo_folder(self.conn, str(folder)), 2)
        self.assertTrue(logo("Sky Sports Main").endswith("Sky Sports-Main.PNG"))
        self.assertTrue(logo("BBC One").endswith("bbc1.uk.svg"))


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.d.name) / "t.db")
        pid = db.add_playlist(self.conn, "P", "m3u", "u")
        with db.transaction(self.conn):
            m = db.sync_categories(self.conn, pid, "live", [("n", "News")])
            db.sync_channels(self.conn, pid, "live", [
                {"external_id": "1", "category_id": m["n"], "name": "CNN", "stream_url": "http://s/1"}])
        self.ch = self.conn.execute("SELECT * FROM channels").fetchone()

    def tearDown(self):
        self.conn.close()
        self.d.cleanup()

    def test_reminders(self):
        now = int(time.time())
        db.add_reminder(self.conn, self.ch["id"], "Show", now + 600, now + 1200)
        db.add_reminder(self.conn, self.ch["id"], "Show", now + 600, now + 1200)   # no duplicate
        self.assertTrue(db.has_reminder(self.conn, self.ch["id"], now + 600))
        self.assertEqual(db.due_reminders(self.conn, now), [])
        due = db.due_reminders(self.conn, now + 550)
        self.assertEqual(len(due), 1)
        db.mark_reminder(self.conn, due[0]["id"], 1)
        self.assertEqual(len(db.due_reminders(self.conn, now + 601)), 1)   # warned, not yet done
        db.mark_reminder(self.conn, due[0]["id"], 2)
        self.assertEqual(db.due_reminders(self.conn, now + 601), [])
        db.prune_reminders(self.conn, now + 1300)
        self.assertEqual(db.list_reminders(self.conn), [])

    def test_recording_schedule(self):
        now = int(time.time())
        rid = db.add_recording(self.conn, self.ch, "Late", now + 3600, now + 7200)
        self.assertIsNone(db.add_recording(self.conn, self.ch, "Overlap", now + 5000, now + 9000))
        self.assertEqual(db.recordings_to_start(self.conn, now), [])
        self.assertEqual([r["id"] for r in db.recordings_to_start(self.conn, now + 3550)], [rid])
        self.assertEqual(db.recording_for(self.conn, self.ch["id"], now + 4000)["id"], rid)
        db.expire_missed_recordings(self.conn, now + 7300)
        self.assertEqual(db.get_recording(self.conn, rid)["status"], "failed")

    def test_recorder_runs_and_stops(self):
        from src import recorder
        folder = Path(self.d.name) / "rec"
        orig_cmd, orig_avail = recorder.ffmpeg_cmd, recorder.Recorder.available
        recorder.ffmpeg_cmd = lambda url, path, d=None: [
            sys.executable, "-c", f"open({path!r}, 'wb').write(b'ts'); import time; time.sleep(30)"]
        recorder.Recorder.available = staticmethod(lambda: True)
        try:
            rec = recorder.Recorder(self.conn, lambda: str(folder))
            now = int(time.time())
            rid = db.add_recording(self.conn, self.ch, "News: Live/Special", now, now + 3600)
            rec.tick()
            r = db.get_recording(self.conn, rid)
            self.assertEqual(r["status"], "recording")
            self.assertTrue(r["path"].startswith(str(folder)))
            self.assertNotIn("/Special", Path(r["path"]).name)
            for _ in range(50):
                if os.path.exists(r["path"]):
                    break
                time.sleep(0.05)
            rec.stop(rid)
            self.assertEqual(db.get_recording(self.conn, rid)["status"], "done")
            self.assertTrue(os.path.exists(r["path"]))
            self.assertEqual(rec.active, {})
        finally:
            recorder.ffmpeg_cmd, recorder.Recorder.available = orig_cmd, orig_avail

    def test_ffmpeg_command(self):
        from src import recorder
        cmd = recorder.ffmpeg_cmd("http://h/live/1.ts", "/tmp/x.ts")
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("copy", cmd)
        self.assertEqual(cmd[-1], "/tmp/x.ts")


class ThemeTest(unittest.TestCase):
    def test_themed_css(self):
        from src import theme
        css = (".a { color: #1E90FF; background-color: #0B0E14; font-size: 20px; }\n"
               ".b { background-color: rgba(11, 14, 20, 0.92); }\n"
               ".c { background-image: linear-gradient(rgba(11,14,20,0.96), rgba(16, 20, 28, 0.5)); }")
        self.assertIn("#1E90FF", theme.themed_css(css))
        out = theme.themed_css(css, accent="#2EB872", bg_key="oled", font_scale=1.3, transparency="less")
        self.assertNotIn("#1E90FF", out.split("@define-color")[0])
        self.assertIn("color: #2EB872", out)
        self.assertIn("background-color: #000000", out)
        self.assertIn("font-size: 26px", out)
        self.assertIn("rgba(0, 0, 0, 0.976)", out)
        self.assertIn("rgba(10, 10, 10, 0.85)", out)
        self.assertIn("accent_bg_color #2EB872", out)
        self.assertIn("#1E90FF", theme.themed_css(css, accent="not-a-colour"))

    def test_user_agent_is_runtime_setting(self):
        from src import recorder
        old = parsers.USER_AGENT
        try:
            parsers.USER_AGENT = "MyBox/1.0"
            self.assertIn("MyBox/1.0", recorder.ffmpeg_cmd("http://h/1.ts", "/tmp/x.ts"))
        finally:
            parsers.USER_AGENT = old


class ParentalProfilesBackupTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.path = Path(self.d.name) / "t.db"
        self.conn = db.connect(self.path)
        self.pid = db.add_playlist(self.conn, "P", "m3u", "u")
        with db.transaction(self.conn):
            m = db.sync_categories(self.conn, self.pid, "live", [("n", "News"), ("a", "Adult")])
            db.sync_channels(self.conn, self.pid, "live", [
                {"external_id": "1", "category_id": m["n"], "name": "CNN", "stream_url": "s1"},
                {"external_id": "2", "category_id": m["a"], "name": "Late", "stream_url": "s2"}])
        self.ch = {r["name"]: r for r in self.conn.execute("SELECT * FROM channels")}

    def tearDown(self):
        self.conn.close()
        self.d.cleanup()

    def test_pin_is_hashed_and_checked(self):
        self.assertFalse(db.has_pin(self.conn))
        db.set_pin(self.conn, "1234")
        self.assertTrue(db.has_pin(self.conn))
        self.assertNotIn("1234", db.get_setting(self.conn, "pin_hash"))
        self.assertTrue(db.check_pin(self.conn, "1234"))
        self.assertFalse(db.check_pin(self.conn, "4321"))
        db.set_pin(self.conn, None)
        self.assertFalse(db.has_pin(self.conn))

    def test_locks(self):
        adult = self.ch["Late"]["category_id"]
        db.set_category_locked(self.conn, adult)
        self.assertTrue(db.is_channel_locked(self.conn, self.ch["Late"]))
        self.assertFalse(db.is_channel_locked(self.conn, self.ch["CNN"]))
        self.assertEqual(db.locked_category_ids(self.conn), {adult})
        db.set_playlist_locked(self.conn, self.pid)
        self.assertTrue(db.is_channel_locked(self.conn, self.ch["CNN"]))
        self.assertEqual(len(db.locked_category_ids(self.conn)), 2)

    def test_profiles_keep_their_own_favorites_and_history(self):
        main = db.current_profile_id(self.conn)
        db.set_favorite(self.conn, self.ch["CNN"]["id"])
        db.set_setting(self.conn, "history", "[1]")
        kids = db.create_profile(self.conn, "Kids", restricted=True)
        db.switch_profile(self.conn, kids)
        self.assertEqual(db.current_profile_id(self.conn), kids)
        self.assertEqual(db.list_favorites(self.conn), [])
        self.assertIsNone(db.get_setting(self.conn, "history"))
        self.assertTrue(db.get_profile(self.conn)["restricted"])
        db.set_favorite(self.conn, self.ch["Late"]["id"])
        db.switch_profile(self.conn, main)
        self.assertEqual([f["name"] for f in db.list_favorites(self.conn)], ["CNN"])
        self.assertEqual(db.get_setting(self.conn, "history"), "[1]")
        db.switch_profile(self.conn, kids)
        self.assertEqual([f["name"] for f in db.list_favorites(self.conn)], ["Late"])
        self.assertFalse(db.delete_profile(self.conn, kids))       # active
        self.assertTrue(db.delete_profile(self.conn, main))

    def test_backup_and_restore(self):
        db.set_setting(self.conn, "accent", "#2EB872")
        with db.transaction(self.conn):
            db.insert_programs(self.conn, [("x", "Show", None, 1, 2)])
        backup = db.backup_to(self.conn, Path(self.d.name) / "b" / ("x" + db.BACKUP_SUFFIX))
        self.assertIsNone(db.validate_backup(backup))
        bconn = sqlite3.connect(backup)
        self.assertEqual(bconn.execute("SELECT COUNT(*) FROM epg_programs").fetchone()[0], 0)
        bconn.close()
        junk = Path(self.d.name) / "junk.xlabtv"
        junk.write_bytes(b"not sqlite at all" * 100)
        self.assertIsNotNone(db.validate_backup(junk))

        db.set_setting(self.conn, "accent", "#E5484D")
        db.delete_playlist(self.conn, self.pid)
        db.stage_restore(backup, self.path)
        self.conn.close()
        self.conn = db.connect(self.path)
        self.assertEqual(db.get_setting(self.conn, "accent"), "#2EB872")
        self.assertEqual([p["name"] for p in db.list_playlists(self.conn)], ["P"])
        self.assertTrue(Path(str(self.path) + ".before-restore").exists())
        self.assertFalse(Path(str(self.path) + ".restore").exists())


class FakePortal(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path != "/stalker_portal/server/load.php":
            self.send_error(404)
            return
        if "mac=00%3A1A%3A79%3A12%3A34%3A56" not in (self.headers.get("Cookie") or ""):
            self._send("Authorization failed.", raw=True)
            return
        action = q.get("action")
        if action == "handshake":
            return self._send({"js": {"token": "TOKEN1"}})
        if self.headers.get("Authorization") != "Bearer TOKEN1":
            return self._send("Authorization failed.", raw=True)
        if action == "get_profile":
            return self._send({"js": {"id": "7", "status": 0}})
        if action == "get_genres":
            return self._send({"js": [{"id": "*", "title": "All"}, {"id": "10", "title": "News"},
                                      {"id": "20", "title": "Sports"}]})
        if action == "get_all_channels":
            return self._send({"js": {"data": [
                {"id": "2", "name": "ESPN", "number": "2", "cmd": "ffmpeg http://localhost/ch/2",
                 "tv_genre_id": "20", "xmltv_id": "espn.us", "logo": "http://l/espn.png"},
                {"id": "1", "name": "CNN", "number": "1", "cmd": "ffmpeg http://localhost/ch/1",
                 "tv_genre_id": "10", "logo": "/stalker_portal/misc/logos/1.png"},
                {"id": "3", "name": "Misc", "number": "3", "cmd": "ffmpeg http://localhost/ch/3",
                 "tv_genre_id": "99", "tv_archive": "1", "tv_archive_duration": "168"}]}})
        typ = q.get("type")
        if typ == "vod" and action == "get_categories":
            return self._send({"js": [{"id": "*", "title": "All"}, {"id": "5", "title": "Action"}]})
        if typ == "series" and action == "get_categories":
            return self._send({"js": [{"id": "8", "title": "Drama"}]})
        if action == "get_ordered_list" and q.get("movie_id"):
            return self._send({"js": {"data": [
                {"id": "s1", "name": "Season 1", "series": [1, 2, 3], "cmd": "/media/show-s1.mpg"},
                {"id": "s2", "name": "Season 2", "series": [1], "cmd": "/media/show-s2.mpg"}]}})
        if typ == "vod" and action == "get_ordered_list":
            page = int(q.get("p", 1))
            items = [{"id": "100", "name": "Big Movie", "cmd": "/media/100.mpg", "description": "Boom.",
                      "year": "2024", "rating_imdb": "7.8", "actors": "A, B", "director": "D",
                      "screenshot_uri": "/stalker_portal/screenshots/100.jpg", "time": "121"},
                     {"id": "101", "name": "Old Show", "cmd": "", "is_series": "1"}] if page == 1 else \
                    [{"id": "102", "name": "Second Page Movie", "cmd": "/media/102.mpg"}] if page == 2 else []
            return self._send({"js": {"total_items": 3, "data": items}})
        if typ == "series" and action == "get_ordered_list":
            return self._send({"js": {"total_items": 1, "data": [{"id": "200", "name": "New Show"}]}})
        if typ == "epg" and action == "get_simple_data_table":
            return self._send({"js": {"data": [{"id": "777", "start_timestamp": "1700000000"}]}})
        if typ == "tv_archive" and action == "create_link":
            return self._send({"js": {"cmd": "auto http://cdn.example/archive/" + q["cmd"].split("/")[-1]}})
        if action == "create_link":
            cid = q["cmd"].rsplit("/", 1)[-1]
            if typ == "vod":
                return self._send({"js": {"cmd": f"ffmpeg http://cdn.example/vod/{cid}?ep={q.get('series', '')}"}})
            return self._send({"js": {"cmd": f"ffmpeg http://cdn.example/live/{cid}.ts?token=abc"}})
        self._send({"js": None})

    def _send(self, body, raw=False):
        data = (body if raw else json.dumps(body)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript")
        self.end_headers()
        self.wfile.write(data)


class StalkerTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.d.name) / "t.db")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakePortal)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.portal = f"http://127.0.0.1:{self.srv.server_address[1]}/c/"
        parsers._stalker_clients.clear()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.d.cleanup()

    def test_mac(self):
        self.assertEqual(parsers.normalize_mac("00-1a-79-12-34-56"), "00:1A:79:12:34:56")
        self.assertIsNone(parsers.normalize_mac("001a79123456x"))

    def test_import_and_resolve(self):
        pid = db.add_playlist(self.conn, "Portal", "stalker", self.portal, "00:1A:79:12:34:56")
        client = parsers.StalkerClient(self.portal, "00:1a:79:12:34:56")
        self.assertEqual(parsers.import_stalker(self.conn, pid, client), 3)
        self.assertTrue(client.endpoint.endswith("/stalker_portal/server/load.php"))   # fell back
        cats = [c["name"] for c in db.list_categories(self.conn, pid, "live")]
        self.assertEqual(cats, ["News", "Sports", "Other"])
        chans = db.list_live_channels(self.conn)
        self.assertEqual([c["name"] for c in chans], ["CNN", "ESPN", "Misc"])
        espn = chans[1]
        self.assertTrue(espn["stream_url"].startswith(parsers.STALKER_SCHEME))
        self.assertEqual((espn["epg_channel_id"], espn["logo_url"]), ("espn.us", "http://l/espn.png"))
        self.assertIsNone(chans[0]["logo_url"])
        self.assertEqual(parsers.resolve_url(self.conn, espn["stream_url"]),
                         "http://cdn.example/live/2.ts?token=abc")
        self.assertEqual(parsers.resolve_url(self.conn, "http://plain/x.ts"), "http://plain/x.ts")

    def test_wrong_mac(self):
        with self.assertRaises(parsers.StalkerError):
            parsers.StalkerClient(self.portal, "00:1A:79:00:00:00").handshake()

    def test_v7_database_gets_stalker_type(self):
        p = Path(self.d.name) / "v7.db"
        old = sqlite3.connect(p)
        old.executescript(db.SCHEMA.replace("'xtream', 'm3u', 'stalker'", "'xtream', 'm3u'"))
        old.execute("PRAGMA user_version=7")
        old.execute("INSERT INTO playlists (name, type, url) VALUES ('M', 'm3u', 'u')")
        old.execute("INSERT INTO categories (playlist_id, external_id, name, type) VALUES (1, 'n', 'News', 'live')")
        old.execute("INSERT INTO channels (playlist_id, category_id, external_id, name) VALUES (1, 1, 'x', 'CNN')")
        old.commit()
        old.close()
        conn = db.connect(p)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0], 1)   # not cascaded away
        db.add_playlist(conn, "S", "stalker", "http://p/c/", "00:1A:79:12:34:56")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        conn.execute("DELETE FROM playlists WHERE name='M'")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0], 0)   # FK still works
        conn.close()


class FrameRateTest(unittest.TestCase):
    def test_pick_rate(self):
        from src.display import pick_rate
        rates = [60.0, 59.94, 50.0, 30.0, 25.0, 24.0, 23.976]
        self.assertEqual(pick_rate(23.976, rates), 23.976)
        self.assertEqual(pick_rate(24, rates), 24.0)
        self.assertEqual(pick_rate(25, [60.0, 50.0]), 50.0)          # 2x when 25 Hz is missing
        self.assertEqual(pick_rate(29.97, [60.0, 59.94, 50.0]), 59.94)
        self.assertEqual(pick_rate(50, rates), 50.0)
        self.assertIsNone(pick_rate(25, [60.0, 59.94]))
        self.assertIsNone(pick_rate(0, rates))

    def _fake_run(self, outputs, calls):
        def run(cmd, **kw):
            calls.append(cmd)
            return type("R", (), {"stdout": outputs.get(cmd[1], ""), "returncode": 0})()
        return run

    def test_kscreen_switch_and_restore(self):
        from src import display
        data = {"outputs": [{"name": "HDMI-A-1", "enabled": True, "connected": True, "priority": 1,
                             "currentModeId": "1", "modes": [
                                 {"id": "1", "size": {"width": 3840, "height": 2160}, "refreshRate": 60.0},
                                 {"id": "2", "size": {"width": 3840, "height": 2160}, "refreshRate": 50.0},
                                 {"id": "3", "size": {"width": 1920, "height": 1080}, "refreshRate": 50.0},
                                 {"id": "4", "size": {"width": 3840, "height": 2160}, "refreshRate": 23.976}]}]}
        calls = []
        orig = display.subprocess.run
        display.subprocess.run = self._fake_run({"-j": "junk before " + json.dumps(data)}, calls)
        try:
            k = display._KScreen()
            self.assertEqual(k.switch(25.0), "50 Hz")
            self.assertEqual(calls[-1], ["kscreen-doctor", "output.HDMI-A-1.mode.2"])   # same 4K size
            k.switch(23.976)
            self.assertEqual(calls[-1], ["kscreen-doctor", "output.HDMI-A-1.mode.4"])
            k.restore()
            self.assertEqual(calls[-1], ["kscreen-doctor", "output.HDMI-A-1.mode.1"])   # original
        finally:
            display.subprocess.run = orig

    def test_xrandr_switch(self):
        from src import display
        out = ("Screen 0: minimum 8 x 8, current 1920 x 1080\n"
               "HDMI-1 connected primary 1920x1080+0+0 (normal) 600mm x 340mm\n"
               "   1920x1080     60.00*+  50.00    59.94    24.00    23.98\n"
               "   1280x720      60.00    50.00\n"
               "DP-1 disconnected (normal left inverted right x axis y axis)\n")
        calls = []
        orig = display.subprocess.run
        display.subprocess.run = self._fake_run({"--current": out}, calls)
        try:
            x = display._XRandr()
            self.assertEqual(x.switch(23.976), "24 Hz")
            self.assertEqual(calls[-1], ["xrandr", "--output", "HDMI-1", "--mode", "1920x1080", "--rate", "23.980"])
            x.restore()
            self.assertEqual(calls[-1][-1], "60.00")
        finally:
            display.subprocess.run = orig


class StalkerVodTest(StalkerTest):
    def test_import_and_resolve(self):      # (covered by StalkerTest)
        pass

    def test_wrong_mac(self):
        pass

    def test_v7_database_gets_stalker_type(self):
        pass

    def test_mac(self):
        pass

    def test_movies_series_and_catchup(self):
        pid = db.add_playlist(self.conn, "Portal", "stalker", self.portal, "00:1A:79:12:34:56")
        parsers.import_stalker(self.conn, pid, parsers.StalkerClient(self.portal, "00:1A:79:12:34:56"))
        movies = db.list_media(self.conn, "vod")
        self.assertEqual([m["name"] for m in movies], ["Big Movie", "Second Page Movie"])   # paged
        big = movies[0]
        info = db.channel_info(big)
        self.assertEqual((info["rating"], info["cast"], info["year"]), ("7.8", "A, B", "2024"))
        self.assertTrue(big["logo_url"].startswith("http://127.0.0.1"))          # relative poster fixed
        self.assertEqual(parsers.resolve_url(self.conn, big["stream_url"]), "http://cdn.example/vod/100.mpg?ep=")

        shows = db.list_media(self.conn, "series")
        self.assertEqual(sorted(s["name"] for s in shows), ["New Show", "Old Show"])   # both styles
        show = next(s for s in shows if s["name"] == "Old Show")
        pl = db.get_playlist(self.conn, pid)
        si = parsers.stalker_series_info(pl, show)
        self.assertEqual(sorted(si["episodes"]), ["1", "2"])
        self.assertEqual([e["episode_num"] for e in si["episodes"]["1"]], [1, 2, 3])
        ep2 = si["episodes"]["1"][1]
        self.assertEqual(parsers.resolve_url(self.conn, ep2["stream_url"]), "http://cdn.example/vod/show-s1.mpg?ep=2")

        misc = next(c for c in db.list_live_channels(self.conn) if c["name"] == "Misc")
        self.assertEqual(misc["catchup_days"], 7)                               # 168 h
        ref = parsers.catchup_url_for(pl, misc, 1700000000, 1700003600)
        self.assertEqual(parsers.resolve_url(self.conn, ref), "http://cdn.example/archive/777.mpg")


class StreamHeadersTest(unittest.TestCase):
    def test_playlist_header_formats(self):
        text = (
            '#EXTM3U\n'
            '#EXTINF:-1 tvg-id="a",VLC style\n'
            '#EXTVLCOPT:http-user-agent=Mozilla/5.0 (X11)\n'
            '#EXTVLCOPT:http-referrer=https://site.example/\n'
            'https://cdn.example/a.m3u8\n'
            '#EXTINF:-1,Kodi pipe\n'
            'https://cdn.example/b.m3u8|User-Agent=Foo%20Bar&Referer=https%3A%2F%2Fr.example%2F\n'
            '#EXTHTTP:{"User-Agent":"Json/1.0","Origin":"https://o.example"}\n'
            '#EXTINF:-1,EXTHTTP before EXTINF\n'
            'https://cdn.example/c.ts\n'
            '#EXTINF:-1,KODIPROP\n'
            '#KODIPROP:inputstream.adaptive.stream_headers=User-Agent=Kodi&Cookie=k%3Dv\n'
            'https://cdn.example/d.mpd\n'
            '#EXTINF:-1,Plain\n'
            'https://cdn.example/e.ts\n')
        got = {e.name: parsers.split_stream_headers(e.url) for e in parsers.parse_m3u(text).entries}
        self.assertEqual(got["VLC style"], ("https://cdn.example/a.m3u8",
                                            {"User-Agent": "Mozilla/5.0 (X11)", "Referer": "https://site.example/"}))
        self.assertEqual(got["Kodi pipe"], ("https://cdn.example/b.m3u8",
                                            {"User-Agent": "Foo Bar", "Referer": "https://r.example/"}))
        self.assertEqual(got["EXTHTTP before EXTINF"][1], {"User-Agent": "Json/1.0", "Origin": "https://o.example"})
        self.assertEqual(got["KODIPROP"][1], {"User-Agent": "Kodi", "Cookie": "k=v"})
        self.assertEqual(got["Plain"], ("https://cdn.example/e.ts", {}))   # headers don't leak to the next entry

    def test_ffmpeg_gets_headers(self):
        from src import recorder
        url = parsers.join_stream_headers("http://h/x.ts", {"User-Agent": "UA/1", "Referer": "http://r/"})
        cmd = recorder.ffmpeg_cmd(url, "/tmp/x.ts")
        self.assertEqual(cmd[cmd.index("-user_agent") + 1], "UA/1")
        self.assertEqual(cmd[cmd.index("-headers") + 1], "Referer: http://r/\r\n")
        self.assertEqual(cmd[cmd.index("-i") + 1], "http://h/x.ts")
