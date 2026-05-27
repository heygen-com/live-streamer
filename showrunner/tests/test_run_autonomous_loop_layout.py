import os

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
