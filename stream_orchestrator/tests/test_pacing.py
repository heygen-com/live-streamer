"""Pacing math tests.

The runway estimator is the single piece of producer-side logic that, if wrong,
silently fails by either dumping the whole corpus into one session or starving
the avatar. Tests pin the arithmetic.
"""

import math

import pytest

from stream_orchestrator import pacing


# ─── estimate_audio_seconds ─────────────────────────────────────────────────


def test_estimate_audio_seconds_empty_returns_zero():
    assert pacing.estimate_audio_seconds("") == 0.0
    assert pacing.estimate_audio_seconds("   \n\t ") == 0.0


def test_estimate_audio_seconds_latin_uses_word_count():
    # 5 words / SPEECH_UNITS_PER_SEC (rate calibrated 2026-06-03 to measured output)
    assert pacing.estimate_audio_seconds("the quick brown fox jumps") == pytest.approx(
        5 / pacing.SPEECH_UNITS_PER_SEC
    )


def test_estimate_audio_seconds_cjk_uses_char_count():
    # 4 non-space CJK chars / 2.5 cps = 1.6s
    result = pacing.estimate_audio_seconds("你好世界。")
    # Period might or might not be counted as non-space depending on impl,
    # but it's <0.5 majority so the CJK char-based branch must fire.
    assert result == pytest.approx(2.0, abs=0.5)  # 4 or 5 chars / 2.5


def test_estimate_audio_seconds_single_token():
    # "hello" alone: 1 word / SPEECH_UNITS_PER_SEC
    assert pacing.estimate_audio_seconds("hello") == pytest.approx(1 / pacing.SPEECH_UNITS_PER_SEC)


def test_estimate_audio_seconds_mixed_majority_latin_uses_words():
    # mostly latin: word count wins
    text = "an english sentence with one 字"
    # 6 "words" if you split on whitespace
    assert pacing.estimate_audio_seconds(text) == pytest.approx(6 / pacing.SPEECH_UNITS_PER_SEC, abs=0.1)


# ─── runway_sec ─────────────────────────────────────────────────────────────


@pytest.fixture
def state_factory():
    """Minimal stand-in for a SessionState. Only the fields runway_sec reads
    must exist. Using a dataclass instead of a Mock keeps the test honest:
    if the real SessionState renames a field, the test fails immediately."""
    from dataclasses import dataclass

    @dataclass
    class FakeState:
        cumulative_speech_seconds: float = 0.0
        streaming_observed_at_monotonic: float | None = None

    return FakeState


def test_runway_before_streaming_returns_cumulative(state_factory):
    s = state_factory(cumulative_speech_seconds=12.0, streaming_observed_at_monotonic=None)
    # Now-monotonic is irrelevant pre-streaming.
    assert pacing.runway_sec(s, now_mono=100.0) == 12.0


def test_runway_after_streaming_subtracts_elapsed(state_factory):
    s = state_factory(cumulative_speech_seconds=40.0, streaming_observed_at_monotonic=100.0)
    # 10s after streaming start, 40s pushed → 30s runway
    assert pacing.runway_sec(s, now_mono=110.0) == pytest.approx(30.0)


def test_runway_can_go_negative_when_emitter_outpaces(state_factory):
    # If we've under-fed and the avatar's gone silent waiting on bytes,
    # runway is negative. The estimator must return that honestly so the
    # feeder pushes hard. Clamping to 0 here would hide a real failure.
    s = state_factory(cumulative_speech_seconds=10.0, streaming_observed_at_monotonic=100.0)
    assert pacing.runway_sec(s, now_mono=130.0) == pytest.approx(-20.0)


# ─── decide() ──────────────────────────────────────────────────────────────


def _cfg(target_low=30.0, target_high=45.0, warmup_cap=60.0, max_silent=15.0):
    """Test-local config stand-in. Real config has more fields; decide only
    reads these four."""
    from dataclasses import dataclass

    @dataclass
    class FakeCfg:
        target_low_sec: float
        target_high_sec: float
        warmup_cap_sec: float
        max_silent_sec: float

    return FakeCfg(target_low, target_high, warmup_cap, max_silent)


def test_decide_push_when_runway_below_low():
    d = pacing.decide(runway=15.0, streaming=True, cfg=_cfg())
    assert d.action == "push"


def test_decide_wait_short_when_in_band():
    d = pacing.decide(runway=37.0, streaming=True, cfg=_cfg())
    assert d.action == "wait"
    assert 0.0 < d.sleep_sec <= 1.0


def test_decide_wait_long_when_over_high():
    d = pacing.decide(runway=60.0, streaming=True, cfg=_cfg())
    assert d.action == "wait"
    # Should be at least (60 - 45) but capped at 5s.
    assert d.sleep_sec >= 5.0 or d.sleep_sec == pytest.approx(60.0 - 45.0, abs=0.1)


def test_decide_warmup_caps_at_warmup_cap():
    # Pre-streaming, we honor warmup_cap, not target_high.
    # cumulative=45s, cap=60s → still pushing
    d = pacing.decide(runway=45.0, streaming=False, cfg=_cfg(warmup_cap=60.0))
    assert d.action == "push"


def test_decide_warmup_blocks_at_cap():
    # cumulative=70s, cap=60s → wait until session starts streaming
    d = pacing.decide(runway=70.0, streaming=False, cfg=_cfg(warmup_cap=60.0))
    assert d.action == "wait"


def test_decide_returns_dataclass_with_action_and_sleep_sec():
    d = pacing.decide(runway=10.0, streaming=True, cfg=_cfg())
    assert hasattr(d, "action")
    assert hasattr(d, "sleep_sec")
    # push decisions still carry a small sleep_sec used as the inter-push gap
    assert math.isfinite(d.sleep_sec)
    assert d.sleep_sec >= 0.0


# ─── legacy max_silent_sec no-op ───────────────────────────────────────────


def test_decide_ignores_legacy_max_silent_floor_during_streaming():
    # Dedicated-queue sessions use runway as the only push trigger.
    d = pacing.decide(runway=60.0, streaming=True, silent_for_sec=20.0, cfg=_cfg(max_silent=15.0))
    assert d.action == "wait"


def test_decide_legacy_max_silent_floor_does_not_fire_during_bootstrap():
    d = pacing.decide(runway=100.0, streaming=False, silent_for_sec=100.0, cfg=_cfg(warmup_cap=60.0, max_silent=15.0))
    assert d.action == "wait"


# ─── Batched-push (mid-word-freeze fix) ────────────────────────────────────
#
# The HeyGen emitter has its own batcher with a 3.5s chunk target
# (TARGET_CHUNK_DURATION_SEC at avatar_realtime_emitter.py:46). Pushing
# sub-3.5s sentences leaves the emitter batcher waiting for more text;
# mid-batch the avatar runs out of audio and stalls 1-3s mid-word.
# Producer-side `build_batch` accumulates sentences until estimated speech
# crosses the same 3.5s target, so the emitter receives a full batch and
# TTSes immediately.


def test_emitter_batch_target_pinned_to_emitter_constant():
    """The batch target must match the emitter's TARGET_CHUNK_DURATION_SEC
    (3.5s). If they drift apart, the mid-word-freeze fix breaks. The emitter
    source of truth lives at
    heygen/temporal/activity/avatar_realtime_emitter.py:46."""
    assert pacing._EMITTER_BATCH_TARGET_SEC == 3.5


def test_build_batch_single_long_sentence_returns_one():
    # A sentence already ≥ target_sec should produce a 1-sentence batch.
    long_sentence = "the quick brown fox jumps over the lazy dog three times in a row"  # 13 words → 5.2s
    calls: list[int] = []

    def get_next() -> str:
        calls.append(1)
        return long_sentence

    batch = pacing.build_batch(get_next, target_sec=3.5)
    assert len(calls) == 1
    assert batch == long_sentence


def test_build_batch_accumulates_short_sentences():
    import math
    # Each "short." is 1 word → 1/SPEECH_UNITS_PER_SEC sec. Need enough to reach 3.5s.
    sentences = iter(["short."] * 100)

    def get_next() -> str:
        return next(sentences)

    batch = pacing.build_batch(get_next, target_sec=3.5)
    n_parts = batch.count(" ") + 1
    # ceil(3.5 * rate) one-word sentences to clear the target
    assert n_parts == math.ceil(3.5 * pacing.SPEECH_UNITS_PER_SEC)
    assert pacing.estimate_audio_seconds(batch) >= 3.5


def test_build_batch_respects_max_sentences_safety_cap():
    # Worst case: empty-ish sentences forever. The cap prevents infinite
    # accumulation. Use 1-char "a" to dodge the empty-skip path.
    inputs = iter(["a"] * 1000)

    def get_next() -> str:
        return next(inputs)

    batch = pacing.build_batch(get_next, target_sec=3.5, max_sentences=5)
    n_parts = batch.count(" ") + 1
    assert n_parts == 5


def test_build_batch_skips_whitespace_only_sentences():
    # The producer might enqueue blanks from a misbehaving template; those
    # should not consume a "slot" — we skip and pull the next one. Provide
    # enough real content for the accumulator to reach the target.
    inputs = iter([
        "", "  ", "first.", "second one.", "  ", "third one here.", "fourth.",
        "fifth sentence.", "sixth.", "seventh.", "eighth.", "ninth.", "tenth.",
    ])

    def get_next() -> str:
        return next(inputs)

    batch = pacing.build_batch(get_next, target_sec=3.5)
    # No empty / whitespace-only entries should appear in the joined output.
    parts = batch.split(" ")
    assert "" not in parts
    # And the batch should have reached the target via real sentences only.
    assert pacing.estimate_audio_seconds(batch) >= 3.5
    # Implicitly verifies the leading blanks were skipped (we'd be short
    # if the blanks had counted as real entries).


def test_build_batch_uses_estimate_audio_seconds():
    """The accumulator must use estimate_audio_seconds — i.e., be tied to the
    same speech-rate heuristic (SPEECH_UNITS_PER_SEC). Verify by constructing a
    sentence whose word count clears the target when divided by the rate."""
    # 9 words / rate — at 2.2 that's ~4.1s, over the 3.5 target (one sentence is enough).
    sentence_at_target = "one two three four five six seven eight nine"
    assert pacing.estimate_audio_seconds(sentence_at_target) == pytest.approx(9 / pacing.SPEECH_UNITS_PER_SEC)

    calls = []

    def get_next() -> str:
        calls.append(1)
        return sentence_at_target

    batch = pacing.build_batch(get_next, target_sec=3.5)
    # One sentence is enough; the accumulator should not pull a second.
    assert len(calls) == 1
    assert batch == sentence_at_target
