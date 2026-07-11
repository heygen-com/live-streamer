"""URL filter: what counts as a GitHub repo URL?"""

from __future__ import annotations

import pytest

from chat_ingester.url_filter import extract_github_repo


# ─── Positive matches ──────────────────────────────────────────────


def test_plain_https_url() -> None:
    link = extract_github_repo("check out https://github.com/foo/bar")
    assert link is not None
    assert link.owner == "foo"
    assert link.repo == "bar"
    assert link.url == "https://github.com/foo/bar"
    assert link.repo_slug == "foo/bar"


def test_url_with_trailing_path_collapses_to_repo_root() -> None:
    # The scene planner starts at the repo root regardless of how
    # deep the chatter linked. /blob/main/README.md is normalized away.
    link = extract_github_repo("https://github.com/foo/bar/blob/main/README.md")
    assert link is not None
    assert link.url == "https://github.com/foo/bar"


def test_url_with_query_string_strips_tracking_params() -> None:
    link = extract_github_repo("https://github.com/foo/bar?ref=trending")
    assert link is not None
    assert link.url == "https://github.com/foo/bar"


def test_url_in_middle_of_sentence() -> None:
    link = extract_github_repo("oh you have to see this https://github.com/openai/codex it's wild")
    assert link is not None
    assert link.repo_slug == "openai/codex"


def test_trailing_period_is_trimmed() -> None:
    # Chat clients glue trailing punctuation to URLs all the time.
    link = extract_github_repo("nice, check https://github.com/foo/bar.")
    assert link is not None
    assert link.repo == "bar"


def test_url_with_owner_underscore_and_repo_dash() -> None:
    link = extract_github_repo("https://github.com/some_user/my-cool-repo")
    assert link is not None
    assert link.owner == "some_user"
    assert link.repo == "my-cool-repo"


def test_url_with_dot_in_repo() -> None:
    # `react.js`, `vue.js` style repos exist.
    link = extract_github_repo("https://github.com/foo/some.js.lib")
    assert link is not None
    assert link.repo == "some.js.lib"


def test_returns_first_url_when_multiple_present() -> None:
    msg = "check https://github.com/foo/bar AND https://github.com/baz/qux"
    link = extract_github_repo(msg)
    assert link is not None
    assert link.repo_slug == "foo/bar"


def test_http_scheme_also_accepted() -> None:
    link = extract_github_repo("http://github.com/foo/bar")
    assert link is not None


def test_www_subdomain_accepted() -> None:
    link = extract_github_repo("https://www.github.com/foo/bar")
    assert link is not None


def test_bare_url_without_scheme_accepted() -> None:
    # How real chat users type it. Live smoke test 2026-05-26: the very
    # first viewer message was schemeless and got dropped by the old
    # scheme-required regex.
    link = extract_github_repo("check out github.com/microsoft/playwright")
    assert link is not None
    assert link.repo_slug == "microsoft/playwright"
    assert link.url == "https://github.com/microsoft/playwright"  # canonicalized WITH scheme


def test_bare_url_at_start_of_message() -> None:
    link = extract_github_repo("github.com/foo/bar is cool")
    assert link is not None
    assert link.repo_slug == "foo/bar"


def test_bare_www_without_scheme() -> None:
    link = extract_github_repo("www.github.com/foo/bar")
    assert link is not None
    assert link.repo_slug == "foo/bar"


def test_email_with_github_domain_not_matched() -> None:
    # "me@github.com/x" — the @ lookbehind prevents a false match.
    assert extract_github_repo("email me@github.com/notarepo") is None


# ─── Negative: not a repo URL ──────────────────────────────────────


def test_empty_or_none_returns_none() -> None:
    assert extract_github_repo("") is None
    assert extract_github_repo("   ") is None


def test_no_url_in_message() -> None:
    assert extract_github_repo("hello chat just here to vibe") is None


def test_non_github_url() -> None:
    assert extract_github_repo("https://gitlab.com/foo/bar") is None
    assert extract_github_repo("https://bitbucket.org/foo/bar") is None


def test_gist_not_accepted() -> None:
    # gist.github.com doesn't render as a repo page; the show would
    # have nothing useful to roast.
    assert extract_github_repo("https://gist.github.com/foo/abc123") is None


def test_raw_githubusercontent_not_accepted() -> None:
    assert extract_github_repo("https://raw.githubusercontent.com/foo/bar/main/README.md") is None


def test_github_pages_not_accepted() -> None:
    # *.github.io is hosting, not a repo.
    assert extract_github_repo("https://foo.github.io/bar/") is None


def test_reserved_owner_paths_rejected() -> None:
    # /settings, /orgs/foo, /trending — not actual repos.
    assert extract_github_repo("https://github.com/settings/profile") is None
    assert extract_github_repo("https://github.com/orgs/anthropics") is None
    assert extract_github_repo("https://github.com/trending/python") is None
    assert extract_github_repo("https://github.com/sponsors/someone") is None


def test_owner_too_long_rejected() -> None:
    # GitHub usernames cap at 39 chars; anything longer is malformed.
    bogus = "a" * 50
    assert extract_github_repo(f"https://github.com/{bogus}/repo") is None


@pytest.mark.parametrize(
    "msg",
    [
        "ungithub.com/foo/bar",                # missing scheme
        "https://github.com/foo",              # missing repo
        "https://github.com/",                 # empty path
        "github is a website at github.com",   # no path at all
    ],
)
def test_malformed_inputs_return_none(msg: str) -> None:
    assert extract_github_repo(msg) is None
