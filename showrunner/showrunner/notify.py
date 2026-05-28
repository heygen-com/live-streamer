"""Shared alert helper — Slack/Discord/macOS/stderr fan-out.

The show has multiple alarm sites (`planner_failure_alarm`,
`browser_failure_alarm`, `corpus_fallback_alarm`, the OBS heartbeat's
black-frame alert, the cost cap's daily-cap-hit, …). All of them go to
Python `logger.error` today, which means they're INVISIBLE unless an
operator is tailing the log.

This module is the single notification API every alarm site can call:

    from showrunner.notify import Notifier, Severity

    notifier = Notifier.from_env()  # at process startup

    notifier.alert(
        kind="planner_failure",
        title="Planner died 3× in a row",
        body="Last error: ScenePlannerError: bad JSON",
        severity=Severity.ERROR,
        fields={"elapsed_sec": 92.4, "repo": "astral-sh/ruff"},
    )

Design discipline:
- **Best-effort + fail-safe.** `alert()` NEVER raises. Webhook 5xxs,
  network errors, file-system issues — all caught and logged. The show
  keeps running.
- **Rate-limited per kind.** A runaway loop firing the same alarm
  every tick shouldn't spam Slack. Default cooldown 60s; only the
  first occurrence inside the window goes through.
- **Multi-sink fan-out.** stderr is always-on (the visible log
  fallback). Slack / Discord / macOS are opt-in via env vars or
  constructor kwargs. One sink failing doesn't block the others.
- **Stdlib-only.** Uses `urllib.request` instead of `httpx` so this
  helper has zero dependency footprint and can run in any Python 3.12+
  environment without pulling in the showrunner's full requirements
  list (e.g., a standalone supervisor script).

Sinks:
- **stderr** — always-on. Prefix is `[<severity>] <kind>: <title>`,
  then the body + fields on subsequent indented lines.
- **Slack** — POST JSON `{"text": "..."}` to the configured incoming
  webhook URL. Slack's simplest payload form.
- **Discord** — POST JSON `{"content": "..."}` to the configured
  webhook URL. Discord's simplest payload form.
- **macOS notification** — `osascript -e 'display notification ...'`.
  Useful when watching the show locally. Toggle off in production
  (only the operator's machine would benefit).

Env vars (from_env() reads these):
- `SLACK_WEBHOOK_URL`
- `DISCORD_WEBHOOK_URL`
- `SHOWRUNNER_NOTIFY_MACOS`         "1" / "true" / "yes" to enable
- `SHOWRUNNER_NOTIFY_RATE_LIMIT_SEC`  default 60
"""

from __future__ import annotations

import enum
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


# ─── Public types ────────────────────────────────────────────────────


class Severity(enum.Enum):
    """The alert vocabulary. Mapped to log levels + visual hints.

    INFO     — interesting but not actionable (e.g., session rotated).
    WARNING  — degraded state, may self-recover (e.g., one repair attempt failed).
    ERROR    — operator action needed (e.g., 3 planner failures in a row).
    """

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


# ─── Rate limiter (per-kind cooldown) ────────────────────────────────


@dataclass
class RateLimiter:
    """Per-kind cooldown to suppress alert floods.

    Tracks the last-emitted monotonic timestamp per kind; allows() only
    when the elapsed time since the last emit exceeds `cooldown_sec`.

    Stateful — one RateLimiter per Notifier. Resetting the limiter
    (e.g., between tests) means reconstructing it.
    """

    _cooldown_sec: float = 60.0
    _last_emit_at: dict[str, float] = field(default_factory=dict)

    def __init__(self, cooldown_sec: float = 60.0) -> None:
        self._cooldown_sec = float(cooldown_sec)
        self._last_emit_at = {}

    def allow(self, kind: str) -> bool:
        """True if `kind` may emit now (and stamp the timestamp); False
        if it's still inside the cooldown window from the last emit."""
        now = time.monotonic()
        last = self._last_emit_at.get(kind)
        if last is not None and (now - last) < self._cooldown_sec:
            return False
        self._last_emit_at[kind] = now
        return True


# ─── HTTP helper (stdlib-only) ───────────────────────────────────────


def _post_json(url: str, body: dict[str, Any], *, timeout_sec: float = 2.0) -> None:
    """POST a JSON body to `url`. Raises on any error.

    Stdlib-only — no httpx dependency. Short timeout so we never block
    the show on a slow webhook. Caller is expected to swallow exceptions
    (the notifier does this for resilience).
    """
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # `urlopen` raises URLError on connection failures, HTTPError on
    # 4xx/5xx. We don't read the response — Slack/Discord webhooks
    # return 204 No Content on success and a JSON error body on failure;
    # neither matters here. The caller handles failure by exception.
    with urllib.request.urlopen(req, timeout=timeout_sec) as _:
        pass


# ─── Notifier ────────────────────────────────────────────────────────


class Notifier:
    """The alert fan-out. Construct once at process startup, call
    `alert(...)` from any alarm site.

    Sinks are configured via constructor kwargs OR `Notifier.from_env()`.
    An unconfigured sink is silently skipped.
    """

    def __init__(
        self,
        *,
        slack_webhook_url: str | None = None,
        discord_webhook_url: str | None = None,
        macos_notification: bool = False,
        rate_limit_sec: float = 60.0,
    ):
        self.slack_webhook_url = slack_webhook_url or None
        self.discord_webhook_url = discord_webhook_url or None
        self.macos_notification = bool(macos_notification)
        self._rate_limiter = RateLimiter(cooldown_sec=rate_limit_sec)

    @classmethod
    def from_env(cls) -> "Notifier":
        """Read configuration from environment variables."""
        return cls(
            slack_webhook_url=os.environ.get("SLACK_WEBHOOK_URL") or None,
            discord_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL") or None,
            macos_notification=os.environ.get("SHOWRUNNER_NOTIFY_MACOS", "").lower()
            in ("1", "true", "yes"),
            rate_limit_sec=float(
                os.environ.get("SHOWRUNNER_NOTIFY_RATE_LIMIT_SEC", "60")
            ),
        )

    def alert(
        self,
        *,
        kind: str,
        title: str,
        body: str = "",
        severity: Severity = Severity.WARNING,
        fields: dict[str, Any] | None = None,
    ) -> None:
        """Fan out an alert to all configured sinks. NEVER raises.

        `kind` is the alarm category (used for rate limiting + the
        message prefix). Use short stable identifiers like
        `planner_failure`, `browser_failure`, `cost_cap_hit`.

        `title` is the short headline. `body` is optional longer text.
        `fields` is an optional dict of structured key/values that get
        appended to the formatted message.

        Suppressed silently if the same `kind` fired inside the
        rate-limit cooldown window.
        """
        if not self._rate_limiter.allow(kind):
            return

        message = _format_message(kind, title, body, severity, fields)

        # 1. stderr — always-on visible log fallback.
        try:
            print(message, file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass

        # 2. Slack webhook (Slack uses `text`).
        if self.slack_webhook_url:
            try:
                _post_json(self.slack_webhook_url, {"text": message})
            except Exception as e:  # noqa: BLE001
                logger.debug("notify.slack_failed err=%s", str(e)[:120])

        # 3. Discord webhook (Discord uses `content`).
        if self.discord_webhook_url:
            try:
                _post_json(self.discord_webhook_url, {"content": message})
            except Exception as e:  # noqa: BLE001
                logger.debug("notify.discord_failed err=%s", str(e)[:120])

        # 4. macOS notification (osascript) — best-effort, useful while
        #    actively watching the show locally.
        if self.macos_notification:
            try:
                _macos_notify(title, body or kind)
            except Exception as e:  # noqa: BLE001
                logger.debug("notify.macos_failed err=%s", str(e)[:120])


# ─── Formatting ──────────────────────────────────────────────────────


def _format_message(
    kind: str,
    title: str,
    body: str,
    severity: Severity,
    fields: dict[str, Any] | None,
) -> str:
    """Build the single-string payload for stderr + webhook bodies.

    Format:
        [ERROR] planner_failure: Planner died 3×
            Last error: ScenePlannerError
            • elapsed_sec=92.4
            • repo=astral-sh/ruff

    Fields are flattened key=value bullets so a webhook recipient can
    eyeball them without needing rich-text formatting (Slack/Discord
    both render this as plain text inside their respective fields).
    """
    parts: list[str] = [f"[{severity.value.upper()}] {kind}: {title}"]
    if body:
        # Indent the body two spaces so it visibly belongs to the alert.
        for line in body.splitlines():
            parts.append(f"  {line}")
    if fields:
        for key, value in fields.items():
            parts.append(f"  • {key}={value}")
    return "\n".join(parts)


# ─── macOS osascript helper ──────────────────────────────────────────


def _macos_notify(title: str, body: str) -> None:
    """Fire a macOS Notification Center alert via osascript. No-op on
    non-macOS systems. Tested via a separate path in the test suite —
    actual osascript invocation isn't exercised in unit tests."""
    if sys.platform != "darwin":
        return
    # Escape double quotes in the title/body so we don't break the
    # osascript single-line form.
    safe_title = (title or "").replace('"', "'")
    safe_body = (body or "").replace('"', "'")
    cmd = (
        f'display notification "{safe_body}" with title "{safe_title}" '
        f'subtitle "Repo Roast Court"'
    )
    subprocess.run(
        ["osascript", "-e", cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=2.0,
        check=False,
    )
