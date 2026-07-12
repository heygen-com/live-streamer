from types import SimpleNamespace

from stream_orchestrator.producer_queue import SOURCE_PLACEHOLDER_FALLBACK
from stream_orchestrator.supervisor import _FallbackMonitor


class _FakeSource:
    last_source = SOURCE_PLACEHOLDER_FALLBACK


def test_fallback_monitor_alarms_on_prolonged_placeholder_fallback(caplog) -> None:
    monitor = _FallbackMonitor(
        SimpleNamespace(stream_id="stream-1"),
        _FakeSource(),
        max_age_sec=0.0,
    )

    monitor._tick()
    monitor._tick()

    assert "supervisor.corpus_fallback_alarm" in caplog.text


def test_fallback_monitor_suppresses_alarm_in_external_producer_mode(caplog) -> None:
    monitor = _FallbackMonitor(
        SimpleNamespace(stream_id="stream-1"),
        _FakeSource(),
        max_age_sec=0.0,
        suppress_alarm=lambda: True,
    )

    monitor._tick()
    monitor._tick()

    assert "supervisor.corpus_fallback_alarm" not in caplog.text
