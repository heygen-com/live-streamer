"""Tests for scripts/disk_watchdog.py.

Pins the helper-function behavior (size walks, byte formatting, the
once-tick alert dedupe). The full asyncio loop is exercised in the live
service; the unit tests cover the per-tick logic deterministically.

Note: scripts/disk_watchdog.py lives in scripts/, not in the showrunner
package — but we can import it via sys.path manipulation. The module is
written to support this (it does its own sys.path tweak on import).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Add scripts/ to sys.path so we can import disk_watchdog as a module.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import disk_watchdog  # noqa: E402 — placed after sys.path mod


# ─── _fmt_bytes ─────────────────────────────────────────────────────


def test_fmt_bytes_kb_range() -> None:
    assert "KB" in disk_watchdog._fmt_bytes(512)
    assert "KB" in disk_watchdog._fmt_bytes(1024 * 100)


def test_fmt_bytes_mb_range() -> None:
    assert "MB" in disk_watchdog._fmt_bytes(5 * 1024**2)
    assert "MB" in disk_watchdog._fmt_bytes(500 * 1024**2)


def test_fmt_bytes_gb_range() -> None:
    assert "GB" in disk_watchdog._fmt_bytes(2 * 1024**3)
    assert "4.20 GB" == disk_watchdog._fmt_bytes(int(4.2 * 1024**3))


def test_fmt_bytes_negative_returns_question_mark() -> None:
    """Free-bytes returns -1 on stat error; the formatter must handle it."""
    assert disk_watchdog._fmt_bytes(-1) == "?"


# ─── _path_size_bytes ───────────────────────────────────────────────


def test_path_size_bytes_missing_returns_zero(tmp_path: Path) -> None:
    assert disk_watchdog._path_size_bytes(tmp_path / "nonexistent") == 0


def test_path_size_bytes_single_file(tmp_path: Path) -> None:
    f = tmp_path / "x.txt"
    f.write_bytes(b"x" * 1234)
    assert disk_watchdog._path_size_bytes(f) == 1234


def test_path_size_bytes_recursive_directory(tmp_path: Path) -> None:
    """Sums all files in a directory tree recursively."""
    (tmp_path / "a.txt").write_bytes(b"x" * 100)
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.txt").write_bytes(b"x" * 200)
    (sub / "c.txt").write_bytes(b"x" * 300)
    deeper = sub / "deeper"
    deeper.mkdir()
    (deeper / "d.txt").write_bytes(b"x" * 400)
    # 100 + 200 + 300 + 400 = 1000
    assert disk_watchdog._path_size_bytes(tmp_path) == 1000


def test_path_size_bytes_handles_disappearing_file(tmp_path: Path) -> None:
    """A file that vanishes between rglob and stat must not raise.
    Common case: caches that the OS clears mid-walk."""
    (tmp_path / "exists.txt").write_bytes(b"x" * 50)
    # Can't easily test the race; just confirm the path with a real
    # file still works without raising even if other entries are
    # mid-deletion (the try/except inside the function handles it).
    assert disk_watchdog._path_size_bytes(tmp_path) == 50


def test_path_size_bytes_ignores_symlinks(tmp_path: Path) -> None:
    """Symlinks shouldn't be followed — otherwise the watchdog could
    double-count or loop forever on circular links."""
    real = tmp_path / "real.txt"
    real.write_bytes(b"x" * 100)
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    # The function should count `real.txt` once (100 bytes) and skip
    # the symlink because it checks `is_symlink()`.
    assert disk_watchdog._path_size_bytes(tmp_path) == 100


# ─── Config.from_env ────────────────────────────────────────────────


def test_from_env_defaults(monkeypatch) -> None:
    """All env vars unset — should fall back to documented defaults."""
    for var in (
        "DISK_WATCHDOG_INTERVAL_SEC",
        "DISK_WATCHDOG_FREE_MIN_GB",
        "DISK_WATCHDOG_REPO_ROOT",
        "DISK_WATCHDOG_LOGS_BUDGET_GB",
        "DISK_WATCHDOG_BROWSER_PROFILE_BUDGET_GB",
        "DISK_WATCHDOG_STATE_BUDGET_GB",
        "DISK_WATCHDOG_LAUNCHD_LOGS_BUDGET_GB",
        "DISK_WATCHDOG_LAUNCHD_FILE_BUDGET_MB",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = disk_watchdog.Config.from_env()
    assert cfg.interval_sec == 600.0
    assert cfg.free_min_bytes == 5 * 1024**3
    # All six default targets enabled — 4 directory + 2 file.
    assert len(cfg.targets) == 6


def test_from_env_zero_budget_disables_target(monkeypatch) -> None:
    """A budget of 0 should drop that target entirely (so the operator
    can switch off a specific check without editing the plist
    structure)."""
    monkeypatch.setenv("DISK_WATCHDOG_BROWSER_PROFILE_BUDGET_GB", "0")
    cfg = disk_watchdog.Config.from_env()
    labels = {t.label for t in cfg.targets}
    assert ".browser-profile/ (Chrome user data)" not in labels


def test_from_env_custom_interval(monkeypatch) -> None:
    monkeypatch.setenv("DISK_WATCHDOG_INTERVAL_SEC", "300")
    cfg = disk_watchdog.Config.from_env()
    assert cfg.interval_sec == 300.0


def test_from_env_custom_free_threshold(monkeypatch) -> None:
    monkeypatch.setenv("DISK_WATCHDOG_FREE_MIN_GB", "10")
    cfg = disk_watchdog.Config.from_env()
    assert cfg.free_min_bytes == 10 * 1024**3


# ─── _check_once integration ────────────────────────────────────────


class _RecordingNotifier:
    """Test double — captures alert calls without sending anything."""

    def __init__(self) -> None:
        self.alerts: list[dict] = []

    def alert(self, **kw) -> None:
        self.alerts.append(kw)


def test_check_once_alerts_when_target_over_budget(tmp_path: Path, monkeypatch) -> None:
    """A directory bigger than its budget triggers an alert. The state
    flag prevents repeat alerts on subsequent ticks."""
    # Pre-fill a directory above the budget.
    (tmp_path / "big.txt").write_bytes(b"x" * 1000)
    target = disk_watchdog.WatchTarget(
        label="test-dir",
        path=tmp_path,
        budget_bytes=500,  # we have 1000 bytes, budget is 500 → over
    )
    cfg = disk_watchdog.Config(
        interval_sec=60.0,
        free_min_bytes=0,  # disable the free-FS check
        repo_root=tmp_path,
        targets=(target,),
        log_path=tmp_path / "wd.log",
    )
    notifier = _RecordingNotifier()
    state = disk_watchdog._AlertedState()

    disk_watchdog._check_once(cfg, notifier, state)
    assert len(notifier.alerts) == 1
    assert notifier.alerts[0]["kind"] == "disk_watchdog_over_budget"
    assert "test-dir" in notifier.alerts[0]["title"]

    # Second tick — same state — should NOT re-alert (dedupe).
    disk_watchdog._check_once(cfg, notifier, state)
    assert len(notifier.alerts) == 1  # still one


def test_check_once_recovery_clears_state(tmp_path: Path) -> None:
    """When a target drops back below its budget, the recovery alert
    fires once and the dedupe state is cleared so a re-cross would
    alert again."""
    f = tmp_path / "big.txt"
    f.write_bytes(b"x" * 1000)
    target = disk_watchdog.WatchTarget(
        label="test-dir",
        path=tmp_path,
        budget_bytes=500,
    )
    cfg = disk_watchdog.Config(
        interval_sec=60.0,
        free_min_bytes=0,
        repo_root=tmp_path,
        targets=(target,),
        log_path=tmp_path / "wd.log",
    )
    notifier = _RecordingNotifier()
    state = disk_watchdog._AlertedState()

    # Tick 1: over budget → alert.
    disk_watchdog._check_once(cfg, notifier, state)
    assert state.over_budget == {"test-dir"}

    # Shrink the directory below the budget.
    f.write_bytes(b"x" * 100)

    # Tick 2: now under budget → recovery alert + state cleared.
    disk_watchdog._check_once(cfg, notifier, state)
    assert state.over_budget == set()
    assert any(a["kind"] == "disk_watchdog_recovered" for a in notifier.alerts)


def test_check_once_no_alert_when_within_budget(tmp_path: Path) -> None:
    """A target well under its budget should NOT fire any alerts."""
    (tmp_path / "small.txt").write_bytes(b"x" * 50)
    target = disk_watchdog.WatchTarget(
        label="test-dir",
        path=tmp_path,
        budget_bytes=10_000,  # plenty of headroom
    )
    cfg = disk_watchdog.Config(
        interval_sec=60.0,
        free_min_bytes=0,
        repo_root=tmp_path,
        targets=(target,),
        log_path=tmp_path / "wd.log",
    )
    notifier = _RecordingNotifier()
    state = disk_watchdog._AlertedState()

    disk_watchdog._check_once(cfg, notifier, state)
    assert notifier.alerts == []
    assert state.over_budget == set()


def test_check_once_missing_path_is_zero_bytes_not_alert(tmp_path: Path) -> None:
    """A target path that doesn't exist (e.g., .browser-profile before
    first run) reports 0 bytes — well under any budget, no alert."""
    target = disk_watchdog.WatchTarget(
        label="missing-dir",
        path=tmp_path / "nonexistent",
        budget_bytes=1024**3,
    )
    cfg = disk_watchdog.Config(
        interval_sec=60.0,
        free_min_bytes=0,
        repo_root=tmp_path,
        targets=(target,),
        log_path=tmp_path / "wd.log",
    )
    notifier = _RecordingNotifier()
    state = disk_watchdog._AlertedState()

    disk_watchdog._check_once(cfg, notifier, state)
    assert notifier.alerts == []
