"""Server-side link pre-fetcher for the episode author's curiosity beats.

httpx (NOT Playwright) — we want the fetch fast and cheap. SPA-rendered
pages will return shell HTML with a title but no useful body; that's
acceptable. The LLM sees `peek=None` for unfetchable links and authors
without them.

Every entry/exit emits a log line so an operator can grep one term and
see the whole lifecycle of every peek.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_DESC_RE = re.compile(
    r'<meta\s+[^>]*name=["\']description["\'][^>]*content=["\']([^"\']*)["\']',
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class LinkPeek:
    title: str
    summary: str       # ≤400 chars, cleaned
    final_url: str     # after redirects


def _extract_title(body: str) -> str:
    m = _TITLE_RE.search(body)
    if not m:
        return ""
    return _WHITESPACE_RE.sub(" ", m.group(1)).strip()[:200]


def _extract_summary(body: str) -> str:
    """Prefer the <meta name=description>; fall back to first ~400 chars of
    visible body text (tags stripped, whitespace collapsed)."""
    m = _META_DESC_RE.search(body)
    if m:
        return _WHITESPACE_RE.sub(" ", m.group(1)).strip()[:400]
    text = _TAG_RE.sub(" ", body)
    return _WHITESPACE_RE.sub(" ", text).strip()[:400]


async def peek_link(
    url: str,
    *,
    timeout_sec: float = 1.0,
    max_bytes: int = 30_000,
) -> LinkPeek | None:
    """Fetch `url`. Return a LinkPeek on a 200 HTML response within budget,
    otherwise None. Never raises — exceptions become None with a log.
    """
    logger.info("episode.link_peek_start url=%s timeout_sec=%s", url, timeout_sec)
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout_sec, follow_redirects=True) as client:
            resp = await client.get(url)
    except httpx.TimeoutException:
        logger.info(
            "episode.link_peek_failed url=%s reason=timeout elapsed_sec=%.3f",
            url, time.monotonic() - started,
        )
        return None
    except Exception as e:  # noqa: BLE001 - any network error is a None result
        logger.info(
            "episode.link_peek_failed url=%s reason=exception elapsed_sec=%.3f err=%s",
            url, time.monotonic() - started, str(e)[:80],
        )
        return None

    elapsed = time.monotonic() - started
    if resp.status_code != 200:
        logger.info(
            "episode.link_peek_failed url=%s reason=http_error_%s elapsed_sec=%.3f",
            url, resp.status_code, elapsed,
        )
        return None

    content_type = (resp.headers.get("content-type") or "").lower()
    if "html" not in content_type:
        logger.info(
            "episode.link_peek_failed url=%s reason=non_html ct=%s elapsed_sec=%.3f",
            url, content_type[:60], elapsed,
        )
        return None

    body = resp.text[:max_bytes]
    title = _extract_title(body)
    summary = _extract_summary(body)
    logger.info(
        "episode.link_peek_done url=%s status_code=%s chars=%s elapsed_sec=%.3f",
        url, resp.status_code, len(body), elapsed,
    )
    return LinkPeek(title=title, summary=summary, final_url=str(resp.url))
