"""Chat-message compressor for the high-volume fallback path.

USAGE NOTE — this is a FALLBACK, not the default. The autonomous_loop's
`_flush_chat_vibe()` sends RAW chat messages to the episode author as
the default behavior. The summarizer here only fires when the buffered
message count is large enough that pasting them all would bloat the
author payload (current threshold: >30 messages).

When that happens, we ask Haiku to compress the messages into ONE short
text fragment (1-2 sentences, ~250 chars) describing both the energy
AND any specific moments worth knowing. That summary becomes a single
synthetic "message" the episode author sees in place of the raw list.

Why a summary instead of dropping the overflow: a viewer raid spamming
50 messages of "GOOOO" carries different signal from 50 messages of
"this take is bad" — losing the difference would be worse than a slightly
lossy compression. Keeping the overflow handled means the author can
still react to bulk-chat moments even when chat is going crazy.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


# System prompt — short and tight. Compresses a chat dump into one
# paragraph the author LLM can glance at. Designed to preserve both
# mood AND any specific phrase worth knowing about, without quoting
# any individual user by name (the author prompt's "never quote
# verbatim" rule is the second line of defense).
_SUMMARY_SYSTEM_PROMPT = """\
You're a chat-mood compressor for a Twitch livestream where a cocky, \
razor-tongued AI host roasts trending GitHub repos. You'll receive a LOT of recent chat \
messages (more than ~30). Compress them into ONE short paragraph (1-2 sentences, \
≤300 characters) the host can glance at.

Capture:
- the dominant mood (hyped / impatient / hostile / curious / mixed / quiet)
- any notably funny or pointed phrase worth knowing about (paraphrase it; \
do NOT include @usernames or quote a viewer verbatim — paraphrase)
- if multiple repos or topics keep getting mentioned, name them generically \
("several viewers asking about the Rust install")

Tone of the summary: factual, neutral. The host is the comedian; YOU are \
the assistant. NO jokes in the summary, NO host-voice, NO advice on what \
to say next. Just the description of the chat state.

Output: just the paragraph, nothing else. Max 300 chars. If chat is too \
neutral to summarize meaningfully, output exactly: NONE"""


async def summarize_chat_messages(
    client,
    messages: list[str],
    *,
    max_chars: int = 300,
) -> str | None:
    """Compress a large list of chat messages into a one-paragraph summary.

    `client` must be a SceneTextClient with `async complete(*, system,
    messages)`. Caller (autonomous_loop) passes the same client the
    episode author uses; the marginal cost is small.

    Returns None when:
      - LLM returned 'NONE' (chat too neutral)
      - LLM raised (transport / quota / etc.)
      - Output was empty after stripping

    Otherwise returns the summary string, truncated to `max_chars`.
    Never raises — vibe is optional atmosphere; a failure here just
    means no chat context flows to the next episode.
    """
    if not messages:
        return None

    user_content = "\n".join(messages)
    try:
        raw = await client.complete(
            system=_SUMMARY_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_content}],
        )
    except Exception as e:  # noqa: BLE001 - summary must never raise to the loop
        logger.warning(
            "chat_vibe.summary_call_failed error=%s based_on=%s",
            str(e)[:120], len(messages),
        )
        return None

    cleaned = (raw or "").strip()
    if not cleaned or cleaned.upper() == "NONE":
        logger.info(
            "chat_vibe.summary_returned_none based_on=%s",
            len(messages),
        )
        return None

    # Hard truncate. The LLM was instructed ≤300 chars but defense-in-depth:
    # if it overruns, clip to keep the payload bounded.
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"

    logger.info(
        "chat_vibe.summary_produced chars=%s based_on=%s",
        len(cleaned), len(messages),
    )
    return cleaned
