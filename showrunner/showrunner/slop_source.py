"""Autonomous "slop source" — a GitHub repo-search finder that feeds the
episode picker as the fallback BELOW the trending ladder, so the show never
goes silent (standby becomes rare) and stays roast-y.

Engine
------
GitHub REST ``GET /search/repositories`` (auth with ``GITHUB_TOKEN``). We do
NOT use code search: the REST ``/search/code`` endpoint is the weak legacy one
(a fingerprint query returned 0), and the good code search (``path:``, regex,
boolean) is web-UI-only — not in the API. Repo search is the reliable path.

Two query flavors, both validated against the live API to return real slop:

* **Description buzzwords** — ``AI-powered``, ``revolutionary``,
  ``enterprise-grade`` … in the description, recent + low-star.
* **Earnest product topics** — ``topic:ai-agent``, ``topic:llm`` … where
  unaware slop self-categorizes.

(``topic:ai-slop`` / ``topic:vibe-coded-slop`` are deliberately NOT used — they
surface slop-DETECTION tools and ironic self-aware repos, not roast fuel.)

Picker priority
---------------
``chat queue → trending ladder → slop source → standby``. The slop source is
autonomous fuel, NOT the chat queue (chat is viewer-drop priority). It can be
forced ahead of trending for one run via ``SHOWRUNNER_SLOP_SOURCE_FIRST=true``.

Hard filters (verified necessary)
---------------------------------
* **Stars floor ~10** — no punching down on beginners' first projects; the
  10–150 band is "claims to be a thing, not vetted." (Recency is baked into the
  query via ``created:>``.)
* **Safety blocklist** — skip repos whose name / description / topics hit
  ``c2``, ``rat``, ``stealer``, ``malware``, ``exploit``, ``ddos``,
  ``phishing``, ``nsfw`` … (a real query surfaced "Vengeance Bot —
  command-and-control"; we never spotlight malware on the stream).

Dedup against the recently-roasted TTL set happens in the loop
(``_durable_roasted_slugs`` passes a ~30h window), so trending and slop both
recycle after a while and the show never permanently exhausts.

Phase-2 (NOT built here): (a) running ``modem-dev/slop-scan`` on candidates to
rank by real sloppiness; (b) a curated awesome-ai-slop seed rung. v1 is the
validated query bank + filters + TTL dedup.
"""

from __future__ import annotations

import logging
import re
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)


# ─── Validated query bank ────────────────────────────────────────────────────
# One query per fetch, rotated. `{since}` is filled with `created:>` recency.
# Order alternates buzzword-description and earnest-topic flavors so a single
# rotation covers both.
SLOP_QUERY_BANK: tuple[str, ...] = (
    "AI-powered in:description created:>{since} stars:10..150 sort:updated",
    'topic:ai-agent created:>{since} stars:10..120',
    '(revolutionary OR next-generation OR "enterprise-grade" OR "cloud-native") '
    "in:description created:>{since} stars:5..120",
    "topic:llm topic:chatbot created:>{since} stars:5..100",
    "(topic:ai-companion OR topic:autonomous-agent OR topic:rag) "
    "created:>{since} stars:10..120",
)


# ─── Safety blocklist ────────────────────────────────────────────────────────
# Single tokens matched on word boundaries (so "rat" hits a RAT repo/topic but
# NOT "integrate"; "c2" hits a C2 repo but NOT "ec2"). Multiword phrases are
# substring-matched on the joined haystack.
_BLOCK_TOKENS: frozenset[str] = frozenset(
    {
        # Malware / abuse tooling.
        "c2", "rat", "rats", "stealer", "stealers", "malware", "exploit",
        "exploits", "ddos", "dos", "phishing", "phish", "nsfw", "porn",
        "keylogger", "ransomware", "botnet", "trojan", "spyware", "rootkit",
        "worm", "cryptostealer", "cryptojacker", "carding", "skimmer", "doxx",
        "doxxing", "grabber", "csam", "loader", "ratware",
        # Offensive-security tooling (consistent with the c2/rat/exploit blocks —
        # we don't spotlight hacking tools on the stream).
        "pentest", "pentesting", "pentester",
        # Piracy / crack-spam genre.
        "cracked", "crack", "cracking", "keygen", "nulled", "warez",
        "activator", "pirated", "preactivated", "crackeado",
    }
)
_BLOCK_PHRASES: tuple[str, ...] = (
    "command-and-control",
    "command and control",
    "remote access trojan",
    "token grabber",
    "password stealer",
    "credential stealer",
    "credential harvest",
    "denial of service",
    "ddos attack",
    "offensive security",
    "offensive-security",
    # Piracy / crack-spam multiword markers (matched as PHRASES so the
    # individual words — "serial", "license", "key", "free" — don't
    # false-positive on legit repos like a serializer or a license manager).
    "serial-key",
    "serial key",
    "license-key",
    "license key",
    "free-download",
    "free download",
    "pre-activated",
    "pre activated",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str | None) -> set[str]:
    return set(_TOKEN_RE.findall((text or "").lower()))


def safety_block_reason(
    *, name: str, description: str | None, topics: "list[str] | tuple[str, ...] | None"
) -> str | None:
    """Return a short reason string when the repo trips the safety blocklist,
    else None. Matches whole tokens (word boundaries) across name + description
    + topics so we never spotlight malware/abuse tooling on the stream, while
    avoiding false hits on substrings like "ec2" or "integrate"."""
    topics = topics or ()
    hay_tokens = _tokens(name) | _tokens(description)
    for t in topics:
        hay_tokens |= _tokens(t)
    hit = hay_tokens & _BLOCK_TOKENS
    if hit:
        return f"safety:{sorted(hit)[0]}"
    low = f"{name or ''} {description or ''} {' '.join(topics)}".lower()
    for ph in _BLOCK_PHRASES:
        if ph in low:
            return "safety:" + ph.replace(" ", "-")
    return None


@dataclass(frozen=True)
class SlopCandidate:
    """One evaluated search result. `kept` is True when it passed every hard
    filter; `reason` carries the rejection cause otherwise (e.g. ``stars<10``,
    ``safety:rat``). The dry-run CLI prints both kept and rejected rows."""

    slug: str
    stars: int
    description: str
    query: str
    kept: bool
    reason: str | None = None


# Injectable HTTP getter: (url, headers) -> parsed JSON dict | None.
HttpGet = Callable[[str, "dict[str, str]"], Awaitable["dict | None"]]


class SlopSource:
    """Rotating GitHub repo-search slop finder with an internal dedup queue.

    Construction is cheap (no network). `enabled` is False without a token —
    the loop then treats the source as absent and degrades to standby. The
    `http_get` hook is injectable so tests run without the network; production
    uses the built-in httpx getter.
    """

    def __init__(
        self,
        *,
        token: str | None,
        query_bank: "tuple[str, ...] | list[str]" = SLOP_QUERY_BANK,
        stars_floor: int = 10,
        per_page: int = 50,
        max_pages: int = 2,
        recency_days: int = 30,
        timeout_sec: float = 10.0,
        http_get: HttpGet | None = None,
        today: date | None = None,
    ):
        self._token = (token or "").strip()
        self._bank = tuple(query_bank) or SLOP_QUERY_BANK
        self._stars_floor = max(0, int(stars_floor))
        self._per_page = max(1, min(100, int(per_page)))
        self._max_pages = max(1, int(max_pages))
        self._recency_days = max(1, int(recency_days))
        self._timeout_sec = float(timeout_sec)
        self._http_get = http_get
        self._today = today
        # Internal source queue (full slugs, e.g. "owner/name") + the set of
        # slugs ever queued this session (so a re-fetch of an overlapping
        # query doesn't re-enqueue the same repo).
        self._queue: deque[str] = deque()
        self._queued_seen: set[str] = set()
        self._query_index = 0

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    @property
    def queue_depth(self) -> int:
        return len(self._queue)

    # ─── query / fetch ───────────────────────────────────────────────────────
    def _since(self) -> str:
        base = self._today or date.today()
        return (base - timedelta(days=self._recency_days)).isoformat()

    def _build_query(self, template: str) -> str:
        return template.format(since=self._since())

    async def _default_http_get(self, url: str, headers: "dict[str, str]") -> "dict | None":
        import httpx

        async with httpx.AsyncClient(timeout=self._timeout_sec, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                logger.warning(
                    "slop_source.http_status status=%s url=%s body=%s",
                    resp.status_code, url[:120], resp.text[:160],
                )
                return None
            return resp.json()

    async def _fetch_page(self, query: str, page: int) -> "dict | None":
        url = (
            "https://api.github.com/search/repositories?q="
            + urllib.parse.quote(query)
            + f"&per_page={self._per_page}&page={page}"
        )
        headers = {"Accept": "application/vnd.github+json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        getter = self._http_get or self._default_http_get
        try:
            return await getter(url, headers)
        except Exception as e:  # noqa: BLE001 - the source must never crash the loop
            logger.warning("slop_source.fetch_failed page=%s error=%s", page, str(e)[:160])
            return None

    def _evaluate(self, item: dict, query: str) -> SlopCandidate:
        slug = str(item.get("full_name") or "").strip()
        try:
            stars = int(item.get("stargazers_count") or 0)
        except (TypeError, ValueError):
            stars = 0
        desc = str(item.get("description") or "")
        topics = item.get("topics") or []
        if not slug or "/" not in slug:
            return SlopCandidate(slug or "(unknown)", stars, desc, query, False, "no-slug")
        reason = safety_block_reason(name=slug, description=desc, topics=topics)
        if reason:
            return SlopCandidate(slug, stars, desc, query, False, reason)
        if stars < self._stars_floor:
            return SlopCandidate(slug, stars, desc, query, False, f"stars<{self._stars_floor}")
        return SlopCandidate(slug, stars, desc, query, True, None)

    async def _refetch(self) -> None:
        """Run ONE query (rotated), paginate, filter, and enqueue fresh kept
        slugs. Logs `slop_source.fetched` (total/kept/blocked) and
        `slop_source.queued repo=…` per newly-queued repo."""
        template = self._bank[self._query_index % len(self._bank)]
        self._query_index += 1
        query = self._build_query(template)
        total = kept = blocked = 0
        for page in range(1, self._max_pages + 1):
            data = await self._fetch_page(query, page)
            items = (data or {}).get("items") or []
            if not items:
                break
            for it in items:
                total += 1
                cand = self._evaluate(it, query)
                if not cand.kept:
                    blocked += 1
                    continue
                kept += 1
                slug_l = cand.slug.lower()
                if slug_l in self._queued_seen:
                    continue
                self._queue.append(cand.slug)
                self._queued_seen.add(slug_l)
                logger.info(
                    "slop_source.queued repo=%s stars=%s", cand.slug, cand.stars,
                )
            if len(items) < self._per_page:
                break
        logger.info(
            "slop_source.fetched query=%r total=%s kept=%s blocked=%s queue_depth=%s",
            query, total, kept, blocked, len(self._queue),
        )

    # ─── public API ────────────────────────────────────────────────────────
    async def next_repo(self, *, exclude: "frozenset[str] | set[str]" = frozenset()) -> str | None:
        """Return the next fresh slop repo URL (``https://github.com/owner/name``)
        not in `exclude` (lowercased slugs — the recently-roasted TTL set), or
        None when the source is disabled / exhausted.

        Drains the internal queue first; when empty, re-fetches the next query
        in the bank. Bounded to one full bank rotation per call so a run of
        all-excluded results can't spin forever."""
        if not self.enabled:
            return None
        excl = {s.lower() for s in exclude}
        rotations = 0
        while True:
            while self._queue:
                slug = self._queue.popleft()
                if slug.lower() in excl:
                    continue
                return f"https://github.com/{slug}"
            if rotations >= len(self._bank):
                logger.info("slop_source.exhausted rotations=%s", rotations)
                return None
            rotations += 1
            await self._refetch()

    async def survey(self, *, limit: int = 20) -> list[SlopCandidate]:
        """Dry-run inspection: run the bank (one page per query) and return ALL
        evaluated candidates (kept AND rejected, with reasons), stopping once
        `limit` kept candidates have been collected. No dedup against the
        roasted set — this shows the raw source + filter behavior for the CLI."""
        out: list[SlopCandidate] = []
        kept = 0
        for template in self._bank:
            query = self._build_query(template)
            data = await self._fetch_page(query, 1)
            items = (data or {}).get("items") or []
            for it in items:
                cand = self._evaluate(it, query)
                out.append(cand)
                if cand.kept:
                    kept += 1
            if kept >= limit:
                break
        return out
