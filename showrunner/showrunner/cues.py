"""Browser cue payload contract."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


ALLOWED_OPS = frozenset({
    "navigate",
    "click",
    "scroll",
    "highlight",
    "point",
    "type",
    "navigate_address_bar",
    "google_search",
    # Compound search-and-click: searches Google for `value` (or derives
    # a query from `target`), then clicks the first result whose href
    # contains `target`. Falls back to direct navigate(target) when no
    # matching result is found. Used by the chat-ack scene so a viewer-
    # submitted repo URL gets the search-then-arrive theatrical flow
    # instead of a cold direct navigate.
    "google_visit",
    "wander",
    # Curiosity ops added in Phase B: navigate history and tab management
    # so the avatar can investigate a link and come back, or open a second
    # source for comparison.
    "back",
    "forward",
    "new_tab",
    "close_tab",
    "switch_tab",
    # GitHub repo reader ops (Diff C). The LLM picks `target` from the
    # enumerated `repo_map.anchors` list provided in the user message;
    # the director validates the anchor id exists; the executor resolves
    # the anchor's selector against the LIVE DOM at fire time. No frozen
    # geometry — if the anchor doesn't resolve, the executor falls back
    # safely (small scroll / no-op).
    "scroll_to_anchor",
    # 3e: scroll the viewport so that a specific visible element from
    # `current_viewport.visible_elements` is centered. Target form is
    # `element:N`. Bridges the gap between `scroll_to_anchor` (only
    # works on enumerated repo_map anchors — GitHub README headings)
    # and `scroll` (relative, semantically blind). When the host says
    # "look at the install command" and the install code block is
    # `element:14` in viewport_elements, `scroll_to_element` lands the
    # camera ON it instead of guessing with `scroll: far_down`.
    "scroll_to_element",
    # Reading-scan (2026-06-02; scroll-as-you-read 2026-06-03): the host READS
    # the page top-to-bottom before reacting — scrolls the README/prose body
    # into view, then interleaves a left→right cursor sweep with a gentle scroll
    # down. Drives the silent "reading beat" (a low-narration scene whose only
    # visual cue is a read_scan anchored to a word in its murmur). `value`/
    # `target` = duration ms (default 5000). It SCROLLS, so it is also a
    # VIEWPORT_CHANGING_OP (see below).
    "read_scan",
})


# Ops that change the page/session — used by autonomous_loop (to know
# when an in-flight scene blocks additional pushes / preplanning) and
# by the 3b enforcement gates (to know when a scene that covers a
# forbidden beat is allowed because it's moving to NEW evidence).
# Single source of truth for cue-op semantics.
PAGE_CHANGING_OPS: frozenset[str] = frozenset({
    "navigate",
    "navigate_address_bar",
    "google_search",
    "google_visit",
    "back",
    "forward",
    "new_tab",
    "close_tab",
    "switch_tab",
    # Click is conservatively included: a click on a visible link IS a
    # page handoff. The director only allows click on GREEN-tier pages,
    # and clicks elsewhere should be page-internal (e.g. expanding a
    # section). For the 3b "moves to new evidence" check, treating
    # click as page-changing is the right call — it lets the host
    # revisit a covered beat via a visible click on a new file/section.
    "click",
})


# Ops that change the VIEWPORT (scroll position) without changing the
# page/session. After one of these fires, any visual cue authored against
# the pre-scroll snapshot would misfire or auto-scroll the page back. Used
# by the director's "scroll is the last visual cue" rule and by
# autonomous_loop's viewport-dirty guard (don't plan from the visible
# viewport while an in-flight scene has an unfired scroll). Single source
# of truth for viewport-op semantics.
VIEWPORT_CHANGING_OPS: frozenset[str] = frozenset({
    "scroll",
    "scroll_to_anchor",
    "scroll_to_element",
    # read_scan scrolls the README down as it reads (2026-06-03), so it
    # changes the viewport. It is NOT in PAGE_CHANGING_OPS on purpose: it
    # neither changes the page/session nor counts as "moving to new
    # evidence," and it should stay droppable when backlogged.
    "read_scan",
})


class CuePayloadError(ValueError):
    """Raised when a cue payload is invalid."""


@dataclass(frozen=True)
class BrowserCue:
    op: str
    target: str | None = None
    value: str | None = None
    lead_ms: int = 0

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": self.op, "lead_ms": self.lead_ms}
        if self.target is not None:
            payload["target"] = self.target
        if self.value is not None:
            payload["value"] = self.value
        return payload


def parse_payload(raw: str) -> BrowserCue:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise CuePayloadError(f"cue payload must be valid JSON: {e.msg}") from e
    if not isinstance(data, dict):
        raise CuePayloadError("cue payload must be a JSON object")

    op = data.get("op")
    if not isinstance(op, str) or not op.strip():
        raise CuePayloadError("cue payload requires non-empty string field 'op'")
    op = op.strip()
    if op not in ALLOWED_OPS:
        raise CuePayloadError(f"unsupported cue op '{op}'")

    return BrowserCue(
        op=op,
        target=_optional_string(data, "target"),
        value=_optional_string(data, "value"),
        lead_ms=_lead_ms(data.get("lead_ms", 0)),
    )


def _optional_string(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise CuePayloadError(f"cue field '{key}' must be a string when present")
    value = value.strip()
    return value or None


def _lead_ms(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CuePayloadError("cue field 'lead_ms' must be an integer")
    if value < -5_000 or value > 5_000:
        raise CuePayloadError("cue field 'lead_ms' must be between -5000 and 5000")
    return value
