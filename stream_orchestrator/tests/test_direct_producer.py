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
    session = _FakeSession(runway_sec=40.0)          # estimate 40, no words seen
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=30.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_clock_source"] == "producer_estimate_fuse"
    assert snap["runway_sec"] == 35.0                # min(estimate 40, fuse clamp 35)
    assert snap["player_clock_reason"] == "warmup"
    assert snap["buffered_word_end_sec"] is None


def test_runway_fuse_when_word_stream_goes_stale(tmp_path: Path) -> None:
    """Words seen earlier but the SSE went silent > stale window. word_end is
    frozen, but currentTime keeps advancing, so B = word_end − currentTime still
    DRAINS accurately — that's the real backlog the avatar has left to play. Use
    it (clamped), NOT the drifting wall estimate. Fix for the words-stale
    over-push (fbb27f1, ported 2026-07-10)."""
    from stream_orchestrator.http_server import _direct_runway_snapshot
    from stream_orchestrator.session_clock import SessionClock
    now = 2_000_000
    session = _FakeSession(runway_sec=22.0)          # wall estimate 22 (ignored on stale path)
    session.latest_word_end_sec = 100.0              # last TTS'd word at media-time 100s
    session.latest_word_end_at_monotonic = time.monotonic() - 30.0   # 30s ago → stale (>25)
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=30.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_clock_source"] == "producer_estimate_fuse"
    assert snap["runway_sec"] == 35.0                # B = 100 − 30 = 70, clamped to fuse ceiling 35
    assert snap["player_clock_reason"] == "words_stale"


def test_runway_stale_fuse_ignores_negative_wall_estimate(tmp_path: Path) -> None:
    """Regression for the words-stale over-push balloon: on a long session the
    wall estimate drifts NEGATIVE and, under the old min(estimate, clamp) fuse,
    leaked through → gate read 'starving' → pusher force-fed → ~90s backlog
    balloon + cue desync. The draining B (never negative) must win instead."""
    from stream_orchestrator.http_server import _direct_runway_snapshot
    from stream_orchestrator.session_clock import SessionClock
    now = 2_000_000
    session = _FakeSession(runway_sec=-8.0)          # estimate drifted negative on a long run
    session.latest_word_end_sec = 120.0              # 15s of real TTS'd audio still buffered
    session.latest_word_end_at_monotonic = time.monotonic() - 30.0   # stale
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=105.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_sec"] == 15.0                # B = 120 − 105, NOT the negative estimate
    assert snap["runway_sec"] > 0                    # never signals false starvation


def test_runway_stale_fuse_drains_to_zero(tmp_path: Path) -> None:
    """The other old-fuse failure: a HIGH wall estimate made min(estimate, clamp)
    report a full buffer even as the real backlog emptied → under-push → dead
    air. The draining B must fall toward 0 so the pusher refills in time."""
    from stream_orchestrator.http_server import _direct_runway_snapshot
    from stream_orchestrator.session_clock import SessionClock
    now = 2_000_000
    session = _FakeSession(runway_sec=40.0)          # optimistic wall estimate
    session.latest_word_end_sec = 100.0              # only 2s of real audio left
    session.latest_word_end_at_monotonic = time.monotonic() - 30.0   # stale
    clock = SessionClock()
    clock.record(_fresh_anchor(session_id="stream-1", current_time_sec=98.0, now_wall_ms=now))
    snap = _direct_runway_snapshot(session, clock, now_wall_ms=now)
    assert snap["runway_sec"] == 2.0                 # B = 100 − 98, reflects the near-empty buffer
