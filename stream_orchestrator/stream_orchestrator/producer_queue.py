"""Producer-queue-first sentence source with placeholder-corpus fallback.

This is one of the four touchpoints Module 2 was allowed to add to Module 1
(see script_producer/MODULE_2_ARCHITECTURE.md §2). It exists as its own
module so that Module 3's eventual readers can find the contract.

Two classes:

* `SentenceSource` — what the feeder pulls from. Prefers a producer queue;
  falls back to the placeholder corpus iterator when the queue is empty.
  Tracks which side served the most recent sentence for the operational
  signals in supervisor.py (§8.1) and /healthz (§8.2).

* `ScriptIngestor` — the receive side. Takes a whole script string + a
  list of markers + a segment_id, splits the script into sentence-bounded
  deltas using the same regex Module 1's corpus.py already uses (and that
  the HeyGen emitter uses server-side), and pushes the sentences onto the
  SentenceSource's queue. Records each script's segment_id + character
  offsets for the /producer/words SSE proxy.
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Iterator


logger = logging.getLogger(__name__)


# Mirror of corpus.py's _SENTENCE_END_RE and the emitter's _SENTENCE_END_PATTERN.
# Three sources must use the same regex (Module 1's corpus, Module 1's ingestor,
# the HeyGen emitter); a pinning test in tests/test_sentence_source.py guards
# against drift.
_SENTENCE_END_RE = re.compile(r"[.!?。！？；;]+\s*|\n+")


# ─── Sentence-source contract ───────────────────────────────────────────────


# Sentinel values for SentenceSource.last_source. Strings (not enum) so they
# appear directly in /healthz JSON without serializer fuss.
SOURCE_PRODUCER_QUEUE = "producer_queue"
SOURCE_PLACEHOLDER_FALLBACK = "placeholder_fallback"


class SentenceSource:
    """Iterator the PlaceholderFeeder pulls sentences from.

    Behavior:
      - If the producer queue has at least one sentence, `__next__` pops and
        returns it. `last_source` becomes "producer_queue".
      - Otherwise, advance the placeholder-corpus iterator and return its
        next sentence. `last_source` becomes "placeholder_fallback".
      - Every transition between sources updates `last_source_changed_at`
        (monotonic wall-clock). The supervisor reads this to drive both
        the corpus-fallback alarm and the /healthz content-source field.

    The feeder calls `next(source)` exactly as it does today against the
    bare corpus iterator — no change to feeder.py beyond what's already
    there. See feeder.py:56.

    Thread-safety: this class is NOT thread-safe. Module 1 is single-event-loop
    asyncio. Producer-side mutations (push_sentences, clear_queue) come from
    the HTTP handler coroutine; consumer-side mutation (__next__) comes from
    the feeder coroutine. Both run on the same event loop, so the only
    interleaving point is `await` boundaries — and none of our methods await.
    """

    def __init__(self, corpus_iter: Iterator[str]) -> None:
        self._corpus = corpus_iter
        self._queue: deque[str] = deque()
        # Initial source is the fallback — we haven't served anything yet,
        # but the natural state is "no producer content available."
        self._last_source: str = SOURCE_PLACEHOLDER_FALLBACK
        self._last_source_changed_at: float = time.monotonic()

    # ─── Producer side ──────────────────────────────────────────────────

    def push_sentences(self, sentences: list[str], *, segment_id: str | None = None) -> int:
        """Enqueue `sentences` for the feeder to consume.

        Returns the post-push queue depth. Empty sentences are skipped
        (they'd round-trip to the API as no-ops at best, validation errors
        at worst — the DTO rejects empty deltas unless final=true).
        """
        appended = 0
        for s in sentences:
            stripped = s.strip()
            if not stripped:
                continue
            self._queue.append(stripped)
            appended += 1
        if appended:
            logger.debug(
                "producer_queue.push",
                extra={"segment_id": segment_id, "sentences": appended, "depth_after": len(self._queue)},
            )
        return len(self._queue)

    def clear_queue(self) -> int:
        """Drop all queued sentences. Called from supervisor on SessionDeath
        (PHASE_3_DESIGN.md §9, MODULE_2_ARCHITECTURE.md §9). Returns the
        number of sentences discarded so the supervisor can log the loss."""
        dropped = len(self._queue)
        self._queue.clear()
        if dropped:
            logger.info("producer_queue.clear", extra={"sentences_dropped": dropped})
        return dropped

    def queue_depth(self) -> int:
        return len(self._queue)

    # ─── Consumer side (feeder) ─────────────────────────────────────────

    def __next__(self) -> str:
        """Return the next sentence. Producer queue wins; otherwise corpus.

        Does not block. The corpus iterator (produced by corpus.sentence_iterator)
        is infinite, so KeyError on an exhausted corpus is structurally
        impossible — but we treat the impossible case defensively in case
        some future test substitutes a finite iterator.
        """
        if self._queue:
            sentence = self._queue.popleft()
            self._mark_source(SOURCE_PRODUCER_QUEUE)
            return sentence
        try:
            sentence = next(self._corpus)
        except StopIteration as e:
            # The placeholder corpus iterator from corpus.sentence_iterator
            # is infinite. Hitting StopIteration means a finite test fixture
            # was substituted, OR (someday) the corpus file was emptied.
            # Either way, surface it loudly rather than silently looping.
            raise RuntimeError("Placeholder corpus exhausted; this should never happen at runtime.") from e
        self._mark_source(SOURCE_PLACEHOLDER_FALLBACK)
        return sentence

    def _mark_source(self, source: str) -> None:
        if source != self._last_source:
            self._last_source = source
            self._last_source_changed_at = time.monotonic()

    # ─── Observation (for /healthz + alarm) ─────────────────────────────

    @property
    def last_source(self) -> str:
        """Which side served the most recent sentence: SOURCE_PRODUCER_QUEUE
        or SOURCE_PLACEHOLDER_FALLBACK. Reset never happens — there's always
        a "most recent" source (initial value: fallback)."""
        return self._last_source

    def last_source_age_sec(self, now_mono: float | None = None) -> float:
        """How long the current last_source has been the source. Used by the
        supervisor's corpus-fallback alarm to detect prolonged starvation."""
        now = now_mono if now_mono is not None else time.monotonic()
        return now - self._last_source_changed_at


# ─── Script ingestion ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Sentence:
    """One sentence + its character span in the original (post-marker-strip)
    script text. The span is exclusive on the high end (half-open). Stored
    so /producer/words can map word positions back to marker offsets."""

    text: str
    start_char: int   # inclusive
    end_char: int     # exclusive


def split_into_sentences(text: str) -> list[_Sentence]:
    """Split `text` into sentences using the canonical regex.

    Sentence boundaries match three sources: corpus.py (Module 1 placeholder
    sentence iteration), the emitter (`_SENTENCE_END_PATTERN` in
    avatar_realtime_emitter.py:56), and this module. A pinning test guards
    the alignment.

    Returns a list of `_Sentence(text, start_char, end_char)` where the
    spans are positions in the *input* text (not concatenated outputs).
    Whitespace-only segments are skipped. A trailing fragment with no
    terminating punctuation is emitted (with its actual span) so a script
    that ends mid-clause isn't silently dropped.
    """
    out: list[_Sentence] = []
    pos = 0
    for m in _SENTENCE_END_RE.finditer(text):
        end = m.end()
        chunk = text[pos:end]
        if chunk.strip():
            out.append(_Sentence(text=chunk.strip(), start_char=pos, end_char=end))
        pos = end
    if pos < len(text):
        tail = text[pos:]
        if tail.strip():
            out.append(_Sentence(text=tail.strip(), start_char=pos, end_char=len(text)))
    return out


class ScriptIngestor:
    """Receives a whole script + markers + segment_id; splits to sentences;
    pushes onto a SentenceSource. Records the markers so the /producer/words
    proxy (or downstream Module 2 word_tracker) can fire them by character
    offset.

    Phase 1: just splits and enqueues. The marker-firing logic lives in
    Module 2's word_tracker — Module 1's ingestor doesn't fire markers,
    it just records them at queue time so /producer/words can correlate.
    """

    def __init__(self, sentence_source: SentenceSource) -> None:
        self._source = sentence_source
        # Maps segment_id → list of markers (preserved across the script's
        # active lifetime). For Phase 1 this is informational; Phase 2's
        # word_tracker correlation reads from here.
        self._segment_markers: dict[str, list[dict]] = {}

    def ingest(self, *, script: str, markers: list[dict], segment_id: str) -> dict:
        """Split `script` into sentences and push onto the SentenceSource.

        `markers` is the list from Module 2 (already stripped from the
        script text by Module 2's markers.py before POSTing). We record
        them by segment_id so /producer/words can correlate.

        Returns `{"sentences_enqueued": int, "queue_depth_sentences": int}`.
        """
        sentences = split_into_sentences(script)
        appended = self._source.push_sentences(
            [s.text for s in sentences],
            segment_id=segment_id,
        )
        self._segment_markers[segment_id] = list(markers)
        logger.info(
            "producer_queue.ingest",
            extra={
                "segment_id": segment_id,
                "script_chars": len(script),
                "sentences_enqueued": len(sentences),
                "queue_depth_sentences": appended,
                "markers": len(markers),
            },
        )
        return {
            "sentences_enqueued": len(sentences),
            "queue_depth_sentences": appended,
        }

    def markers_for(self, segment_id: str) -> list[dict] | None:
        """Lookup markers by segment_id. None if unknown (already cleared
        on recovery, or never ingested)."""
        return self._segment_markers.get(segment_id)

    def clear_segment(self, segment_id: str) -> None:
        """Drop markers for one segment. Called on SessionDeath via the
        supervisor's clear_queue path so abandoned scripts don't leak
        their markers indefinitely."""
        self._segment_markers.pop(segment_id, None)

    def clear_all_segments(self) -> int:
        """Drop all marker maps. Mirror of SentenceSource.clear_queue() — the
        supervisor calls both on SessionDeath."""
        n = len(self._segment_markers)
        self._segment_markers.clear()
        if n:
            logger.info("producer_queue.markers_cleared", extra={"segments_dropped": n})
        return n
