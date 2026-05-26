from showrunner.media_telemetry import MediaTelemetryConfig, summarize_marker_log, summarize_media_samples


def test_summarize_media_samples_counts_stall_and_clock_lag():
    samples = [
        {"wall_elapsed_sec": 0.0, "current_time_sec": 10.0, "paused": False, "ready_state": 4, "buffer_ahead_sec": 3.0},
        {"wall_elapsed_sec": 0.5, "current_time_sec": 10.5, "paused": False, "ready_state": 4, "buffer_ahead_sec": 3.0},
        {"wall_elapsed_sec": 1.0, "current_time_sec": 10.5, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.5},
        {"wall_elapsed_sec": 1.5, "current_time_sec": 10.5, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.0},
        {"wall_elapsed_sec": 2.0, "current_time_sec": 11.0, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.2},
    ]

    summary = summarize_media_samples(samples, config=MediaTelemetryConfig(stall_threshold_sec=0.75))

    assert summary["video_sample_count"] == 5
    assert summary["stalls"]["count"] == 1
    assert summary["stalls"]["total_sec"] == 1.0
    assert summary["clock_lag_sec"]["max"] == 1.0
    assert summary["continuous"] is False


def test_summarize_media_samples_accepts_continuous_playback():
    samples = [
        {"wall_elapsed_sec": 0.0, "current_time_sec": 5.0, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.0},
        {"wall_elapsed_sec": 0.5, "current_time_sec": 5.5, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.0},
        {"wall_elapsed_sec": 1.0, "current_time_sec": 6.0, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.0},
    ]

    summary = summarize_media_samples(samples)

    assert summary["stalls"]["count"] == 0
    assert summary["playback_rate_observed"] == 1.0
    assert summary["continuous"] is True


def test_summarize_media_samples_tracks_hls_clock_discontinuity():
    samples = [
        {"wall_elapsed_sec": 0.0, "current_time_sec": 7.0, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.0},
        {"wall_elapsed_sec": 0.5, "current_time_sec": 7.5, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.0},
        {"wall_elapsed_sec": 1.0, "current_time_sec": 1.0, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.0},
        {"wall_elapsed_sec": 1.5, "current_time_sec": 1.5, "paused": False, "ready_state": 4, "buffer_ahead_sec": 2.0},
    ]

    summary = summarize_media_samples(samples)

    assert summary["discontinuities"]["count"] == 1
    assert summary["media_advanced_sec"] == 1.0
    assert summary["continuous"] is False


def test_summarize_marker_log_reports_drift_and_paths():
    lines = [
        '{"marker_alignment_drift_ms": 2.0, "fire_path": "A-player"}',
        '{"marker_alignment_drift_ms": 12.0, "fire_path": "A-player"}',
        '{"marker_alignment_drift_ms": 12.0, "fire_path": "tail-timeout"}',
    ]

    summary = summarize_marker_log(lines)

    assert summary["marker_count"] == 3
    assert summary["drift_ms"]["mean"] == 8.6667
    assert summary["fire_paths"] == {"A-player": 2, "tail-timeout": 1}
