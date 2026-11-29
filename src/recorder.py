"""Records live channels to disk with ffmpeg (stream copy, no re-encoding).

Each recording is its own ``ffmpeg`` process, independent of what the player is
showing — note that it opens a second connection to the provider, which some
plans don't allow. Recordings only run while xStreamLab is open; :meth:`tick`
(called every few seconds from the main loop) starts scheduled ones, stops
finished ones and notices processes that died.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

from . import db
from . import parsers

log = logging.getLogger(__name__)

PRE_PAD_S = 60        # start a minute early …
POST_PAD_S = 120      # … and keep going two minutes after the programme ends


def default_dir() -> str:
    videos = Path.home() / "Videos"
    return str((videos if videos.is_dir() else Path.home()) / "xStreamLab")


def _safe(text: str) -> str:
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", text).strip()
    return re.sub(r"\s+", " ", text)[:80] or "recording"


def file_name(channel_name: str, title: str, start_ts: int) -> str:
    stamp = time.strftime("%Y-%m-%d %H%M", time.localtime(start_ts))
    return f"{_safe(title)} - {_safe(channel_name)} - {stamp}.ts"


def ffmpeg_cmd(url: str, path: str, duration_s: int | None = None) -> list[str]:
    url, headers = parsers.split_stream_headers(url)      # per-stream headers from the playlist
    ua = next((v for k, v in headers.items() if k.lower() == "user-agent"), parsers.USER_AGENT)
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-user_agent", ua]
    other = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
    if other:
        cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in other.items())]
    if url.startswith("http"):
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    cmd += ["-i", url, "-map", "0:v?", "-map", "0:a?", "-map", "0:s?", "-c", "copy",
            "-f", "mpegts"]
    if duration_s:
        cmd += ["-t", str(int(duration_s))]
    return cmd + [path]


class Recorder:
    def __init__(self, conn, get_dir, on_change=None):
        self.conn = conn
        self._get_dir = get_dir            # () -> folder (setting, may change)
        self._on_change = on_change        # (message) -> None, for toasts / UI refresh
        self.active: dict[int, subprocess.Popen] = {}
        # Anything left "recording" by a crash or a closed app is over.
        for r in conn.execute("SELECT * FROM recordings WHERE status='recording'").fetchall():
            ok = r["path"] and os.path.exists(r["path"]) and os.path.getsize(r["path"]) > 0
            db.set_recording_status(conn, r["id"], "done" if ok else "failed",
                                    error=None if ok else "Interrupted")

    @staticmethod
    def available() -> bool:
        return shutil.which("ffmpeg") is not None

    def _notify(self, msg: str):
        log.info("recorder: %s", msg)
        if self._on_change:
            self._on_change(msg)

    def tick(self) -> None:
        now = int(time.time())
        db.expire_missed_recordings(self.conn, now)
        for r in db.recordings_to_start(self.conn, now, PRE_PAD_S):
            self._start(r)
        for rec_id, proc in list(self.active.items()):
            r = db.get_recording(self.conn, rec_id)
            if r is None or r["status"] != "recording":
                self._kill(rec_id)
                continue
            code = proc.poll()
            if code is None:
                if now >= r["end_ts"] + POST_PAD_S:
                    self._kill(rec_id)
                    db.set_recording_status(self.conn, rec_id, "done")
                    self._notify(f'Recorded: {r["title"]}')
                continue
            del self.active[rec_id]
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace").strip()
            size = os.path.getsize(r["path"]) if r["path"] and os.path.exists(r["path"]) else 0
            if now >= r["end_ts"] or (code == 0 and size):
                db.set_recording_status(self.conn, rec_id, "done")
                self._notify(f'Recorded: {r["title"]}')
            else:
                db.set_recording_status(self.conn, rec_id, "failed" if not size else "done",
                                        error=(err.splitlines() or [f"ffmpeg exited ({code})"])[-1][:300])
                self._notify(f'Recording stopped early: {r["title"]}')

    def _start(self, r) -> None:
        if not self.available():
            db.set_recording_status(self.conn, r["id"], "failed", error="ffmpeg is not installed")
            self._notify("Can't record: ffmpeg is not installed")
            return
        ch = db.get_channel(self.conn, r["channel_id"]) if r["channel_id"] else None
        if ch is None or not ch["stream_url"]:
            db.set_recording_status(self.conn, r["id"], "failed", error="Channel no longer exists")
            return
        folder = Path(os.path.expanduser(self._get_dir() or default_dir()))
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            db.set_recording_status(self.conn, r["id"], "failed", error=f"Folder: {e}")
            self._notify(f"Can't record to {folder}: {e.strerror}")
            return
        path = str(folder / file_name(r["channel_name"], r["title"], max(r["start_ts"], int(time.time()))))
        try:
            url = parsers.resolve_url(self.conn, ch["stream_url"])   # Stalker: fresh portal link
        except Exception as e:  # portal unreachable / refused
            db.set_recording_status(self.conn, r["id"], "failed", error=f"Portal: {e}")
            self._notify(f'Recording failed: {r["title"]}')
            return
        try:
            proc = subprocess.Popen(ffmpeg_cmd(url, path), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    start_new_session=True)
        except OSError as e:
            db.set_recording_status(self.conn, r["id"], "failed", error=str(e))
            return
        self.active[r["id"]] = proc
        db.set_recording_status(self.conn, r["id"], "recording", path=path)
        self._notify(f'Recording: {r["title"]}')

    def stop(self, rec_id: int) -> None:
        """Stop an active recording now (keeps the file) or cancel a scheduled one."""
        r = db.get_recording(self.conn, rec_id)
        if r is None:
            return
        if r["status"] == "recording":
            self._kill(rec_id)
            db.set_recording_end(self.conn, rec_id, int(time.time()))
            db.set_recording_status(self.conn, rec_id, "done")
        elif r["status"] == "scheduled":
            db.set_recording_status(self.conn, rec_id, "cancelled")

    def _kill(self, rec_id: int) -> None:
        proc = self.active.pop(rec_id, None)
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.send_signal(signal.SIGINT)      # lets ffmpeg finish the file cleanly
            proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            proc.kill()

    def shutdown(self) -> None:
        for rec_id in list(self.active):
            self._kill(rec_id)
            r = db.get_recording(self.conn, rec_id)
            if r is not None and r["status"] == "recording":
                db.set_recording_end(self.conn, rec_id, int(time.time()))
                db.set_recording_status(self.conn, rec_id, "done")
