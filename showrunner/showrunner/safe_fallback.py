"""Safe deterministic fallback for real browser scenes."""

from __future__ import annotations

import json
from typing import Any


class ViewportSafeFallbackSceneClient:
    """Return a generic scene grounded only in the current viewport.

    This is intentionally boring. If the real LLM fails, the fallback must buy
    time without inventing selectors, quotes, buttons, or page facts.
    """

    async def complete(self, *, system: str, messages: list[dict[str, Any]]) -> str:
        state = _extract_state(messages)
        page = state.get("current_page") if isinstance(state.get("current_page"), dict) else {}
        url = _string(page.get("url")) or "https://docs.github.com"
        title = _string(page.get("title")) or "current page"
        fallback_url = _string(state.get("fallback_url"))
        if "You choose the next safe public page" in system:
            payload = {
                "url": url,
                "topic": f"safe fallback on {title[:60]}",
                "source_label": "safe_fallback",
            }
            if fallback_url:
                payload["fallback_url"] = fallback_url
            return json.dumps(payload)
        payload = {
            "url": url,
            "topic": f"safe fallback on {title[:60]}",
            "source_label": "safe_fallback",
            "authored_shots": [
                {
                    "narration": (
                        "I am going to slow down on this page and keep the camera honest. "
                        "No fake receipts, no magic confidence, just visible evidence."
                    ),
                    "cue": {"op": "wait", "value": "500"},
                    "anchor": "slow down",
                },
                {
                    "narration": (
                        "I will scroll once for context, then judge what is actually on screen. "
                        "Polish note: evidence first, victory lap later."
                    ),
                    "cue": {"op": "scroll", "value": "down"},
                    "anchor": "scroll once",
                },
            ],
        }
        if fallback_url:
            payload["fallback_url"] = fallback_url
        return json.dumps(payload)

    async def aclose(self) -> None:
        return None


def _extract_state(messages: list[dict[str, Any]]) -> dict[str, Any]:
    for message in reversed(messages):
        text = _message_text(message)
        start = text.find("{")
        if start < 0:
            continue
        try:
            parsed = json.loads(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    pieces: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            pieces.append(block["text"])
    return "\n".join(pieces)


def _string(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""
