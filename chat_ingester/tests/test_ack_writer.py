"""AckWriter: LLM happy path + timeout/failure fallbacks + bad-URL path."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import httpx
import pytest

from chat_ingester.ack_writer import (
    AckResult,
    AckWriter,
    AckWriterConfig,
)


# ─── Fake Anthropic client ─────────────────────────────────────────


@dataclass
class _FakeContentBlock:
    type: str
    text: str


@dataclass
class _FakeMessagesResponse:
    content: list


class _FakeAnthropic:
    """Records each call; returns canned response text. Optionally
    raises or sleeps so tests can simulate failures / timeouts."""

    def __init__(
        self,
        *,
        text: str = "alice dropped foo/bar. Camera's heading over.",
        raise_exc: Exception | None = None,
        sleep_sec: float = 0.0,
    ):
        self.text = text
        self.raise_exc = raise_exc
        self.sleep_sec = sleep_sec
        self.calls: list[dict] = []

        # The SDK exposes .messages.create(...) — mirror that.
        class _Messages:
            def __init__(_self, parent: "_FakeAnthropic"):
                _self._parent = parent

            async def create(_self, **kwargs):
                _self._parent.calls.append(kwargs)
                if _self._parent.sleep_sec:
                    await asyncio.sleep(_self._parent.sleep_sec)
                if _self._parent.raise_exc is not None:
                    raise _self._parent.raise_exc
                return _FakeMessagesResponse(
                    content=[_FakeContentBlock(type="text", text=_self._parent.text)]
                )

        self.messages = _Messages(self)


# ─── Fake URL precheck via httpx mock transport ────────────────────


def _http_client_with_status(status_code: int = 200) -> httpx.AsyncClient:
    """Return an httpx.AsyncClient whose HEAD requests all answer with
    the given status."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _http_client_that_errors(exc: Exception) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ─── Tests ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_happy_path_returns_llm_ack() -> None:
    fake = _FakeAnthropic(text="alice dropped microsoft/playwright. Let's see if it earns the reputation.")
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="alice",
            github_url="https://github.com/microsoft/playwright",
            github_repo="microsoft/playwright",
        )
    assert isinstance(result, AckResult)
    assert result.source == "llm"
    assert "playwright" in result.text.lower()


@pytest.mark.asyncio
async def test_llm_timeout_falls_back_to_template() -> None:
    fake = _FakeAnthropic(sleep_sec=2.0)  # slow
    cfg = AckWriterConfig(llm_timeout_sec=0.05)
    async with AckWriter(
        config=cfg,
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="bob",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "template"
    # Template still substitutes user + repo.
    assert "bob" in result.text or "foo/bar" in result.text


@pytest.mark.asyncio
async def test_llm_exception_falls_back_to_template() -> None:
    fake = _FakeAnthropic(raise_exc=RuntimeError("Anthropic 500"))
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="charlie",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "template"
    assert "charlie" in result.text or "foo/bar" in result.text


@pytest.mark.asyncio
async def test_llm_empty_response_falls_back_to_template() -> None:
    # LLM returns whitespace only — must NOT propagate as a valid ack.
    fake = _FakeAnthropic(text="   ")
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="dave",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "template"


@pytest.mark.asyncio
async def test_dead_url_returns_bad_url_template_without_llm_call() -> None:
    fake = _FakeAnthropic()
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(404),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="eve",
            github_url="https://github.com/dead/repo",
            github_repo="dead/repo",
        )
    assert result.source == "template_bad_url"
    # Apology mentions the user and repo so it doesn't sound generic.
    assert "eve" in result.text and "dead/repo" in result.text
    # The LLM should NOT have been called — money saved.
    assert fake.calls == []


@pytest.mark.asyncio
async def test_network_error_on_precheck_assumes_alive_and_uses_llm() -> None:
    """Transient network failure on the URL precheck must NOT cause a
    false 'your link is broken' apology — assume alive, let the
    browser sort it out at fire time."""
    fake = _FakeAnthropic(text="alice dropped foo/bar. Camera's heading over.")
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_that_errors(httpx.ConnectError("DNS fail")),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="alice",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "llm"


@pytest.mark.asyncio
async def test_5xx_on_precheck_assumes_alive() -> None:
    """GitHub returns 502/503 during incidents. We can't tell from a
    HEAD whether the repo exists, so assume alive — the browser will
    deal with whatever shows up."""
    fake = _FakeAnthropic(text="alice dropped foo/bar. Let's see what shows up.")
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(503),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="alice",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "llm"


@pytest.mark.asyncio
async def test_template_only_skips_llm_for_good_url() -> None:
    """The ingester sets template_only=True — the showrunner regenerates
    the real ack at fire time. So a good URL must NOT trigger an LLM
    call; it goes straight to a template ack."""
    fake = _FakeAnthropic()
    cfg = AckWriterConfig(template_only=True)
    async with AckWriter(
        config=cfg,
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="alice",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "template"
    assert fake.calls == []  # LLM was NOT called — money saved
    assert "alice" in result.text or "foo/bar" in result.text


@pytest.mark.asyncio
async def test_template_only_still_detects_bad_url() -> None:
    """template_only skips the LLM but the bad-URL precheck + apology
    must still run."""
    fake = _FakeAnthropic()
    cfg = AckWriterConfig(template_only=True)
    async with AckWriter(
        config=cfg,
        anthropic_client=fake,
        http_client=_http_client_with_status(404),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="alice",
            github_url="https://github.com/dead/repo",
            github_repo="dead/repo",
        )
    assert result.source == "template_bad_url"
    assert fake.calls == []


@pytest.mark.asyncio
async def test_precheck_can_be_disabled_for_tests() -> None:
    cfg = AckWriterConfig(enable_url_precheck=False)
    fake = _FakeAnthropic(text="alice dropped foo/bar. Camera's heading over.")
    # No http client needed at all.
    async with AckWriter(config=cfg, anthropic_client=fake) as writer:
        result = await writer.make_ack(
            twitch_user="alice",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "llm"


@pytest.mark.asyncio
async def test_llm_overlong_response_is_truncated() -> None:
    long_text = "Alice dropped foo/bar. " + ("This is way too long. " * 30)
    fake = _FakeAnthropic(text=long_text)
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="alice",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "llm"
    assert len(result.text) <= 225  # 220 + ending period


@pytest.mark.asyncio
async def test_llm_call_includes_fewshot_and_user_turn() -> None:
    fake = _FakeAnthropic(text="alice dropped foo/bar. Camera's heading over.")
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
    ) as writer:
        await writer.make_ack(
            twitch_user="alice",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert len(fake.calls) == 1
    call = fake.calls[0]
    msgs = call["messages"]
    # Should have at least 4 few-shot pairs (8 messages) + 1 real user turn = 9
    assert len(msgs) >= 5
    assert msgs[-1]["role"] == "user"
    assert "alice" in msgs[-1]["content"]
    assert "foo/bar" in msgs[-1]["content"]
    # System prompt must be passed.
    assert "Repo Roast Court" in call["system"]


# ─── roasted-aware reply (2026-06-02) ────────────────────────────────


@pytest.mark.asyncio
async def test_roasted_drop_threads_prior_verdict_into_llm_prompt() -> None:
    """When verdict_lookup reports a prior verdict, the LLM call gets the
    roasted framing (score in the system + user message) and the result is an
    LLM ack — not a fresh-look one."""
    fake = _FakeAnthropic(text="bob, we already ran foo/bar — it got a 41. That stands.")
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
        verdict_lookup=lambda slug: (41, "All vibes, no tests."),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="bob",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "llm"
    # The roasted framing reached the model: prior score in the system + the
    # re-review ("RUNNING IT BACK") instruction + the "AGAIN" ask, and NO
    # fresh-look few-shot prefix (single user message).
    sent = fake.calls[-1]
    assert "roasted this repo before" in sent["system"]
    assert "RUNNING IT BACK" in sent["system"]
    assert "41" in sent["system"]
    assert len(sent["messages"]) == 1
    assert "AGAIN" in sent["messages"][0]["content"]


@pytest.mark.asyncio
async def test_roasted_drop_template_fallback_recalls_score() -> None:
    """LLM off (template_only) but verdict_lookup found a prior score → the
    template fallback recalls the score, not the generic 'here we go'."""
    async with AckWriter(
        config=AckWriterConfig(template_only=True),
        http_client=_http_client_with_status(200),
        verdict_lookup=lambda slug: (41, "All vibes, no tests."),
    ) as writer:
        result = await writer.make_ack(
            twitch_user="bob",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "template_roasted"
    assert "41" in result.text


@pytest.mark.asyncio
async def test_fresh_drop_unaffected_when_lookup_returns_none() -> None:
    """A repo not previously roasted (lookup → None) takes the normal fresh
    LLM path with the few-shot prefix."""
    fake = _FakeAnthropic(text="bob brings us foo/bar. Let's see the receipts.")
    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
        verdict_lookup=lambda slug: None,
    ) as writer:
        result = await writer.make_ack(
            twitch_user="bob",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "llm"
    sent = fake.calls[-1]
    assert "RUNNING IT BACK" not in sent["system"]
    assert len(sent["messages"]) > 1  # few-shot prefix present


@pytest.mark.asyncio
async def test_verdict_lookup_error_degrades_to_fresh() -> None:
    """A throwing verdict_lookup must never crash the ack — it degrades to the
    fresh path."""
    fake = _FakeAnthropic(text="bob brings us foo/bar. Let's see.")

    def _boom(slug):
        raise RuntimeError("db locked")

    async with AckWriter(
        anthropic_client=fake,
        http_client=_http_client_with_status(200),
        verdict_lookup=_boom,
    ) as writer:
        result = await writer.make_ack(
            twitch_user="bob",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        )
    assert result.source == "llm"
    assert "RUNNING IT BACK" not in fake.calls[-1]["system"]


# ─── _make_verdict_lookup: read-only verdicts.sqlite reader ───────────


def _seed_verdicts_db(path: str) -> None:
    import sqlite3
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    recent = now.isoformat()
    old = (now - timedelta(hours=100)).isoformat()
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE repo_scores (id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT, score INTEGER, verdict_line TEXT, ruled_at TEXT);"
        "CREATE TABLE roasted_repos (id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT, score INTEGER, verdict_line TEXT, recorded_at TEXT);"
    )
    conn.execute("INSERT INTO repo_scores (repo, score, verdict_line, ruled_at) VALUES (?,?,?,?)",
                 ("foo/recent", 41, "All vibes.", recent))
    conn.execute("INSERT INTO repo_scores (repo, score, verdict_line, ruled_at) VALUES (?,?,?,?)",
                 ("foo/stale", 12, "Old one.", old))
    conn.execute("INSERT INTO roasted_repos (repo, score, verdict_line, recorded_at) VALUES (?,?,?,?)",
                 ("bar/ledgeronly", 55, "From ledger.", recent))
    conn.commit()
    conn.close()


def test_make_verdict_lookup_reads_within_ttl(tmp_path) -> None:
    from chat_ingester.__main__ import _make_verdict_lookup
    db = str(tmp_path / "verdicts.sqlite")
    _seed_verdicts_db(db)
    lookup = _make_verdict_lookup(db, ttl_hours=30.0)

    assert lookup("foo/recent") == (41, "All vibes.")       # repo_scores, in window
    assert lookup("FOO/RECENT") == (41, "All vibes.")       # case-insensitive
    assert lookup("foo/stale") is None                       # 100h old, outside 30h TTL
    assert lookup("bar/ledgeronly") == (55, "From ledger.")  # falls back to roasted_repos
    assert lookup("never/seen") is None
    assert lookup("") is None


def test_make_verdict_lookup_missing_db_returns_none(tmp_path) -> None:
    from chat_ingester.__main__ import _make_verdict_lookup
    lookup = _make_verdict_lookup(str(tmp_path / "nope.sqlite"), ttl_hours=30.0)
    assert lookup("foo/bar") is None


def test_make_verdict_lookup_ttl_zero_is_all_time(tmp_path) -> None:
    from chat_ingester.__main__ import _make_verdict_lookup
    db = str(tmp_path / "verdicts.sqlite")
    _seed_verdicts_db(db)
    lookup = _make_verdict_lookup(db, ttl_hours=0.0)  # 0 → no time filter
    assert lookup("foo/stale") == (12, "Old one.")   # the 100h-old row is now visible
