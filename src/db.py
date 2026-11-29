"""SQLite data layer for xStreamLab.

The database lives at ``$XDG_DATA_HOME/xstreamlab/xstreamlab.db`` (by default
``~/.local/share/xstreamlab/xstreamlab.db``; data from the old xlab-tv location is
moved there on first start). It runs in WAL mode so the UI can read
while a background refresh writes, and keeps FTS5 indexes over channel names
and EPG programme titles/descriptions for instant search.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

SCHEMA_VERSION = 9

SCHEMA = """
-- Small key/value store for UI state (last channel, volume, ...). Added in v2;
-- the whole script is idempotent so v1 databases just gain this table.
CREATE TABLE IF NOT EXISTS settings (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

CREATE TABLE IF NOT EXISTS playlists (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    type          TEXT NOT NULL CHECK (type IN ('xtream', 'm3u', 'stalker')),
    url           TEXT NOT NULL,
    username      TEXT,
    password      TEXT,
    epg_url       TEXT,
    last_updated  INTEGER
);

CREATE TABLE IF NOT EXISTS categories (
    id           INTEGER PRIMARY KEY,
    playlist_id  INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    external_id  TEXT NOT NULL,
    name         TEXT NOT NULL,
    type         TEXT NOT NULL CHECK (type IN ('live', 'vod', 'series')),
    position     INTEGER NOT NULL DEFAULT 0,
    hidden       INTEGER NOT NULL DEFAULT 0,
    UNIQUE (playlist_id, type, external_id)
);

-- Live channels, VOD items and series all live here; stream_type mirrors the
-- category type so Xtream IDs (which overlap between live/vod/series) stay unique.
CREATE TABLE IF NOT EXISTS channels (
    id              INTEGER PRIMARY KEY,
    playlist_id     INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    category_id     INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    external_id     TEXT NOT NULL,
    stream_type     TEXT NOT NULL DEFAULT 'live' CHECK (stream_type IN ('live', 'vod', 'series')),
    name            TEXT NOT NULL,
    stream_url      TEXT,
    logo_url        TEXT,
    epg_channel_id  TEXT,
    catchup_days    INTEGER NOT NULL DEFAULT 0,
    is_favorite     INTEGER NOT NULL DEFAULT 0,
    position        INTEGER NOT NULL DEFAULT 0,
    hidden          INTEGER NOT NULL DEFAULT 0,
    UNIQUE (playlist_id, stream_type, external_id)
);
CREATE INDEX IF NOT EXISTS idx_channels_category ON channels (category_id, position);
CREATE INDEX IF NOT EXISTS idx_channels_epg ON channels (epg_channel_id);
CREATE INDEX IF NOT EXISTS idx_channels_favorite ON channels (is_favorite) WHERE is_favorite = 1;

CREATE TABLE IF NOT EXISTS epg_programs (
    id              INTEGER PRIMARY KEY,
    channel_epg_id  TEXT NOT NULL,
    title           TEXT NOT NULL,
    description     TEXT,
    start_ts        INTEGER NOT NULL,
    end_ts          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_epg_channel_time ON epg_programs (channel_epg_id, start_ts, end_ts);
-- Lets a guide re-import upsert instead of duplicating programmes.
CREATE UNIQUE INDEX IF NOT EXISTS uq_epg_channel_start ON epg_programs (channel_epg_id, start_ts);
CREATE INDEX IF NOT EXISTS idx_epg_end ON epg_programs (end_ts);

-- Movie / episode resume points (v3). episode_id is '' for movies; for series it is
-- the panel's episode id. Survives playlist refreshes because channel ids are upserted.
CREATE TABLE IF NOT EXISTS watch_progress (
    channel_id  INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    episode_id  TEXT NOT NULL DEFAULT '',
    position    REAL NOT NULL DEFAULT 0,
    duration    REAL NOT NULL DEFAULT 0,
    watched     INTEGER NOT NULL DEFAULT 0,
    title       TEXT,
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (channel_id, episode_id)
);
CREATE INDEX IF NOT EXISTS idx_progress_recent ON watch_progress (updated_at);

-- Programme reminders and recordings (v6). Times are unix seconds.
CREATE TABLE IF NOT EXISTS reminders (
    id          INTEGER PRIMARY KEY,
    channel_id  INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    start_ts    INTEGER NOT NULL,
    end_ts      INTEGER NOT NULL,
    notified    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (channel_id, start_ts)
);
CREATE TABLE IF NOT EXISTS recordings (
    id          INTEGER PRIMARY KEY,
    channel_id  INTEGER REFERENCES channels(id) ON DELETE SET NULL,
    channel_name TEXT NOT NULL,
    title       TEXT NOT NULL,
    start_ts    INTEGER NOT NULL,
    end_ts      INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'scheduled'
                CHECK (status IN ('scheduled', 'recording', 'done', 'failed', 'cancelled')),
    path        TEXT,
    error       TEXT,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recordings_status ON recordings (status, start_ts);

-- Viewing profiles (v7). Each keeps its own favorites / My List and a few settings
-- (history, last channel); the active profile's are live in channels.is_favorite
-- and settings, the others are parked here.
CREATE TABLE IF NOT EXISTS profiles (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    restricted  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS profile_favorites (
    profile_id  INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    channel_id  INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    PRIMARY KEY (profile_id, channel_id)
);
CREATE TABLE IF NOT EXISTS profile_settings (
    profile_id  INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    key         TEXT NOT NULL,
    value       TEXT,
    PRIMARY KEY (profile_id, key)
);

-- User-made channel groups (v4), shown after Favorites / All Channels.
CREATE TABLE IF NOT EXISTS custom_groups (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL,
    position  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS custom_group_items (
    group_id    INTEGER NOT NULL REFERENCES custom_groups(id) ON DELETE CASCADE,
    channel_id  INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, channel_id)
);

-- FTS5 external-content indexes, kept in sync by triggers.
CREATE VIRTUAL TABLE IF NOT EXISTS channels_fts USING fts5 (
    name,
    content='channels', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2', prefix='1 2 3'
);
CREATE TRIGGER IF NOT EXISTS channels_ai AFTER INSERT ON channels BEGIN
    INSERT INTO channels_fts (rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER IF NOT EXISTS channels_ad AFTER DELETE ON channels BEGIN
    INSERT INTO channels_fts (channels_fts, rowid, name) VALUES ('delete', old.id, old.name);
END;
CREATE TRIGGER IF NOT EXISTS channels_au AFTER UPDATE OF name ON channels BEGIN
    INSERT INTO channels_fts (channels_fts, rowid, name) VALUES ('delete', old.id, old.name);
    INSERT INTO channels_fts (rowid, name) VALUES (new.id, new.name);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS epg_fts USING fts5 (
    title, description,
    content='epg_programs', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2', prefix='2 3'
);
CREATE TRIGGER IF NOT EXISTS epg_ai AFTER INSERT ON epg_programs BEGIN
    INSERT INTO epg_fts (rowid, title, description) VALUES (new.id, new.title, new.description);
END;
CREATE TRIGGER IF NOT EXISTS epg_ad AFTER DELETE ON epg_programs BEGIN
    INSERT INTO epg_fts (epg_fts, rowid, title, description)
        VALUES ('delete', old.id, old.title, old.description);
END;
CREATE TRIGGER IF NOT EXISTS epg_au AFTER UPDATE OF title, description ON epg_programs BEGIN
    INSERT INTO epg_fts (epg_fts, rowid, title, description)
        VALUES ('delete', old.id, old.title, old.description);
    INSERT INTO epg_fts (rowid, title, description) VALUES (new.id, new.title, new.description);
END;
"""


# --------------------------------------------------------------------------- #
# Connection
# --------------------------------------------------------------------------- #

def default_db_path() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(Path.home(), ".local", "share")
    return Path(data_home) / "xstreamlab" / "xstreamlab.db"


def _migrate_legacy_data(new_path: Path) -> None:
    """Move the pre-rebrand ``xlab-tv/xlabtv.db`` (and its WAL files) to the new place once."""
    if new_path.exists():
        return
    old = new_path.parent.parent / "xlab-tv" / "xlabtv.db"
    if not old.exists():
        return
    new_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", ".before-restore", ".restore"):
        src = Path(str(old) + suffix)
        if src.exists():
            src.replace(str(new_path) + suffix)


def connect(path: str | os.PathLike | None = None) -> sqlite3.Connection:
    """Open (and create/migrate) the database. ``path=None`` uses the default location."""
    db_path = Path(path) if path is not None else default_db_path()
    if path is None:
        _migrate_legacy_data(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _apply_staged_restore(db_path)
    # isolation_level=None: we manage transactions explicitly with BEGIN/COMMIT.
    conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA busy_timeout=5000")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    (version,) = conn.execute("PRAGMA user_version").fetchone()
    if version >= SCHEMA_VERSION:
        return
    conn.executescript(SCHEMA)
    # v4: user renames and group order, kept across playlist refreshes.
    for table, cols in (("categories", ("custom_name TEXT", "orig_name TEXT", "user_position INTEGER")),
                        ("channels", ("custom_name TEXT", "orig_name TEXT")),
                        # v5: guide sources — the playlist's own guide, kept apart from the
                        # user's extra URLs, and a time offset applied when importing.
                        ("playlists", ("provider_epg_url TEXT", "epg_offset_min INTEGER NOT NULL DEFAULT 0",
                                       # v7: parental lock
                                       "locked INTEGER NOT NULL DEFAULT 0")),
                        ("categories", ("locked INTEGER NOT NULL DEFAULT 0",)),
                        # v9: provider metadata for movies / series (JSON: plot, cast, rating…)
                        ("channels", ("info TEXT",))):
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col in cols:
            if col.split()[0] not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    _allow_stalker(conn)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def _allow_stalker(conn) -> None:
    """v8: widen playlists.type's CHECK to 'stalker'. SQLite can't alter a CHECK, so the
    table is rebuilt (foreign keys off, so categories/channels aren't cascaded away)."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='playlists'").fetchone()[0]
    if "'stalker'" in sql:
        return
    cols = [r[1] for r in conn.execute("PRAGMA table_info(playlists)")]
    new_sql = sql.replace("'xtream', 'm3u')", "'xtream', 'm3u', 'stalker')").replace(
        "CREATE TABLE playlists", "CREATE TABLE playlists_v8", 1)
    if new_sql == sql or "'stalker'" not in new_sql:
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN")
        conn.execute(new_sql)
        names = ", ".join(cols)
        conn.execute(f"INSERT INTO playlists_v8 ({names}) SELECT {names} FROM playlists")
        conn.execute("DROP TABLE playlists")
        conn.execute("ALTER TABLE playlists_v8 RENAME TO playlists")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


class transaction:
    """``with transaction(conn): ...`` — one BEGIN IMMEDIATE/COMMIT, rollback on error."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")


# --------------------------------------------------------------------------- #
# Settings (UI state)
# --------------------------------------------------------------------------- #

def get_setting(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(conn, key: str, value) -> None:
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                 "ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                 (key, None if value is None else str(value)))


def channel_info(row) -> dict:
    """The provider metadata stored with a movie / series (``{}`` if none)."""
    try:
        raw = row["info"] if "info" in row.keys() else None
        return json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}


def get_channel(conn, channel_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()


# --------------------------------------------------------------------------- #
# Playlists
# --------------------------------------------------------------------------- #

def add_playlist(conn, name: str, type: str, url: str, username: str | None = None,
                 password: str | None = None, epg_url: str | None = None,
                 epg_offset_min: int = 0) -> int:
    cur = conn.execute(
        "INSERT INTO playlists (name, type, url, username, password, epg_url, epg_offset_min) "
        "VALUES (?,?,?,?,?,?,?)",
        (name, type, url, username, password, epg_url, int(epg_offset_min or 0)),
    )
    return cur.lastrowid


def get_playlist(conn, playlist_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM playlists WHERE id=?", (playlist_id,)).fetchone()


def list_playlists(conn) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM playlists ORDER BY name").fetchall()


def update_playlist(conn, playlist_id: int, name: str, type: str, url: str,
                    username: str | None = None, password: str | None = None,
                    epg_url: str | None = None, epg_offset_min: int | None = None) -> None:
    """Edit a playlist's details. Channels are kept and re-synced on the next import."""
    conn.execute(
        "UPDATE playlists SET name=?, type=?, url=?, username=?, password=?, epg_url=?, "
        "epg_offset_min=COALESCE(?, epg_offset_min) WHERE id=?",
        (name, type, url, username, password, epg_url,
         None if epg_offset_min is None else int(epg_offset_min), playlist_id),
    )


def delete_playlist(conn, playlist_id: int) -> None:
    conn.execute("DELETE FROM playlists WHERE id=?", (playlist_id,))


def touch_playlist(conn, playlist_id: int, epg_url: str | None = None) -> None:
    """Mark a playlist imported; ``epg_url`` is the guide the playlist itself advertises."""
    if epg_url:
        conn.execute("UPDATE playlists SET last_updated=?, provider_epg_url=? WHERE id=?",
                     (int(time.time()), epg_url, playlist_id))
    else:
        conn.execute("UPDATE playlists SET last_updated=? WHERE id=?", (int(time.time()), playlist_id))


# --------------------------------------------------------------------------- #
# Categories / channels sync (call inside a transaction)
# --------------------------------------------------------------------------- #

def sync_categories(conn, playlist_id: int, type: str,
                    rows: Iterable[tuple[str, str]]) -> dict[str, int]:
    """Upsert ``(external_id, name)`` rows in order; drop categories no longer present.

    User-controlled ``hidden`` is preserved. Returns ``{external_id: category.id}``.
    """
    rows = list(rows)
    conn.executemany(
        """INSERT INTO categories (playlist_id, external_id, name, orig_name, type, position)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT (playlist_id, type, external_id)
           DO UPDATE SET name=COALESCE(categories.custom_name, excluded.name),
                         orig_name=excluded.name, position=excluded.position""",
        [(playlist_id, ext, name, name, type, pos) for pos, (ext, name) in enumerate(rows)],
    )
    _delete_missing(conn, "categories", "type", playlist_id, type, [ext for ext, _ in rows])
    return {
        r["external_id"]: r["id"]
        for r in conn.execute("SELECT id, external_id FROM categories WHERE playlist_id=? AND type=?",
                              (playlist_id, type))
    }


CHANNEL_FIELDS = ("external_id", "category_id", "name", "stream_url", "logo_url",
                  "epg_channel_id", "catchup_days", "info")


def sync_channels(conn, playlist_id: int, stream_type: str, rows: Iterable[dict]) -> int:
    """Upsert channel dicts (keys: CHANNEL_FIELDS) in order; drop ones no longer present.

    User-controlled ``is_favorite`` and ``hidden`` are preserved. Returns row count.
    """
    params = []
    seen = []
    for pos, r in enumerate(rows):
        seen.append(r["external_id"])
        row = {f: r.get(f) for f in CHANNEL_FIELDS}
        row["catchup_days"] = row["catchup_days"] or 0
        if isinstance(row["info"], dict):
            row["info"] = json.dumps({k: v for k, v in row["info"].items() if v not in (None, "", [])})
        params.append((playlist_id, stream_type, pos, *row.values(), row["name"]))
    conn.executemany(
        f"""INSERT INTO channels (playlist_id, stream_type, position, {", ".join(CHANNEL_FIELDS)}, orig_name)
            VALUES (?,?,?,{",".join("?" * len(CHANNEL_FIELDS))},?)
            ON CONFLICT (playlist_id, stream_type, external_id) DO UPDATE SET
                category_id=excluded.category_id,
                name=COALESCE(channels.custom_name, excluded.name), orig_name=excluded.name,
                stream_url=excluded.stream_url, logo_url=excluded.logo_url,
                epg_channel_id=excluded.epg_channel_id, catchup_days=excluded.catchup_days,
                info=COALESCE(excluded.info, channels.info),
                position=excluded.position""",
        params,
    )
    _delete_missing(conn, "channels", "stream_type", playlist_id, stream_type, seen)
    return len(params)


def _delete_missing(conn, table: str, type_col: str, playlist_id: int, type: str,
                    keep: Sequence[str]) -> None:
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _keep (external_id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _keep")
    conn.executemany("INSERT OR IGNORE INTO _keep VALUES (?)", ((k,) for k in keep))
    conn.execute(
        f"""DELETE FROM {table} WHERE playlist_id=? AND {type_col}=?
            AND external_id NOT IN (SELECT external_id FROM _keep)""",
        (playlist_id, type),
    )
    conn.execute("DELETE FROM _keep")


# --------------------------------------------------------------------------- #
# Browsing / user state
# --------------------------------------------------------------------------- #

# User order first (Move up/down), then the provider's; categories the provider adds
# later land after the ones the user arranged.
CAT_ORDER = "COALESCE(g.user_position, 100000 + g.position, 1e9)"


def list_categories(conn, playlist_id: int, type: str = "live",
                    include_hidden: bool = False) -> list[sqlite3.Row]:
    sql = "SELECT * FROM categories WHERE playlist_id=? AND type=?"
    if not include_hidden:
        sql += " AND hidden=0"
    return conn.execute(sql + f" ORDER BY {CAT_ORDER.replace('g.', '')}", (playlist_id, type)).fetchall()


def list_channels(conn, category_id: int, include_hidden: bool = False) -> list[sqlite3.Row]:
    sql = "SELECT * FROM channels WHERE category_id=?"
    if not include_hidden:
        sql += " AND hidden=0"
    return conn.execute(sql + " ORDER BY position", (category_id,)).fetchall()


def list_live_channels(conn) -> list[sqlite3.Row]:
    """Every visible live channel, in playlist → category → channel order ("All Channels")."""
    return conn.execute(
        """SELECT c.* FROM channels c LEFT JOIN categories g ON g.id = c.category_id
           WHERE c.stream_type='live' AND c.hidden=0 AND COALESCE(g.hidden, 0)=0
           ORDER BY c.playlist_id, """ + CAT_ORDER + """, c.position"""
    ).fetchall()


def live_category_counts(conn) -> dict[int, int]:
    """``{category_id: visible live channel count}`` in one pass."""
    return {
        r[0]: r[1] for r in conn.execute(
            "SELECT category_id, COUNT(*) FROM channels "
            "WHERE stream_type='live' AND hidden=0 AND category_id IS NOT NULL GROUP BY category_id")
    }


def list_favorites(conn) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM channels WHERE is_favorite=1 AND hidden=0 ORDER BY playlist_id, position"
    ).fetchall()


def set_favorite(conn, channel_id: int, favorite: bool = True) -> None:
    conn.execute("UPDATE channels SET is_favorite=? WHERE id=?", (int(favorite), channel_id))


def set_channel_hidden(conn, channel_id: int, hidden: bool = True) -> None:
    conn.execute("UPDATE channels SET hidden=? WHERE id=?", (int(hidden), channel_id))


def set_category_hidden(conn, category_id: int, hidden: bool = True) -> None:
    conn.execute("UPDATE categories SET hidden=? WHERE id=?", (int(hidden), category_id))


def rename_channel(conn, channel_id: int, name: str | None) -> None:
    """Give a channel your own name (``None``/empty restores the playlist's)."""
    name = (name or "").strip() or None
    conn.execute("UPDATE channels SET custom_name=?, name=COALESCE(?, orig_name, name) WHERE id=?",
                 (name, name, channel_id))


def rename_category(conn, category_id: int, name: str | None) -> None:
    name = (name or "").strip() or None
    conn.execute("UPDATE categories SET custom_name=?, name=COALESCE(?, orig_name, name) WHERE id=?",
                 (name, name, category_id))


def move_category(conn, category_id: int, step: int) -> bool:
    """Move a group up (``-1``) or down (``+1``) among its playlist's groups of the same type."""
    cat = conn.execute("SELECT playlist_id, type FROM categories WHERE id=?", (category_id,)).fetchone()
    if cat is None:
        return False
    ids = [r[0] for r in conn.execute(
        f"SELECT id FROM categories g WHERE playlist_id=? AND type=? ORDER BY {CAT_ORDER}",
        (cat[0], cat[1]))]
    i = ids.index(category_id)
    j = i + step
    if not 0 <= j < len(ids):
        return False
    ids[i], ids[j] = ids[j], ids[i]
    with transaction(conn):
        conn.executemany("UPDATE categories SET user_position=? WHERE id=?",
                         [(pos, cid) for pos, cid in enumerate(ids)])
    return True


def reset_category_order(conn, playlist_id: int, type: str = "live") -> None:
    conn.execute("UPDATE categories SET user_position=NULL WHERE playlist_id=? AND type=?",
                 (playlist_id, type))


def list_hidden_channels(conn) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT c.*, g.name AS category_name FROM channels c
           LEFT JOIN categories g ON g.id = c.category_id
           WHERE c.hidden=1 ORDER BY c.stream_type, c.name""").fetchall()


def list_hidden_categories(conn) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM categories WHERE hidden=1 ORDER BY type, name").fetchall()


# -- custom groups ------------------------------------------------------------ #

def list_groups(conn) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT g.*, (SELECT COUNT(*) FROM custom_group_items i JOIN channels c ON c.id=i.channel_id
                        WHERE i.group_id=g.id AND c.hidden=0) AS count
           FROM custom_groups g ORDER BY g.position, g.id""").fetchall()


def get_group(conn, group_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM custom_groups WHERE id=?", (group_id,)).fetchone()


def create_group(conn, name: str) -> int:
    pos = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM custom_groups").fetchone()[0]
    return conn.execute("INSERT INTO custom_groups (name, position) VALUES (?, ?)",
                        (name.strip() or "My Group", pos)).lastrowid


def rename_group(conn, group_id: int, name: str) -> None:
    if name.strip():
        conn.execute("UPDATE custom_groups SET name=? WHERE id=?", (name.strip(), group_id))


def delete_group(conn, group_id: int) -> None:
    conn.execute("DELETE FROM custom_groups WHERE id=?", (group_id,))


def move_group(conn, group_id: int, step: int) -> bool:
    ids = [r["id"] for r in list_groups(conn)]
    i = ids.index(group_id)
    j = i + step
    if not 0 <= j < len(ids):
        return False
    ids[i], ids[j] = ids[j], ids[i]
    conn.executemany("UPDATE custom_groups SET position=? WHERE id=?",
                     [(pos, gid) for pos, gid in enumerate(ids)])
    return True


def add_to_group(conn, group_id: int, channel_id: int) -> bool:
    """Append a channel to a group; ``False`` if it was already there."""
    pos = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM custom_group_items WHERE group_id=?",
                       (group_id,)).fetchone()[0]
    cur = conn.execute("INSERT OR IGNORE INTO custom_group_items (group_id, channel_id, position) "
                       "VALUES (?,?,?)", (group_id, channel_id, pos))
    return cur.rowcount > 0


def remove_from_group(conn, group_id: int, channel_id: int) -> None:
    conn.execute("DELETE FROM custom_group_items WHERE group_id=? AND channel_id=?",
                 (group_id, channel_id))


def move_in_group(conn, group_id: int, channel_id: int, step: int) -> bool:
    ids = [r[0] for r in conn.execute(
        "SELECT channel_id FROM custom_group_items WHERE group_id=? ORDER BY position", (group_id,))]
    if channel_id not in ids:
        return False
    i = ids.index(channel_id)
    j = i + step
    if not 0 <= j < len(ids):
        return False
    ids[i], ids[j] = ids[j], ids[i]
    conn.executemany("UPDATE custom_group_items SET position=? WHERE group_id=? AND channel_id=?",
                     [(pos, group_id, cid) for pos, cid in enumerate(ids)])
    return True


def group_channels(conn, group_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT c.* FROM custom_group_items i JOIN channels c ON c.id = i.channel_id
           WHERE i.group_id=? AND c.hidden=0 ORDER BY i.position""", (group_id,)).fetchall()


def channel_groups(conn, channel_id: int) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT group_id FROM custom_group_items WHERE channel_id=?", (channel_id,))]


def list_media(conn, stream_type: str, category_id: int | None = None) -> list[sqlite3.Row]:
    """Visible VOD (``'vod'``) or series (``'series'``) items, optionally for one category."""
    sql = """SELECT c.* FROM channels c LEFT JOIN categories g ON g.id = c.category_id
             WHERE c.stream_type=? AND c.hidden=0 AND COALESCE(g.hidden, 0)=0"""
    args: list = [stream_type]
    if category_id is not None:
        sql += " AND c.category_id=?"
        args.append(category_id)
    sql += f" ORDER BY c.playlist_id, {CAT_ORDER}, c.position"
    return conn.execute(sql, args).fetchall()


def media_category_counts(conn, stream_type: str) -> dict[int, int]:
    return {
        r[0]: r[1] for r in conn.execute(
            "SELECT category_id, COUNT(*) FROM channels WHERE stream_type=? AND hidden=0 "
            "AND category_id IS NOT NULL GROUP BY category_id", (stream_type,))
    }


def split_urls(text: str | None) -> list[str]:
    """Guide URLs typed or advertised as one string: spaces, newlines, ``;`` or ``,``
    before a new URL/path separate them."""
    import re
    if not text:
        return []
    parts = re.split(r"[\s;]+|,(?=\s*(?:[a-z]+://|/))", text.strip(), flags=re.I)
    return [p.strip().rstrip(",") for p in parts if p.strip()]


def epg_sources(playlist) -> list[str]:
    """Every guide to import for a playlist: the user's URLs, then the provider's own."""
    out: list[str] = []
    keys = playlist.keys()
    for u in split_urls(playlist["epg_url"]) + split_urls(
            playlist["provider_epg_url"] if "provider_epg_url" in keys else None):
        if u not in out:
            out.append(u)
    return out


def apply_epg_logos(conn, icons: dict[str, str], overwrite: bool = False) -> int:
    """Use XMLTV ``<channel><icon>`` logos for live channels (only those without one,
    unless ``overwrite``). Returns channels changed."""
    sql = "UPDATE channels SET logo_url=? WHERE epg_channel_id=? AND stream_type='live'"
    if not overwrite:
        sql += " AND (logo_url IS NULL OR logo_url='')"
    n = 0
    for epg_id, src in icons.items():
        if epg_id and src:
            n += conn.execute(sql, (src, epg_id)).rowcount
    return n


def _logo_key(text: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def apply_logo_folder(conn, folder: str) -> int:
    """Logos from a local folder, matched by file name against the EPG id or the channel
    name (case, spaces and punctuation ignored): ``bbc1.uk.png``, ``BBC One.svg``."""
    p = Path(os.path.expanduser(folder))
    if not p.is_dir():
        return 0
    files: dict[str, str] = {}
    for f in p.iterdir():
        if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".svg", ".webp") and f.is_file():
            files.setdefault(_logo_key(f.stem), str(f.resolve()))
            files.setdefault(f.stem.lower(), str(f.resolve()))
    if not files:
        return 0
    n = 0
    for ch in conn.execute("SELECT id, name, epg_channel_id FROM channels WHERE stream_type='live'").fetchall():
        epg = ch["epg_channel_id"] or ""
        hit = files.get(epg.lower()) or files.get(_logo_key(epg)) if epg else None
        hit = hit or files.get(_logo_key(ch["name"]))
        if hit:
            n += conn.execute("UPDATE channels SET logo_url=? WHERE id=?", (hit, ch["id"])).rowcount
    return n


# -- reminders --------------------------------------------------------------- #

def add_reminder(conn, channel_id: int, title: str, start_ts: int, end_ts: int) -> None:
    conn.execute("INSERT OR IGNORE INTO reminders (channel_id, title, start_ts, end_ts) VALUES (?,?,?,?)",
                 (channel_id, title, int(start_ts), int(end_ts)))


def delete_reminder(conn, channel_id: int, start_ts: int) -> None:
    conn.execute("DELETE FROM reminders WHERE channel_id=? AND start_ts=?", (channel_id, int(start_ts)))


def has_reminder(conn, channel_id: int, start_ts: int) -> bool:
    return conn.execute("SELECT 1 FROM reminders WHERE channel_id=? AND start_ts=?",
                        (channel_id, int(start_ts))).fetchone() is not None


def due_reminders(conn, now: int, lead_s: int = 60) -> list[sqlite3.Row]:
    """Reminders not yet handled (``notified`` 0 = new, 1 = warned, 2 = done) whose
    programme starts within ``lead_s`` and hasn't ended."""
    return conn.execute("SELECT * FROM reminders WHERE notified<2 AND start_ts<=? AND end_ts>? "
                        "ORDER BY start_ts", (now + lead_s, now)).fetchall()


def mark_reminder(conn, reminder_id: int, notified: int) -> None:
    conn.execute("UPDATE reminders SET notified=? WHERE id=?", (notified, reminder_id))


def prune_reminders(conn, now: int) -> None:
    conn.execute("DELETE FROM reminders WHERE end_ts<=?", (now,))


def list_reminders(conn) -> list[sqlite3.Row]:
    return conn.execute("""SELECT r.*, c.name AS channel_name FROM reminders r
                           JOIN channels c ON c.id = r.channel_id ORDER BY r.start_ts""").fetchall()


# -- recordings -------------------------------------------------------------- #

def add_recording(conn, channel, title: str, start_ts: int, end_ts: int) -> int | None:
    """Schedule a recording; ``None`` if this channel is already set to record that time."""
    dup = conn.execute("SELECT 1 FROM recordings WHERE channel_id=? AND status IN ('scheduled','recording') "
                       "AND start_ts<? AND end_ts>?", (channel["id"], int(end_ts), int(start_ts))).fetchone()
    if dup:
        return None
    return conn.execute(
        "INSERT INTO recordings (channel_id, channel_name, title, start_ts, end_ts, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (channel["id"], channel["name"], title, int(start_ts), int(end_ts), int(time.time()))).lastrowid


def get_recording(conn, rec_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM recordings WHERE id=?", (rec_id,)).fetchone()


def list_recordings(conn) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM recordings ORDER BY
             CASE status WHEN 'recording' THEN 0 WHEN 'scheduled' THEN 1 ELSE 2 END,
             CASE WHEN status='scheduled' THEN start_ts ELSE -start_ts END""").fetchall()


def recordings_to_start(conn, now: int, pre_s: int = 60) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM recordings WHERE status='scheduled' AND start_ts-?<=? AND end_ts>?",
                        (pre_s, now, now)).fetchall()


def expire_missed_recordings(conn, now: int) -> None:
    conn.execute("UPDATE recordings SET status='failed', error='Missed (xStreamLab was not running)' "
                 "WHERE status='scheduled' AND end_ts<=?", (now,))


def set_recording_status(conn, rec_id: int, status: str, path: str | None = None,
                         error: str | None = None) -> None:
    conn.execute("UPDATE recordings SET status=?, path=COALESCE(?, path), error=? WHERE id=?",
                 (status, path, error, rec_id))


def set_recording_end(conn, rec_id: int, end_ts: int) -> None:
    conn.execute("UPDATE recordings SET end_ts=? WHERE id=?", (int(end_ts), rec_id))


def delete_recording(conn, rec_id: int) -> None:
    conn.execute("DELETE FROM recordings WHERE id=?", (rec_id,))


def recording_for(conn, channel_id: int, start_ts: int) -> sqlite3.Row | None:
    """A scheduled/active recording of this channel covering ``start_ts``."""
    return conn.execute("SELECT * FROM recordings WHERE channel_id=? AND status IN ('scheduled','recording') "
                        "AND start_ts<=? AND end_ts>? ORDER BY start_ts LIMIT 1",
                        (channel_id, int(start_ts), int(start_ts))).fetchone()


# -- parental controls ------------------------------------------------------- #

def _hash_pin(pin: str, salt: str) -> str:
    import hashlib
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 100_000).hex()


def has_pin(conn) -> bool:
    return bool(get_setting(conn, "pin_hash"))


def set_pin(conn, pin: str | None) -> None:
    """Set (or with ``None`` remove) the parental PIN. Only a salted hash is stored."""
    if not pin:
        conn.execute("DELETE FROM settings WHERE key='pin_hash'")
        return
    import secrets
    salt = secrets.token_hex(8)
    set_setting(conn, "pin_hash", f"{salt}${_hash_pin(pin, salt)}")


def check_pin(conn, pin: str) -> bool:
    import hmac
    stored = get_setting(conn, "pin_hash") or ""
    if "$" not in stored:
        return False
    salt, digest = stored.split("$", 1)
    return hmac.compare_digest(_hash_pin(pin, salt), digest)


def set_category_locked(conn, category_id: int, locked: bool = True) -> None:
    conn.execute("UPDATE categories SET locked=? WHERE id=?", (int(locked), category_id))


def set_playlist_locked(conn, playlist_id: int, locked: bool = True) -> None:
    conn.execute("UPDATE playlists SET locked=? WHERE id=?", (int(locked), playlist_id))


def list_locked_categories(conn) -> list[sqlite3.Row]:
    return conn.execute("""SELECT g.*, p.name AS playlist_name FROM categories g
                           JOIN playlists p ON p.id = g.playlist_id WHERE g.locked=1
                           ORDER BY g.type, g.name""").fetchall()


def locked_category_ids(conn) -> set[int]:
    """Categories that need the PIN: locked themselves or in a locked playlist."""
    return {r[0] for r in conn.execute(
        "SELECT g.id FROM categories g JOIN playlists p ON p.id = g.playlist_id "
        "WHERE g.locked=1 OR p.locked=1")}


def is_channel_locked(conn, channel) -> bool:
    row = conn.execute(
        """SELECT COALESCE(g.locked, 0) OR p.locked FROM channels c
           JOIN playlists p ON p.id = c.playlist_id LEFT JOIN categories g ON g.id = c.category_id
           WHERE c.id=?""", (channel["id"],)).fetchone()
    return bool(row and row[0])


# -- profiles ------------------------------------------------------------------ #

PROFILE_KEYS = ("history", "last_channel_id", "last_category")


def current_profile_id(conn) -> int:
    """The active profile (a "Main" profile is created on first use)."""
    pid = get_setting(conn, "profile_id")
    if pid and conn.execute("SELECT 1 FROM profiles WHERE id=?", (int(pid),)).fetchone():
        return int(pid)
    row = conn.execute("SELECT id FROM profiles ORDER BY id LIMIT 1").fetchone()
    pid = row[0] if row else conn.execute("INSERT INTO profiles (name) VALUES ('Main')").lastrowid
    set_setting(conn, "profile_id", pid)
    return pid


def get_profile(conn, profile_id: int | None = None) -> sqlite3.Row:
    return conn.execute("SELECT * FROM profiles WHERE id=?",
                        (profile_id or current_profile_id(conn),)).fetchone()


def list_profiles(conn) -> list[sqlite3.Row]:
    current_profile_id(conn)
    return conn.execute("SELECT * FROM profiles ORDER BY id").fetchall()


def create_profile(conn, name: str, restricted: bool = False) -> int:
    current_profile_id(conn)
    return conn.execute("INSERT INTO profiles (name, restricted) VALUES (?, ?)",
                        (name.strip() or "Profile", int(restricted))).lastrowid


def update_profile(conn, profile_id: int, name: str | None = None, restricted: bool | None = None) -> None:
    if name is not None and name.strip():
        conn.execute("UPDATE profiles SET name=? WHERE id=?", (name.strip(), profile_id))
    if restricted is not None:
        conn.execute("UPDATE profiles SET restricted=? WHERE id=?", (int(restricted), profile_id))


def delete_profile(conn, profile_id: int) -> bool:
    """Delete a profile that isn't active (and isn't the last one)."""
    if profile_id == current_profile_id(conn) or len(list_profiles(conn)) < 2:
        return False
    conn.execute("DELETE FROM profiles WHERE id=?", (profile_id,))
    return True


def switch_profile(conn, profile_id: int) -> None:
    """Park the active profile's favorites and settings, bring in ``profile_id``'s."""
    cur = current_profile_id(conn)
    if profile_id == cur or not conn.execute("SELECT 1 FROM profiles WHERE id=?", (profile_id,)).fetchone():
        return
    with transaction(conn):
        conn.execute("DELETE FROM profile_favorites WHERE profile_id=?", (cur,))
        conn.execute("INSERT INTO profile_favorites (profile_id, channel_id) "
                     "SELECT ?, id FROM channels WHERE is_favorite=1", (cur,))
        conn.execute("UPDATE channels SET is_favorite=0 WHERE is_favorite=1")
        conn.execute("UPDATE channels SET is_favorite=1 WHERE id IN "
                     "(SELECT channel_id FROM profile_favorites WHERE profile_id=?)", (profile_id,))
        for key in PROFILE_KEYS:
            conn.execute("INSERT OR REPLACE INTO profile_settings (profile_id, key, value) "
                         "SELECT ?, key, value FROM settings WHERE key=?", (cur, key))
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
            conn.execute("INSERT INTO settings (key, value) SELECT key, value FROM profile_settings "
                         "WHERE profile_id=? AND key=?", (profile_id, key))
        set_setting(conn, "profile_id", profile_id)


# -- backup / restore ------------------------------------------------------------ #

BACKUP_SUFFIX = ".xstreamlab"
BACKUP_SUFFIXES = (BACKUP_SUFFIX, ".xlabtv")   # also restore pre-rebrand backups


def backup_to(conn, path: str | os.PathLike) -> Path:
    """Write a complete copy of the database (minus the re-downloadable guide) to ``path``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    if tmp.exists():
        tmp.unlink()
    out = sqlite3.connect(tmp)
    try:
        conn.backup(out)
        out.execute("DELETE FROM epg_programs")
        out.execute("INSERT INTO epg_fts (epg_fts) VALUES ('rebuild')")
        out.commit()
        out.execute("VACUUM")
    finally:
        out.close()
    tmp.replace(path)
    return path


def validate_backup(path: str | os.PathLike) -> str | None:
    """``None`` if ``path`` is a usable xStreamLab backup, otherwise why not."""
    try:
        con = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            (version,) = con.execute("PRAGMA user_version").fetchone()
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        return f"Not an xStreamLab backup ({e})"
    if not {"playlists", "channels", "settings"} <= tables:
        return "Not an xStreamLab backup"
    if version > SCHEMA_VERSION:
        return "Made by a newer xStreamLab — update first"
    return None


def stage_restore(path: str | os.PathLike, db_path: str | os.PathLike | None = None) -> None:
    """Copy a backup next to the database; it replaces it the next time xStreamLab starts."""
    import shutil
    target = Path(db_path) if db_path is not None else default_db_path()
    shutil.copyfile(path, str(target) + ".restore")


def _apply_staged_restore(db_path: Path) -> None:
    staged = Path(str(db_path) + ".restore")
    if not staged.exists():
        return
    if validate_backup(staged) is not None:
        staged.unlink()
        return
    for suffix in ("-wal", "-shm"):
        side = Path(str(db_path) + suffix)
        if side.exists():
            side.unlink()
    if db_path.exists():
        db_path.replace(str(db_path) + ".before-restore")
    staged.replace(db_path)


def max_catchup_days(conn) -> int:
    return conn.execute("SELECT COALESCE(MAX(catchup_days), 0) FROM channels "
                        "WHERE stream_type='live'").fetchone()[0]


# --------------------------------------------------------------------------- #
# Watch progress (movies / episodes)
# --------------------------------------------------------------------------- #

WATCHED_FRACTION = 0.92      # past this, the item counts as finished
MIN_RESUME_S = 30            # don't offer "Resume" for the first half minute


def save_progress(conn, channel_id: int, episode_id: str | None, position: float,
                  duration: float, title: str | None = None) -> bool:
    """Store a resume point; near the end it is stored as watched instead. Returns ``watched``."""
    position, duration = max(0.0, float(position or 0)), max(0.0, float(duration or 0))
    watched = bool(duration) and (position >= duration * WATCHED_FRACTION or duration - position < 60)
    conn.execute(
        """INSERT INTO watch_progress (channel_id, episode_id, position, duration, watched, title, updated_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT (channel_id, episode_id) DO UPDATE SET
               position=excluded.position, duration=excluded.duration, watched=excluded.watched,
               title=COALESCE(excluded.title, title), updated_at=excluded.updated_at""",
        (channel_id, episode_id or "", 0.0 if watched else position, duration, int(watched), title,
         int(time.time())),
    )
    return watched


def set_watched(conn, channel_id: int, episode_id: str | None, watched: bool,
                title: str | None = None) -> None:
    if watched:
        conn.execute(
            """INSERT INTO watch_progress (channel_id, episode_id, position, watched, title, updated_at)
               VALUES (?,?,0,1,?,?)
               ON CONFLICT (channel_id, episode_id) DO UPDATE SET
                   position=0, watched=1, title=COALESCE(excluded.title, title),
                   updated_at=excluded.updated_at""",
            (channel_id, episode_id or "", title, int(time.time())))
    else:
        clear_progress(conn, channel_id, episode_id)


def clear_progress(conn, channel_id: int, episode_id: str | None = None) -> None:
    """Forget one resume point, or (``episode_id=None`` on a series) all of them."""
    if episode_id is None:
        conn.execute("DELETE FROM watch_progress WHERE channel_id=?", (channel_id,))
    else:
        conn.execute("DELETE FROM watch_progress WHERE channel_id=? AND episode_id=?",
                     (channel_id, episode_id))


def get_progress(conn, channel_id: int, episode_id: str | None = "") -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM watch_progress WHERE channel_id=? AND episode_id=?",
                        (channel_id, episode_id or "")).fetchone()


def series_progress(conn, channel_id: int) -> dict[str, sqlite3.Row]:
    """``{episode_id: progress row}`` for every episode of a series with saved state."""
    return {r["episode_id"]: r for r in conn.execute(
        "SELECT * FROM watch_progress WHERE channel_id=? AND episode_id != ''", (channel_id,))}


def resume_position(row) -> float:
    """Seconds to resume from, or 0 when there is nothing worth resuming."""
    if row is None or row["watched"] or row["position"] < MIN_RESUME_S:
        return 0.0
    return float(row["position"])


def continue_watching(conn, stream_type: str, limit: int = 60) -> list[sqlite3.Row]:
    """Movies / series with an unfinished resume point, most recently watched first."""
    return conn.execute(
        """SELECT c.* FROM channels c
           JOIN (SELECT channel_id, MAX(updated_at) AS t FROM watch_progress
                 WHERE watched=0 AND position >= ? GROUP BY channel_id) p ON p.channel_id = c.id
           WHERE c.stream_type=? AND c.hidden=0 ORDER BY p.t DESC LIMIT ?""",
        (MIN_RESUME_S, stream_type, limit),
    ).fetchall()


# --------------------------------------------------------------------------- #
# EPG
# --------------------------------------------------------------------------- #

EPG_UPSERT = """
INSERT INTO epg_programs (channel_epg_id, title, description, start_ts, end_ts)
VALUES (?,?,?,?,?)
ON CONFLICT (channel_epg_id, start_ts) DO UPDATE SET
    title=excluded.title, description=excluded.description, end_ts=excluded.end_ts
"""
# Note: ON CONFLICT DO UPDATE (not INSERT OR REPLACE) so the FTS update trigger
# fires; REPLACE's implicit delete skips triggers unless recursive_triggers is on.


def insert_programs(conn, rows: Iterable[tuple[str, str, str | None, int, int]]) -> None:
    """Upsert ``(channel_epg_id, title, description, start_ts, end_ts)`` rows."""
    conn.executemany(EPG_UPSERT, rows)


def prune_programs(conn, before_ts: int | None = None) -> int:
    """Delete programmes that ended before ``before_ts`` (default: now)."""
    cutoff = int(time.time()) if before_ts is None else before_ts
    return conn.execute("DELETE FROM epg_programs WHERE end_ts < ?", (cutoff,)).rowcount


def programs_for_channel(conn, channel_epg_id: str, start_ts: int, end_ts: int) -> list[sqlite3.Row]:
    """Programmes overlapping ``[start_ts, end_ts)`` — uses the composite index."""
    return conn.execute(
        """SELECT * FROM epg_programs
           WHERE channel_epg_id=? AND start_ts < ? AND end_ts > ?
           ORDER BY start_ts""",
        (channel_epg_id, end_ts, start_ts),
    ).fetchall()


def now_and_next(conn, channel_epg_id: str, at_ts: int | None = None) -> list[sqlite3.Row]:
    at = int(time.time()) if at_ts is None else at_ts
    return conn.execute(
        """SELECT * FROM epg_programs
           WHERE channel_epg_id=? AND end_ts > ? ORDER BY start_ts LIMIT 2""",
        (channel_epg_id, at),
    ).fetchall()


# --------------------------------------------------------------------------- #
# Search
# --------------------------------------------------------------------------- #

def fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 prefix query: ``bbc one`` -> ``"bbc"* "one"*``."""
    tokens = [t.replace('"', '""') for t in text.split()]
    return " ".join(f'"{t}"*' for t in tokens if t)


def search_channels(conn, text: str, limit: int = 50,
                    stream_type: str | None = None) -> list[sqlite3.Row]:
    q = fts_query(text)
    if not q:
        return []
    sql = """SELECT c.* FROM channels_fts f JOIN channels c ON c.id = f.rowid
             WHERE channels_fts MATCH ? AND c.hidden = 0"""
    args: list = [q]
    if stream_type:
        sql += " AND c.stream_type = ?"
        args.append(stream_type)
    sql += " ORDER BY bm25(channels_fts), c.position LIMIT ?"
    args.append(limit)
    return conn.execute(sql, args).fetchall()


def search_programs(conn, text: str, limit: int = 50,
                    from_ts: int | None = None) -> list[sqlite3.Row]:
    q = fts_query(text)
    if not q:
        return []
    cutoff = int(time.time()) if from_ts is None else from_ts
    return conn.execute(
        """SELECT p.* FROM epg_fts f JOIN epg_programs p ON p.id = f.rowid
           WHERE epg_fts MATCH ? AND p.end_ts > ?
           ORDER BY bm25(epg_fts, 10.0, 1.0), p.start_ts LIMIT ?""",
        (q, cutoff, limit),
    ).fetchall()
