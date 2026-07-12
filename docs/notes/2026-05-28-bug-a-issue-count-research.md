# Bug A — Issue/PR Count Hallucination

**Date:** 2026-05-28 · **Status:** Mostly fixed in `07a79d0` (2026-05-28 04:27); verification recommended.

## What the user observed

Live run at 06:24 of `astral-sh/ruff` — the avatar said:

> "Activity: last commit May 28, 2026. 411 releases. **One open issue — one — which means either the issue tracker is immaculate or someone is closing things with terrifying speed.** 320 open PRs..."

Reality: `astral-sh/ruff` has **~1,344 open issues** (displayed as "1.3k" in the GitHub UI). The LLM read "One" as the count.

## Root cause (pre-fix)

In `showrunner/showrunner/browser_scout.py` `_safe_repo_map._extract_repo_map_js`, the activity extractor used:

```js
const issuesLink = document.querySelector('a[href*="/issues"]');
const txt = issuesLink?.innerText || '';
const m = txt.match(/(\d[\d,.]*[kKmM]?)/);
```

That selector `a[href*="/issues"]` matched **EVERY** anchor containing `/issues` — including inline links to specific issues like `/owner/repo/issues/1` (whose link text is "Issue 1: Foo"). The regex then picked up the **issue number**, not the count.

Result: `activity.open_issues_text = "1"` for any repo whose first matched anchor was a deep link to issue #1. The LLM dutifully narrated "one open issue" with high confidence.

## The fix (already shipped)

The same file now has a `findCount(label)` helper that:

1. **Primary path:** queries the repo's canonical nav tab (`nav a[role="tab"]`, `a.UnderlineNav-item`) and pulls the `.Counter` element. GitHub's `.Counter` carries the FULL number in its `title` attribute (e.g., `title="1,344"` for displayed text `"1.3k"`).
2. **Fallback path:** scans `a[href*="/issues"]` but **skips deep links** matching `/issues/<id>`, taking the first remaining anchor's numeric text.

Both paths normalize commas (`"1,344"` → `"1344"`) before returning.

Applied to `findCount('issues')`, `findCount('pulls')`, and `findCount('releases')` — three counts fixed in one pass.

`last_commit_text` was already extracted from a semantic `relative-time` element, so it wasn't affected.

## Why the buggy run STILL showed "One open issue" after the fix

Three possibilities:

1. **The fix's primary path failed silently for ruff.** If `nav a[role="tab"]` doesn't return the right element (GitHub changed markup, A/B test, viewport-dependent rendering), the function falls through to the deep-link skip filter. If the fallback ALSO didn't find a match, `findCount` returns `null` and the bundle gets `open_issues_text=null`. The LLM then **made up "one"** because the prompt asks for receipts and a `null` field reads as missing.

2. **The fix returned a number that looks like "1k"** but the LLM parsed it as "1" — possible if the title attribute wasn't read (GitHub sometimes omits it) and the visible text "1k" got truncated by `findCount`'s regex.

3. **Bundle was cached / pre-fix run.** Less likely — the run started at 06:24 which is ~2 hours after commit 07a79d0. But possible if the hidden browser had a stale page.

## Verification steps

To know which of the three:

1. **Check the actual `activity.open_issues_text` value the LLM saw.** Run with `--episode-mode --real-llm` against ruff, then grep the showrunner.log + `/debug/state` for the bundle payload. Look for `"open_issues_text"`.
2. **If it's `null`** → primary + fallback both failed → need to tighten the selector OR add more fallbacks (`a[data-tab-item="i0issues-tab"]`, `[data-view-component="true"][href$="/issues"]`, etc.)
3. **If it's a wrong number** → the fix needs to handle that DOM shape.
4. **If it's the correct number** → the LLM is ignoring the field. Prompt issue, not capture issue.

## Confidence level

**~80% the fix works** based on the code (the `.Counter` element is GitHub's documented pattern and stable for years).

**~20% it still misses** for edge cases like archived repos, repos with disabled issues, or A/B-tested DOM layouts.

## What's left to do for Bug A (if anything)

- [ ] Run a fresh `--episode-mode` on ruff after the fix is in HEAD. Verify `activity.open_issues_text` shows the real count.
- [ ] If still wrong: add a third fallback that queries `[data-pjax="#js-repo-pjax-container"] .Counter` or `meta[name="octolytics-dimension-repository_*"]` (repo metadata meta tags) for a guaranteed-fresh count.
- [ ] If the LLM ignores the field: tighten the prompt to require quoting the count by name ("412 releases", "1,344 open issues").

## Tests that would have caught this

- A unit test for `_safe_repo_map` that feeds a fixture DOM where `a[href$="/issues/1"]` exists with text "Issue 1: Foo" — should return the COUNT (from `.Counter`), not "1".
- A snapshot test for the `activity` field on a known repo (ruff has stable counts; assert `int(open_issues_text) > 100`).

Neither exists today. Worth adding as part of any future Plan 8 (capture quality) work.
