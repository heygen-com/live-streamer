"""Restart ledger: durable boot history + rapid-restart detection.

A 6-day unattended run is supervised by launchd, which respawns the
showrunner ~30s after any non-zero exit. That's the right recovery for a
transient crash — but if the same condition recurs immediately (a wedged
browser, a bad seed, HeyGen down), launchd will respawn forever, making no
progress, with nothing surfacing the loop. This ledger records every boot to
a durable JSON file and, when too many boots land inside a short window,
emits a `rapid_restart` alert so the operator sees the crash-loop instead of
discovering a frozen stream hours later.

Mirrors the codebase's state-file discipline (cost_cap / anti_repeat_store):
atomic JSON write, best-effort, never raises into the boot path.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


@dataclass(frozen=True)
class RestartInfo:
    total_boots: int
    recent_in_window: int
    rapid: bool
    # True only on the boot that TRANSITIONS into rapid-restart state (the
    # edge), so callers/tests can tell an alert-worthy crossing from a
    # steady-state rapid loop that should stay quiet.
    crossed_into_rapid: bool = False


class RestartLedger:
    """Append boot timestamps; flag rapid restarts within a window."""

    def __init__(
        self,
        path: str | Path,
        *,
        window_sec: float = 300.0,
        rapid_threshold: int = 3,
        max_history: int = 300,
    ):
        self._path = Path(path)
        self._window_sec = float(window_sec)
        self._rapid_threshold = int(rapid_threshold)
        self._max_history = int(max_history)

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict:
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            return obj if isinstance(obj, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}
        except OSError as e:
            logger.warning("restart_ledger.load_failed path=%s error=%s", self._path, str(e)[:160])
            return {}

    def record_boot(self, *, now: float | None = None, notifier=None) -> RestartInfo:
        """Record one boot. Returns RestartInfo; alerts (best-effort) when the
        boot count inside `window_sec` reaches `rapid_threshold`. Never
        raises — a ledger failure must not block startup."""
        now = float(now) if now is not None else time.time()
        data = self._load()
        boots = [float(t) for t in data.get("boots", []) if isinstance(t, (int, float))]
        boots.append(now)
        boots = boots[-self._max_history:]
        recent = [t for t in boots if now - t <= self._window_sec]
        total = int(data.get("total_boots", 0)) + 1
        rapid = len(recent) >= self._rapid_threshold
        # Alert only on the EDGE into rapid state. The Notifier's cooldown is
        # in-memory and resets on every crash — useless for a crash loop where
        # each boot is a fresh process. Persisting `was_rapid` lets us alert
        # once when the loop STARTS thrashing and stay quiet on every
        # subsequent rapid boot until it recovers and re-enters.
        prev_was_rapid = bool(data.get("was_rapid", False))
        crossed = rapid and not prev_was_rapid

        saved = {"boots": boots, "total_boots": total, "last_boot": now, "was_rapid": rapid}
        if crossed:
            saved["last_rapid_alert_at"] = now
        elif "last_rapid_alert_at" in data:
            saved["last_rapid_alert_at"] = data["last_rapid_alert_at"]
        try:
            _atomic_write_json(self._path, saved)
        except Exception as e:  # noqa: BLE001 - persistence must not crash boot
            logger.warning("restart_ledger.save_failed path=%s error=%s", self._path, str(e)[:160])

        logger.info(
            "restart_ledger.boot total_boots=%s recent_in_window=%s window_sec=%.0f rapid=%s crossed=%s",
            total, len(recent), self._window_sec, rapid, crossed,
        )
        if rapid:
            logger.warning(
                "restart_ledger.rapid_restart recent=%s window_sec=%.0f total_boots=%s crossed=%s",
                len(recent), self._window_sec, total, crossed,
            )
            if crossed and notifier is not None:
                try:
                    from .notify import Severity
                    notifier.alert(
                        kind="rapid_restart",
                        title="Showrunner rapid-restart loop",
                        body=(
                            f"{len(recent)} restarts within {self._window_sec:.0f}s "
                            f"(total boots {total}). The show is likely crash-looping — "
                            f"launchd keeps respawning a process that exits immediately."
                        ),
                        severity=Severity.ERROR,
                        fields={
                            "recent_in_window": len(recent),
                            "window_sec": self._window_sec,
                            "total_boots": total,
                        },
                    )
                except Exception as e:  # noqa: BLE001 - alert must not crash boot
                    logger.warning("restart_ledger.alert_failed error=%s", str(e)[:160])
        return RestartInfo(
            total_boots=total, recent_in_window=len(recent), rapid=rapid,
            crossed_into_rapid=crossed,
        )
