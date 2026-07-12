"""Direct-producer contract for showrunner-controlled avatar speech."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from stream_orchestrator.activity_state import ActivityState
from stream_orchestrator.http_server import build_app
from stream_orchestrator.producer_queue import ScriptIngestor, SentenceSource
from stream_orchestrator.session_clock import SessionClock
from stream_orchestrator.supervisor import SessionSupervisor


class _FakeSession:
    def __init__(self, *, runway_sec: float = 0.0, status: str = "streaming") -> None:
        self.stream_id = "stream-1"
        self.last_status = status
        self._runway_sec = runway_sec
        self.cumulative_speech_seconds = runway_sec
        self.appended: list[str] = []
        self.last_push_at_monotonic = time.monotonic() - 12.0

    def runway_sec(self) -> float:
        return self._runway_sec

    async def append_text(self, delta: str) -> int:
        self.appended.append(delta)
        self._runway_sec += 4.0
        self.cumulative_speech_seconds += 4.0
        self.last_push_at_monotonic = time.monotonic()
        return 1234

    def to_health_dict(self) -> dict:
        return {
            "stream_id": self.stream_id,
            "status": self.last_status,
            "runway_sec": self._runway_sec,
            "append_count": len(self.appended),
        }


class _FakeSupervisor:
    def __init__(self, session: _FakeSession | None) -> None:
        self.current_session = session
        self.sentence_source = SentenceSource(_placeholder_iter())
        self.hls_version = 0
        self.uptime_sec = 0.0
        self._stop = asyncio.Event()
        self.external_producer_mode = False

    def set_external_producer_mode(self, enabled: bool) -> None:
        self.external_producer_mode = enabled


def _placeholder_iter():
    while True:
        yield "placeholder."


def _cfg(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        current_hls_poll_interval_ms=1000,
        activity_cache_dir=tmp_path,
        api_base_url="http://heygen.test",
        api_key="test-key",
    )


def _client(supervisor: _FakeSupervisor, tmp_path: Path) -> TestClient:
    ingestor = ScriptIngestor(supervisor.sentence_source)
    app = build_app(supervisor, ingestor, _cfg(tmp_path), activity_state=ActivityState(), session_clock=SessionClock())
    return TestClient(app)


def _post_fresh_player_clock(client: TestClient, *, current_time_sec: float = 0.0) -> None:
    now_ms = int(time.time() * 1000)
    response = client.post(
        "/control/video_started",
        json={
            "session_id": "stream-1",
            "wall_time_at_session_t0_ms": int(now_ms - current_time_sec * 1000),
            "sampled_at_wall_ms": now_ms,
            "sample_video_current_time_sec": current_time_sec,
            "client_id": "primary-test",
        },
    )
    assert response.status_code == 202


def test_direct_mode_endpoint_pauses_placeholder_feeder(tmp_path: Path) -> None:
    supervisor = _FakeSupervisor(_FakeSession())
    with _client(supervisor, tmp_path) as client:
        response = client.post("/producer/direct_mode", json={"enabled": True})

    assert response.status_code == 200
    assert response.json()["external_producer_mode"] is True
    assert supervisor.external_producer_mode is True


def test_video_clock_anchor_ignores_stale_session_id(tmp_path: Path) -> None:
    supervisor = _FakeSupervisor(_FakeSession())
    ingestor = ScriptIngestor(supervisor.sentence_source)
    session_clock = SessionClock()
    app = build_app(supervisor, ingestor, _cfg(tmp_path), activity_state=ActivityState(), session_clock=session_clock)

    stale_payload = {
        "session_id": "previous-stream",
        "wall_time_at_session_t0_ms": 1000,
        "sampled_at_wall_ms": 2000,
        "sample_video_current_time_sec": 1.0,
    }
    live_payload = {**stale_payload, "session_id": "stream-1"}
    with TestClient(app) as client:
        stale = client.post("/control/video_started", json=stale_payload)
        assert session_clock.anchor is None
        live = client.post("/control/video_started", json=live_payload)

    assert stale.status_code == 202
    assert live.status_code == 202
    assert session_clock.anchor is not None
    assert session_clock.anchor.session_id == "stream-1"


def test_video_clock_anchor_ignores_secondary_player_while_primary_active(tmp_path: Path) -> None:
    supervisor = _FakeSupervisor(_FakeSession())
    ingestor = ScriptIngestor(supervisor.sentence_source)
    session_clock = SessionClock()
    app = build_app(supervisor, ingestor, _cfg(tmp_path), activity_state=ActivityState(), session_clock=session_clock)

    primary_payload = {
        "session_id": "stream-1",
        "wall_time_at_session_t0_ms": 1000,
        "sampled_at_wall_ms": 2000,
        "sample_video_current_time_sec": 1.0,
        "client_id": "obs-source",
    }
    secondary_payload = {
        **primary_payload,
        "wall_time_at_session_t0_ms": 9000,
        "sampled_at_wall_ms": 2250,
        "sample_video_current_time_sec": 1.2,
        "client_id": "side-monitor",
    }
    with TestClient(app) as client:
        assert client.post("/control/video_started", json=primary_payload).status_code == 202
        assert client.post("/control/video_started", json=secondary_payload).status_code == 202

    assert session_clock.anchor is not None
    assert session_clock.anchor.client_id == "obs-source"
    assert session_clock.anchor.wall_time_at_session_t0_ms == 1000


def test_push_segment_appends_directly_to_active_session(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=8.0)
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        _post_fresh_player_clock(client)
        response = client.post(
            "/producer/push_segment",
            json={
                "script": "Live browser check starts now.",
                "markers": [{"type": "CUE", "char_offset": 5, "payload": "{}"}],
                "segment_id": "seg-1",
                "max_runway_sec": 25.0,
            },
        )

    assert response.status_code == 200
    # The wire payload prepends a single space so HeyGen's tokenizer can't
    # glue this segment's first word to the previous segment's last word
    # (see http_server.py — fixes the segment-boundary bug observed when
    # `seg N ends with later.` and `seg N+1 starts with 'Graphs`).
    assert session.appended == [" Live browser check starts now."]
    assert supervisor.external_producer_mode is True
    body = response.json()
    assert body["accepted"] is True
    assert body["sentences_enqueued"] == 0
    assert body["buffered_bytes"] == 1234


def test_push_segment_rejects_when_runway_is_too_high_and_pauses_feeder(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=40.0)
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        _post_fresh_player_clock(client)
        response = client.post(
            "/producer/push_segment",
            json={
                "script": "This should wait.",
                "markers": [],
                "segment_id": "seg-1",
                "max_runway_sec": 25.0,
            },
        )

    assert response.status_code == 409
    assert session.appended == []
    assert supervisor.external_producer_mode is True
    assert response.json()["reason"] == "runway_above_direct_push_threshold"


def test_push_segment_rejects_when_player_clock_is_not_ready(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=8.0)
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        response = client.post(
            "/producer/push_segment",
            json={
                "script": "This should not leave the showrunner yet.",
                "markers": [{"type": "CUE", "char_offset": 5, "payload": "{}"}],
                "segment_id": "seg-1",
                "max_runway_sec": 25.0,
            },
        )

    assert response.status_code == 409
    assert session.appended == []
    assert response.json()["reason"] == "player_clock_not_ready"


def test_push_segment_returns_409_when_session_remote_gone(tmp_path: Path) -> None:
    # RC-1: a session HeyGen destroyed still reports last_status="streaming", so
    # it passes the gate — but remote_gone must yield a distinct 409 (NOT a 500 /
    # append attempt), so the showrunner treats it as a transient deferral and
    # retries until M1 swaps in a fresh session, instead of escalating to a
    # browser_failure_alarm storm.
    session = _FakeSession(runway_sec=8.0)
    session.remote_gone = True
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        response = client.post(
            "/producer/push_segment",
            json={
                "script": "Session is dead; do not append.",
                "markers": [],
                "segment_id": "seg-1",
                "max_runway_sec": 25.0,
            },
        )

    assert response.status_code == 409
    assert response.json()["reason"] == "session_remote_gone"
    assert session.appended == []  # early guard returns before any append


def test_push_segment_returns_503_without_streaming_session(tmp_path: Path) -> None:
    supervisor = _FakeSupervisor(None)
    with _client(supervisor, tmp_path) as client:
        response = client.post(
            "/producer/push_segment",
            json={
                "script": "No session yet.",
                "markers": [],
                "segment_id": "seg-1",
            },
        )

    assert response.status_code == 503


def test_runway_omits_legacy_producer_silence(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=12.0)
    session.last_push_at_monotonic = time.monotonic() - 26.0
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        response = client.get("/producer/runway")

    assert response.status_code == 200
    body = response.json()
    assert body["runway_sec"] == 12.0
    assert "producer_silence_sec" not in body
    assert "producer_silence_state" not in body


def test_runway_is_word_end_backlog_when_words_fresh(tmp_path: Path) -> None:
    """#2 (2026-06-04): with a fresh player clock AND a fresh words stream,
    runway_sec = B = latest_word_end − currentTime (the real TTS'd backlog)."""
    session = _FakeSession(runway_sec=50.0)
    session.latest_word_end_sec = 50.0
    session.latest_word_end_at_monotonic = time.monotonic()  # fresh words
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        _post_fresh_player_clock(client, current_time_sec=12.39)
        body = client.get("/producer/runway").json()

    assert body["player_clock_ready"] is True
    assert body["runway_clock_source"] == "player_backlog"
    assert body["runway_sec"] == 37.61                      # B = 50 − 12.39
    assert body["buffered_word_end_sec"] == 50.0
    assert body["player_clock_current_time_sec"] == 12.39


def test_debug_state_includes_recent_direct_push_text_and_markers(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=8.0)
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        _post_fresh_player_clock(client)
        response = client.post(
            "/producer/push_segment",
            json={
                "script": "Exact text the avatar should say.",
                "markers": [{"type": "CUE", "char_offset": 11, "payload": '{"op":"point","target":"clock"}'}],
                "segment_id": "seg-debug",
                "max_runway_sec": 25.0,
            },
        )
        assert response.status_code == 200

        debug_response = client.get("/debug/state")

    assert debug_response.status_code == 200
    body = debug_response.json()
    assert body["current"]["stream_id"] == "stream-1"
    assert body["recent_pushes"][0]["segment_id"] == "seg-debug"
    assert body["recent_pushes"][0]["script"] == "Exact text the avatar should say."
    assert body["recent_pushes"][0]["marker_count"] == 1
    assert body["recent_pushes"][0]["markers"][0]["payload"] == '{"op":"point","target":"clock"}'
    assert "producer_silence_sec" not in body["current"]
    assert "producer_silence_state" not in body["current"]


def test_debug_state_includes_showrunner_debug_events(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=8.0)
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        posted = client.post(
            "/debug/showrunner_event",
            json={
                "kind": "llm_response",
                "payload": {"phase": "scene", "raw_response": '{"topic":"debug"}'},
                "at_wall_ms": 123,
            },
        )
        debug_response = client.get("/debug/state")

    assert posted.status_code == 202
    assert debug_response.status_code == 200
    body = debug_response.json()
    assert body["showrunner_events"][0]["kind"] == "llm_response"
    assert body["showrunner_events"][0]["payload"]["raw_response"] == '{"topic":"debug"}'
    assert body["showrunner_events"][0]["at_wall_ms"] == 123


def test_supervisor_direct_mode_pauses_current_and_future_feeders() -> None:
    supervisor = SessionSupervisor(
        SimpleNamespace(),
        SimpleNamespace(),
        SentenceSource(_placeholder_iter()),
        SimpleNamespace(),
    )
    feeder = SimpleNamespace(paused=False, resumed=False)
    feeder.pause = lambda: setattr(feeder, "paused", True)
    feeder.resume = lambda: setattr(feeder, "resumed", True)
    supervisor._active_feeder = feeder
    supervisor._current = SimpleNamespace(last_status="streaming")

    supervisor.set_external_producer_mode(True)
    assert supervisor.external_producer_mode is True
    assert feeder.paused is True

    supervisor.set_external_producer_mode(False)
    assert supervisor.external_producer_mode is False
    assert feeder.resumed is True


def test_supervisor_direct_mode_pauses_feeder_during_bootstrap() -> None:
    supervisor = SessionSupervisor(
        SimpleNamespace(),
        SimpleNamespace(),
        SentenceSource(_placeholder_iter()),
        SimpleNamespace(),
    )
    feeder = SimpleNamespace(paused=False)
    feeder.pause = lambda: setattr(feeder, "paused", True)
    supervisor._active_feeder = feeder
    supervisor._current = SimpleNamespace(last_status="pending")

    supervisor.set_external_producer_mode(True)

    assert supervisor.external_producer_mode is True
    assert feeder.paused is True


def test_supervisor_can_start_in_external_producer_mode() -> None:
    supervisor = SessionSupervisor(
        SimpleNamespace(external_producer_mode_on_start=True),
        SimpleNamespace(),
        SentenceSource(_placeholder_iter()),
        SimpleNamespace(),
    )

    assert supervisor.external_producer_mode is True


# ─── runway is the wall-elapsed estimate; word_end is telemetry only ─────────
# (2026-06-03 keyed runway off max(estimate, word_end) − currentTime; 2026-06-04
#  REVERTED — that LED rendered video and starved the avatar. See
#  _direct_runway_snapshot + memory: push-buffer-cap-semantics.)

def test_max_word_end_in_chunk_parses_largest_end() -> None:
    from stream_orchestrator.http_server import _max_word_end_in_chunk
    chunk = (
        'data: {"words":[{"word":"hello","start":1.0,"end":1.4},'
        '{"word":"world","start":1.4,"end":2.1}]}\n\n'
    )
    assert _max_word_end_in_chunk(chunk) == 2.1
    assert _max_word_end_in_chunk(": keep-alive\n\n") == 0.0
    assert _max_word_end_in_chunk("data: not json\n\n") == 0.0


def _fresh_anchor(*, session_id: str, current_time_sec: float, now_wall_ms: int) -> "ClockAnchor":
    from stream_orchestrator.session_clock import ClockAnchor
    return ClockAnchor(
        session_id=session_id,
        wall_time_at_session_t0_ms=now_wall_ms - int(current_time_sec * 1000),
        sampled_at_wall_ms=now_wall_ms - 100,   # 100ms old → fresh
        sample_video_current_time_sec=current_time_sec,
        client_id="obs",
    )


def test_runway_backlog_uses_word_end_not_estimate(tmp_path: Path) -> None:
    """B keys off the REAL word_end (HeyGen's TTS'd position), not our words/2.2
    `cumulative` estimate. Fresh words → source=player_backlog, runway = B."""
    from stream_orchestrator.http_server import _direct_runway_snapshot
    from stream_orchestrator.session_clock import SessionClock
    now = 2_000_000
    session = _FakeSession(runway_sec=40.0)          # cumulative estimate = 40
    session.latest_word_end_sec = 80.0               # HeyGen has TTS'd to 80s
    session.latest_word_end_at_monotonic = time.monotonic()   # fresh stream
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=30.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_clock_source"] == "player_backlog"
    assert snap["runway_sec"] == 50.0                # B = 80 − 30 (word_end, NOT estimate 40)
    assert snap["player_clock_ready"] is True
    assert snap["buffered_word_end_sec"] == 80.0


def test_runway_fuse_to_clamped_estimate_on_warmup(tmp_path: Path) -> None:
    """No words yet (warmup) → fuse to the wall estimate, CLAMPED to the fuse
    ceiling so a high estimate can't park a huge queue before words arrive."""
    from stream_orchestrator.http_server import _direct_runway_snapshot
    from stream_orchestrator.session_clock import SessionClock
    now = 2_000_000
    session = _FakeSession(runway_sec=80.0)          # estimate 80, no words seen
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=30.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_clock_source"] == "producer_estimate_fuse"
    assert snap["runway_sec"] == 60.0                # min(estimate 80, fuse clamp 60)
    assert snap["player_clock_reason"] == "warmup"
    assert snap["buffered_word_end_sec"] is None


def test_runway_fuse_when_word_stream_goes_stale(tmp_path: Path) -> None:
    """Words seen earlier but the SSE went silent > stale window. currentTime is
    fresh (passed the age check), so the REAL backlog B = word_end − currentTime
    drains accurately as the avatar plays the buffer — use B (NOT the wall
    estimate, which drifts negative), clamped to the fuse ceiling. A genuinely
    DEEP buffer must read at/above the high-water cap so the gate holds; it must
    NOT be clamped down into the gate's push/cap dead zone (see _FUSE_CLAMP_SEC,
    which regression-fixed the 2026-06-05 session-0e83dfa3 stall)."""
    from stream_orchestrator.http_server import _direct_runway_snapshot
    from stream_orchestrator.session_clock import SessionClock
    now = 2_000_000
    session = _FakeSession(runway_sec=22.0)          # wall estimate 22 (ignored — B wins)
    session.latest_word_end_sec = 100.0              # frozen max while SSE silent
    session.latest_word_end_at_monotonic = time.monotonic() - 30.0   # 30s ago → stale (>25)
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=30.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_clock_source"] == "producer_estimate_fuse"
    assert snap["runway_sec"] == 60.0                # min(B = word_end 100 − currentTime 30 = 70, fuse clamp 60)
    assert snap["player_clock_reason"] == "words_stale"
    assert snap["buffered_word_end_sec"] == 100.0


def test_runway_fuse_uses_draining_backlog_below_ceiling(tmp_path: Path) -> None:
    """Words stale but currentTime fresh, and BOTH generated-position signals
    (word_end AND cumulative_speech) are low — a genuinely drained buffer with no
    hidden backlog. Report the backlog AS-IS (unclamped) so it keeps draining
    toward the push threshold and the gate can push again, instead of
    dead-zone-stalling on a clamped value."""
    from stream_orchestrator.http_server import _direct_runway_snapshot
    from stream_orchestrator.session_clock import SessionClock
    now = 2_000_000
    session = _FakeSession(runway_sec=50.0)          # cumulative 50 ≈ word_end 50: truly drained
    session.latest_word_end_sec = 50.0
    session.latest_word_end_at_monotonic = time.monotonic() - 30.0   # stale (>25)
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=30.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_clock_source"] == "producer_estimate_fuse"
    assert snap["runway_sec"] == 20.0                # max(word_end 50, cumulative 50) − 30, below clamp 60 → unclamped
    assert snap["player_clock_reason"] == "words_stale"


def test_runway_fuse_holds_when_cumulative_high_during_stall(tmp_path: Path) -> None:
    """REGRESSION (2026-06-07, session 4747a5b2): when the word stream goes stale,
    word_end FREEZES while we keep pushing text — so word_end − currentTime drains
    toward 0 and the OLD fuse reported a near-empty runway, driving an unbounded
    over-push that ballooned the backend render backlog to ~900s and monopolized
    the GPU worker (which then starved the next sessions into bootstrap_timeout).
    The fuse must instead read the real backlog from cumulative_speech_seconds
    (our own push counter) and currentTime (player anchor) — BOTH stay fresh during
    a word-SSE drop — so a stalled player reports its true LARGE backlog and the
    gate HOLDS (clamped to the ceiling) rather than over-feeding."""
    from stream_orchestrator.http_server import _direct_runway_snapshot
    from stream_orchestrator.session_clock import SessionClock
    now = 2_000_000
    session = _FakeSession(runway_sec=900.0)         # we have pushed ~900s of speech
    session.latest_word_end_sec = 50.0               # word_end FROZEN at 50 (SSE died early)
    session.latest_word_end_at_monotonic = time.monotonic() - 30.0   # stale (>25)
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=30.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_clock_source"] == "producer_estimate_fuse"
    # max(word_end 50, cumulative 900) − currentTime 30 = 870 → clamped to ceiling 60.
    # The OLD code returned word_end 50 − 30 = 20 here → gate over-pushed. 60 >> the
    # showrunner high-water (35) so the gate now HOLDS.
    assert snap["runway_sec"] == 60.0
    assert snap["player_clock_reason"] == "words_stale"
