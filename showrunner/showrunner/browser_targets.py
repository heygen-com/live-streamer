"""Helpers for resolving LLM-friendly browser targets."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any


_INDEX_TARGET_RE = re.compile(r"^(?:(?:element|index)\s*[:=]\s*|#\s*)(\d+)$", re.IGNORECASE)


class BrowserTargetError(ValueError):
    """Raised when an indexed browser target cannot be resolved."""


def parse_element_index_target(target: str | None) -> int | None:
    """Return the visible-element index from targets like `element:4`."""
    if target is None:
        return None
    match = _INDEX_TARGET_RE.match(target.strip())
    if not match:
        return None
    return int(match.group(1))


def target_for_viewport_element(element: Mapping[str, Any]) -> str | None:
    """Return the best executable cue target for a viewport element."""
    selector = str(element.get("selector") or "").strip()
    if selector:
        return selector
    text = str(element.get("text") or "").strip()
    if text:
        return f"text={text[:80]}"
    return None


def resolve_element_index_target(target: str | None, viewport_elements: Iterable[Mapping[str, Any]]) -> str | None:
    """Resolve `element:N`/`index:N`/`#N` into an executable selector.

    Non-index targets are returned unchanged. Missing or unresolvable indexes
    raise because silently treating `element:12` as visible text would make the
    browser click the wrong thing.
    """
    index = parse_element_index_target(target)
    if index is None:
        return target
    for element in viewport_elements:
        try:
            element_index = int(element.get("index"))
        except Exception:
            continue
        if element_index != index:
            continue
        resolved = target_for_viewport_element(element)
        if resolved:
            return resolved
        raise BrowserTargetError(f"element:{index} has no selector or visible text")
    raise BrowserTargetError(f"element:{index} is not present in the current viewport snapshot")


def find_viewport_element_for_target(
    target: str | None,
    viewport_elements: Iterable[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Find the viewport element addressed by an LLM/browser target."""
    if not target:
        return None
    index = parse_element_index_target(target)
    normalized = target.strip()
    text_needle = normalized[len("text="):].strip() if normalized.startswith("text=") else ""
    for element in viewport_elements:
        if index is not None:
            try:
                if int(element.get("index")) == index:
                    return element
            except Exception:
                continue
        selector = str(element.get("selector") or "").strip()
        text = str(element.get("text") or "").strip()
        if selector and selector == normalized:
            return element
        if target_for_viewport_element(element) == normalized:
            return element
        if text_needle and text and text_needle.lower() in text.lower():
            return element
    return None


def viewport_element_is_navigation(element: Mapping[str, Any] | None) -> bool:
    if element is None:
        return False
    affordances = element.get("affordances") or ()
    try:
        if "navigate" in affordances:
            return True
    except TypeError:
        pass
    href = str(element.get("href") or "").strip()
    return bool(href)
