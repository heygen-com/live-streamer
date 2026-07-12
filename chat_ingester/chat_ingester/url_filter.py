"""GitHub URL extraction + normalization for chat messages.

Accepts an arbitrary chat string, returns the FIRST GitHub repo URL
found (canonicalized to `https://github.com/owner/repo`), or None.

Design choices:
- Only `github.com` is accepted in v1 (matches the show's GitHub-only
  host lock at the browser layer). gists, raw.githubusercontent, and
  pages.github.io are filtered out — they don't render usefully on
  the avatar's review format.
- We strip tracking params (`?ref=`, `?utm_*`, `&via=...`) so two
  links to the same repo from different referrers dedupe correctly.
- We canonicalize to the bare `/owner/repo` path: deep links like
  `/owner/repo/blob/main/README.md` collapse to `/owner/repo` because
  the show's scene planner starts at the repo root anyway.
- `owner` and `repo` accept the same character set GitHub itself
  allows for usernames + repo names: alphanumeric, dash, underscore,
  period. We reject reserved owner names that are GitHub site paths,
  not user/org pages (see _RESERVED_OWNERS in browser_scout.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass


# Owner segment of a GitHub URL when the path is NOT actually a repo —
# things like /orgs/foo, /settings, /sponsors. Mirrors the list in
# showrunner/browser_scout.py:_GITHUB_NON_REPO_OWNERS so the filter
# here agrees with the executor's host-lock at runtime.
_RESERVED_OWNERS: frozenset[str] = frozenset({
    "settings", "marketplace", "explore", "topics", "trending",
    "collections", "events", "sponsors", "features", "pricing",
    "enterprise", "team", "customer-stories", "security", "login",
    "join", "logout", "signup", "search", "notifications", "issues",
    "pulls", "codespaces", "organizations", "site", "about", "readme",
    "new", "orgs",
})


# Match github.com/<owner>/<repo>. The capture groups extract the
# canonical repo identifier. The scheme (https://) is OPTIONAL — real
# chat users type "github.com/foo/bar", not "https://github.com/...".
# Live smoke test 2026-05-26 confirmed: the first message a viewer sent
# was bare "github.com/microsoft/playwright" and the scheme-required
# regex silently dropped it. Optional www, trailing slash, and any
# deeper path (we discard everything after /owner/repo). The
# `(?<![@\w.-])` lookbehind prevents matching inside a longer token
# like "ungithub.com/foo" or an email "me@github.com/x".
_GITHUB_REPO_RE = re.compile(
    r"(?<![@\w.-])(?:https?://)?(?:www\.)?github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)",
    re.IGNORECASE,
)


# Trim trailing punctuation that often leaks into chat-pasted URLs
# (e.g., "check out https://github.com/foo/bar." — the period is not
# part of the URL). Same for parens that wrap parenthetical mentions.
_URL_TRAILING_TRIM = ".,;:!?)]}>"


@dataclass(frozen=True)
class GitHubLink:
    owner: str
    repo: str

    @property
    def repo_slug(self) -> str:
        """`owner/repo` — used as the dedupe key and the row's github_repo."""
        return f"{self.owner}/{self.repo}"

    @property
    def url(self) -> str:
        """The canonical https URL — what the browser navigates to."""
        return f"https://github.com/{self.owner}/{self.repo}"


def extract_github_repo(message: str) -> GitHubLink | None:
    """Return the first GitHub repo URL in `message`, canonicalized.

    Filters out:
    - Non-github URLs
    - gist.github.com, raw.githubusercontent.com (no repo to roast)
    - GitHub site paths (/settings, /orgs/foo, /trending, etc.)
    - Trailing punctuation that chat clients glue to URLs
    """
    if not isinstance(message, str) or not message:
        return None
    match = _GITHUB_REPO_RE.search(message)
    if match is None:
        return None
    owner_raw = match.group("owner")
    repo_raw = match.group("repo")
    # Trim trailing punctuation
    while owner_raw and owner_raw[-1] in _URL_TRAILING_TRIM:
        owner_raw = owner_raw[:-1]
    while repo_raw and repo_raw[-1] in _URL_TRAILING_TRIM:
        repo_raw = repo_raw[:-1]
    if not owner_raw or not repo_raw:
        return None
    if owner_raw.lower() in _RESERVED_OWNERS:
        return None
    # GitHub usernames cap at 39 chars; repo names go higher but we
    # cap at 100 to avoid pathological inputs.
    if len(owner_raw) > 39 or len(repo_raw) > 100:
        return None
    return GitHubLink(owner=owner_raw, repo=repo_raw)
