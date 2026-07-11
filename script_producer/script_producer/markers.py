"""Marker parsing for generated scripts.

Markers per MODULE_2_BRIEF.md §6 plus the browser-host cue contract:

  [SEG_START: <repo_name>]
  [SEG_END]
  [VIEW: <view_type>]
  [HIGHLIGHT: "<phrase>"]
  [CUE: {"op":"highlight","target":"pricing limits column","lead_ms":-300}]

Three operations:

* `parse(raw)` — returns `(stripped_text, [Marker(...)])`. Each marker's
  `char_offset` is the position in `stripped_text` where the marker fired
  in the *original* text. After stripping, that position points to the
  first character after the marker.

* `to_json` / `from_json` — serialize/deserialize marker lists. Stored in
  the orchestrator's `script_queue.markers_json` column so the
  /producer/words proxy and downstream word_tracker can correlate.

Round-trip discipline: markers are *informational* for Module 1 (it never
fires them itself) and *actionable* for Module 2's word_tracker and
eventual Module 3 visual layer. Module 1's only responsibility is to
record them at queue time and surface them on /producer/words.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass


# Marker types that should be fired through word_tracker once their
# char_offset crosses the spoken cursor.
ACTIONABLE_MARKER_TYPES = frozenset({
    "SEG_START",
    "SEG_END",
    "VIEW",
    "HIGHLIGHT",
    "CUE",
})

# Recognized marker types. Anything else inside [...] is left intact in
# the stripped text — we don't want to eat brackets in normal prose.
# Order in this list dictates precedence when multiple patterns could match
# (longest-first to avoid e.g. SEG matching before SEG_START).
_MARKER_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # [SEG_START: <payload>] — payload is anything up to the closing bracket.
    # SEG_START additionally consumes a single trailing whitespace character
    # if present, so the segment's first spoken word doesn't start with a
    # leading space (which would add a half-beat pause before the cold-open).
    # SEG_END and the others are pure zero-width replacements — they leave
    # surrounding whitespace alone, matching the test discipline.
    ("SEG_START", re.compile(r"\[SEG_START:\s*([^\]]+?)\s*\]\s?")),
    # [SEG_END] — no payload, zero-width
    ("SEG_END", re.compile(r"\[SEG_END\]")),
    # [VIEW: <payload>] — payload is anything up to the closing bracket
    ("VIEW", re.compile(r"\[VIEW:\s*([^\]]+?)\s*\]")),
    # [HIGHLIGHT: "<phrase>"] — payload is the quoted phrase
    ("HIGHLIGHT", re.compile(r"\[HIGHLIGHT:\s*\"([^\"]*)\"\s*\]")),
    # [CUE: {...}] — strict JSON object payload, validated by cues.py.
    ("CUE", re.compile(r"\[CUE:\s*([^\]]+?)\s*\]")),
]


@dataclass(frozen=True)
class Marker:
    """One marker found in a generated script.

    `char_offset` is the position in the *stripped* text (post-`parse`)
    where this marker fired in the *raw* text. To check "has the avatar
    spoken past this marker yet?", compare against the cursor that
    word_tracker advances as the SSE delivers words.
    """

    type: str
    char_offset: int
    payload: str | None


def parse(raw: str) -> tuple[str, list[Marker]]:
    """Strip markers from `raw`, return (stripped_text, ordered_markers).

    Algorithm: single left-to-right scan. At each position, try each
    pattern; if any matches at the current position, record the marker
    (with its char_offset = current length of stripped output) and skip
    over the marker text in the raw input. Otherwise, append one
    character to the stripped output and advance by one.

    This guarantees:
    - Markers are stripped exactly once each (no greedy regex foot-guns).
    - char_offset values land in the stripped output's coordinate space.
    - Unknown bracketed text (e.g. `[TODO: ...]`) is left intact since
      no pattern matches it.
    """
    if not raw:
        return "", []

    out_chars: list[str] = []
    markers_found: list[Marker] = []
    i = 0
    n = len(raw)

    while i < n:
        # Fast path: not a bracket — append and move on.
        if raw[i] != "[":
            out_chars.append(raw[i])
            i += 1
            continue

        # Try each marker pattern at this position.
        matched = False
        for marker_type, pattern in _MARKER_PATTERNS:
            m = pattern.match(raw, i)
            if m is None:
                continue
            # Extract payload (None for SEG_END which has no capture group).
            payload: str | None
            if m.groups():
                payload = m.group(1)
            else:
                payload = None
            markers_found.append(
                Marker(
                    type=marker_type,
                    char_offset=len(out_chars),
                    payload=payload,
                )
            )
            i = m.end()
            matched = True
            break

        if not matched:
            # Unknown bracketed content — keep the bracket as a literal char.
            out_chars.append(raw[i])
            i += 1

    return "".join(out_chars), markers_found


def strip(raw: str) -> str:
    """Convenience: return only the stripped text."""
    return parse(raw)[0]


def to_json(ms: list[Marker]) -> str:
    """Serialize markers for storage in script_queue.markers_json."""
    return json.dumps(
        [
            {"type": m.type, "char_offset": m.char_offset, "payload": m.payload}
            for m in ms
        ]
    )


def from_json(s: str) -> list[Marker]:
    """Deserialize markers from JSON storage."""
    if not s:
        return []
    data = json.loads(s)
    return [
        Marker(
            type=entry["type"],
            char_offset=int(entry["char_offset"]),
            payload=entry.get("payload"),
        )
        for entry in data
    ]
