"""Producer queue + sentence-source tests.

Three areas covered:

1. SentenceSource behavior — queue-first, fallback-correct, source-tracking,
   clear-on-recovery semantics.
2. Sentence-split invariant — Module 1's producer_queue.split_into_sentences,
   Module 1's corpus._split_into_sentences, and the HeyGen emitter's
   _SENTENCE_END_PATTERN must all use the same boundary regex. Drift here
   means our queue-fed deltas don't align with the emitter's batch points.
3. ScriptIngestor ingest/clear round-trip.
"""

from __future__ import annotations

import re

import pytest

from stream_orchestrator import producer_queue
from stream_orchestrator.producer_queue import (
    SOURCE_PLACEHOLDER_FALLBACK,
    SOURCE_PRODUCER_QUEUE,
    ScriptIngestor,
    SentenceSource,
    split_into_sentences,
)


# ─── Sentence-split invariant ───────────────────────────────────────────────


def test_sentence_regex_matches_corpus_module():
    """If corpus._SENTENCE_END_RE and producer_queue._SENTENCE_END_RE drift
    apart, queue-fed deltas no longer line up with the placeholder corpus's
    flush boundaries — and silently, since both files would still "work."
    Pin them."""
    from stream_orchestrator.corpus import _SENTENCE_END_RE as corpus_re

    assert producer_queue._SENTENCE_END_RE.pattern == corpus_re.pattern, (
        "Sentence-end regex drifted between corpus.py and producer_queue.py — "
        "fix both to match the emitter's _SENTENCE_END_PATTERN."
    )


def test_sentence_split_matches_corpus_module_on_real_text():
    """Strong invariant: feeding the same text through both splitters must
    produce identical sentence sequences (modulo the dataclass wrapping).
    This catches drift even if the regex strings match but processing
    diverges in subtle ways."""
    from stream_orchestrator.corpus import _split_into_sentences as corpus_split

    sample = (
        "The mind is everything. What you think, you become. "
        "Guard your thoughts as you would guard a fire on a cold night."
    )

    ours = [s.text for s in split_into_sentences(sample)]
    theirs = corpus_split(sample)
    assert ours == theirs


def test_sentence_split_drops_whitespace_only_chunks():
    assert split_into_sentences("   \n\t  ") == []


def test_sentence_split_keeps_trailing_fragment_without_terminator():
    # A trailing fragment without sentence-end punctuation should still be
    # emitted (Module 2 may produce scripts that end mid-clause; we'd
    # rather speak it than silently drop it).
    out = split_into_sentences("Complete sentence one. Fragment two")
    assert len(out) == 2
    assert out[1].text == "Fragment two"


def test_sentence_split_records_character_spans():
    # Spans should index into the input string. start_char inclusive,
    # end_char exclusive (half-open).
    text = "Hello world. Goodbye world."
    out = split_into_sentences(text)
    assert len(out) == 2
    # First sentence span includes its trailing whitespace; .text is .strip()ed.
    assert text[out[0].start_char : out[0].end_char].rstrip() == "Hello world."
    assert text[out[1].start_char : out[1].end_char].rstrip() == "Goodbye world."


# ─── SentenceSource behavior ────────────────────────────────────────────────


def _placeholder_iter(items=("alpha", "beta", "gamma")):
    """Infinite cycle of placeholder sentences for tests. SentenceSource
    expects an infinite iterator; tests that want to verify it never falls
    back can use an iterator that would error on advance (see below)."""
    while True:
        for x in items:
            yield x


def test_source_starts_in_fallback_state():
    src = SentenceSource(_placeholder_iter())
    # Initial source is fallback — nothing's been served yet, but the
    # natural state matches an empty queue.
    assert src.last_source == SOURCE_PLACEHOLDER_FALLBACK
    assert src.queue_depth() == 0


def test_source_serves_from_queue_when_non_empty():
    src = SentenceSource(_placeholder_iter())
    src.push_sentences(["First.", "Second.", "Third."])
    assert src.queue_depth() == 3
    assert next(src) == "First."
    assert src.last_source == SOURCE_PRODUCER_QUEUE
    assert next(src) == "Second."
    assert next(src) == "Third."
    assert src.queue_depth() == 0


def test_source_falls_back_to_corpus_when_queue_empty():
    src = SentenceSource(_placeholder_iter())
    assert next(src) == "alpha"
    assert src.last_source == SOURCE_PLACEHOLDER_FALLBACK


def test_source_transitions_update_last_source_changed_at():
    import time as _time

    src = SentenceSource(_placeholder_iter())
    t0 = src.last_source_age_sec()
    _time.sleep(0.02)
    # First call: still fallback (no transition).
    next(src)
    assert src.last_source == SOURCE_PLACEHOLDER_FALLBACK
    # Push and consume — transition to producer_queue.
    src.push_sentences(["From producer."])
    next(src)
    assert src.last_source == SOURCE_PRODUCER_QUEUE
    # And the age should have reset.
    assert src.last_source_age_sec() < t0 + 0.05


def test_source_push_skips_empty_strings():
    src = SentenceSource(_placeholder_iter())
    pushed = src.push_sentences(["", "  ", "Real sentence.", "\n\t"])
    assert pushed == 1
    assert src.queue_depth() == 1
    assert next(src) == "Real sentence."


def test_clear_queue_drops_pending_sentences():
    src = SentenceSource(_placeholder_iter())
    src.push_sentences(["A.", "B.", "C."])
    dropped = src.clear_queue()
    assert dropped == 3
    assert src.queue_depth() == 0
    # Next read falls through to corpus.
    assert next(src) == "alpha"


def test_clear_queue_returns_zero_when_empty():
    src = SentenceSource(_placeholder_iter())
    assert src.clear_queue() == 0


def test_source_raises_loudly_on_corpus_exhaustion():
    """The placeholder corpus iterator is supposed to be infinite. A
    finite iterator means a test fixture is wrong or the corpus file has
    been emptied — surface that instead of silently breaking."""

    def finite():
        yield "only one"

    src = SentenceSource(finite())
    assert next(src) == "only one"
    with pytest.raises(RuntimeError, match="Placeholder corpus exhausted"):
        next(src)


# ─── ScriptIngestor ─────────────────────────────────────────────────────────


def test_ingest_splits_script_and_enqueues_sentences():
    src = SentenceSource(_placeholder_iter())
    ing = ScriptIngestor(src)
    result = ing.ingest(
        script="First sentence. Second sentence. Third one!",
        markers=[],
        segment_id="seg-1",
    )
    assert result["sentences_enqueued"] == 3
    assert result["queue_depth_sentences"] == 3
    assert next(src) == "First sentence."
    assert next(src) == "Second sentence."
    assert next(src) == "Third one!"


def test_ingest_records_markers_per_segment():
    src = SentenceSource(_placeholder_iter())
    ing = ScriptIngestor(src)
    markers = [
        {"type": "SEG_START", "char_offset": 0, "payload": "repo_name"},
        {"type": "SEG_END", "char_offset": 42},
    ]
    ing.ingest(script="One. Two. Three.", markers=markers, segment_id="seg-1")
    assert ing.markers_for("seg-1") == markers


def test_ingest_unknown_segment_id_returns_none():
    src = SentenceSource(_placeholder_iter())
    ing = ScriptIngestor(src)
    assert ing.markers_for("never-ingested") is None


def test_clear_segment_drops_only_that_segments_markers():
    src = SentenceSource(_placeholder_iter())
    ing = ScriptIngestor(src)
    ing.ingest(script="A.", markers=[{"type": "X"}], segment_id="seg-keep")
    ing.ingest(script="B.", markers=[{"type": "Y"}], segment_id="seg-drop")
    ing.clear_segment("seg-drop")
    assert ing.markers_for("seg-keep") == [{"type": "X"}]
    assert ing.markers_for("seg-drop") is None


def test_clear_all_segments_drops_everything_and_returns_count():
    src = SentenceSource(_placeholder_iter())
    ing = ScriptIngestor(src)
    ing.ingest(script="A.", markers=[{"type": "X"}], segment_id="s1")
    ing.ingest(script="B.", markers=[{"type": "Y"}], segment_id="s2")
    ing.ingest(script="C.", markers=[{"type": "Z"}], segment_id="s3")
    dropped = ing.clear_all_segments()
    assert dropped == 3
    assert ing.markers_for("s1") is None
    assert ing.markers_for("s2") is None
    assert ing.markers_for("s3") is None
