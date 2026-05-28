"""Disk-space watchdog for 24/7 operation.

Walks a fixed set of paths on a schedule, alerts via `notify.py` when
any of three things happens:

1. **Root filesystem free space drops below a threshold.** Default 5 GB.
   This is the load-bearing check — once the disk is full, EVERY
   service starts failing in surprising ways (logs can't write, SQLite
   can't insert, Chrome can't cache).

2. **A specific directory grows past its budget.** Each watched path
   has its own budget (e.g., logs/ at 5 GB, .browser-profile/ at 15 GB,
   ~/Library/Logs at 1 GB). Useful for early warning BEFORE the root
   FS fills.

3. **A specific file balloons past a per-file budget.** Catches the
   case where one stderr.log grows unboundedly while everything else
   is fine.

Designed to run as its own launchd service alongside the OBS heartbeat.
~5MB resident, runs once every N minutes (default 10), then sleeps.

Uses the shared `showrunner.notify` module so alerts go to the same
Slack/Discord webhooks the rest of the show uses. Same rate-limiter
prevents alert floods if disk stays full for hours.

Env vars (all optional — sensible defaults):

  SLACK_WEBHOOK_URL              — pipes through notify.py
  DISCORD_WEBHOOK_URL            — pipes through notify.py
  SHOWRUNNER_NOTIFY_MACOS=1      — macOS popups (off by default)

  DISK_WATCHDOG_INTERVAL_SEC     — default 600 (10 min)
  DISK_WATCHDOG_FREE_MIN_GB      — default 5  (root FS free)
  DISK_WATCHDOG_LOG_PATH         — default ~/.heygen-stream/disk_watchdog.log

  DISK_WATCHDOG_REPO_ROOT        — default $HOME/Desktop/live-streamer
                                   (the live-streamer repo we watch)

  Per-directory budgets (in GB, set to 0 to disable that specific check):
  DISK_WATCHDOG_LOGS_BUDGET_GB           default 5
  DISK_WATCHDOG_BROWSER_PROFILE_BUDGET_GB default 15
  DISK_WATCHDOG_STATE_BUDGET_GB          default 1
  DISK_WATCHDOG_LAUNCHD_LOGS_BUDGET_GB   default 1

  Per-file budgets:
  DISK_WATCHDOG_LAUNCHD_FILE_BUDGET_MB    default 500
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Allow running as a standalone script from the repo root (uses uv) OR
# under launchd (where the showrunner package is on PATH via the plist).
# This sys.path hack lets us import notify regardless.
_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (_REPO_ROOT, _REPO_ROOT / "showrunner"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from showrunner.notify import Notifier, Severity  # noqa: E402

logger = logging.getLogger("disk_watchdog")


# ─── Config ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WatchTarget:
    """One directory or file to monitor against a budget."""

    label: str            # human-readable name for the alert
    path: Path            # absolute path to watch
    budget_bytes: int     # if total exceeds this → alert
    is_file: bool = False  # True for single-file checks (vs recursive dir)


@dataclass(frozen=True)
class Config:
    interval_sec: float
    free_min_bytes: int
    repo_root: Path
    targets: tuple[WatchTarget, ...]
    log_path: Path

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ.get
        repo_root = Path(
            env("DISK_WATCHDOG_REPO_ROOT", str(Path.home() / "Desktop" / "live-streamer"))
        ).resolve()
        home_logs = Path.home() / "Library" / "Logs"

        # Each budget is in GB (or MB for the per-file). 0 disables that target.
        def _gb_target(label: str, env_var: str, default_gb: int, path: Path) -> WatchTarget | None:
            gb = int(env(env_var, str(default_gb)))
            if gb <= 0:
                return None
            return WatchTarget(label, path, gb * 1024**3)

        def _mb_target(label: str, env_var: str, default_mb: int, path: Path) -> WatchTarget | None:
            mb = int(env(env_var, str(default_mb)))
            if mb <= 0:
                return None
            return WatchTarget(label, path, mb * 1024**2, is_file=True)

        candidates = [
            _gb_target(
                "logs/ (showrunner log archives)",
                "DISK_WATCHDOG_LOGS_BUDGET_GB", 5,
                repo_root / "logs",
            ),
            _gb_target(
                ".browser-profile/ (Chrome user data)",
                "DISK_WATCHDOG_BROWSER_PROFILE_BUDGET_GB", 15,
                repo_root / ".browser-profile",
            ),
            _gb_target(
                "state/ (SQLite + WAL)",
                "DISK_WATCHDOG_STATE_BUDGET_GB", 1,
                repo_root / "state",
            ),
            _gb_target(
                "~/Library/Logs (launchd stdout/stderr)",
                "DISK_WATCHDOG_LAUNCHD_LOGS_BUDGET_GB", 1,
                home_logs,
            ),
            _mb_target(
                "heygen-stream-showrunner.stderr.log",
                "DISK_WATCHDOG_LAUNCHD_FILE_BUDGET_MB", 500,
                home_logs / "heygen-stream-showrunner.stderr.log",
            ),
            _mb_target(
                "heygen-stream-m1.stderr.log",
                "DISK_WATCHDOG_LAUNCHD_FILE_BUDGET_MB", 500,
                home_logs / "heygen-stream-m1.stderr.log",
            ),
        ]
        # Drop the targets the user disabled (set their budget to 0).
        targets = tuple(t for t in candidates if t is not None)

        return cls(
            interval_sec=float(env("DISK_WATCHDOG_INTERVAL_SEC", "600")),
            free_min_bytes=int(env("DISK_WATCHDOG_FREE_MIN_GB", "5")) * 1024**3,
            repo_root=repo_root,
            targets=targets,
            log_path=Path(
                env("DISK_WATCHDOG_LOG_PATH",
                    str(Path.home() / ".heygen-stream" / "disk_watchdog.log"))
            ),
        )


# ─── Size helpers ────────────────────────────────────────────────────


def _path_size_bytes(path: Path) -> int:
    """Total bytes of `path`. Files return their size; directories
    return the recursive sum. Missing paths return 0. Never raises —
    disk-walk errors (permission denied, etc.) are skipped silently."""
    try:
        if not path.exists():
            return 0
        if path.is_file():
            return path.stat().st_size
        total = 0
        for entry in path.rglob("*"):
            try:
                if entry.is_file() and not entry.is_symlink():
                    total += entry.stat().st_size
            except (OSError, FileNotFoundError):
                # A file disappeared between rglob and stat — common in
                # /tmp / cache dirs. Skip and continue.
                continue
        return total
    except OSError:
        return 0


def _free_bytes(path: Path = Path("/")) -> int:
    """Free bytes on the filesystem containing `path`. Defaults to root."""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return -1


def _fmt_bytes(n: int) -> str:
    """Human-readable byte count (e.g., '4.2 GB', '512 MB')."""
    if n < 0:
        return "?"
    if n < 1024**2:
        return f"{n / 1024:.1f} KB"
    if n < 1024**3:
        return f"{n / 1024**2:.1f} MB"
    return f"{n / 1024**3:.2f} GB"


# ─── Watchdog loop ───────────────────────────────────────────────────


@dataclass
class _AlertedState:
    """Tracks which targets are currently over-budget so we don't alert
    on every tick. Cleared per-target when the target returns below
    budget (so a subsequent re-cross fires fresh)."""

    over_budget: set[str] = field(default_factory=set)
    free_low: bool = False


def _check_once(cfg: Config, notifier: Notifier, state: _AlertedState) -> None:
    """One tick: check free space + each watched target."""
    # 1. Root FS free space.
    free = _free_bytes()
    if 0 <= free < cfg.free_min_bytes:
        if not state.free_low:
            notifier.alert(
                kind="disk_watchdog_free_low",
                title=f"Disk free dropped below {_fmt_bytes(cfg.free_min_bytes)}",
                body=(
                    f"Root filesystem has only {_fmt_bytes(free)} free. "
                    f"Once disk fills, log writes / SQLite inserts / Chrome "
                    f"caches all start failing in surprising ways. Clear "
                    f"space NOW (typical wins: rm logs/live-run-archived-* "
                    f"older than 3 days, clear .browser-profile/Default/Cache)."
                ),
                severity=Severity.ERROR,
                fields={
                    "free_bytes": free,
                    "free_human": _fmt_bytes(free),
                    "threshold_human": _fmt_bytes(cfg.free_min_bytes),
                },
            )
            state.free_low = True
        # Log every tick at WARNING regardless of alert dedupe.
        logger.warning(
            "disk_watchdog.free_low free=%s threshold=%s",
            _fmt_bytes(free), _fmt_bytes(cfg.free_min_bytes),
        )
    else:
        if state.free_low:
            # Recovered — clear the dedupe so we'd alert again if it dropped.
            notifier.alert(
                kind="disk_watchdog_free_recovered",
                title="Disk free recovered above threshold",
                body=f"Free space is now {_fmt_bytes(free)} (was below {_fmt_bytes(cfg.free_min_bytes)}).",
                severity=Severity.INFO,
                fields={"free_human": _fmt_bytes(free)},
            )
            state.free_low = False

    # 2. Per-target budgets.
    for target in cfg.targets:
        size = _path_size_bytes(target.path)
        if size > target.budget_bytes:
            if target.label not in state.over_budget:
                notifier.alert(
                    kind=f"disk_watchdog_over_budget",
                    title=f"{target.label} over budget",
                    body=(
                        f"{target.path} is {_fmt_bytes(size)} "
                        f"(budget: {_fmt_bytes(target.budget_bytes)}). "
                        f"Consider clearing or rotating."
                    ),
                    severity=Severity.WARNING,
                    fields={
                        "path": str(target.path),
                        "size_human": _fmt_bytes(size),
                        "budget_human": _fmt_bytes(target.budget_bytes),
                    },
                )
                state.over_budget.add(target.label)
            logger.warning(
                "disk_watchdog.over_budget label=%r path=%s size=%s budget=%s",
                target.label, target.path, _fmt_bytes(size),
                _fmt_bytes(target.budget_bytes),
            )
        else:
            if target.label in state.over_budget:
                # Recovered.
                notifier.alert(
                    kind="disk_watchdog_recovered",
                    title=f"{target.label} back under budget",
                    body=f"Now {_fmt_bytes(size)} (budget: {_fmt_bytes(target.budget_bytes)}).",
                    severity=Severity.INFO,
                    fields={
                        "path": str(target.path),
                        "size_human": _fmt_bytes(size),
                    },
                )
                state.over_budget.discard(target.label)
            logger.info(
                "disk_watchdog.ok label=%r size=%s budget=%s",
                target.label, _fmt_bytes(size),
                _fmt_bytes(target.budget_bytes),
            )


async def watchdog_loop(cfg: Config) -> None:
    """Run forever. Each tick: check, sleep, repeat. Designed for SIGTERM
    shutdown via launchd."""
    notifier = Notifier.from_env()
    state = _AlertedState()
    logger.info(
        "disk_watchdog.start interval_sec=%.0f free_min=%s targets=%s",
        cfg.interval_sec, _fmt_bytes(cfg.free_min_bytes),
        [t.label for t in cfg.targets],
    )

    while True:
        try:
            _check_once(cfg, notifier, state)
        except Exception as e:  # noqa: BLE001 - never crash the watchdog itself
            logger.exception("disk_watchdog.check_failed err=%s", str(e)[:200])
        await asyncio.sleep(cfg.interval_sec)


def _setup_logging(log_path: Path) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            from logging.handlers import TimedRotatingFileHandler
            handlers.append(TimedRotatingFileHandler(
                str(log_path), when="midnight", backupCount=7,
            ))
        except OSError:
            pass  # stdout is enough
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
    )


def main() -> int:
    cfg = Config.from_env()
    _setup_logging(cfg.log_path)
    try:
        asyncio.run(watchdog_loop(cfg))
        return 0
    except KeyboardInterrupt:
        logger.info("disk_watchdog.interrupted")
        return 0
    except Exception as e:  # noqa: BLE001
        logger.exception("disk_watchdog.crashed err=%s", str(e)[:200])
        return 1


if __name__ == "__main__":
    sys.exit(main())
