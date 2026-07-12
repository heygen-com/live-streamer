"""SLO writer — the judgment layer over the observability DB.

Phase 3 of docs/OBSERVABILITY_DESIGN.md. Every ~60 s it:

1. Materializes ONE `minute_health` row — the per-minute SLI: was the show
   viewer-good this minute, and if not, which component is to blame. Sources:
   M1 /healthz (live session), the sampler's player samples (clock actually
   advancing — the anti-zombie signal), station_sampler's obs/twitch samples.
2. Evaluates multi-window burn rates (Google SRE workbook): with a 99.5%/30d
   availability SLO the error budget is 0.5%; a 14.4x burn (page) means
   >7.2% bad minutes over BOTH the last hour and the last 5 minutes. A slow
   1x burn over 3 days opens a ticket-severity alert once a day.
3. Credit sentinel: scans the tail of M1's log for the EXACT string
   `402 insufficient_credit` (a bare '402' also matches millisecond
   timestamps — HANDOFF §8 trap). Any hit in the last ~3 minutes pages
   immediately. This is the alert that was missing during the 38-hour
   Jul 8-9 blackout (3,659 consecutive 402s, zero pages).

Alerts go to $DISCORD_WEBHOOK_URL (same sink the rest of the stack uses);
cooldowns live in the DB `_meta` table so restarts don't re-page. Fail-soft
everywhere: a broken input means a NULL field, never a crash.
"""

from __future__ import annotations

import calendar
import json
import logging
import logging.handlers
import os
import re
import sqlite3
import time
import urllib.request
from pathlib import Path

logger = logging.getLogger("slo_writer")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DB_PATH = _REPO_ROOT / "state" / "observability.sqlite"
_M1_LOG = Path.home() / "Library" / "Logs" / "heygen-stream-m1.stdout.log"
_HEALTHZ = "http://127.0.0.1:8765/healthz"

_SLO_BUDGET = 0.005                 # 99.5%/30d availability
_PAGE_BURN = 14.4                   # SRE-workbook fast burn → page
_PAGE_FRAC = _SLO_BUDGET * _PAGE_BURN   # 7.2% bad minutes
_TICKET_FRAC = _SLO_BUDGET          # 1x burn over 3d → ticket
_CREDIT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\S*\s.*402 insufficient_credit")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts_utc     REAL NOT NULL,
    session_id TEXT,
    kind       TEXT NOT NULL,
    attrs      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS smp ON samples(kind, ts_utc);

CREATE TABLE IF NOT EXISTS minute_health (
    minute_utc      INTEGER PRIMARY KEY,
    session_id      TEXT,
    live            INTEGER,
    speaking        INTEGER,
    clock_advancing INTEGER,
    obs_streaming   INTEGER,
    twitch_live     INTEGER,
    good            INTEGER,
    fault           TEXT
);
CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _connect() -> sqlite3.Connection:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_DB_PATH), isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(_SCHEMA)
    return conn


def _healthz() -> dict | None:
    try:
        with urllib.request.urlopen(_HEALTHZ, timeout=3) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — M1 down IS a data point
        return None


def _latest_samples(conn: sqlite3.Connection, kind: str, *, n: int = 2, max_age_sec: float = 180.0):
    rows = conn.execute(
        "SELECT ts_utc, session_id, attrs FROM samples WHERE kind = ? AND ts_utc > ? ORDER BY ts_utc DESC LIMIT ?",
        (kind, time.time() - max_age_sec, n),
    ).fetchall()
    return [(ts, sid, json.loads(attrs)) for ts, sid, attrs in rows]


def _notify(title: str, body: str) -> None:
    url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not url:
        logger.info("notify.skipped reason=no_webhook title=%s", title[:80])
        return
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"content": f"**{title}**\n{body}"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3):
            pass
        logger.info("notify.sent title=%s", title[:80])
    except Exception as e:  # noqa: BLE001
        logger.warning("notify.failed title=%s error=%s", title[:80], str(e)[:160])


def _cooldown_ok(conn: sqlite3.Connection, key: str, period_sec: float) -> bool:
    row = conn.execute("SELECT value FROM _meta WHERE key = ?", (f"cooldown:{key}",)).fetchone()
    if row is not None:
        try:
            if time.time() - float(row[0]) < period_sec:
                return False
        except ValueError:
            pass
    conn.execute(
        "INSERT OR REPLACE INTO _meta (key, value) VALUES (?, ?)",
        (f"cooldown:{key}", str(time.time())),
    )
    return True


def _tail_m1_log(max_bytes: int = 262144) -> list[str]:
    try:
        with _M1_LOG.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            return f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _credit_sentinel(conn: sqlite3.Connection) -> bool:
    """True if a genuine `402 insufficient_credit` hit M1's log in the last
    ~3 minutes (M1 log timestamps are UTC)."""
    cutoff = time.time() - 180.0
    for line in reversed(_tail_m1_log()):
        m = _CREDIT_RE.match(line)
        if not m:
            continue
        try:
            # M1 log timestamps are UTC → timegm, NOT mktime-timezone (that
            # pair is off by the DST hour on this PDT machine).
            hit = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            continue
        if hit >= cutoff:
            if _cooldown_ok(conn, "credit_402", 1800.0):
                _notify(
                    "🚨 HeyGen credits exhausted (402)",
                    f"M1 is receiving `402 insufficient_credit` — the stream is (or is about to go) dark.\n"
                    f"Top up gift-quota for space `ab230132...` then `launchctl kickstart -k gui/$(id -u)/com.heygen.livestream.m1`.\n"
                    f"Log line: `{line[:180]}`",
                )
            return True
        break  # newest matching line is already too old
    return False


def _write_minute(conn: sqlite3.Connection) -> None:
    minute = int(time.time() // 60)
    hz = _healthz()
    current = (hz or {}).get("current") or {}
    session_id = current.get("stream_id")
    live = bool(hz) and current.get("status") == "streaming"

    players = _latest_samples(conn, "player", n=3)
    cts = [p[2].get("ct") for p in players if isinstance(p[2].get("ct"), (int, float))]
    clock_advancing = len(cts) >= 2 and abs(cts[0] - cts[-1]) > 0.5
    if session_id is None and players:
        session_id = players[0][1]

    # Dead-edge detection (2026-07-12): when the backend abort-kills the
    # render ~90 s in (quota-hold denial), the KVS live edge never advances
    # but the player REPLAYS the stale tail on a recover loop — the clock
    # "advances", fooling the SLI (13 h of dead air scored ~75% good). A
    # session whose media clock is far behind its wall age has no fresh
    # content, whatever the clock is doing.
    age_sec = current.get("age_sec")
    dead_edge = (
        live
        and isinstance(age_sec, (int, float)) and age_sec > 300
        and bool(cts) and cts[0] < age_sec - 300
    )

    obs_rows = _latest_samples(conn, "obs", n=1, max_age_sec=120.0)
    obs_streaming = None
    if obs_rows:
        a = obs_rows[0][2]
        obs_streaming = bool(a.get("reachable")) and bool(a.get("output_active"))

    tw_rows = _latest_samples(conn, "twitch", n=1, max_age_sec=240.0)
    twitch_live = tw_rows[0][2].get("live") if tw_rows else None

    credit_hot = _credit_sentinel(conn)

    good = (
        live and clock_advancing and not dead_edge
        and obs_streaming is not False and twitch_live is not False
    )
    fault = None
    if not good:
        if credit_hot:
            fault = "credits"
        elif hz is None:
            fault = "m1"
        elif obs_streaming is False:
            fault = "obs"
        elif not live:
            fault = "heygen"
        elif dead_edge:
            fault = "heygen_render_dead"  # render aborted, player looping stale tail
        elif not clock_advancing:
            fault = "heygen_gpu"   # streaming-but-frozen = the zombie signature
        else:
            fault = "unknown"

    conn.execute(
        """
        INSERT OR REPLACE INTO minute_health
            (minute_utc, session_id, live, speaking, clock_advancing, obs_streaming, twitch_live, good, fault)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            minute, session_id, int(live), int(clock_advancing), int(clock_advancing),
            None if obs_streaming is None else int(obs_streaming),
            None if twitch_live is None else int(bool(twitch_live)),
            int(good), fault,
        ),
    )


def _frac_bad(conn: sqlite3.Connection, window_min: int) -> tuple[float, int, str | None]:
    now_min = int(time.time() // 60)
    rows = conn.execute(
        "SELECT COUNT(*), SUM(good = 0) FROM minute_health WHERE minute_utc > ?",
        (now_min - window_min,),
    ).fetchone()
    total, bad = rows[0] or 0, rows[1] or 0
    top = conn.execute(
        "SELECT fault, COUNT(*) c FROM minute_health WHERE minute_utc > ? AND good = 0 GROUP BY fault ORDER BY c DESC LIMIT 1",
        (now_min - window_min,),
    ).fetchone()
    return (bad / total if total else 0.0), bad, (top[0] if top else None)


def _burn_rate_alerts(conn: sqlite3.Connection) -> None:
    frac_5m, bad_5m, fault_5m = _frac_bad(conn, 5)
    frac_1h, bad_1h, fault_1h = _frac_bad(conn, 60)
    if frac_5m > _PAGE_FRAC and frac_1h > _PAGE_FRAC and bad_1h >= 5:
        if _cooldown_ok(conn, "fast_burn", 1800.0):
            _notify(
                "🔥 Stream SLO fast burn — page",
                f"Bad minutes: {bad_5m}/5 (last 5m), {bad_1h}/60 (last 1h) — burn > {_PAGE_BURN}x on the 99.5% SLO.\n"
                f"Dominant fault: `{fault_1h or fault_5m or 'unknown'}`. "
                f"Triage order: HANDOFF.md §11 (dark → credits → GPU → zombie → OBS → desync).",
            )
    frac_3d, bad_3d, fault_3d = _frac_bad(conn, 3 * 24 * 60)
    if frac_3d > _TICKET_FRAC and bad_3d >= 20:
        if _cooldown_ok(conn, "slow_burn", 86400.0):
            _notify(
                "📉 Stream SLO slow burn — ticket",
                f"{bad_3d} bad minutes over the last 3 days ({frac_3d:.2%} > {_TICKET_FRAC:.1%} budget). "
                f"Dominant fault: `{fault_3d or 'unknown'}`. Worth a look before it becomes a page.",
            )


def main() -> None:
    log_path = Path.home() / ".heygen-stream" / "slo_writer.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.TimedRotatingFileHandler(log_path, when="midnight", backupCount=7)
    logging.basicConfig(
        level="INFO",
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[handler, logging.StreamHandler()],
    )
    # Secrets fallback: same .env the stack uses (real env wins).
    for env_file in (_REPO_ROOT / ".env", _REPO_ROOT / "stream_orchestrator" / ".env"):
        try:
            if env_file.exists():
                for line in env_file.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, _, v = line.partition("=")
                        os.environ.setdefault(k.strip(), v.strip().strip("'\""))
        except OSError:
            pass
    conn = _connect()
    logger.info("slo_writer.start db=%s webhook=%s", _DB_PATH, "on" if os.environ.get("DISCORD_WEBHOOK_URL") else "OFF")
    while True:
        started = time.monotonic()
        try:
            _write_minute(conn)
            _burn_rate_alerts(conn)
        except Exception as e:  # noqa: BLE001 — the judge must outlive its inputs
            logger.warning("tick_failed error=%s", str(e)[:200])
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            conn = _connect()
        time.sleep(max(5.0, 60.0 - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
