from tools import run_autonomous_loop


def test_live_headed_loop_uses_fixed_obs_viewport_by_default():
    args = run_autonomous_loop._parser().parse_args(["--headed"])  # noqa: SLF001

    assert run_autonomous_loop._resolve_use_native_viewport(args, headed=True) is False  # noqa: SLF001


def test_live_headed_loop_can_opt_into_native_viewport():
    args = run_autonomous_loop._parser().parse_args(["--headed", "--native-viewport"])  # noqa: SLF001

    assert run_autonomous_loop._resolve_use_native_viewport(args, headed=True) is True  # noqa: SLF001


def test_legacy_emulated_viewport_flag_keeps_fixed_viewport():
    args = run_autonomous_loop._parser().parse_args(["--headed", "--emulated-viewport"])  # noqa: SLF001

    assert run_autonomous_loop._resolve_use_native_viewport(args, headed=True) is False  # noqa: SLF001
