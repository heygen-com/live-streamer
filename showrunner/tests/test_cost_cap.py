"""Tests for showrunner.cost_cap — Anthropic token spend tracker.

Pins:
- `record_usage()` accumulates tokens and persists to disk
- The daily counter resets at UTC midnight (configurable for tests)
- `should_block()` returns True only once tokens_today >= daily_cap
- A warning alert fires once at 80% of the cap
- A blocking alert fires once when the cap is crossed
- Persistence survives a fresh CostCap construction
- Corrupted state file resets the counter (doesn't crash)
- Cost cap can be disabled entirely (no env, no constructor cap)
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from showrunner.cost_cap import CostCap


class _RecordingNotifier:
    """Test double — captures alerts for assertion."""

    def __init__(self) -> None:
        self.alerts: list[dict] = []

    def alert(self, **kw) -> None:
        self.alerts.append(kw)


def _today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ─── basic counting ─────────────────────────────────────────────────


def test_record_usage_accumulates_tokens(tmp_path: Path) -> None:
    cap = CostCap(state_path=tmp_path / "cost.json", daily_token_cap=10_000)
    cap.record_usage(input_tokens=500, output_tokens=200)
    cap.record_usage(input_tokens=100, output_tokens=50)
    assert cap.tokens_today == 850


def test_record_usage_persists_across_reconstruction(tmp_path: Path) -> None:
    """A second CostCap pointed at the same state file should read the
    accumulated total — this is the "survives restart" property."""
    p = tmp_path / "cost.json"
    cap1 = CostCap(state_path=p, daily_token_cap=10_000)
    cap1.record_usage(input_tokens=300, output_tokens=100)
    cap2 = CostCap(state_path=p, daily_token_cap=10_000)
    assert cap2.tokens_today == 400


def test_no_state_file_yet_starts_at_zero(tmp_path: Path) -> None:
    cap = CostCap(state_path=tmp_path / "nonexistent.json", daily_token_cap=10_000)
    assert cap.tokens_today == 0


# ─── blocking + warnings ────────────────────────────────────────────


def test_should_block_false_below_cap(tmp_path: Path) -> None:
    cap = CostCap(state_path=tmp_path / "cost.json", daily_token_cap=10_000)
    cap.record_usage(input_tokens=4_000, output_tokens=5_000)
    assert cap.should_block() is False  # 9000 < 10000


def test_should_block_true_at_or_above_cap(tmp_path: Path) -> None:
    cap = CostCap(state_path=tmp_path / "cost.json", daily_token_cap=10_000)
    cap.record_usage(input_tokens=5_000, output_tokens=5_000)
    assert cap.should_block() is True  # 10000 >= 10000


def test_warning_alert_fires_at_80_percent(tmp_path: Path) -> None:
    """At 80% of the cap, a one-shot warning alert fires so the operator
    can intervene before the show stops itself."""
    notifier = _RecordingNotifier()
    cap = CostCap(
        state_path=tmp_path / "cost.json",
        daily_token_cap=10_000,
        notifier=notifier,
    )
    cap.record_usage(input_tokens=4_000, output_tokens=4_100)  # 8100 = 81%
    assert any(a.get("kind") == "cost_cap_warning" for a in notifier.alerts)


def test_warning_alert_fires_only_once_per_day(tmp_path: Path) -> None:
    """Crossing 80% multiple times in a day should not re-alert. The
    flag persists in state."""
    notifier = _RecordingNotifier()
    cap = CostCap(
        state_path=tmp_path / "cost.json",
        daily_token_cap=10_000,
        notifier=notifier,
    )
    cap.record_usage(input_tokens=4_000, output_tokens=4_100)  # 81%
    warnings_after_first = [a for a in notifier.alerts if a.get("kind") == "cost_cap_warning"]
    assert len(warnings_after_first) == 1
    cap.record_usage(input_tokens=100, output_tokens=100)  # still over 80%
    warnings_after_second = [a for a in notifier.alerts if a.get("kind") == "cost_cap_warning"]
    assert len(warnings_after_second) == 1  # no new warning


def test_block_alert_fires_when_cap_crossed(tmp_path: Path) -> None:
    notifier = _RecordingNotifier()
    cap = CostCap(
        state_path=tmp_path / "cost.json",
        daily_token_cap=10_000,
        notifier=notifier,
    )
    cap.record_usage(input_tokens=5_000, output_tokens=5_500)  # 10500 over cap
    assert any(a.get("kind") == "cost_cap_hit" for a in notifier.alerts)


def test_block_alert_fires_only_once_per_day(tmp_path: Path) -> None:
    notifier = _RecordingNotifier()
    cap = CostCap(
        state_path=tmp_path / "cost.json",
        daily_token_cap=10_000,
        notifier=notifier,
    )
    cap.record_usage(input_tokens=5_000, output_tokens=5_500)  # crosses
    cap.record_usage(input_tokens=100, output_tokens=100)  # still over
    hits = [a for a in notifier.alerts if a.get("kind") == "cost_cap_hit"]
    assert len(hits) == 1


# ─── daily reset ────────────────────────────────────────────────────


def test_daily_reset_clears_counter(tmp_path: Path, monkeypatch) -> None:
    """When the UTC date changes, the counter resets to 0 and alerts
    re-arm. Simulated by monkeypatching the cost_cap's clock."""
    p = tmp_path / "cost.json"
    today = ["2026-05-28"]
    monkeypatch.setattr("showrunner.cost_cap._today_utc", lambda: today[0])

    cap = CostCap(state_path=p, daily_token_cap=10_000)
    cap.record_usage(input_tokens=4_000, output_tokens=3_000)
    assert cap.tokens_today == 7_000

    # Day rolls over.
    today[0] = "2026-05-29"
    cap.record_usage(input_tokens=100, output_tokens=100)
    assert cap.tokens_today == 200  # fresh day, fresh counter


def test_warning_realarm_after_daily_reset(tmp_path: Path, monkeypatch) -> None:
    """After the day rolls over, the 80% warning can fire again (since
    a new day means a fresh cap)."""
    p = tmp_path / "cost.json"
    today = ["2026-05-28"]
    monkeypatch.setattr("showrunner.cost_cap._today_utc", lambda: today[0])

    notifier = _RecordingNotifier()
    cap = CostCap(
        state_path=p, daily_token_cap=10_000, notifier=notifier,
    )
    cap.record_usage(input_tokens=4_000, output_tokens=4_100)  # 81% day 1
    assert sum(1 for a in notifier.alerts if a["kind"] == "cost_cap_warning") == 1

    today[0] = "2026-05-29"
    cap.record_usage(input_tokens=4_000, output_tokens=4_100)  # 81% day 2
    assert sum(1 for a in notifier.alerts if a["kind"] == "cost_cap_warning") == 2


# ─── disabled cap ───────────────────────────────────────────────────


def test_zero_cap_disables_blocking(tmp_path: Path) -> None:
    """`daily_token_cap=0` means 'no cap' — should_block always False,
    no alerts fire. Useful for development."""
    notifier = _RecordingNotifier()
    cap = CostCap(
        state_path=tmp_path / "cost.json",
        daily_token_cap=0,
        notifier=notifier,
    )
    cap.record_usage(input_tokens=999_999, output_tokens=999_999)
    assert cap.should_block() is False
    assert notifier.alerts == []


def test_from_env_reads_cap_and_state_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHOWRUNNER_COST_DAILY_TOKEN_CAP", "50000")
    monkeypatch.setenv("SHOWRUNNER_COST_STATE_PATH", str(tmp_path / "alt.json"))
    cap = CostCap.from_env()
    assert cap.daily_token_cap == 50_000
    assert cap.state_path == tmp_path / "alt.json"


def test_from_env_disabled_when_cap_unset(monkeypatch) -> None:
    monkeypatch.delenv("SHOWRUNNER_COST_DAILY_TOKEN_CAP", raising=False)
    cap = CostCap.from_env()
    assert cap.daily_token_cap == 0  # disabled by default — opt-in only


# ─── robustness ─────────────────────────────────────────────────────


def test_corrupt_state_file_resets_safely(tmp_path: Path) -> None:
    """A corrupt JSON in the state file shouldn't crash startup — log
    the issue and start fresh."""
    p = tmp_path / "cost.json"
    p.write_text("not valid json at all { ]")
    cap = CostCap(state_path=p, daily_token_cap=10_000)
    assert cap.tokens_today == 0  # reset
    # And it should still write correctly on subsequent records.
    cap.record_usage(input_tokens=10, output_tokens=10)
    assert cap.tokens_today == 20


def test_record_usage_never_raises_on_disk_error(tmp_path, monkeypatch) -> None:
    """A disk failure during persistence must NOT crash the caller —
    the show keeps running even if we can't save the counter."""
    p = tmp_path / "cost.json"
    cap = CostCap(state_path=p, daily_token_cap=10_000)
    # Break the write by monkeypatching the persistence write.
    monkeypatch.setattr(
        "showrunner.cost_cap._atomic_write_json",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    # Should not raise.
    cap.record_usage(input_tokens=100, output_tokens=100)


def test_state_file_format_is_human_readable(tmp_path: Path) -> None:
    """The state JSON should be a dict with `date`, `tokens_today`,
    `warned_at_80`, `blocked_at_cap` — readable by hand if the operator
    wants to manually reset/inspect."""
    p = tmp_path / "cost.json"
    cap = CostCap(state_path=p, daily_token_cap=10_000)
    cap.record_usage(input_tokens=100, output_tokens=50)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert "date" in data
    assert "tokens_today" in data
    assert data["tokens_today"] == 150
