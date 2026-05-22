"""Prompt memory assembly for the 7-day streamer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .event_log import EventLog
from .events import EventType, StreamEvent


@dataclass(frozen=True)
class PromptMemory:
    current_state: str
    recent_summary: str
    long_summary: str
    durable_rules: str

    def render(self) -> str:
        """Render bounded context for the LLM.

        The showrunner should pass summaries, not the raw event log, into
        generation prompts. This keeps seven-day runs stable and cheap.
        """
        return "\n\n".join(
            part
            for part in (
                f"CURRENT STATE:\n{self.current_state.strip()}",
                f"RECENT MEMORY:\n{self.recent_summary.strip()}",
                f"LONG MEMORY:\n{self.long_summary.strip()}",
                f"DURABLE RULES:\n{self.durable_rules.strip()}",
            )
            if part.strip()
        )


@dataclass(frozen=True)
class MemoryCompactionConfig:
    recent_event_limit: int = 80
    recent_item_limit: int = 10
    max_item_chars: int = 180
    # When summarizing past committed/spoken segments, include this many
    # characters of the actual spoken text so the LLM can see HOW it
    # phrased the previous scene and avoid repeating itself. The terse
    # event metadata alone made consecutive scenes sound like strangers.
    narration_head_chars: int = 220


def build_prompt_memory(*, snapshots: dict[str, dict[str, str | None]], current_state: str) -> PromptMemory:
    return PromptMemory(
        current_state=current_state,
        recent_summary=(snapshots.get("recent") or {}).get("summary") or "No recent summary yet.",
        long_summary=(snapshots.get("long") or {}).get("summary") or "No long-running summary yet.",
        durable_rules=(snapshots.get("durable_rules") or {}).get("summary") or "Follow the showrunner policy and avoid stale speech.",
    )


def compact_memory(
    event_log: EventLog,
    *,
    current_state: str,
    config: MemoryCompactionConfig = MemoryCompactionConfig(),
) -> PromptMemory:
    """Compact raw events into bounded prompt memory snapshots.

    This is intentionally deterministic. It gives the 24/7 loop a reliable
    baseline before any model-generated summarizer is introduced.
    """
    events = list(reversed(event_log.recent(limit=config.recent_event_limit)))
    recent_summary = _recent_summary(events[-config.recent_item_limit :], config=config)
    long_summary = _long_summary(events, config=config)
    compaction_event = event_log.append(
        StreamEvent(
            type=EventType.MEMORY_COMPACTED,
            payload={
                "recent_event_count": len(events),
                "recent_summary": recent_summary,
                "long_summary": long_summary,
            },
        )
    )
    event_log.upsert_memory_snapshot(
        key="recent",
        updated_at=compaction_event.created_at,
        summary=recent_summary,
        source_event_id=compaction_event.id,
    )
    event_log.upsert_memory_snapshot(
        key="long",
        updated_at=compaction_event.created_at,
        summary=long_summary,
        source_event_id=compaction_event.id,
    )
    return build_prompt_memory(snapshots=event_log.memory_snapshots(), current_state=current_state)


def _recent_summary(events: list[dict[str, Any]], *, config: MemoryCompactionConfig) -> str:
    items = [_describe_event(event, config=config) for event in events]
    items = [item for item in items if item]
    if not items:
        return "No recent events yet."
    return "\n".join(f"- {item}" for item in items)


def _long_summary(events: list[dict[str, Any]], *, config: MemoryCompactionConfig) -> str:
    if not events:
        return "No long-running summary yet."
    counts: dict[str, int] = {}
    latest_titles: list[str] = []
    watchouts: list[str] = []
    for event in events:
        event_type = str(event.get("type") or "unknown")
        counts[event_type] = counts.get(event_type, 0) + 1
        payload = _payload(event)
        title = _string(payload.get("title"))
        if title and title not in latest_titles:
            latest_titles.append(title)
        if event_type == EventType.ERROR.value:
            watchout = _string(payload.get("kind")) or _string(payload.get("source")) or _string(payload.get("reason"))
            if watchout and watchout not in watchouts:
                watchouts.append(watchout)

    parts = [
        "Event window: "
        + ", ".join(f"{name}={count}" for name, count in sorted(counts.items()))
        + ".",
    ]
    if latest_titles:
        parts.append("Recent topics: " + "; ".join(_clip(title, config.max_item_chars) for title in latest_titles[:5]) + ".")
    if watchouts:
        parts.append("Watchouts: " + "; ".join(_clip(item, config.max_item_chars) for item in watchouts[:5]) + ".")
    return " ".join(parts)


def _describe_event(event: dict[str, Any], *, config: MemoryCompactionConfig) -> str:
    event_type = str(event.get("type") or "")
    segment_id = _string(event.get("segment_id"))
    payload = _payload(event)
    if event_type == EventType.SEGMENT_COMMITTED.value:
        title = _string(payload.get("title")) or segment_id or "untitled segment"
        seconds = payload.get("estimated_speech_sec")
        suffix = f" (~{seconds}s)" if isinstance(seconds, (int, float)) else ""
        spoken_head = _spoken_head(payload, config=config)
        if spoken_head:
            return _clip(f"Committed {title}{suffix}. Said: \"{spoken_head}\"", config.max_item_chars * 2)
        return _clip(f"Committed {title}{suffix}.", config.max_item_chars)
    if event_type == EventType.SEGMENT_SPEAKING.value:
        title = _string(payload.get("title")) or segment_id or "untitled segment"
        spoken_head = _spoken_head(payload, config=config)
        if spoken_head:
            return _clip(f"Sent {title} to the avatar. Words: \"{spoken_head}\"", config.max_item_chars * 2)
        return _clip(f"Sent {title} to the avatar.", config.max_item_chars)
    if event_type == EventType.SEGMENT_COMPLETED.value:
        return _clip(f"Completed segment {segment_id or 'unknown'}.", config.max_item_chars)
    if event_type == EventType.SEGMENT_ABANDONED.value:
        reason = _string(payload.get("reason")) or "no reason recorded"
        return _clip(f"Abandoned segment {segment_id or 'unknown'}: {reason}.", config.max_item_chars)
    if event_type == EventType.BROWSER_ACTION.value:
        cue = payload.get("cue") if isinstance(payload.get("cue"), dict) else {}
        op = _string(cue.get("op")) or "action"
        target = _string(cue.get("target")) or _string(cue.get("value")) or "page"
        return _clip(f"Browser {op} on {target}.", config.max_item_chars)
    if event_type == EventType.ERROR.value:
        kind = _string(payload.get("kind")) or _string(payload.get("source")) or "error"
        detail = _string(payload.get("error")) or _string(payload.get("reason")) or "no detail"
        return _clip(f"Error {kind}: {detail}.", config.max_item_chars)
    if event_type == EventType.HEALTH_SAMPLE.value:
        runway = payload.get("runway_sec") or payload.get("runway")
        if isinstance(runway, (int, float)):
            return _clip(f"Health sample: runway {round(float(runway), 2)}s.", config.max_item_chars)
    return ""


def _spoken_head(payload: dict[str, Any], *, config: MemoryCompactionConfig) -> str:
    text = _string(payload.get("spoken_text"))
    if not text:
        return ""
    if len(text) <= config.narration_head_chars:
        return text
    return text[: config.narration_head_chars].rstrip() + "..."


def _payload(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    return payload if isinstance(payload, dict) else {}


def _string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value or None


def _clip(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[: max(0, max_chars - 3)].rstrip() + "..."
