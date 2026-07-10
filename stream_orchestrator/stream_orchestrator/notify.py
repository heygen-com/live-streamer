"""Best-effort operator alerts for Module 1 (stdlib-only, never raises).

M1 is the standalone integration layer (its own venv), so it does NOT import the
showrunner's richer `Notifier` — this is a minimal Discord-webhook sink that
mirrors the same `DISCORD_WEBHOOK_URL` env var the rest of the stack uses.

Used for the rare, genuinely actionable 24/7 alarm: the bootstrap breaker
tripping (HeyGen can't provision a session). An alert must never take down the
supervisor, so every failure path here is swallowed and logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request

logger = logging.getLogger(__name__)

_DISCORD_WEBHOOK_ENV = "DISCORD_WEBHOOK_URL"


def notify_operator(
    title: str,
    body: str,
    *,
    webhook_url: str | None = None,
    timeout_sec: float = 2.0,
) -> bool:
    """POST a Discord alert (best-effort). Returns True if sent, False if no
    webhook is configured or the POST failed. Never raises.

    `webhook_url` defaults to `$DISCORD_WEBHOOK_URL`. The payload is Discord's
    simplest form (`{"content": ...}`); a short timeout keeps a slow webhook
    from blocking the supervisor's recovery loop.
    """
    url = webhook_url if webhook_url is not None else os.environ.get(_DISCORD_WEBHOOK_ENV)
    if not url:
        logger.info("notify.skipped reason=no_webhook title=%s", (title or "")[:80])
        return False
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"content": f"**{title}**\n{body}"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec):
            pass
        logger.info("notify.sent title=%s", (title or "")[:80])
        return True
    except Exception as e:  # noqa: BLE001 — an alert must never crash the show
        logger.warning("notify.failed title=%s error=%s", (title or "")[:80], str(e)[:160])
        return False


async def notify_operator_async(
    title: str,
    body: str,
    *,
    webhook_url: str | None = None,
    timeout_sec: float = 2.0,
) -> bool:
    """Async wrapper for `notify_operator`.

    `notify_operator` does a blocking `urlopen` (up to `timeout_sec`). Calling it
    directly from the supervisor's async loop froze the single shared event loop
    — every feeder/poller/SSE task stalled for up to 2s, exactly during the
    incident that triggered the alert. Offload the blocking POST to a worker
    thread so the loop keeps servicing the stream. Never raises.
    """
    return await asyncio.to_thread(
        notify_operator, title, body, webhook_url=webhook_url, timeout_sec=timeout_sec
    )
