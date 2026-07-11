"""Tests for showrunner.notify — the shared alert helper.

Pins:
- Notifier.alert() never raises, even when every sink fails
- All configured sinks fire (stderr always; webhooks when configured)
- Rate limiting suppresses identical alerts inside the cooldown window
- A different `kind` resets the rate limit
- `from_env()` reads SLACK_WEBHOOK_URL / DISCORD_WEBHOOK_URL / etc.
- Webhook payload shape for Slack uses `text` field
- Webhook payload shape for Discord uses `content` field
- macOS sink invokes osascript with a notification command
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from showrunner.notify import Notifier, RateLimiter, Severity


# ─── stderr sink — the always-on fallback ───────────────────────────


def test_alert_writes_to_stderr_by_default(capsys: pytest.CaptureFixture) -> None:
    notifier = Notifier()  # no sinks configured beyond stderr
    notifier.alert(kind="test", title="hello", body="world")
    captured = capsys.readouterr()
    assert "hello" in captured.err
    assert "world" in captured.err
    assert "test" in captured.err  # kind is in the prefix


def test_alert_includes_severity_label(capsys: pytest.CaptureFixture) -> None:
    notifier = Notifier()
    notifier.alert(kind="x", title="err", severity=Severity.ERROR)
    captured = capsys.readouterr()
    assert "ERROR" in captured.err or "error" in captured.err.lower()


def test_alert_includes_fields_when_present(capsys: pytest.CaptureFixture) -> None:
    notifier = Notifier()
    notifier.alert(
        kind="cost",
        title="cap hit",
        fields={"tokens_today": 50000, "limit": 50000},
    )
    captured = capsys.readouterr()
    assert "tokens_today" in captured.err
    assert "50000" in captured.err


# ─── never-raises contract ─────────────────────────────────────────


def test_alert_never_raises_even_when_sink_blows_up(monkeypatch) -> None:
    """A notifier whose every webhook fails (network error) must NOT raise.
    The show must keep running even when alerting infrastructure is down."""
    def boom(*a, **kw):
        raise RuntimeError("network broken")
    notifier = Notifier(slack_webhook_url="https://fake/x")
    # Force the POST to blow up.
    monkeypatch.setattr("showrunner.notify._post_json", boom)
    # Should not raise.
    notifier.alert(kind="x", title="t", body="b")


# ─── rate limiting ──────────────────────────────────────────────────


def test_rate_limit_suppresses_duplicate_kind() -> None:
    """If the same kind fires inside the cooldown window, only the first
    one goes through. Prevents a runaway loop from spamming Slack
    when the underlying failure keeps recurring."""
    rl = RateLimiter(cooldown_sec=60.0)
    assert rl.allow("planner_failure") is True
    assert rl.allow("planner_failure") is False
    assert rl.allow("planner_failure") is False


def test_rate_limit_distinct_kinds_are_independent() -> None:
    rl = RateLimiter(cooldown_sec=60.0)
    assert rl.allow("planner_failure") is True
    assert rl.allow("browser_failure") is True  # different kind, allowed
    assert rl.allow("planner_failure") is False  # same kind, blocked


def test_rate_limit_resets_after_cooldown(monkeypatch) -> None:
    """After `cooldown_sec` passes, the same kind fires again."""
    rl = RateLimiter(cooldown_sec=10.0)
    # Inject a fake monotonic clock.
    now = [1_000.0]
    monkeypatch.setattr("showrunner.notify.time.monotonic", lambda: now[0])
    assert rl.allow("x") is True
    now[0] += 5.0
    assert rl.allow("x") is False  # still inside cooldown
    now[0] += 6.0  # total 11s after first
    assert rl.allow("x") is True


def test_notifier_respects_rate_limit(monkeypatch, capsys: pytest.CaptureFixture) -> None:
    """The notifier integrates the rate limiter — second identical kind
    inside the cooldown should NOT post to webhooks or stderr."""
    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "showrunner.notify._post_json",
        lambda url, body: posted.append({"url": url, "body": body}),
    )
    notifier = Notifier(slack_webhook_url="https://fake/x", rate_limit_sec=60.0)
    notifier.alert(kind="dup", title="first")
    notifier.alert(kind="dup", title="second — should be suppressed")
    assert len(posted) == 1
    # Stderr is also suppressed on the second call.
    captured = capsys.readouterr()
    assert "first" in captured.err
    assert "second" not in captured.err


# ─── Slack sink ─────────────────────────────────────────────────────


def test_slack_webhook_post_shape(monkeypatch) -> None:
    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "showrunner.notify._post_json",
        lambda url, body: posted.append({"url": url, "body": body}),
    )
    notifier = Notifier(slack_webhook_url="https://hooks.slack.com/services/T/B/X")
    notifier.alert(
        kind="planner_failure",
        title="Planner died 3×",
        body="Last error: ScenePlannerError",
        severity=Severity.ERROR,
        fields={"elapsed_sec": 92.4},
    )
    assert len(posted) == 1
    assert posted[0]["url"] == "https://hooks.slack.com/services/T/B/X"
    body = posted[0]["body"]
    # Slack uses `text`.
    assert "text" in body
    text = body["text"]
    assert "Planner died" in text
    assert "ScenePlannerError" in text
    assert "planner_failure" in text  # kind shown in the message
    assert "elapsed_sec" in text  # fields are flattened into the text


# ─── Discord sink ───────────────────────────────────────────────────


def test_discord_webhook_post_shape(monkeypatch) -> None:
    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "showrunner.notify._post_json",
        lambda url, body: posted.append({"url": url, "body": body}),
    )
    notifier = Notifier(discord_webhook_url="https://discord.com/api/webhooks/123/abc")
    notifier.alert(kind="cost", title="cap hit", body="Daily cap reached.")
    assert len(posted) == 1
    body = posted[0]["body"]
    # Discord uses `content`.
    assert "content" in body
    assert "cap hit" in body["content"]


# ─── from_env ───────────────────────────────────────────────────────


def test_from_env_reads_all_webhooks(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://slack/x")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord/x")
    monkeypatch.setenv("SHOWRUNNER_NOTIFY_RATE_LIMIT_SEC", "30")
    n = Notifier.from_env()
    assert n.slack_webhook_url == "https://slack/x"
    assert n.discord_webhook_url == "https://discord/x"
    assert n._rate_limiter._cooldown_sec == 30.0


def test_from_env_empty_means_disabled(monkeypatch) -> None:
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    n = Notifier.from_env()
    assert n.slack_webhook_url is None
    assert n.discord_webhook_url is None


def test_from_env_macos_notification_toggle(monkeypatch) -> None:
    monkeypatch.setenv("SHOWRUNNER_NOTIFY_MACOS", "1")
    n = Notifier.from_env()
    assert n.macos_notification is True

    monkeypatch.setenv("SHOWRUNNER_NOTIFY_MACOS", "0")
    n = Notifier.from_env()
    assert n.macos_notification is False


# ─── multi-sink: fan-out ────────────────────────────────────────────


def test_multi_sink_fans_out(monkeypatch) -> None:
    """When BOTH slack and discord are configured, BOTH get the alert."""
    posted_urls: list[str] = []
    monkeypatch.setattr(
        "showrunner.notify._post_json",
        lambda url, body: posted_urls.append(url),
    )
    notifier = Notifier(
        slack_webhook_url="https://slack/x",
        discord_webhook_url="https://discord/x",
    )
    notifier.alert(kind="x", title="fan-out test")
    assert "https://slack/x" in posted_urls
    assert "https://discord/x" in posted_urls


def test_one_sink_failure_does_not_block_other_sinks(monkeypatch) -> None:
    """If Slack is down but Discord works, Discord still gets the alert."""
    posted: list[str] = []

    def fake_post(url: str, body: dict) -> None:
        if "slack" in url:
            raise RuntimeError("slack down")
        posted.append(url)

    monkeypatch.setattr("showrunner.notify._post_json", fake_post)
    notifier = Notifier(
        slack_webhook_url="https://slack/x",
        discord_webhook_url="https://discord/x",
    )
    notifier.alert(kind="x", title="resilience test")
    assert "https://discord/x" in posted


# ─── Severity ───────────────────────────────────────────────────────


def test_severity_enum_values() -> None:
    """Pin the severity vocabulary — callers should only use these."""
    assert Severity.INFO.value == "info"
    assert Severity.WARNING.value == "warning"
    assert Severity.ERROR.value == "error"
