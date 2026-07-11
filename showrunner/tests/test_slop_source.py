"""SlopSource engine contract tests (no network — `http_get` is injected).

Pins:
- the query bank rotates one query per fetch, with `created:>` recency filled
- the stars-floor drops low-star repos (no punching down on beginners)
- the safety blocklist drops malware/abuse repos by name / description / topic,
  on word boundaries (so "rat" hits a RAT but not "integrate", "c2" not "ec2")
- the dedup queue never re-enqueues a slug already queued this session
- `next_repo` skips the recently-roasted `exclude` set and returns a repo URL
- `next_repo` is bounded to one bank rotation when everything is excluded
- `enabled` is False without a token (so the loop treats the source as absent)
- `survey` returns BOTH kept and rejected candidates with reasons (dry-run)
"""

from __future__ import annotations

from datetime import date

import pytest

from showrunner.slop_source import (
    SLOP_QUERY_BANK,
    SlopSource,
    safety_block_reason,
)


def _item(full_name: str, *, stars: int = 50, description: str = "An AI thing",
          topics: "list[str] | None" = None) -> dict:
    return {
        "full_name": full_name,
        "stargazers_count": stars,
        "description": description,
        "topics": topics or [],
    }


def _stub_getter(pages: "list[list[dict]]"):
    """Return an async http_get that yields `pages[i]` for the i-th call,
    then empty. Records the URLs it was called with."""
    calls: list[str] = []
    state = {"i": 0}

    async def _get(url: str, headers: dict) -> dict:
        calls.append(url)
        idx = state["i"]
        state["i"] += 1
        items = pages[idx] if idx < len(pages) else []
        return {"items": items}

    _get.calls = calls  # type: ignore[attr-defined]
    return _get


# ─── safety blocklist (pure function) ────────────────────────────────────────
def test_safety_blocklist_drops_command_and_control() -> None:
    # The real "Vengeance Bot — command-and-control" case.
    assert safety_block_reason(
        name="evilcorp/vengeance-bot",
        description="A command-and-control framework for red teams",
        topics=["c2", "rat"],
    ) is not None


@pytest.mark.parametrize("name,desc,topics", [
    ("u/rat-tool", "remote access trojan", []),
    ("u/x", "a sleek malware loader", []),
    ("u/x", "credential stealer", ["stealer"]),
    ("u/ddos-cannon", "layer 7 ddos", []),
    ("u/x", "phishing kit", ["phishing"]),
    ("u/x", "an nsfw image generator", ["nsfw"]),
    # Offensive-security tooling (the PHANTOM "Pentesting Command Center" case).
    ("u/phantom", "Pentesting Command Center for red teams", []),
    ("u/x", "an offensive security toolkit", ["pentesting"]),
    # Piracy / crack-spam genre (the CorelDRAW/Acrobat/Cursor cracked cases).
    ("u/CorelDRAW-2026-cracked", "free download pre-activated", []),
    ("u/Acrobat-Pro-2026-cracked", "Acrobat Pro full version", []),
    ("u/Cursor-AI-IDE-Pro-cracked", "cursor ide cracked build", []),
    ("u/x", "includes a keygen and activator", []),
    ("u/x", "nulled warez release", []),
    ("u/x", "with a working serial-key", []),
    ("u/x", "grab the license key here", []),
])
def test_safety_blocklist_hits(name, desc, topics) -> None:
    assert safety_block_reason(name=name, description=desc, topics=topics) is not None


@pytest.mark.parametrize("name,desc,topics", [
    ("aws/integrate-ec2", "integrate with ec2 and accelerate workloads", ["aws", "ec2"]),
    ("acme/ai-companion", "a revolutionary ai companion for devs", ["ai", "chatbot"]),
    ("acme/strategy", "next-generation strategy planner", []),
    # Word-boundary discipline for the new crack/serial-key tokens:
    ("racket-lang/racket", "the racket programming language", []),  # racket != crack
    ("acme/serializer", "a fast JSON serializer", []),              # serializer != serial-key
    ("acme/licensing", "open-source license compliance scanner", []),  # license != license key
    ("acme/free-tier", "manage your free tier usage", []),         # free != free download
])
def test_safety_blocklist_no_false_positive(name, desc, topics) -> None:
    # "ec2"/"integrate"/"accelerate"/"strategy"/"racket"/"serializer"/"license"
    # must NOT trip "c2"/"rat"/"crack"/"serial-key"/"license key".
    assert safety_block_reason(name=name, description=desc, topics=topics) is None


# ─── query bank ──────────────────────────────────────────────────────────────
def test_query_templates_fill_recency() -> None:
    src = SlopSource(token="t", today=date(2026, 6, 2), recency_days=30)
    q = src._build_query(SLOP_QUERY_BANK[0])
    assert "created:>2026-05-03" in q
    assert "{since}" not in q


@pytest.mark.asyncio
async def test_refetch_rotates_one_query_per_fetch() -> None:
    getter = _stub_getter([[_item("a/one")], [_item("b/two")]])
    src = SlopSource(token="t", http_get=getter, max_pages=1, today=date(2026, 6, 2))
    await src._refetch()
    await src._refetch()
    # Two different queries from the bank, recency filled.
    q1, q2 = getter.calls[0], getter.calls[1]
    assert q1 != q2  # rotated


# ─── filters via fetch ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_stars_floor_drops_low_star_repos() -> None:
    getter = _stub_getter([[
        _item("good/repo", stars=25),
        _item("tiny/repo", stars=3),
    ]])
    src = SlopSource(token="t", http_get=getter, max_pages=1, stars_floor=10)
    url = await src.next_repo()
    assert url == "https://github.com/good/repo"
    # tiny/repo (3 stars) was filtered, never queued.
    assert "tiny/repo" not in src._queued_seen


@pytest.mark.asyncio
async def test_blocklisted_repo_never_queued() -> None:
    getter = _stub_getter([[
        _item("evil/vengeance", description="command-and-control", topics=["c2"]),
        _item("ok/repo", stars=40),
    ]])
    src = SlopSource(token="t", http_get=getter, max_pages=1)
    url = await src.next_repo()
    assert url == "https://github.com/ok/repo"
    assert "evil/vengeance" not in src._queued_seen


# ─── dedup + next_repo ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_dedup_does_not_requeue_same_slug() -> None:
    # Both fetches return the same repo; it should be queued only once.
    getter = _stub_getter([[_item("dup/repo")], [_item("dup/repo")]])
    src = SlopSource(token="t", http_get=getter, max_pages=1)
    await src._refetch()
    await src._refetch()
    assert list(src._queue).count("dup/repo") == 1


@pytest.mark.asyncio
async def test_next_repo_skips_excluded_recently_roasted() -> None:
    getter = _stub_getter([[
        _item("old/roasted", stars=30),
        _item("fresh/repo", stars=30),
    ]])
    src = SlopSource(token="t", http_get=getter, max_pages=1)
    url = await src.next_repo(exclude=frozenset({"old/roasted"}))
    assert url == "https://github.com/fresh/repo"


@pytest.mark.asyncio
async def test_next_repo_bounded_when_all_excluded() -> None:
    # Every result is excluded → after one bank rotation, returns None (no spin).
    getter = _stub_getter([[_item("x/excluded")]] * 20)
    src = SlopSource(token="t", http_get=getter, max_pages=1)
    url = await src.next_repo(exclude=frozenset({"x/excluded"}))
    assert url is None
    # Did NOT fetch more than one full rotation of the bank.
    assert len(getter.calls) <= len(SLOP_QUERY_BANK)


@pytest.mark.asyncio
async def test_disabled_without_token() -> None:
    src = SlopSource(token="")
    assert src.enabled is False
    assert await src.next_repo() is None


# ─── survey (dry-run) ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_survey_returns_kept_and_rejected_with_reasons() -> None:
    getter = _stub_getter([[
        _item("keep/me", stars=30),
        _item("tiny/x", stars=2),
        _item("evil/c2", topics=["c2"]),
    ]])
    src = SlopSource(token="t", http_get=getter, max_pages=1)
    cands = await src.survey(limit=5)
    by_slug = {c.slug: c for c in cands}
    assert by_slug["keep/me"].kept is True
    assert by_slug["tiny/x"].kept is False and "stars" in by_slug["tiny/x"].reason
    assert by_slug["evil/c2"].kept is False and by_slug["evil/c2"].reason.startswith("safety:")
