from pathlib import Path

from stream_orchestrator.config import load


def _write_config(path: Path) -> None:
    path.write_text(
        """
api_base_url = "https://api-canary.heygen.com"
api_key_env_var = "HEYGEN_API_KEY"
avatar_id = "avatar"
voice_id = "voice"
seed_text = "..."
bootstrap_continuation_text = "still bootstrapping"
bootstrap_continuation_silence_sec = 27.0
max_session_time_sec = 3600
rotation_lead_sec = 30
max_consecutive_bootstrap_failures = 3
bootstrap_backoff_cap_sec = 30.0
corpus_fallback_alarm_threshold_sec = 30.0
target_low_sec = 30.0
target_high_sec = 45.0
warmup_cap_sec = 60.0
max_silent_sec = 15.0
bootstrap_timeout_sec = 180.0
steady_poll_sec = 5.0
wrapper_server_host = "127.0.0.1"
wrapper_server_port = 8765
current_hls_poll_interval_ms = 1000
log_dir = "logs"
placeholder_corpus_path = "placeholder_corpus.txt"
state_db_path = "state.db"
log_level = "INFO"
""",
        encoding="utf-8",
    )


def test_external_producer_mode_defaults_false(monkeypatch, tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _write_config(config_path)
    monkeypatch.setenv("HEYGEN_API_KEY", "test-key")
    monkeypatch.delenv("STREAM_ORCHESTRATOR_EXTERNAL_PRODUCER_MODE", raising=False)

    cfg = load(config_path)

    assert cfg.external_producer_mode_on_start is False
    assert cfg.bootstrap_continuation_text == "still bootstrapping"
    assert cfg.bootstrap_continuation_silence_sec == 27.0


def test_external_producer_mode_can_be_enabled_by_env(monkeypatch, tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _write_config(config_path)
    monkeypatch.setenv("HEYGEN_API_KEY", "test-key")
    monkeypatch.setenv("STREAM_ORCHESTRATOR_EXTERNAL_PRODUCER_MODE", "1")

    cfg = load(config_path)

    assert cfg.external_producer_mode_on_start is True
