"""Plan §7+§8 Task 11: Phase A walks chat queue marking duplicates;
Phase B assembles the source with the callback scene prepended (if any).
"""

from dataclasses import dataclass

from showrunner.autonomous_loop import AutonomousLoop, _EpisodeSource
from showrunner.episode_transitions import TransitionKind
from showrunner.show_ledger import EpisodeSummary, ShowLedger


@dataclass
class _FakeChatRow:
    id: int
    twitch_user: str
    github_repo: str
    github_url: str
    ack_text: str = "ack"
    ack_source: str = "template"
    twitch_msg_id: str = "m"


class _FakeChatQueue:
    def __init__(self, rows: list[_FakeChatRow]):
        self._rows = list(rows)
        self.skipped: list[tuple[int, str]] = []

    def peek_head(self):
        return self._rows[0] if self._rows else None

    def peek_at(self, offset: int):
        return self._rows[offset] if 0 <= offset < len(self._rows) else None

    def mark_skipped(self, row_id: int, reason: str) -> None:
        self.skipped.append((row_id, reason))


def _loop_with(queue: _FakeChatQueue, ledger: ShowLedger | None = None) -> AutonomousLoop:
    """Construct a loop bare enough for selector tests — skip __init__."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._chat_queue = queue
    loop._show_ledger = ledger or ShowLedger()
    loop._episode_seeded = True       # past seed bootstrap
    # chat_allow_repeat=False so these tests exercise the callback-collapse path
    # (the default is now True — chat drops re-roast instead of collapsing).
    loop._config = type("Cfg", (), {"episode_seed_url": "", "episode_mode": True, "chat_allow_repeat": False})()
    loop._autonomous_trending_on_empty = True
    loop._callback_enabled = True
    return loop


def test_phase_a_returns_google_ack_for_fresh_head() -> None:
    q = _FakeChatQueue([_FakeChatRow(1, "alex", "vercel/next.js", "https://github.com/vercel/next.js")])
    loop = _loop_with(q)
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.GOOGLE_ACK
    assert src.url == "https://github.com/vercel/next.js"
    assert src.submitter == "alex"
    assert src.collapsed_chat_request_ids == ()


def test_phase_a_returns_direct_ack_for_bad_url() -> None:
    q = _FakeChatQueue([
        _FakeChatRow(1, "alex", "nope/dead", "https://github.com/nope/dead", ack_source="template_bad_url"),
    ])
    loop = _loop_with(q)
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.DIRECT_ACK
    assert src.bad_url is True


def test_phase_a_walks_past_one_dup_collapses_callback() -> None:
    """row0 = duplicate, row1 = fresh → callback prepended onto GOOGLE_ACK."""
    ledger = ShowLedger()
    ledger.record(EpisodeSummary(repo="vercel/next.js", score=28, verdict_line="x"))
    q = _FakeChatQueue([
        _FakeChatRow(11, "ari", "vercel/next.js", "https://github.com/vercel/next.js"),
        _FakeChatRow(22, "clay", "astral-sh/ruff", "https://github.com/astral-sh/ruff"),
    ])
    loop = _loop_with(q, ledger=ledger)
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.GOOGLE_ACK
    assert src.url == "https://github.com/astral-sh/ruff"
    assert src.submitter == "clay"
    assert src.collapsed_chat_request_ids == (11,)
    # Template callback scene prepended.
    assert len(src.transition_scenes) >= 1
    assert "ari" in src.transition_scenes[0].narration.lower()


def test_chat_allow_repeat_reroasts_instead_of_collapsing() -> None:
    """2026-06-02 default: a re-dropped (already-roasted) repo from chat is
    RE-ROASTED, not collapsed into a callback — it becomes a full GOOGLE_ACK
    episode with no collapsed ids."""
    ledger = ShowLedger()
    ledger.record(EpisodeSummary(repo="vercel/next.js", score=28, verdict_line="x"))
    q = _FakeChatQueue([
        _FakeChatRow(11, "ari", "vercel/next.js", "https://github.com/vercel/next.js"),
    ])
    loop = _loop_with(q, ledger=ledger)
    # Flip to the new default — chat drops re-roast.
    loop._config = type("Cfg", (), {"episode_seed_url": "", "episode_mode": True, "chat_allow_repeat": True})()
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.GOOGLE_ACK
    assert src.url == "https://github.com/vercel/next.js"   # the re-dropped repo itself
    assert src.submitter == "ari"
    assert src.collapsed_chat_request_ids == ()             # NOT collapsed
    assert src.transition_scenes == ()                       # no callback scene


def test_phase_a_collapses_up_to_three_dups_then_takes_fresh() -> None:
    ledger = ShowLedger()
    ledger.record(EpisodeSummary(repo="a/one", score=10, verdict_line="x"))
    ledger.record(EpisodeSummary(repo="b/two", score=10, verdict_line="x"))
    ledger.record(EpisodeSummary(repo="c/three", score=10, verdict_line="x"))
    q = _FakeChatQueue([
        _FakeChatRow(1, "u1", "a/one", "https://github.com/a/one"),
        _FakeChatRow(2, "u2", "b/two", "https://github.com/b/two"),
        _FakeChatRow(3, "u3", "c/three", "https://github.com/c/three"),
        _FakeChatRow(4, "u4", "d/four", "https://github.com/d/four"),
    ])
    loop = _loop_with(q, ledger=ledger)
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.url == "https://github.com/d/four"
    assert src.collapsed_chat_request_ids == (1, 2, 3)


def test_phase_b_falls_to_trending_when_all_chat_rows_are_dups() -> None:
    ledger = ShowLedger()
    ledger.record(EpisodeSummary(repo="a/one", score=10, verdict_line="x"))
    q = _FakeChatQueue([_FakeChatRow(1, "u1", "a/one", "https://github.com/a/one")])
    loop = _loop_with(q, ledger=ledger)
    src = loop._select_next_episode_source()
    assert src is not None
    # Phase A found no fresh row; Phase B falls through to trending.
    assert src.transition is TransitionKind.TRENDING_BROWSE
    # Callback row was still consumed and the scene prepended.
    assert src.collapsed_chat_request_ids == (1,)
    assert len(src.transition_scenes) >= 1


def test_phase_b_returns_none_when_no_sources_no_trending() -> None:
    q = _FakeChatQueue([])
    loop = _loop_with(q)
    loop._autonomous_trending_on_empty = False
    src = loop._select_next_episode_source()
    assert src is None


def test_phase_b_returns_seed_direct_ack_first_time() -> None:
    q = _FakeChatQueue([])
    loop = _loop_with(q)
    loop._episode_seeded = False
    loop._config = type("Cfg", (), {
        "episode_seed_url": "https://github.com/astral-sh/ruff",
        "episode_mode": True,
    })()
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.DIRECT_ACK
    assert src.url == "https://github.com/astral-sh/ruff"
    assert src.submitter is None
