"""Station sampler — persists OBS + Twitch health into the observability DB.

Phase 2 of docs/OBSERVABILITY_DESIGN.md. Before this, OBS state existed only
as obs_heartbeat threshold ALERTS — "was OBS actually streaming at 03:14?"
was unanswerable after the fact. This daemon samples:

  every ~10 s → samples kind='obs':   output_active, reconnecting, congestion,
                and the THREE frame-loss counters OBS distinguishes (render-
                missed / encode-skipped / network-dropped — different root
                causes, logged separately, as per-interval deltas), fps, cpu.
  every ~60 s → samples kind='twitch': live + viewer_count via Helix
                Get Streams (skipped unless TWITCH_CLIENT_ID and
                TWITCH_APP_ACCESS_TOKEN are set — OBS congestion/net-dropped
                is the local proxy otherwise).

Writes to state/observability.sqlite over its own WAL connection (M1 owns the
schema; the CREATE here is a safety net for boot ordering). Fail-soft: any
OBS/Twitch/DB error logs and skips the tick — this daemon must never need
babysitting. Run via launchd (com.heygen.livestream.station_sampler.plist).
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sqlite3
import time
import urllib.request
from pathlib import Path

logger = logging.getLogger("station_sampler")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DB_PATH = _REPO_ROOT / "state" / "observability.sqlite"

_SAMPLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts_utc     REAL NOT NULL,
    session_id TEXT,
    kind       TEXT NOT NULL,
    attrs      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS smp ON samples(kind, ts_utc);
"""

_OBS_INTERVAL_SEC = 10.0
_TWITCH_INTERVAL_SEC = 60.0


def _load_dotenv_fallback() -> None:
    """Fill missing env vars from the repo .env (launchd plists don't carry
    secrets; obs_heartbeat gets them from its plist, we read the same source
    of truth the stack uses). Real env always wins."""
    for env_file in (_REPO_ROOT / ".env", _REPO_ROOT / "stream_orchestrator" / ".env"):
        try:
            if not env_file.exists():
                continue
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
        except OSError:
            pass


class _Db:
    def __init__(self, path: Path):
        self._path = path
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._path), isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(_SAMPLES_SCHEMA)
            self._conn = conn
        return self._conn

    def sample(self, kind: str, attrs: dict) -> None:
        try:
            self._connect().execute(
                "INSERT INTO samples (ts_utc, session_id, kind, attrs) VALUES (?, NULL, ?, ?)",
                (time.time(), kind, json.dumps(attrs)),
            )
        except sqlite3.Error as e:
            logger.warning("db.write_failed kind=%s error=%s", kind, str(e)[:160])
            try:
                if self._conn is not None:
                    self._conn.close()
            finally:
                self._conn = None


class _ObsPoller:
    """obsws-python wrapper with lazy (re)connect and counter deltas."""

    def __init__(self) -> None:
        self._client = None
        self._last: dict[str, float] = {}

    def _connect(self):
        if self._client is None:
            import obsws_python as obs  # import here: daemon must boot without OBS up

            self._client = obs.ReqClient(
                host=os.environ.get("OBS_HEARTBEAT_HOST", "127.0.0.1"),
                port=int(os.environ.get("OBS_HEARTBEAT_PORT", "4455")),
                password=os.environ.get("OBS_HEARTBEAT_PASSWORD", ""),
                timeout=5,
            )
        return self._client

    def poll(self) -> dict | None:
        try:
            client = self._connect()
            stats = client.get_stats()
            stream = client.get_stream_status()
        except Exception as e:  # noqa: BLE001 — OBS down/wedged is a data point
            self._client = None
            return {"reachable": False, "error": str(e)[:120]}
        totals = {
            "render_skipped": float(getattr(stats, "render_skipped_frames", 0) or 0),
            "render_total": float(getattr(stats, "render_total_frames", 0) or 0),
            "encode_skipped": float(getattr(stats, "output_skipped_frames", 0) or 0),
            "encode_total": float(getattr(stats, "output_total_frames", 0) or 0),
            "net_dropped": float(getattr(stream, "output_skipped_frames", 0) or 0),
            "net_total": float(getattr(stream, "output_total_frames", 0) or 0),
        }
        deltas = {
            f"d_{k}": max(0.0, v - self._last.get(k, v))  # counter reset → 0, not negative
            for k, v in totals.items()
        }
        self._last = totals
        return {
            "reachable": True,
            "output_active": bool(getattr(stream, "output_active", False)),
            "reconnecting": bool(getattr(stream, "output_reconnecting", False)),
            "congestion": round(float(getattr(stream, "output_congestion", 0.0) or 0.0), 4),
            "output_bytes": int(getattr(stream, "output_bytes", 0) or 0),
            "fps": round(float(getattr(stats, "active_fps", 0.0) or 0.0), 1),
            "avg_render_ms": round(float(getattr(stats, "average_frame_render_time", 0.0) or 0.0), 2),
            "cpu": round(float(getattr(stats, "cpu_usage", 0.0) or 0.0), 1),
            **{k: int(v) for k, v in deltas.items()},
        }


def _poll_twitch() -> dict | None:
    client_id = os.environ.get("TWITCH_CLIENT_ID")
    token = os.environ.get("TWITCH_APP_ACCESS_TOKEN")
    login = os.environ.get("TWITCH_CHANNEL", "heygendev")
    if not client_id or not token:
        return None
    try:
        req = urllib.request.Request(
            f"https://api.twitch.tv/helix/streams?user_login={login}",
            headers={"Client-Id": client_id, "Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8")).get("data") or []
        if data:
            return {"live": True, "viewers": int(data[0].get("viewer_count", 0))}
        return {"live": False, "viewers": 0}
    except Exception as e:  # noqa: BLE001
        return {"live": None, "error": str(e)[:120]}


def main() -> None:
    log_path = Path.home() / ".heygen-stream" / "station_sampler.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.TimedRotatingFileHandler(log_path, when="midnight", backupCount=7)
    logging.basicConfig(
        level="INFO",
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[handler, logging.StreamHandler()],
    )
    _load_dotenv_fallback()
    db = _Db(_DB_PATH)
    obs = _ObsPoller()
    twitch_enabled = bool(os.environ.get("TWITCH_CLIENT_ID") and os.environ.get("TWITCH_APP_ACCESS_TOKEN"))
    logger.info("station_sampler.start db=%s twitch=%s", _DB_PATH, "on" if twitch_enabled else "off (no TWITCH_CLIENT_ID/TWITCH_APP_ACCESS_TOKEN)")
    last_twitch = 0.0
    while True:
        started = time.monotonic()
        snap = obs.poll()
        if snap is not None:
            db.sample("obs", snap)
        if twitch_enabled and time.monotonic() - last_twitch >= _TWITCH_INTERVAL_SEC:
            last_twitch = time.monotonic()
            tw = _poll_twitch()
            if tw is not None:
                db.sample("twitch", tw)
        time.sleep(max(0.5, _OBS_INTERVAL_SEC - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
