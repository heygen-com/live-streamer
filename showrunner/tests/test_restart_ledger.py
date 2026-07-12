"""Restart ledger: boot history persists; rapid restarts flag + alert."""

from __future__ import annotations

from showrunner.restart_ledger import RestartLedger


def test_single_boot_is_not_rapid(tmp_path) -> None:
    led = RestartLedger(tmp_path / "restart.json", window_sec=300.0, rapid_threshold=3)
    info = led.record_boot(now=1000.0)
    assert info.total_boots == 1
    assert info.recent_in_window == 1
    assert info.rapid is False


def test_rapid_restart_within_window(tmp_path) -> None:
    led = RestartLedger(tmp_path / "restart.json", window_sec=300.0, rapid_threshold=3)
    led.record_boot(now=1000.0)
    led.record_boot(now=1100.0)
    info = led.record_boot(now=1200.0)  # 3 boots within 300s
    assert info.total_boots == 3
    assert info.recent_in_window == 3
    assert info.rapid is True


def test_old_boots_outside_window_not_counted(tmp_path) -> None:
    led = RestartLedger(tmp_path / "restart.json", window_sec=300.0, rapid_threshold=3)
    led.record_boot(now=0.0)
    led.record_boot(now=100.0)
    info = led.record_boot(now=5000.0)  # far past the window
    assert info.total_boots == 3  # all-time count keeps climbing
    assert info.recent_in_window == 1  # only this boot is within 300s
    assert info.rapid is False


def test_total_persists_across_instances(tmp_path) -> None:
    p = tmp_path / "restart.json"
    RestartLedger(p).record_boot(now=1.0)
    info = RestartLedger(p).record_boot(now=2.0)
    assert info.total_boots == 2


def test_rapid_restart_alerts_via_notifier(tmp_path) -> None:
    calls = []

    class _FakeNotifier:
        def alert(self, **kwargs):
            calls.append(kwargs)

    led = RestartLedger(tmp_path / "restart.json", window_sec=300.0, rapid_threshold=2)
    led.record_boot(now=1000.0, notifier=_FakeNotifier())  # not rapid yet
    led.record_boot(now=1050.0, notifier=_FakeNotifier())  # rapid → alert
    assert len(calls) == 1
    assert calls[0]["kind"] == "rapid_restart"


def test_alert_only_on_crossing_into_rapid_not_every_boot(tmp_path) -> None:
    """The Notifier cooldown resets each crash, so we must NOT alert on every
    rapid boot — only the edge into rapid state. Across many rapid boots, a
    single alert fires."""
    calls = []

    class _FakeNotifier:
        def alert(self, **kwargs):
            calls.append(kwargs)

    p = tmp_path / "restart.json"
    # Each boot is a FRESH ledger instance + fresh notifier (mirrors a real
    # crash loop where every restart is a new process).
    RestartLedger(p, window_sec=300.0, rapid_threshold=2).record_boot(now=1000.0, notifier=_FakeNotifier())
    info2 = RestartLedger(p, window_sec=300.0, rapid_threshold=2).record_boot(now=1010.0, notifier=_FakeNotifier())
    info3 = RestartLedger(p, window_sec=300.0, rapid_threshold=2).record_boot(now=1020.0, notifier=_FakeNotifier())
    info4 = RestartLedger(p, window_sec=300.0, rapid_threshold=2).record_boot(now=1030.0, notifier=_FakeNotifier())

    assert info2.rapid is True and info2.crossed_into_rapid is True
    assert info3.rapid is True and info3.crossed_into_rapid is False
    assert info4.rapid is True and info4.crossed_into_rapid is False
    # Exactly ONE alert across the whole crash loop.
    assert len(calls) == 1


def test_recovery_then_re_entry_alerts_again(tmp_path) -> None:
    calls = []

    class _FakeNotifier:
        def alert(self, **kwargs):
            calls.append(kwargs)

    p = tmp_path / "restart.json"
    led = lambda: RestartLedger(p, window_sec=100.0, rapid_threshold=2)
    led().record_boot(now=1000.0, notifier=_FakeNotifier())
    led().record_boot(now=1010.0, notifier=_FakeNotifier())  # crossed → alert 1
    # Long gap: boots fall out of the window, rapid state clears.
    led().record_boot(now=5000.0, notifier=_FakeNotifier())  # not rapid (was_rapid reset)
    led().record_boot(now=5010.0, notifier=_FakeNotifier())  # crossed again → alert 2
    assert len(calls) == 2


def test_corrupt_ledger_file_does_not_crash(tmp_path) -> None:
    p = tmp_path / "restart.json"
    p.write_text("{not valid json", encoding="utf-8")
    info = RestartLedger(p).record_boot(now=1.0)
    # Treated as a fresh ledger rather than raising.
    assert info.total_boots == 1
