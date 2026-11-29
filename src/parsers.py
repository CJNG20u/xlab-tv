"""Playlist and guide parsers for xStreamLab: Xtream Codes API, M3U, and streaming XMLTV."""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import IO, Any

from . import db

DEFAULT_USER_AGENT = "Lavf/60.16.100"
USER_AGENT = DEFAULT_USER_AGENT   # Settings > General > User agent replaces this
HTTP_TIMEOUT = 30

# Many IPTV panels (XUI / Xtream UI and friends) block ffmpeg's "Lavf" agent for
# playlist and API downloads to stop restreamers, answering with non-standard codes
# such as 884. When that happens we retry with agents of popular players and keep
# whichever one the host accepted for later requests.
FALLBACK_USER_AGENTS = (
    "TiviMate/5.1.6 (Android 12)",
    "IPTVSmartersPlayer",
    "VLC/3.0.20 LibVLC/3.0.20",
    "okhttp/4.12.0",
)
_RETRY_STATUSES = {400, 403, 405, 406, 429, 451, 500, 502, 503, 512, 513, 520, 521, 884}
_host_agent: dict[str, str] = {}


class PlaylistHTTPError(RuntimeError):
    """A playlist/API download failed with an HTTP status; message is user-facing."""

    def __init__(self, status: int, url: str):
        self.status = status
        host = urllib.parse.urlsplit(url).netloc
        if status == 884 or status >= 600:
            hint = (f"{host} refused the download (HTTP {status}). This is the provider "
                    "blocking this client or M3U downloads — add it as Xtream Codes instead.")
        elif status in (401, 403):
            hint = f"{host} denied access (HTTP {status}) — check the username/password."
        elif status == 404:
            hint = f"Playlist not found on {host} (HTTP 404) — check the URL."
        else:
            hint = f"{host} returned HTTP {status}."
        super().__init__(hint)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def _open_with(url: str, agent: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": agent, "Accept": "*/*"})
    return urllib.request.urlopen(req, timeout=timeout)


def http_open(url: str, timeout: float = HTTP_TIMEOUT):
    """Open ``url`` with the player User-Agent, falling back to other player agents
    if the server rejects it. Returns a streaming response."""
    host = urllib.parse.urlsplit(url).netloc
    first = _host_agent.get(host, USER_AGENT)
    agents = [first] + [a for a in (USER_AGENT, *FALLBACK_USER_AGENTS) if a != first]
    last_error: urllib.error.HTTPError | None = None
    for agent in agents:
        try:
            resp = _open_with(url, agent, timeout)
        except urllib.error.HTTPError as e:
            last_error = e
            if e.code not in _RETRY_STATUSES and e.code < 600:
                break
            continue
        _host_agent[host] = agent
        return resp
    assert last_error is not None
    raise PlaylistHTTPError(last_error.code, url) from last_error


def xtream_login_from_url(url: str) -> tuple[str, str, str] | None:
    """``http://h:8080/get.php?username=u&password=p&type=m3u_plus`` -> (server, user, pass).

    Lets an M3U link from an Xtream panel be imported through ``player_api.php``
    (as popular IPTV players do), which panels rarely block.
    """
    parts = urllib.parse.urlsplit(url.strip())
    if not parts.scheme.startswith("http") or not parts.path.lower().endswith("get.php"):
        return None
    q = dict(urllib.parse.parse_qsl(parts.query))
    if not q.get("username") or not q.get("password"):
        return None
    return f"{parts.scheme}://{parts.netloc}", q["username"], q["password"]


def http_get_text(url: str, timeout: float = HTTP_TIMEOUT) -> str:
    with http_open(url, timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode(charset, errors="replace")


def http_get_json(url: str, timeout: float = HTTP_TIMEOUT) -> Any:
    text = http_get_text(url, timeout).strip()
    return json.loads(text) if text else None


# --------------------------------------------------------------------------- #
# Xtream Codes
# --------------------------------------------------------------------------- #

class XtreamError(RuntimeError):
    pass


class XtreamClient:
    """Minimal ``player_api.php`` client.

    ``output`` is the live container: ``"ts"`` (MPEG-TS) or ``"m3u8"`` (HLS).
    """

    def __init__(self, server: str, username: str, password: str, output: str = "ts",
                 timeout: float = HTTP_TIMEOUT):
        server = server.strip().rstrip("/")
        if not re.match(r"^https?://", server, re.I):
            server = "http://" + server
        # Accept a pasted full URL such as http://host:8080/player_api.php?...
        parts = urllib.parse.urlsplit(server)
        self.base = f"{parts.scheme}://{parts.netloc}"
        self.username = username
        self.password = password
        if output not in ("ts", "m3u8"):
            raise ValueError("output must be 'ts' or 'm3u8'")
        self.output = output
        self.timeout = timeout

    # -- API ---------------------------------------------------------------- #

    def api_url(self, action: str | None = None, **params) -> str:
        q = {"username": self.username, "password": self.password}
        if action:
            q["action"] = action
        q.update({k: v for k, v in params.items() if v is not None})
        return f"{self.base}/player_api.php?{urllib.parse.urlencode(q)}"

    def _call(self, action: str | None = None, **params) -> Any:
        data = http_get_json(self.api_url(action, **params), self.timeout)
        if isinstance(data, dict) and data.get("user_info", {}).get("auth") == 0:
            raise XtreamError("Xtream authentication failed")
        return data

    def _list(self, action: str, **params) -> list[dict]:
        data = self._call(action, **params)
        # Some panels return {} or null instead of [] for empty lists.
        if isinstance(data, dict):
            return list(data.values()) if data else []
        return data or []

    def authenticate(self) -> dict:
        data = self._call()
        if not isinstance(data, dict) or "user_info" not in data:
            raise XtreamError("Unexpected player_api.php response")
        return data

    def get_live_categories(self) -> list[dict]:
        return self._list("get_live_categories")

    def get_live_streams(self, category_id: str | None = None) -> list[dict]:
        return self._list("get_live_streams", category_id=category_id)

    def get_vod_categories(self) -> list[dict]:
        return self._list("get_vod_categories")

    def get_vod_streams(self, category_id: str | None = None) -> list[dict]:
        return self._list("get_vod_streams", category_id=category_id)

    def get_series_categories(self) -> list[dict]:
        return self._list("get_series_categories")

    def get_series(self, category_id: str | None = None) -> list[dict]:
        return self._list("get_series", category_id=category_id)

    def get_series_info(self, series_id: str | int) -> dict:
        return self._call("get_series_info", series_id=series_id) or {}

    def get_vod_info(self, vod_id: str | int) -> dict:
        return self._call("get_vod_info", vod_id=vod_id) or {}

    # -- URLs --------------------------------------------------------------- #

    def _creds(self) -> str:
        q = urllib.parse.quote
        return f"{q(self.username, safe='')}/{q(self.password, safe='')}"

    def live_url(self, stream_id: str | int, output: str | None = None) -> str:
        return f"{self.base}/live/{self._creds()}/{stream_id}.{output or self.output}"

    def vod_url(self, stream_id: str | int, container_extension: str = "mp4") -> str:
        return f"{self.base}/movie/{self._creds()}/{stream_id}.{container_extension or 'mp4'}"

    def episode_url(self, episode_id: str | int, container_extension: str = "mp4") -> str:
        return f"{self.base}/series/{self._creds()}/{episode_id}.{container_extension or 'mp4'}"

    def catchup_url(self, stream_id: str | int, start_ts: int, duration_min: int) -> str:
        """Timeshift URL. Start time is in the panel's local time; most panels use UTC."""
        start = datetime.fromtimestamp(start_ts, tz=timezone.utc).strftime("%Y-%m-%d:%H-%M")
        return f"{self.base}/timeshift/{self._creds()}/{int(duration_min)}/{start}/{stream_id}.ts"

    def epg_url(self) -> str:
        q = urllib.parse.urlencode({"username": self.username, "password": self.password})
        return f"{self.base}/xmltv.php?{q}"


# --------------------------------------------------------------------------- #
# Stalker / Ministra portals (MAG set-top-box API)
# --------------------------------------------------------------------------- #

STALKER_UA = ("Mozilla/5.0 (QtEmbedded; U; Linux; C) AppleWebKit/533.3 (KHTML, like Gecko) "
              "MAG200 stbapp ver: 2 rev: 250 Safari/533.3")
STALKER_SCHEME = "stalker://"
_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


class StalkerError(RuntimeError):
    pass


def normalize_mac(mac: str) -> str | None:
    mac = (mac or "").strip()
    if not _MAC_RE.match(mac):
        return None
    return mac.replace("-", ":").upper()


class StalkerClient:
    """Talks to ``…/portal.php`` or ``…/stalker_portal/server/load.php`` as a MAG box.

    The token from ``handshake`` is kept and renewed when the portal rejects it.
    """

    def __init__(self, portal: str, mac: str, timeout: float = HTTP_TIMEOUT):
        portal = portal.strip()
        if not re.match(r"^https?://", portal, re.I):
            portal = "http://" + portal
        parts = urllib.parse.urlsplit(portal)
        self.root = f"{parts.scheme}://{parts.netloc}"
        path = parts.path.rstrip("/")
        if path.endswith(".php"):
            self.endpoints = [self.root + path]
        elif "stalker_portal" in path:
            self.endpoints = [self.root + "/stalker_portal/server/load.php"]
        else:
            # "http://host/c/" style: try the short API first, then the classic one.
            base = self.root + (path[:-2] if path.endswith("/c") else path)
            self.endpoints = [base + "/portal.php", self.root + "/stalker_portal/server/load.php"]
        self.mac = normalize_mac(mac) or mac.strip().upper()
        self.timeout = timeout
        self.token: str | None = None
        self.endpoint: str | None = None

    def _headers(self) -> dict:
        h = {"User-Agent": STALKER_UA, "X-User-Agent": "Model: MAG250; Link: WiFi",
             "Accept": "*/*", "Referer": self.root + "/c/",
             "Cookie": f"mac={urllib.parse.quote(self.mac)}; stb_lang=en; timezone=UTC"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _get(self, endpoint: str, params: dict) -> Any:
        q = dict(params, JsHttpRequest="1-xml")
        req = urllib.request.Request(f"{endpoint}?{urllib.parse.urlencode(q)}", headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise PlaylistHTTPError(e.code, endpoint) from e
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            if "Authorization failed" in text:
                raise StalkerError("Portal refused this MAC address") from e
            raise StalkerError("Portal sent an unexpected reply") from e
        return data.get("js") if isinstance(data, dict) else data

    def handshake(self) -> None:
        last: Exception | None = None
        for ep in ([self.endpoint] if self.endpoint else self.endpoints):
            try:
                self.token = None
                js = self._get(ep, {"type": "stb", "action": "handshake", "token": ""})
            except (PlaylistHTTPError, StalkerError, OSError) as e:
                last = e
                continue
            if isinstance(js, dict) and js.get("token"):
                self.endpoint, self.token = ep, js["token"]
                # Some portals only hand out channels once the box profile was requested.
                prof = self._get(ep, {"type": "stb", "action": "get_profile", "hd": "1", "sn": "",
                                      "stb_type": "MAG250", "num_banks": "2", "ver": ""})
                if isinstance(prof, dict) and str(prof.get("status", "0")) not in ("0", "", "None") \
                        and not prof.get("id"):
                    raise StalkerError(prof.get("msg") or "Portal refused this MAC address")
                return
        raise StalkerError(f"No Stalker portal answered at {self.root}" + (f" ({last})" if last else ""))

    def call(self, type_: str, action: str, **params) -> Any:
        if not self.token:
            self.handshake()
        try:
            return self._get(self.endpoint, {"type": type_, "action": action, **params})
        except (PlaylistHTTPError, StalkerError):
            self.handshake()            # token expired: one retry with a fresh one
            return self._get(self.endpoint, {"type": type_, "action": action, **params})

    def get_genres(self) -> list[dict]:
        js = self.call("itv", "get_genres")
        return js if isinstance(js, list) else []

    def get_channels(self) -> list[dict]:
        js = self.call("itv", "get_all_channels")
        if isinstance(js, dict):
            js = js.get("data")
        return js if isinstance(js, list) else []

    # -- movies & series -------------------------------------------------- #

    MAX_PAGES = 40          # per category; big portals have thousands of titles

    def get_vod_categories(self, kind: str = "vod") -> list[dict]:
        try:
            js = self.call(kind, "get_categories")
        except (StalkerError, PlaylistHTTPError, OSError):
            return []            # many portals have no separate "series" section
        return [c for c in js if isinstance(c, dict) and str(c.get("id")) not in ("*", "")] \
            if isinstance(js, list) else []

    def iter_vod(self, category_id, kind: str = "vod"):
        """Every item of a movie / series category, page by page."""
        page, seen = 1, 0
        while page <= self.MAX_PAGES:
            js = self.call(kind, "get_ordered_list", category=category_id, genre=category_id,
                           p=page, sortby="added", fav="0", hd="0", not_ended="0", abc="*")
            if not isinstance(js, dict):
                return
            data = js.get("data") or []
            if not data:
                return
            yield from (d for d in data if isinstance(d, dict))
            seen += len(data)
            total = _int(js.get("total_items"))
            if total and seen >= total:
                return
            page += 1

    def get_seasons(self, movie_id, kind: str = "vod") -> list[dict]:
        """Seasons of a series: items with ``series`` = list of episode numbers and a ``cmd``."""
        js = self.call(kind, "get_ordered_list", movie_id=movie_id, season_id="0", episode_id="0",
                       p=1, sortby="added")
        data = js.get("data") if isinstance(js, dict) else js
        return [d for d in (data or []) if isinstance(d, dict)]

    def archive_link(self, channel_id, start_ts: int) -> str:
        """Catch-up: find the portal's programme starting at ``start_ts`` and get its archive link."""
        day = time.strftime("%Y-%m-%d", time.localtime(start_ts))
        for page in range(1, 6):
            js = self.call("epg", "get_simple_data_table", ch_id=channel_id, date=day, p=page)
            data = js.get("data") if isinstance(js, dict) else None
            if not data:
                break
            for prog in data:
                st = _int(prog.get("start_timestamp"))
                if st and abs(st - start_ts) <= 300:
                    js2 = self.call("tv_archive", "create_link", cmd=f'auto /media/{prog.get("id")}.mpg',
                                    series="", forced_storage="", disable_ad="0", download="0")
                    return self._clean_link(js2, "")
        raise StalkerError("This programme isn't in the portal's archive")

    @staticmethod
    def _clean_link(js, fallback: str) -> str:
        link = ((js.get("cmd") if isinstance(js, dict) else None) or fallback).strip()
        if link.lower().startswith(("ffmpeg ", "auto ")):
            link = link.split(" ", 1)[1].strip()
        if not re.match(r"^[a-z]+://", link, re.I):
            raise StalkerError("Portal didn't return a playable link")
        return link

    def create_link(self, cmd: str, kind: str = "itv", series: str = "") -> str:
        js = self.call(kind, "create_link", cmd=cmd, series=series, forced_storage="undefined",
                       disable_ad="0", download="0")
        return self._clean_link(js, cmd)


def stalker_ref(playlist_id: int, cmd: str, kind: str = "itv", **extra) -> str:
    """What a Stalker item stores as its stream URL; :func:`resolve_url` turns it into a
    real (short-lived) link when played. ``kind``: itv / vod / series; ``extra``: e.g.
    ``series=3`` (episode) or ``archive=<channel id>&start=<ts>`` (catch-up)."""
    ref = f"{STALKER_SCHEME}{playlist_id}/{urllib.parse.quote(cmd, safe='')}"
    params = {k: v for k, v in {"type": kind if kind != "itv" else None, **extra}.items() if v not in (None, "")}
    return ref + ("?" + urllib.parse.urlencode(params) if params else "")


_stalker_clients: dict[int, StalkerClient] = {}


def resolve_url(conn, url: str) -> str:
    """Playable URL for a stored stream URL (Stalker references are resolved; others pass)."""
    if not url or not url.startswith(STALKER_SCHEME):
        return url
    pid_s, _, rest = url[len(STALKER_SCHEME):].partition("/")
    cmd_q, _, query = rest.partition("?")
    q = dict(urllib.parse.parse_qsl(query))
    pid = int(pid_s)
    pl = db.get_playlist(conn, pid)
    if pl is None:
        raise StalkerError("Playlist no longer exists")
    client = _stalker_clients.get(pid)
    if client is None or client.mac != (normalize_mac(pl["username"] or "") or pl["username"]):
        client = _stalker_clients[pid] = StalkerClient(pl["url"], pl["username"] or "")
    if "archive" in q:
        return client.archive_link(q["archive"], int(q["start"]))
    return client.create_link(urllib.parse.unquote(cmd_q), kind=q.get("type", "itv"),
                              series=q.get("series", ""))


def stalker_client(playlist) -> StalkerClient:
    client = _stalker_clients.get(playlist["id"])
    if client is None:
        client = _stalker_clients[playlist["id"]] = StalkerClient(playlist["url"], playlist["username"] or "")
    return client


def stalker_series_info(playlist, row) -> dict:
    """Seasons / episodes of a Stalker series in the same shape as Xtream's get_series_info."""
    info = db.channel_info(row)
    kind = info.get("_kind", "vod")
    movie_id = info.get("_id") or row["external_id"]
    episodes: dict[str, list[dict]] = {}
    for i, season in enumerate(stalker_client(playlist).get_seasons(movie_id, kind), 1):
        snum = str(_int(re.sub(r"\D", "", str(season.get("season_number") or season.get("name") or "")), i) or i)
        nums = season.get("series") or []
        cmd = season.get("cmd") or ""
        if not nums and cmd:             # a season item that is itself one episode
            nums = [1]
        episodes[snum] = [{
            "id": f'{season.get("id")}:{n}', "episode_num": n, "season": snum,
            "title": f"Episode {n}", "stream_url": stalker_ref(playlist["id"], cmd, kind, series=n),
        } for n in nums]
    return {"info": info, "episodes": episodes}


def import_stalker(conn, playlist_id: int, client: StalkerClient) -> int:
    """Import a portal's live channels (genres become categories)."""
    genres = client.get_genres()
    chans = client.get_channels()
    names = {str(g.get("id")): g.get("title") or g.get("alias") or "Unnamed" for g in genres
             if str(g.get("id")) not in ("*", "")}
    used = [str(c.get("tv_genre_id") or "") for c in chans]
    order = [gid for gid in names if gid in used]
    if "" in used or any(u not in names for u in used):
        order.append("other")
        names["other"] = "Other"
    vod = _stalker_media(client, playlist_id, "vod")
    series = _stalker_media(client, playlist_id, "series")
    # Portals without a separate series section mark series inside the movies list.
    series_cats = {c: n for c, n in series[0]}
    for item in [i for i in vod[1] if i.pop("_series", False)]:
        vod[1].remove(item)
        series_cats.setdefault(item["category_id"], dict(vod[0]).get(item["category_id"], "Series"))
        series[1].append(item)
    with db.transaction(conn):
        cat_map = db.sync_categories(conn, playlist_id, "live", [(gid, names[gid]) for gid in order])
        n = db.sync_channels(conn, playlist_id, "live", [
            {
                "external_id": str(c.get("id")),
                "category_id": cat_map[str(c.get("tv_genre_id") or "") if str(c.get("tv_genre_id") or "")
                                       in cat_map else "other"],
                "name": c.get("name") or f'Channel {c.get("number", "")}',
                "stream_url": stalker_ref(playlist_id, c.get("cmd") or ""),
                "logo_url": (c.get("logo") or None) if str(c.get("logo") or "").startswith("http") else None,
                "epg_channel_id": c.get("xmltv_id") or None,
                "catchup_days": _archive_days(c),
                "info": {"_id": c.get("id")},
            }
            for c in sorted(chans, key=lambda c: _int(c.get("number")) or 10 ** 6)
            if c.get("cmd")
        ])
        for st, (cats, items) in (("vod", vod), ("series", (list(series_cats.items()), series[1]))):
            cmap = db.sync_categories(conn, playlist_id, st, [(str(k), v) for k, v in cats])
            db.sync_channels(conn, playlist_id, st, [dict(i, category_id=cmap.get(str(i["category_id"])))
                                                     for i in items])
        db.touch_playlist(conn, playlist_id)
    return n


def _archive_days(c: dict) -> int:
    if str(c.get("tv_archive") or c.get("archive") or "0") not in ("1", "true", "True"):
        return 0
    dur = _int(c.get("tv_archive_duration"))
    return max(1, round(dur / 24)) if dur > 30 else (dur or 3)   # portals give hours (or days)


def _stalker_media(client: "StalkerClient", playlist_id: int, kind: str):
    """``([(category id, name)], [channel dict…])`` for a portal's movies or series."""
    cats = client.get_vod_categories(kind)
    out: list[dict] = []
    seen: set[str] = set()
    for cat in cats:
        try:
            items = list(client.iter_vod(cat.get("id"), kind))
        except (StalkerError, PlaylistHTTPError, OSError):
            continue
        for it in items:
            ext = str(it.get("id"))
            if not ext or ext in seen:
                continue
            seen.add(ext)
            is_series = kind == "series" or str(it.get("is_series") or "0") == "1"
            poster = it.get("screenshot_uri") or it.get("cover_big") or it.get("pic") or ""
            if poster.startswith("/"):
                poster = client.root + poster
            out.append({
                "external_id": ext,
                "category_id": str(cat.get("id")),
                "name": it.get("name") or it.get("o_name") or f"Title {ext}",
                "stream_url": None if is_series else stalker_ref(playlist_id, it.get("cmd") or "", kind),
                "logo_url": poster if poster.startswith("http") else None,
                "epg_channel_id": None,
                "catchup_days": 0,
                "info": {"_id": it.get("id"), "_kind": kind, "plot": it.get("description"),
                         "year": it.get("year"), "genre": it.get("genres_str"),
                         "director": it.get("director"), "cast": it.get("actors"),
                         "rating": it.get("rating_imdb") or it.get("rating_kinopoisk"),
                         "duration": f'{it.get("time")} min' if _int(it.get("time")) else None,
                         "cover_big": poster or None, "backdrop_path": it.get("backdrop") or None,
                         "youtube_trailer": it.get("trailer_url") or None},
                "_series": is_series and kind == "vod",
            })
    return [(str(c.get("id")), c.get("title") or "Unnamed") for c in cats], out


def client_for(playlist) -> XtreamClient | None:
    """An :class:`XtreamClient` for an Xtream playlist row (``None`` for M3U)."""
    if playlist is None or playlist["type"] != "xtream":
        return None
    return XtreamClient(playlist["url"], playlist["username"] or "", playlist["password"] or "")


# Xtream-style live URLs as they appear in get.php M3U exports:
#   http://host:port/live/user/pass/123.ts   or   http://host:port/user/pass/123
_XTREAM_LIVE_RE = re.compile(r"^(https?://[^/]+)/(?:live/)?([^/]+)/([^/]+)/(\d+)(?:\.\w+)?$", re.I)


def catchup_url_for(playlist, channel, start_ts: int, end_ts: int) -> str | None:
    """Timeshift URL for a past programme, or ``None`` if the channel can't do catch-up.

    Xtream playlists use their stored credentials; M3U playlists work when the
    stream URL is an Xtream-style ``/live/user/pass/id`` link.
    """
    if channel is None or not channel["catchup_days"]:
        return None
    if playlist is not None and playlist["type"] == "stalker":
        return stalker_ref(playlist["id"], "", "itv", archive=channel["external_id"], start=int(start_ts))
    duration_min = max(1, -(-(end_ts - start_ts) // 60))   # ceil
    client = client_for(playlist)
    if client is not None:
        return client.catchup_url(channel["external_id"], start_ts, duration_min)
    m = _XTREAM_LIVE_RE.match(channel["stream_url"] or "")
    if not m:
        return None
    base, user, pw, sid = m.groups()
    c = XtreamClient(base, urllib.parse.unquote(user), urllib.parse.unquote(pw))
    return c.catchup_url(sid, start_ts, duration_min)


def _int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def import_xtream(conn, playlist_id: int, client: XtreamClient,
                  include_vod: bool = True, include_series: bool = True) -> dict[str, int]:
    """Fetch everything from an Xtream panel and sync it into the DB in one transaction."""
    # Network first, so the write transaction stays short.
    live_cats, live = client.get_live_categories(), client.get_live_streams()
    vod_cats, vod = (client.get_vod_categories(), client.get_vod_streams()) if include_vod else ([], [])
    ser_cats, series = (client.get_series_categories(), client.get_series()) if include_series else ([], [])

    def cats(rows):
        return [(str(c.get("category_id")), c.get("category_name") or "Unnamed") for c in rows]

    counts = {}
    with db.transaction(conn):
        cat_map = db.sync_categories(conn, playlist_id, "live", cats(live_cats))
        counts["live"] = db.sync_channels(conn, playlist_id, "live", [
            {
                "external_id": str(s.get("stream_id")),
                "category_id": cat_map.get(str(s.get("category_id"))),
                "name": s.get("name") or "",
                "stream_url": client.live_url(s.get("stream_id")),
                "logo_url": s.get("stream_icon") or None,
                "epg_channel_id": s.get("epg_channel_id") or None,
                "catchup_days": _int(s.get("tv_archive_duration")) if _int(s.get("tv_archive")) else 0,
            }
            for s in live if s.get("stream_id") is not None
        ])
        if include_vod:
            cat_map = db.sync_categories(conn, playlist_id, "vod", cats(vod_cats))
            counts["vod"] = db.sync_channels(conn, playlist_id, "vod", [
                {
                    "external_id": str(s.get("stream_id")),
                    "category_id": cat_map.get(str(s.get("category_id"))),
                    "name": s.get("name") or "",
                    "stream_url": client.vod_url(s.get("stream_id"), s.get("container_extension")),
                    "logo_url": s.get("stream_icon") or None,
                }
                for s in vod if s.get("stream_id") is not None
            ])
        if include_series:
            cat_map = db.sync_categories(conn, playlist_id, "series", cats(ser_cats))
            counts["series"] = db.sync_channels(conn, playlist_id, "series", [
                {
                    "external_id": str(s.get("series_id")),
                    "category_id": cat_map.get(str(s.get("category_id"))),
                    "name": s.get("name") or "",
                    "stream_url": None,  # episodes resolved on demand via get_series_info
                    "logo_url": s.get("cover") or None,
                }
                for s in series if s.get("series_id") is not None
            ])
        db.touch_playlist(conn, playlist_id, client.epg_url())
    return counts


# --------------------------------------------------------------------------- #
# M3U
# --------------------------------------------------------------------------- #

@dataclass
class M3UEntry:
    name: str
    url: str
    tvg_id: str | None = None
    tvg_name: str | None = None
    tvg_logo: str | None = None
    group_title: str | None = None
    catchup_days: int = 0
    attrs: dict[str, str] = field(default_factory=dict)


@dataclass
class M3UPlaylist:
    entries: list[M3UEntry]
    epg_url: str | None = None
    header_attrs: dict[str, str] = field(default_factory=dict)


_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s,"]+))')


def _parse_attrs(s: str) -> dict[str, str]:
    return {m.group(1).lower(): next(g for g in m.groups()[1:] if g is not None)
            for m in _ATTR_RE.finditer(s)}


def _split_extinf(line: str) -> tuple[str, str]:
    """Split ``#EXTINF:-1 a="x,y" b="z",Title`` into (attr part, title) at the first unquoted comma."""
    body = line[len("#EXTINF:"):]
    quote = None
    for i, ch in enumerate(body):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == ",":
            return body[:i], body[i + 1:].strip()
    return body, ""


# -- per-stream HTTP headers ------------------------------------------------ #
# Playlists say which User-Agent / Referer a stream needs in several ways:
#   #EXTVLCOPT:http-user-agent=…   #EXTVLCOPT:http-referrer=…
#   #EXTHTTP:{"User-Agent": "…", "Referer": "…"}
#   #KODIPROP:inputstream.adaptive.stream_headers=User-Agent=…&Referer=…
#   http://host/stream.m3u8|User-Agent=…&Referer=…      (Kodi style)
# They are kept on the stream URL in the Kodi form and split off again when played.

_VLCOPT_HEADERS = {"http-user-agent": "User-Agent", "http-referrer": "Referer", "http-referer": "Referer",
                   "http-origin": "Origin", "http-cookie": "Cookie"}


def split_stream_headers(url: str) -> tuple[str, dict[str, str]]:
    """``"http://x/a.ts|User-Agent=Foo&Referer=http%3A//y"`` → (``"http://x/a.ts"``, headers)."""
    if not url or "|" not in url:
        return url, {}
    base, _, extra = url.partition("|")
    headers: dict[str, str] = {}
    for part in extra.split("&"):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            headers[key.strip()] = urllib.parse.unquote(value.strip())
    return base, headers


def join_stream_headers(url: str, headers: dict[str, str]) -> str:
    if not headers:
        return url
    base, existing = split_stream_headers(url)
    merged = {**headers, **existing}          # headers written on the URL itself win
    return base + "|" + "&".join(f"{k}={urllib.parse.quote(v, safe='')}" for k, v in merged.items())


def _header_line(line: str) -> dict[str, str]:
    """Headers from one #EXTVLCOPT / #EXTHTTP / #KODIPROP line (``{}`` if none)."""
    upper = line.upper()
    if upper.startswith("#EXTVLCOPT:"):
        key, _, value = line[11:].partition("=")
        name = _VLCOPT_HEADERS.get(key.strip().lower())
        return {name: value.strip().strip('"')} if name and value.strip() else {}
    if upper.startswith("#EXTHTTP:"):
        try:
            data = json.loads(line[9:].strip())
        except json.JSONDecodeError:
            return {}
        return {str(k): str(v) for k, v in data.items() if v} if isinstance(data, dict) else {}
    if upper.startswith("#KODIPROP:"):
        key, _, value = line[10:].partition("=")
        if key.strip().lower() in ("inputstream.adaptive.stream_headers", "inputstream.adaptive.common_headers",
                                   "inputstream.adaptive.manifest_headers"):
            return split_stream_headers("x|" + value.strip())[1]
    return {}


def parse_m3u(text: str) -> M3UPlaylist:
    """Parse ``#EXTM3U`` playlist text."""
    if text.startswith("﻿"):
        text = text[1:]
    entries: list[M3UEntry] = []
    header: dict[str, str] = {}
    pending: M3UEntry | None = None
    pending_group: str | None = None  # from #EXTGRP
    pending_headers: dict[str, str] = {}  # from #EXTVLCOPT / #EXTHTTP / #KODIPROP, for the next URL

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("#EXTM3U"):
            header.update(_parse_attrs(line[7:]))
        elif upper.startswith("#EXTINF:"):
            attr_part, title = _split_extinf(line)
            attrs = _parse_attrs(attr_part)
            catchup = attrs.get("catchup-days") or attrs.get("catchup_days") or attrs.get("tvg-rec")
            pending = M3UEntry(
                name=title or attrs.get("tvg-name") or "",
                url="",
                tvg_id=attrs.get("tvg-id") or None,
                tvg_name=attrs.get("tvg-name") or None,
                tvg_logo=attrs.get("tvg-logo") or None,
                group_title=attrs.get("group-title") or None,
                catchup_days=_int(catchup),
                attrs=attrs,
            )
            pending_group = None
        elif upper.startswith("#EXTGRP:"):
            pending_group = line[8:].strip() or None
        elif line.startswith("#"):
            pending_headers.update(_header_line(line))   # other comments are ignored
        else:
            entry = pending or M3UEntry(name=line, url="")
            entry.url = join_stream_headers(line, pending_headers)
            pending_headers = {}
            if not entry.group_title and pending_group:
                entry.group_title = pending_group
            if not entry.name:
                entry.name = entry.tvg_name or line
            entries.append(entry)
            pending, pending_group = None, None

    epg = header.get("url-tvg") or header.get("x-tvg-url") or header.get("tvg-url")
    if epg:
        epg = " ".join(db.split_urls(epg)) or None  # some lists give several comma-separated guides
    return M3UPlaylist(entries=entries, epg_url=epg, header_attrs=header)


def load_m3u(source: str) -> M3UPlaylist:
    """Parse an M3U from a URL or a local path."""
    if re.match(r"^https?://", source, re.I):
        return parse_m3u(http_get_text(source))
    with open(source, "rb") as f:
        raw = f.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return parse_m3u(raw.decode("utf-8", errors="replace"))


def import_m3u(conn, playlist_id: int, playlist: M3UPlaylist) -> int:
    """Sync parsed M3U entries into the DB (as live channels) in one transaction."""
    groups: dict[str, None] = {}
    for e in playlist.entries:
        groups.setdefault(e.group_title or "Uncategorized", None)
    with db.transaction(conn):
        cat_map = db.sync_categories(conn, playlist_id, "live", [(g, g) for g in groups])
        n = db.sync_channels(conn, playlist_id, "live", [
            {
                # The stream URL is the only stable identity M3U offers; tvg-id is
                # often blank or shared between SD/HD variants.
                "external_id": e.url,
                "category_id": cat_map[e.group_title or "Uncategorized"],
                "name": e.name,
                "stream_url": e.url,
                "logo_url": e.tvg_logo,
                "epg_channel_id": e.tvg_id,
                "catchup_days": e.catchup_days,
            }
            for e in playlist.entries
        ])
        db.touch_playlist(conn, playlist_id, playlist.epg_url)
    return n


# --------------------------------------------------------------------------- #
# XMLTV (streaming)
# --------------------------------------------------------------------------- #

_TZ_RE = re.compile(r"([+-])(\d{2}):?(\d{2})$")


def parse_xmltv_time(value: str | None) -> int | None:
    """``20231001120000 +0100`` -> unix timestamp. Missing offset means UTC."""
    if not value:
        return None
    value = value.strip()
    digits = re.match(r"\d+", value)
    if not digits or len(digits.group()) < 8:
        return None
    d = digits.group().ljust(14, "0")[:14]
    try:
        dt = datetime(int(d[0:4]), int(d[4:6]), int(d[6:8]),
                      int(d[8:10]), int(d[10:12]), int(d[12:14]), tzinfo=timezone.utc)
    except ValueError:
        return None
    m = _TZ_RE.search(value)
    if m:
        offset = timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))
        dt = dt - offset if m.group(1) == "+" else dt + offset
    return int(dt.timestamp())


def _open_xmltv(source: str | os.PathLike | IO[bytes]) -> tuple[IO[bytes], list]:
    """Return a binary stream for a path/URL/file object, transparently gunzipping."""
    closers: list = []
    if hasattr(source, "read"):
        raw = source
    elif isinstance(source, str) and re.match(r"^https?://", source, re.I):
        raw = http_open(source, timeout=120)
        closers.append(raw)
    else:
        raw = open(source, "rb")
        closers.append(raw)
    buffered = raw if hasattr(raw, "peek") else io.BufferedReader(raw)  # type: ignore[arg-type]
    if buffered.peek(2)[:2] == b"\x1f\x8b":  # sniff magic, not extension
        stream = gzip.GzipFile(fileobj=buffered)
        closers.insert(0, stream)
        return stream, closers
    return buffered, closers


def iter_xmltv(source: str | os.PathLike | IO[bytes], icons: dict[str, str] | None = None,
               offset_s: int = 0):
    """Yield ``(channel_epg_id, title, description, start_ts, end_ts)`` one programme at a time.

    ``icons`` (if given) collects ``{channel id: <icon src>}``; ``offset_s`` shifts every
    programme (for guides whose times are off by some hours).

    Uses ``iterparse`` and clears each element after use, so memory stays flat
    regardless of guide size.
    """
    stream, closers = _open_xmltv(source)
    try:
        context = ET.iterparse(stream, events=("start", "end"))
        _, root = next(context)
        for event, elem in context:
            if event != "end":
                continue
            if elem.tag == "programme":
                ch = elem.get("channel")
                start = parse_xmltv_time(elem.get("start"))
                stop = parse_xmltv_time(elem.get("stop"))
                title = elem.findtext("title")
                if ch and start is not None and title:
                    if stop is None or stop <= start:
                        stop = start + 1800  # unknown/invalid stop: assume 30 min
                    start, stop = start + offset_s, stop + offset_s
                    desc = elem.findtext("desc")
                    yield ch, title.strip(), (desc.strip() or None) if desc else None, start, stop
                root.clear()
            elif elem.tag == "channel":
                if icons is not None:
                    icon = elem.find("icon")
                    if icon is not None and icon.get("src") and elem.get("id"):
                        icons[elem.get("id")] = icon.get("src")
                root.clear()
    finally:
        for c in closers:
            c.close()


def import_xmltv(conn, source: str | os.PathLike | IO[bytes], batch_size: int = 5000,
                 channel_ids: set[str] | None = None, prune_before: int | None = None,
                 offset_s: int = 0, icons: dict[str, str] | None = None) -> int:
    """Stream an XMLTV guide (``.xml``/``.xml.gz``, path or URL) into ``epg_programs``.

    All batches go into a single transaction, so readers see either the old or the
    new guide. ``channel_ids`` optionally restricts import to known channels;
    programmes ending before ``prune_before`` (default: now - 1 day) are skipped and
    old ones deleted. Returns the number of programmes written.
    """
    cutoff = int(time.time()) - 86400 if prune_before is None else prune_before
    count = 0
    batch: list[tuple] = []
    # Parse before BEGIN would require buffering everything; instead hold one
    # write transaction while streaming. WAL keeps readers unblocked.
    with db.transaction(conn):
        db.prune_programs(conn, cutoff)
        for row in iter_xmltv(source, icons=icons, offset_s=offset_s):
            if row[4] < cutoff or (channel_ids is not None and row[0] not in channel_ids):
                continue
            batch.append(row)
            if len(batch) >= batch_size:
                db.insert_programs(conn, batch)
                count += len(batch)
                batch.clear()
        if batch:
            db.insert_programs(conn, batch)
            count += len(batch)
    return count
