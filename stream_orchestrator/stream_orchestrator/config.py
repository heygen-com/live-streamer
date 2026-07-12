"""Config loader.

Reads `config.toml` from the project root (or a path supplied via the
STREAM_ORCHESTRATOR_CONFIG env var) and exposes a frozen dataclass.

API key is read from the env var named by `api_key_env_var`. It is NEVER
written into a file or logged.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    # ─── API ────────────────────────────────────────────────────────────
    api_base_url: str
    api_key_env_var: str
    api_key: str  # resolved from os.environ[api_key_env_var]
    avatar_id: str
    voice_id: str
    seed_text: str
    bootstrap_continuation_text: str
    bootstrap_continuation_silence_sec: float

    # ─── Session lifecycle ──────────────────────────────────────────────
    # Informational only — server resolves the actual cap from Nacos at
    # avatar_realtime_v3.py:401; we cannot pass this on create. See
    # PHASE_3_DESIGN.md §3. Mirror the server-side value here.
    max_session_time_sec: int
    rotation_lead_sec: int

    # ─── Recovery (Phase 3) ─────────────────────────────────────────────
    max_consecutive_bootstrap_failures: int
    bootstrap_backoff_cap_sec: float

    # ─── Module 2 producer queue + operational signals ──────────────────
    # If placeholder-corpus fallback persists past this many seconds (rolling
    # episode, reset on transition back to producer_queue), emit
    # supervisor.corpus_fallback_alarm at ERROR. See MODULE_2_ARCHITECTURE.md §8.1.
    corpus_fallback_alarm_threshold_sec: float
    external_producer_mode_on_start: bool
    # When False (config.toml), the supervisor opens exactly ONE session and never
    # auto-creates another — not on bootstrap timeout, not on session death. One
    # create request, then wait on it; if it never provisions or later dies, the
    # stream goes dark until a manual restart (operator is paged). Default True keeps
    # the indefinite recovery loop. Env: STREAM_ORCHESTRATOR_RECOVER_ON_SESSION_DEATH.
    recover_on_session_death: bool

    # ─── Pacing ─────────────────────────────────────────────────────────
    target_low_sec: float
    target_high_sec: float
    warmup_cap_sec: float
    max_silent_sec: float

    # ─── Polling ────────────────────────────────────────────────────────
    bootstrap_timeout_sec: float
    # Milestone deadline for a session to PROVISION its HLS (reach has_hls /
    # streaming), much shorter than the full bootstrap_timeout_sec. A healthy
    # session warms up in ~10s (HeyGen's own TTFF spec is <5s); a session that
    # froze-then-rotated into a dead replacement sits status=pending
    # has_hls=false indefinitely. Abandoning at this deadline turns a 73s+
    # dead-air stall into a fast bootstrap failure that counts toward the
    # max_consecutive_bootstrap_failures breaker. Env override:
    # STREAM_ORCHESTRATOR_HLS_PROVISION_DEADLINE_SEC.
    hls_provision_deadline_sec: float
    steady_poll_sec: float

    # ─── Local HTTP server ──────────────────────────────────────────────
    wrapper_server_host: str
    wrapper_server_port: int
    current_hls_poll_interval_ms: int

    # ─── Module 3 integration (activity screen) ─────────────────────────
    # Shared filesystem cache directory. Module 3 (activity_screen daemon)
    # writes Playwright PNGs here; Module 1 serves them via
    # /activity/screenshot/{key}.png. Default lives under $HOME so it
    # survives process restarts and stays out of the repo. See
    # MODULE_3_ARCHITECTURE.md §5.
    activity_cache_dir: Path

    # ─── Logging + persistence ──────────────────────────────────────────
    project_root: Path
    log_dir: Path
    placeholder_corpus_path: Path
    state_db_path: Path
    log_level: str


def load(config_path: Path | None = None) -> Config:
    """Load config from TOML. The TOML's relative paths are resolved against
    the directory containing the config file, so the orchestrator can be
    started from any cwd."""
    if config_path is None:
        env_override = os.environ.get("STREAM_ORCHESTRATOR_CONFIG")
        if env_override:
            config_path = Path(env_override)
        else:
            # Default: config.toml next to this package's parent dir.
            config_path = Path(__file__).resolve().parent.parent / "config.toml"

    config_path = config_path.resolve()
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Config file not found at {config_path}. "
            "Set STREAM_ORCHESTRATOR_CONFIG or copy config.toml to the project root."
        )

    with config_path.open("rb") as f:
        raw = tomllib.load(f)

    project_root = config_path.parent

    def _path(key: str) -> Path:
        p = Path(raw[key])
        return p if p.is_absolute() else (project_root / p).resolve()

    api_key_env_var = raw["api_key_env_var"]
    api_key = os.environ.get(api_key_env_var)
    if not api_key:
        raise RuntimeError(
            f"Environment variable {api_key_env_var} is not set. "
            "Export your HeyGen API key before starting the orchestrator."
        )

    activity_section = raw.get("activity", {})
    activity_cache_raw = activity_section.get(
        "cache_dir",
        "~/.experiment-framework/activity_cache",
    )
    activity_cache_dir = Path(activity_cache_raw).expanduser()
    if not activity_cache_dir.is_absolute():
        activity_cache_dir = (project_root / activity_cache_dir).resolve()
    activity_cache_dir.mkdir(parents=True, exist_ok=True)

    return Config(
        api_base_url=raw["api_base_url"].rstrip("/"),
        api_key_env_var=api_key_env_var,
        api_key=api_key,
        avatar_id=raw["avatar_id"],
        voice_id=raw["voice_id"],
        seed_text=raw["seed_text"],
        bootstrap_continuation_text=raw.get("bootstrap_continuation_text", ""),
        bootstrap_continuation_silence_sec=float(raw.get("bootstrap_continuation_silence_sec", 0.0)),
        max_session_time_sec=int(raw["max_session_time_sec"]),
        rotation_lead_sec=int(raw["rotation_lead_sec"]),
        max_consecutive_bootstrap_failures=int(raw.get("max_consecutive_bootstrap_failures", 3)),
        bootstrap_backoff_cap_sec=float(raw.get("bootstrap_backoff_cap_sec", 30.0)),
        corpus_fallback_alarm_threshold_sec=float(raw.get("corpus_fallback_alarm_threshold_sec", 30.0)),
        external_producer_mode_on_start=_bool_env_override(
            "STREAM_ORCHESTRATOR_EXTERNAL_PRODUCER_MODE",
            default=bool(raw.get("external_producer_mode_on_start", False)),
        ),
        recover_on_session_death=_bool_env_override(
            "STREAM_ORCHESTRATOR_RECOVER_ON_SESSION_DEATH",
            default=bool(raw.get("recover_on_session_death", True)),
        ),
        target_low_sec=float(raw["target_low_sec"]),
        target_high_sec=float(raw["target_high_sec"]),
        warmup_cap_sec=float(raw["warmup_cap_sec"]),
        max_silent_sec=float(raw.get("max_silent_sec", 0.0)),
        bootstrap_timeout_sec=float(raw["bootstrap_timeout_sec"]),
        hls_provision_deadline_sec=_float_env_override(
            "STREAM_ORCHESTRATOR_HLS_PROVISION_DEADLINE_SEC",
            default=float(raw.get("hls_provision_deadline_sec", 20.0)),
        ),
        steady_poll_sec=float(raw["steady_poll_sec"]),
        wrapper_server_host=raw["wrapper_server_host"],
        wrapper_server_port=int(raw["wrapper_server_port"]),
        current_hls_poll_interval_ms=int(raw["current_hls_poll_interval_ms"]),
        activity_cache_dir=activity_cache_dir,
        project_root=project_root,
        log_dir=_path("log_dir"),
        placeholder_corpus_path=_path("placeholder_corpus_path"),
        state_db_path=_path("state_db_path"),
        log_level=raw["log_level"].upper(),
    )


def _float_env_override(name: str, *, default: float) -> float:
    """Read a float from env `name`, falling back to `default` (the toml value).
    A malformed value logs nothing here — it raises ValueError at load, which is
    the right loud failure for a misconfigured deadline."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _bool_env_override(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
