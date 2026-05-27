"""Dedup state: per-user cooldown + per-repo window."""

from __future__ import annotations

from chat_ingester.dedup import DedupConfig, DedupState


def test_first_submission_is_accepted() -> None:
    state = DedupState()
    assert state.check_and_record(
        twitch_user="alice", repo_slug="foo/bar", now=1000.0,
    ) is None


def test_same_user_blocked_by_cooldown() -> None:
    state = DedupState(cfg=DedupConfig(per_user_cooldown_sec=60.0, repo_dedupe_window_sec=300.0))
    state.check_and_record(twitch_user="alice", repo_slug="foo/bar", now=1000.0)
    # 30s later, same user tries again with a DIFFERENT repo.
    reason = state.check_and_record(twitch_user="alice", repo_slug="baz/qux", now=1030.0)
    assert reason is not None
    assert "user_cooldown" in reason


def test_same_user_accepted_after_cooldown_passes() -> None:
    state = DedupState(cfg=DedupConfig(per_user_cooldown_sec=60.0, repo_dedupe_window_sec=300.0))
    state.check_and_record(twitch_user="alice", repo_slug="foo/bar", now=1000.0)
    # 61s later, cooldown has elapsed; different repo so no repo dedupe.
    reason = state.check_and_record(twitch_user="alice", repo_slug="baz/qux", now=1061.0)
    assert reason is None


def test_different_users_independent_cooldowns() -> None:
    state = DedupState(cfg=DedupConfig(per_user_cooldown_sec=60.0))
    state.check_and_record(twitch_user="alice", repo_slug="foo/bar", now=1000.0)
    # Bob submits a different repo a second later — should be accepted.
    reason = state.check_and_record(twitch_user="bob", repo_slug="baz/qux", now=1001.0)
    assert reason is None


def test_same_repo_blocked_within_window_even_from_different_users() -> None:
    state = DedupState(cfg=DedupConfig(per_user_cooldown_sec=60.0, repo_dedupe_window_sec=300.0))
    state.check_and_record(twitch_user="alice", repo_slug="foo/bar", now=1000.0)
    # 120s later (past user cooldown) but inside repo window, Bob
    # submits the same repo — dropped.
    reason = state.check_and_record(twitch_user="bob", repo_slug="foo/bar", now=1120.0)
    assert reason == "repo_recently_submitted"


def test_same_repo_accepted_after_window() -> None:
    state = DedupState(cfg=DedupConfig(per_user_cooldown_sec=60.0, repo_dedupe_window_sec=300.0))
    state.check_and_record(twitch_user="alice", repo_slug="foo/bar", now=1000.0)
    # 301s later, repo window expired — Bob can resubmit.
    reason = state.check_and_record(twitch_user="bob", repo_slug="foo/bar", now=1301.0)
    assert reason is None


def test_case_insensitive_user_and_repo_matching() -> None:
    state = DedupState()
    state.check_and_record(twitch_user="Alice", repo_slug="Foo/Bar", now=1000.0)
    # Same user/repo with different case — should still be blocked.
    reason = state.check_and_record(twitch_user="alice", repo_slug="foo/bar", now=1010.0)
    assert reason is not None


def test_missing_user_or_repo_rejected_gracefully() -> None:
    state = DedupState()
    assert state.check_and_record(twitch_user="", repo_slug="foo/bar", now=1000.0) == "missing_user_or_repo"
    assert state.check_and_record(twitch_user="alice", repo_slug="", now=1000.0) == "missing_user_or_repo"


def test_prune_drops_expired_entries() -> None:
    state = DedupState(cfg=DedupConfig(per_user_cooldown_sec=60.0, repo_dedupe_window_sec=300.0))
    state.check_and_record(twitch_user="alice", repo_slug="foo/bar", now=1000.0)
    state.check_and_record(twitch_user="bob", repo_slug="baz/qux", now=1100.0)
    # At t=1500, alice's user cooldown is expired, bob's is expired,
    # foo/bar's repo window is expired, baz/qux's repo window is expired
    # (1500 - 1100 = 400 > 300). Everything should prune out.
    state.prune(now=1500.0)
    assert state._last_submit_per_user == {}
    assert state._last_submit_per_repo == {}
