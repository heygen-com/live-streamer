"""TrendingMap: structured view of github.com/trending for autonomous discovery.

Mirrors `RepoMap.anchors` in shape so the LLM can pick a repo card the same
way it picks a README anchor. `filter_against` drops entries whose
`repo_slug` is in the cross-episode ledger (no re-roasting). `filter_low_signal`
drops entries that look like trending spam — no language tag, no description.
Both filters return NEW TrendingMaps; the original is immutable (frozen).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TrendingEntry:
    """One repo card on github.com/trending."""

    repo_slug: str          # "owner/name" — the anti-dup key vs ShowLedger
    repo_url: str           # absolute https URL the click lands on
    headline_text: str      # visible card text (used as the LLM's "ref text")
    description: str        # short repo description from the card
    selector: str           # css=a[href$="/owner/name"] — Playwright-stable
    rank: int               # 1..N — position on the page
    language: str | None    # "Python", etc. (None when GitHub omits it)


@dataclass(frozen=True)
class TrendingMap:
    """Bounded list of trending entries + the trending period."""

    entries: tuple[TrendingEntry, ...]
    period: str             # "today" | "weekly" | "monthly"
    # The FULL board URL these entries came from, e.g.
    # "https://github.com/trending" or "https://github.com/trending/go?since=weekly".
    # The browse/pick transition must navigate HERE (not a hardcoded /trending),
    # or the pick's `href$="/owner/name"` click selector misses on the wrong board.
    source_url: str = ""

    def filter_against(self, ledger_slugs: frozenset[str]) -> "TrendingMap":
        """Drop entries whose repo_slug is in `ledger_slugs`.

        Comparison is case-insensitive: GitHub routes owner/name
        case-insensitively, and the durable roasted set (VerdictStore)
        stores lowercased slugs while trending cards carry GitHub's
        display case (e.g. `harry0703/MoneyPrinterTurbo`). Lowercasing
        both sides prevents a silent miss that would re-roast a repo we
        meant to exclude.
        """
        if not ledger_slugs:
            return self
        excluded = {s.lower() for s in ledger_slugs}
        kept = tuple(e for e in self.entries if e.repo_slug.lower() not in excluded)
        return TrendingMap(entries=kept, period=self.period, source_url=self.source_url)

    def filter_low_signal(self) -> "TrendingMap":
        """Drop entries with no language OR no non-whitespace description."""
        kept = tuple(
            e for e in self.entries
            if e.language is not None and (e.description or "").strip()
        )
        return TrendingMap(entries=kept, period=self.period, source_url=self.source_url)
