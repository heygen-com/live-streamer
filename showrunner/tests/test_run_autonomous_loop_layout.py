import os

import pytest

from tools import run_autonomous_loop


# ─── public_interactive_hosts parsing + CLI/env wiring ──────────────


def test_parse_public_interactive_hosts_empty_returns_empty_set():
    assert run_autonomous_loop._parse_public_interactive_hosts("") == frozenset()
    assert run_autonomous_loop._parse_public_interactive_hosts(None) == frozenset()


def test_parse_public_interactive_hosts_splits_on_comma_and_normalizes():
    parsed = run_autonomous_loop._parse_public_interactive_hosts(
        "Understand-Anything.com, www.foo.example , , bar.dev"
    )
    # Lowercased, www. stripped, blanks dropped, dedupe-safe.
    assert parsed == frozenset({"understand-anything.com", "foo.example", "bar.dev"})


def test_parse_public_interactive_hosts_dedupes_repeated_entries():
    parsed = run_autonomous_loop._parse_public_interactive_hosts(
        "foo.com,foo.com,FOO.COM"
    )
    assert parsed == frozenset({"foo.com"})


def test_cli_flag_overrides_env_var(monkeypatch):
    monkeypatch.setenv("SHOWRUNNER_PUBLIC_INTERACTIVE_HOSTS", "from-env.example")
    args = run_autonomous_loop._parser().parse_args([
        "--public-interactive-hosts", "from-cli.example",
    ])
    assert args.public_interactive_hosts == "from-cli.example"


def test_env_var_supplies_default_when_flag_absent(monkeypatch):
    monkeypatch.setenv("SHOWRUNNER_PUBLIC_INTERACTIVE_HOSTS", "from-env.example,other.example")
    args = run_autonomous_loop._parser().parse_args([])
    # Default reads the env at parser construction time — but the env is
    # captured by os.environ.get on first call, so re-instantiate.
    args = run_autonomous_loop._parser().parse_args([])
    parsed = run_autonomous_loop._parse_public_interactive_hosts(args.public_interactive_hosts)
    assert parsed == frozenset({"from-env.example", "other.example"})


def test_default_is_empty_without_env_or_flag(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_PUBLIC_INTERACTIVE_HOSTS", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    assert run_autonomous_loop._parse_public_interactive_hosts(args.public_interactive_hosts) == frozenset()


def test_live_headed_loop_uses_fixed_obs_viewport_by_default():
    args = run_autonomous_loop._parser().parse_args(["--headed"])  # noqa: SLF001

    assert run_autonomous_loop._resolve_use_native_viewport(args, headed=True) is False  # noqa: SLF001


def test_live_headed_loop_can_opt_into_native_viewport():
    args = run_autonomous_loop._parser().parse_args(["--headed", "--native-viewport"])  # noqa: SLF001

    assert run_autonomous_loop._resolve_use_native_viewport(args, headed=True) is True  # noqa: SLF001


def test_legacy_emulated_viewport_flag_keeps_fixed_viewport():
    args = run_autonomous_loop._parser().parse_args(["--headed", "--emulated-viewport"])  # noqa: SLF001

    assert run_autonomous_loop._resolve_use_native_viewport(args, headed=True) is False  # noqa: SLF001


# ─── Episode v2 flags + chat-queue + producer helpers (Plan 5) ─────


def test_episode_flags_parse(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_EPISODE_MODE", raising=False)
    monkeypatch.delenv("SHOWRUNNER_EPISODE_SEED_URL", raising=False)
    args = run_autonomous_loop._parser().parse_args([
        "--episode-mode", "--episode-seed-url", "https://github.com/foo/bar",
    ])
    assert args.episode_mode is True
    assert args.episode_seed_url == "https://github.com/foo/bar"


def test_episode_mode_defaults_off(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_EPISODE_MODE", raising=False)
    monkeypatch.delenv("SHOWRUNNER_EPISODE_SEED_URL", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    assert args.episode_mode is False
    assert args.episode_seed_url == ""


def test_resolve_chat_queue_db_prefers_flag_over_env(monkeypatch):
    monkeypatch.setenv("CHAT_QUEUE_DB", "/from/env.sqlite")
    args = run_autonomous_loop._parser().parse_args(["--chat-queue-db", "/from/cli.sqlite"])
    assert run_autonomous_loop._resolve_chat_queue_db(args) == "/from/cli.sqlite"


def test_resolve_chat_queue_db_empty_when_unset(monkeypatch):
    monkeypatch.delenv("CHAT_QUEUE_DB", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    assert run_autonomous_loop._resolve_chat_queue_db(args) == ""


# ─── Plan 7: --verdicts-db resolver ──────────────────────────────────


def test_resolve_verdicts_db_prefers_flag_over_env(monkeypatch):
    monkeypatch.setenv("VERDICTS_DB", "/from/env.sqlite")
    args = run_autonomous_loop._parser().parse_args(["--verdicts-db", "/from/cli.sqlite"])
    assert run_autonomous_loop._resolve_verdicts_db(args) == "/from/cli.sqlite"


def test_resolve_verdicts_db_env_when_flag_empty(monkeypatch):
    monkeypatch.setenv("VERDICTS_DB", "/from/env.sqlite")
    args = run_autonomous_loop._parser().parse_args([])
    assert run_autonomous_loop._resolve_verdicts_db(args) == "/from/env.sqlite"


def test_resolve_verdicts_db_default_path(monkeypatch):
    """Default points at <repo_root>/state/verdicts.sqlite — the exact
    path the orchestrator's leaderboard reader defaults to. Drift between
    these two would silently hide verdicts from the overlay."""
    monkeypatch.delenv("VERDICTS_DB", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    resolved = run_autonomous_loop._resolve_verdicts_db(args)
    assert resolved.endswith("state/verdicts.sqlite")


def test_build_episode_producer_none_without_preflight():
    assert run_autonomous_loop._build_episode_producer(
        preflight_executor=None, client=object()
    ) is None


def test_build_episode_producer_none_without_client():
    assert run_autonomous_loop._build_episode_producer(
        preflight_executor=object(), client=None
    ) is None


def test_build_episode_producer_returns_callable():
    prod = run_autonomous_loop._build_episode_producer(
        preflight_executor=object(), client=object(),
    )
    assert callable(prod)


def test_min_inter_push_sec_default_zero(monkeypatch):
    """Reactive default: no pacing — the floor is 0.0, byte-for-byte unchanged."""
    monkeypatch.delenv("SHOWRUNNER_MIN_INTER_PUSH_SEC", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    assert args.min_inter_push_sec == 0.0


def test_min_inter_push_sec_env_then_flag(monkeypatch):
    """Env override + CLI flag both reach the runner config."""
    monkeypatch.setenv("SHOWRUNNER_MIN_INTER_PUSH_SEC", "2.5")
    args = run_autonomous_loop._parser().parse_args([])
    assert args.min_inter_push_sec == 2.5
    args = run_autonomous_loop._parser().parse_args(["--min-inter-push-sec", "4.0"])
    assert args.min_inter_push_sec == 4.0


# ─── Plan 6: producer forwards memory= kwarg ───────────────────────────


@pytest.mark.asyncio
async def test_episode_producer_forwards_memory(monkeypatch):
    """Plan 6: the one-shot producer callable returned by
    `_build_episode_producer` MUST forward `memory=` from the loop into
    `produce_episode` (which threads it into `author_episode`'s payload)."""
    captured: dict = {}

    async def fake_produce(
        url, *, hidden_executor, client, memory="", chat_messages=None, submitter=None,
        on_blocked=None,
    ):
        captured["url"] = url
        captured["memory"] = memory
        captured["submitter"] = submitter
        return "PRODUCED"

    import showrunner.episode_pipeline as ep
    monkeypatch.setattr(ep, "produce_episode", fake_produce)

    prod = run_autonomous_loop._build_episode_producer(
        preflight_executor=object(), client=object(),
    )
    result = await prod("https://github.com/foo/bar", memory="prev: x/y 22/100")
    assert result == "PRODUCED"
    assert captured["url"] == "https://github.com/foo/bar"
    assert captured["memory"] == "prev: x/y 22/100"


@pytest.mark.asyncio
async def test_episode_producer_stream_forwards_memory(monkeypatch):
    """Plan 6: same as above for the STREAMING producer — the loop's
    `_compile_next_episode_streaming` passes memory= via this callable."""
    captured: dict = {}

    def fake_produce_stream(
        url, *, hidden_executor, client, memory="", chat_messages=None, submitter=None,
        on_blocked=None,
    ):
        captured["url"] = url
        captured["memory"] = memory
        captured["submitter"] = submitter

        async def _agen():
            return
            yield  # pragma: no cover - never reached

        return _agen()

    import showrunner.episode_pipeline as ep
    monkeypatch.setattr(ep, "produce_episode_stream", fake_produce_stream)

    prod = run_autonomous_loop._build_episode_producer_stream(
        preflight_executor=object(), client=object(),
    )
    gen = prod("https://github.com/foo/bar", memory="prev: a/b 30/100")
    # Iterate to ensure the generator is started (which is what binds memory).
    async for _ in gen:
        pass
    assert captured["url"] == "https://github.com/foo/bar"
    assert captured["memory"] == "prev: a/b 30/100"


# ─── Plan §7+§8 Task 15: new CLI flags + env vars ──────────────────────


def test_autonomous_trending_on_empty_default_off_without_episode_mode(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    resolved = run_autonomous_loop._resolve_autonomous_trending_on_empty(args)
    assert resolved is False


def test_autonomous_trending_on_empty_default_on_with_episode_mode(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY", raising=False)
    args = run_autonomous_loop._parser().parse_args(["--episode-mode"])
    resolved = run_autonomous_loop._resolve_autonomous_trending_on_empty(args)
    assert resolved is True


def test_autonomous_trending_on_empty_flag_overrides_default(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY", raising=False)
    args = run_autonomous_loop._parser().parse_args([
        "--episode-mode", "--autonomous-trending-on-empty=false",
    ])
    assert run_autonomous_loop._resolve_autonomous_trending_on_empty(args) is False


def test_autonomous_trending_on_empty_env_var(monkeypatch):
    monkeypatch.setenv("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY", "false")
    args = run_autonomous_loop._parser().parse_args(["--episode-mode"])
    assert run_autonomous_loop._resolve_autonomous_trending_on_empty(args) is False


def test_callback_on_duplicates_default_on_with_episode_mode(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_CALLBACK_ON_DUPLICATES", raising=False)
    args = run_autonomous_loop._parser().parse_args(["--episode-mode"])
    assert run_autonomous_loop._resolve_callback_on_duplicates(args) is True


def test_callback_on_duplicates_flag_overrides(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_CALLBACK_ON_DUPLICATES", raising=False)
    args = run_autonomous_loop._parser().parse_args([
        "--episode-mode", "--callback-on-duplicates=false",
    ])
    assert run_autonomous_loop._resolve_callback_on_duplicates(args) is False


def test_callback_on_duplicates_default_off_without_episode_mode(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_CALLBACK_ON_DUPLICATES", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    assert run_autonomous_loop._resolve_callback_on_duplicates(args) is False


# ─── _resolve_log_path: relative env values resolve against repo root ─────


def test_resolve_log_path_relative_env_resolves_under_repo_root():
    """The run script cd's into showrunner/, so a relative env value like
    SHOWRUNNER_LLM_LOG=logs/live-run/llm_responses.jsonl must resolve under the
    REPO ROOT, not the showrunner/ CWD (the 2026-05-31 misplacement bug)."""
    repo_root = run_autonomous_loop._REPO_ROOT
    resolved = run_autonomous_loop._resolve_log_path(
        "logs/live-run/llm_responses.jsonl", "logs", "live-run", "llm_responses.jsonl"
    )
    assert resolved == str(repo_root / "logs" / "live-run" / "llm_responses.jsonl")
    # And specifically NOT under showrunner/
    assert "/showrunner/logs/" not in resolved


def test_resolve_log_path_absolute_env_is_honored():
    resolved = run_autonomous_loop._resolve_log_path(
        "/tmp/custom/llm.jsonl", "logs", "live-run", "llm_responses.jsonl"
    )
    assert resolved == "/tmp/custom/llm.jsonl"


def test_resolve_log_path_default_when_no_env():
    repo_root = run_autonomous_loop._REPO_ROOT
    resolved = run_autonomous_loop._resolve_log_path(None, "state", "restart_ledger.json")
    assert resolved == str(repo_root / "state" / "restart_ledger.json")


# ─── DebugSceneClient persists episode-author stream raw (issue 5) ─────


@pytest.mark.asyncio
async def test_debug_scene_client_persists_stream_raw_even_on_early_break(tmp_path):
    """The episode author's streaming raw must reach llm_responses.jsonl even
    when the parser stops consuming deltas early (closes the generator at the
    JSON's closing brace). 2026-05-31: only non-streaming transition 'scene'
    responses were persisted; episode_author streams were lost."""
    from showrunner.llm_response_log import LLMResponseLog

    log = LLMResponseLog(tmp_path / "llm.jsonl")

    class _Sink:
        async def post(self, *a, **k):
            return None

    class _Inner:
        async def complete_stream(self, *, system, messages):
            for d in ('{"chunks": [', '{"beat": "claim"}], ', '"verdict": {}}', 'TRAILING-IGNORED'):
                yield d

        async def aclose(self):
            return None

    client = run_autonomous_loop.DebugSceneClient(inner=_Inner(), sink=_Sink(), llm_log=log)

    # Consumer stops EARLY (emulates parse stopping once the JSON closes).
    got = []
    agen = client.complete_stream(system="author system", messages=[])
    async for delta in agen:
        got.append(delta)
        if len(got) == 3:  # stop before the trailing junk
            break
    await agen.aclose()

    records = list(LLMResponseLog.read_all(tmp_path / "llm.jsonl"))
    assert len(records) == 1
    assert records[0]["kind"] == "episode_author"
    assert records[0]["raw"] == '{"chunks": [{"beat": "claim"}], "verdict": {}}'


@pytest.mark.asyncio
async def test_debug_scene_client_persists_stream_raw_on_full_consume_once(tmp_path):
    """Full consumption records exactly once (no double record from the
    finally + post-loop)."""
    from showrunner.llm_response_log import LLMResponseLog

    log = LLMResponseLog(tmp_path / "llm.jsonl")

    class _Sink:
        async def post(self, *a, **k):
            return None

    class _Inner:
        async def complete_stream(self, *, system, messages):
            for d in ("a", "b", "c"):
                yield d

        async def aclose(self):
            return None

    client = run_autonomous_loop.DebugSceneClient(inner=_Inner(), sink=_Sink(), llm_log=log)
    out = [d async for d in client.complete_stream(system="s", messages=[])]
    assert out == ["a", "b", "c"]
    records = list(LLMResponseLog.read_all(tmp_path / "llm.jsonl"))
    assert len(records) == 1
    assert records[0]["raw"] == "abc"
