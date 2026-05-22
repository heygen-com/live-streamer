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
        self.appended: list[str] = []
        self.last_push_at_monotonic = time.monotonic() - 12.0

    def runway_sec(self) -> float:
        return self._runway_sec

    async def append_text(self, delta: str) -> int:
        self.appended.append(delta)
        self._runway_sec += 4.0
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


def test_direct_mode_endpoint_pauses_placeholder_feeder(tmp_path: Path) -> None:
    supervisor = _FakeSupervisor(_FakeSession())
    with _client(supervisor, tmp_path) as client:
        response = client.post("/producer/direct_mode", json={"enabled": True})

    assert response.status_code == 200
    assert response.json()["external_producer_mode"] is True
    assert supervisor.external_producer_mode is True


def test_push_segment_appends_directly_to_active_session(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=8.0)
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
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
    assert session.appended == ["Live browser check starts now."]
    assert supervisor.external_producer_mode is True
    body = response.json()
    assert body["accepted"] is True
    assert body["sentences_enqueued"] == 0
    assert body["buffered_bytes"] == 1234


def test_push_segment_rejects_when_runway_is_too_high_and_pauses_feeder(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=40.0)
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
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


def test_runway_includes_producer_silence(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=12.0)
    session.last_push_at_monotonic = time.monotonic() - 26.0
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
        response = client.get("/producer/runway")

    assert response.status_code == 200
    body = response.json()
    assert body["runway_sec"] == 12.0
    assert body["producer_silence_sec"] >= 25.0
    assert body["producer_silence_state"] == "danger"


def test_debug_state_includes_recent_direct_push_text_and_markers(tmp_path: Path) -> None:
    session = _FakeSession(runway_sec=8.0)
    supervisor = _FakeSupervisor(session)
    with _client(supervisor, tmp_path) as client:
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
    assert body["current"]["producer_silence_sec"] < 1.0
    assert body["current"]["producer_silence_state"] == "ok"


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
