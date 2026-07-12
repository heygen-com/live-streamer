"""Slop-source wiring in the episode picker.

Pins the priority contract: chat queue → trending ladder → **slop source** →
standby. Specifically:

- when trending is exhausted (empty map), the picker pulls a repo from the slop
  source instead of going to standby;
- when trending is exhausted AND slop is dry/absent, it still degrades to
  standby (unchanged last-resort behavior);
- `_slop_source_first` substitutes a slop repo AHEAD of trending (the
  force-primary toggle) without ever calling produce_trending_pick;
- `_resolve_slop_source` wraps the slop URL as a submitter-less GOOGLE_ACK
  source (the same direct-roast path a chat drop uses).
"""

from __future__ import annotations

import logging

import pytest

from showrunner.autonomous_loop import _EpisodeSource
from showrunner.episode_transitions import TransitionKind
from showrunner.trending_map import TrendingMap

from tests.test_autonomous_loop_episode import _streaming_loop, _stream_scene


class _FakeSlop:
    """Minimal SlopSource double: returns one fixed repo URL."""

    def __init__(self, url: str | None, *, enabled: bool = True):
        self._url = url
        self.enabled = enabled
        self.exclude_seen: list = []

    async def next_repo(self, *, exclude=frozenset()):
        self.exclude_seen.append(exclude)
        return self._url


def _prep_loop(slop: "_FakeSlop | None", *, slop_first: bool = False):
    loop = _streaming_loop()
    loop._scene_episode_ctx = {}
    loop._episode_repo_url = "https://github.com/prior/aired"
    loop._preflight_executor = "exec"
    loop._publish_now_roasting = lambda: None
    loop._emit_debug = lambda *a, **k: None
    loop._slop_source = slop
    loop._slop_source_first = slop_first
    # Autonomous trending source (empty map below → exhaustion).
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )
    return loop


def _capturing_producer(seen: dict):
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        seen["url"] = url
        seen["submitter"] = submitter
        yield _stream_scene("roast-1")
    return producer


@pytest.mark.asyncio
async def test_trending_exhausted_falls_to_slop_source(caplog) -> None:
    slop_url = "https://github.com/sloppy/ai-powered-thing"
    loop = _prep_loop(_FakeSlop(slop_url))
    loop._pending_trending_map = TrendingMap(entries=(), period="today")  # exhausted

    standby_calls: list = []
    loop._enqueue_standby_scene = lambda **k: standby_calls.append(1)

    seen: dict = {}
    loop._episode_producer_stream = _capturing_producer(seen)

    with caplog.at_level(logging.INFO, logger="showrunner.autonomous_loop"):
        await loop._compile_next_episode_streaming()
        if loop._episode_stream_task is not None:
            await loop._episode_stream_task

    msgs = [r.getMessage() for r in caplog.records]
    assert any("slop_source.picked" in m and "reason=trending_exhausted" in m for m in msgs)
    assert not standby_calls, "standby must NOT fire while the slop source has fuel"
    # The slop repo is what actually got roasted, with no submitter.
    assert seen.get("url") == slop_url
    assert seen.get("submitter") is None


@pytest.mark.asyncio
async def test_trending_exhausted_standby_when_no_slop() -> None:
    loop = _prep_loop(slop=None)  # no slop source wired
    loop._pending_trending_map = TrendingMap(entries=(), period="today")

    standby_calls: list = []
    loop._enqueue_standby_scene = lambda **k: standby_calls.append(1)

    await loop._compile_next_episode_streaming()

    assert standby_calls, "standby is the last resort when slop is dry/absent"


@pytest.mark.asyncio
async def test_trending_exhausted_standby_when_slop_disabled() -> None:
    loop = _prep_loop(_FakeSlop(None, enabled=False))  # present but no token
    loop._pending_trending_map = TrendingMap(entries=(), period="today")

    standby_calls: list = []
    loop._enqueue_standby_scene = lambda **k: standby_calls.append(1)

    await loop._compile_next_episode_streaming()

    assert standby_calls


@pytest.mark.asyncio
async def test_slop_source_first_overrides_trending(monkeypatch, caplog) -> None:
    slop_url = "https://github.com/sloppy/revolutionary-agent"
    loop = _prep_loop(_FakeSlop(slop_url), slop_first=True)
    # A non-empty trending map would normally drive produce_trending_pick — but
    # slop-first must short-circuit it BEFORE the trending branch runs.
    loop._pending_trending_map = TrendingMap(entries=(), period="today")

    pick_calls: list = []

    async def fake_pick(*a, **k):
        pick_calls.append(1)
        return None

    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)

    seen: dict = {}
    loop._episode_producer_stream = _capturing_producer(seen)

    with caplog.at_level(logging.INFO, logger="showrunner.autonomous_loop"):
        await loop._compile_next_episode_streaming()
        if loop._episode_stream_task is not None:
            await loop._episode_stream_task

    msgs = [r.getMessage() for r in caplog.records]
    assert any("slop_source.picked" in m and "reason=slop_first" in m for m in msgs)
    assert not pick_calls, "slop-first must not invoke the trending pick"
    assert seen.get("url") == slop_url


@pytest.mark.asyncio
async def test_resolve_slop_source_returns_submitterless_google_ack() -> None:
    loop = _prep_loop(_FakeSlop("https://github.com/x/y"))
    src = await loop._resolve_slop_source()
    assert src is not None
    assert src.transition is TransitionKind.GOOGLE_ACK
    assert src.url == "https://github.com/x/y"
    assert src.submitter is None


@pytest.mark.asyncio
async def test_resolve_slop_source_none_when_absent_or_disabled() -> None:
    assert await _prep_loop(slop=None)._resolve_slop_source() is None
    assert await _prep_loop(_FakeSlop("u/v", enabled=False))._resolve_slop_source() is None
