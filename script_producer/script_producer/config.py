"""Config loader for the script producer (Module 2).

Mirrors Module 1's pattern: TOML on disk for tunables, env vars for secrets,
all paths resolved relative to the config file's directory.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    # ─── Module 1 contract ──────────────────────────────────────────────
    orchestrator_base_url: str

    # ─── API access ─────────────────────────────────────────────────────
    github_token_env_var: str
    github_token: str
    claude_api_key_env_var: str
    claude_api_key: str

    # ─── Models ─────────────────────────────────────────────────────────
    generation_model: str
    validation_model: str
    generation_max_tokens: int
    generation_target_words: int
    generation_timeout_sec: float

    # ─── Phase 1 selection (Phase 3: last-resort tier seed list) ────────
    phase_1_repos: list[str]

    # ─── Phase 3: tier weights + per-tier knobs ─────────────────────────
    tier_weights: dict[str, float]
    trending_url: str
    trending_cache_ttl_hours: int
    backlog_cooldown_days: int
    patter_min_covered: int
    patter_dedup_window_hours: float
    tier_max_attempts: int

    # ─── Backpressure ───────────────────────────────────────────────────
    queue_target_minutes: int
    runway_poll_interval_sec: float
    producer_queue_low_watermark_sentences: int

    # ─── Paths ──────────────────────────────────────────────────────────
    project_root: Path
    log_dir: Path
    state_db_path: Path
    show_bible_path: Path
    generation_prompt_path: Path
    patter_prompt_path: Path
    backlog_seed_path: Path
    marker_events_log_path: Path
    log_level: str


def load(config_path: Path | None = None) -> Config:
    if config_path is None:
        env_override = os.environ.get("SCRIPT_PRODUCER_CONFIG")
        if env_override:
            config_path = Path(env_override)
        else:
            config_path = Path(__file__).resolve().parent.parent / "producer_config.toml"

    config_path = config_path.resolve()
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Config not found at {config_path}. "
            "Set SCRIPT_PRODUCER_CONFIG or copy producer_config.toml to the project root."
        )

    with config_path.open("rb") as f:
        raw = tomllib.load(f)

    project_root = config_path.parent

    paths = raw["paths"]
    logging_cfg = raw["logging"]

    def _path(key: str) -> Path:
        p = Path(paths[key])
        return p if p.is_absolute() else (project_root / p).resolve()

    github_env = raw["github_token_env_var"]
    claude_env = raw["claude_api_key_env_var"]
    github_token = os.environ.get(github_env, "")
    claude_key = os.environ.get(claude_env, "")
    if not claude_key:
        raise RuntimeError(
            f"Environment variable {claude_env} is not set. "
            "Export your Anthropic API key before starting the producer (or set it in .env)."
        )
    # GITHUB_TOKEN: warn but don't hard-fail at load time. Producer can still
    # boot for tests that don't hit GitHub. Live-run failures will surface
    # the first time github_client tries to fetch.
    if not github_token:
        import warnings
        warnings.warn(
            f"Environment variable {github_env} is not set; GitHub API calls will fail.",
            RuntimeWarning,
            stacklevel=2,
        )

    # ─── Phase 3: tier weights + per-tier sections (all optional with defaults) ─
    tier_weights_raw = raw.get("tier_weights", {})
    tier_weights = {
        "trending": float(tier_weights_raw.get("trending", 0.7)),
        "backlog":  float(tier_weights_raw.get("backlog",  0.2)),
        "patter":   float(tier_weights_raw.get("patter",   0.1)),
    }
    trending_section = raw.get("trending", {})
    backlog_section = raw.get("backlog", {})
    patter_section = raw.get("patter", {})

    # patter_prompt_path is required when patter is in the rotation — same shape
    # as generation_prompt_path. Lives in paths.
    patter_prompt_path_str = paths.get("patter_prompt_path", "prompts/patter_system.txt")
    patter_prompt_path = (
        Path(patter_prompt_path_str)
        if Path(patter_prompt_path_str).is_absolute()
        else (project_root / patter_prompt_path_str).resolve()
    )

    return Config(
        orchestrator_base_url=raw["orchestrator_base_url"].rstrip("/"),
        github_token_env_var=github_env,
        github_token=github_token,
        claude_api_key_env_var=claude_env,
        claude_api_key=claude_key,
        generation_model=raw["generation_model"],
        validation_model=raw["validation_model"],
        generation_max_tokens=int(raw["generation_max_tokens"]),
        generation_target_words=int(raw["generation_target_words"]),
        generation_timeout_sec=float(raw["generation_timeout_sec"]),
        phase_1_repos=list(raw["phase_1_repos"]),
        tier_weights=tier_weights,
        trending_url=str(trending_section.get("url", "https://github.com/trending")),
        trending_cache_ttl_hours=int(trending_section.get("cache_ttl_hours", 24)),
        backlog_cooldown_days=int(backlog_section.get("cooldown_days", 14)),
        patter_min_covered=int(patter_section.get("min_covered_repos_for_cold_start", 3)),
        patter_dedup_window_hours=float(patter_section.get("dedup_window_hours", 24)),
        tier_max_attempts=int(raw.get("tier_max_attempts", 3)),
        queue_target_minutes=int(raw["queue_target_minutes"]),
        runway_poll_interval_sec=float(raw["runway_poll_interval_sec"]),
        producer_queue_low_watermark_sentences=int(raw.get("producer_queue_low_watermark_sentences", 5)),
        project_root=project_root,
        log_dir=_path("log_dir"),
        state_db_path=_path("state_db_path"),
        show_bible_path=_path("show_bible_path"),
        generation_prompt_path=_path("generation_prompt_path"),
        patter_prompt_path=patter_prompt_path,
        backlog_seed_path=_path("backlog_seed_path"),
        marker_events_log_path=_path("marker_events_log_path"),
        log_level=logging_cfg["level"].upper(),
    )
