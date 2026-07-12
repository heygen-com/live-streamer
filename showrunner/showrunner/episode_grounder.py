"""Deterministic grounding: an EpisodePlan + one EvidenceBundle -> list[SegmentPlan].

No browser, no LLM. Each CueIntent becomes a cursor cue with a verified,
unique, live-resolving target — preferring a captured selector from the
bundle outline (css=#id / css=a[href], unique by construction), falling
back to a shortest-unique text= span, degrading to the section heading,
then skipping. `section` intents become scroll_to_anchor(target=id,
value=selector). Cues fire in narration order (= page order). Each scene
is validated with compile_segment (trim + drop-stale-anchor) and the
director's narration-safety net.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace

from .browser_director import _reject_unsafe_narration
from .browser_director import BrowserSceneError
from .cues import PAGE_CHANGING_OPS, BrowserCue
from .episode_author import CueIntent, EpisodePlan, Scene
from .episode_capture import EvidenceBundle, OutlineEntry
from .segment_plan import (
    MAX_SEGMENT_SPEECH_SEC,
    SegmentCue,
    SegmentPlan,
    SegmentPlanError,
    compile_segment,
    estimate_speech_seconds,
    strip_voice_control_tags,
)

# Deterministic spoken-word cap (2026-06-01). The 26s speech cap (~65 words at
# 2.5 w/s) is too loose to hold the prompt's ≤50-word rule — a 52-55 word scene
# slips under 26s yet blows the cap. The model can't count words mid-generation,
# so we enforce the spoken-word cap in CODE here, reusing the same sentence-drop +
# cue/score protection as the seconds-cap trim. Tags are excluded from the count
# the same way cue-anchor coordinates exclude them (strip_voice_control_tags).
# 2026-06-01: lowered 50 → 44. Live runs read "robotic / it just keeps talking"
# — scenes ran dense at the 50-word ceiling with almost no [pause]s (21 tags /
# 436 scenes). A tighter cap leaves room for the mandatory pause/reaction beats
# (the prompt now requires them) to breathe; the silence isn't counted here
# (strip_voice_control_tags), so pauses never eat the word budget.
MAX_SEGMENT_SPOKEN_WORDS = 44


def _spoken_word_count(text: str) -> int:
    """Spoken words in `text`, excluding [voice-control] tags — matches how the
    author prompt's ≤50-word rule and the cue-anchor coordinate space count."""
    return len(strip_voice_control_tags(text or "").split())


def _within_caps(text: str) -> bool:
    """True when `text` is under BOTH the speech-seconds cap and the spoken-word
    cap. The trimmer drops sentences until this holds."""
    return (
        estimate_speech_seconds(text) <= MAX_SEGMENT_SPEECH_SEC
        and _spoken_word_count(text) <= MAX_SEGMENT_SPOKEN_WORDS
    )

logger = logging.getLogger(__name__)

_MAX_TARGET_WORDS = 12

# Content-driven navigation (2026-06-01, replaces the cutaway+dwell-guard model).
# Each scene declares the page its cues reference (README anchors → repo README;
# a quote/#LC against a captured blob → that file; an off-host visit → that URL).
# If that differs from the page we're already on, the scene NAVIGATES there at
# its start; there's no automatic forward-return — the return to README happens
# naturally when a later README-referencing scene navigates back. One minimal
# anti-thrash rule: don't navigate into a scene too short to stay (~2s), so we
# never open a page and leave within ~2s.
_MIN_NAV_DWELL_SEC = 2.0
# The page-change navigate fires EARLY and LED: a GitHub load takes ~1-2s, so we
# start it well ahead of the spoken anchor and the scene's content cues so the
# page is rendered by the time they fire. (word_tracker fires earlier for a
# negative lead; the executor never WAITS on a negative lead.)
_EPISODE_NAV_CUE_LEAD_MS = -1500

# Cursor-travel lead (2026-06-01). A point/highlight isn't instant: episode-mode
# autoscroll-to-center + Bezier travel take ~1s (measured exec_ms 0.97–2.05s),
# so a cue fired AT the spoken anchor word lands the cursor ~1s LATE. Firing the
# marker this many ms EARLY (negative lead) starts the move ahead of the word so
# the cursor ARRIVES on it. word_tracker schedules at wall_t0 + word.start +
# lead_ms, so a negative value fires earlier; the executor only WAITS for
# lead_ms > 0, so a negative lead never inserts a delay. Applied to point/
# highlight only (the cursor-travel cues) — navigate/click/scroll are timed
# differently. ~−900ms sits in the requested −800..−1200 band.
_EPISODE_POINT_CUE_LEAD_MS = -900
# scroll_to_anchor moves the whole VIEWPORT, which must FINISH before the avatar
# names the section — otherwise the section slides into view ~1s after he says it
# (live 2026-06-01: scroll_to_anchor lag median ~440ms, max ~1020ms). Give it a
# larger negative lead than a cursor point so the scroll starts earlier and the
# section is already framed as the word lands. Target: scroll lag → ~0/negative.
_EPISODE_SCROLL_CUE_LEAD_MS = -1200
# Per-op travel lead applied when the author left lead_ms unset (==0). navigate/
# click keep their own timing (page changes are sequenced differently).
_TRAVEL_LED_MS_BY_OP = {
    "point": _EPISODE_POINT_CUE_LEAD_MS,
    "highlight": _EPISODE_POINT_CUE_LEAD_MS,
    "scroll_to_anchor": _EPISODE_SCROLL_CUE_LEAD_MS,
}
_TRAVEL_LED_OPS = frozenset(_TRAVEL_LED_MS_BY_OP)


def _count_overlapping(haystack: str, needle: str) -> int:
    count = 0
    start = 0
    while True:
        pos = haystack.find(needle, start)
        if pos == -1:
            break
        count += 1
        start = pos + 1
    return count


def _add_thousands_commas(text: str) -> str | None:
    """Return `text` with thousand-separator commas inserted for pure numbers
    of 4+ digits. "1678" → "1,678", "412" → "412" (unchanged), "abc" → None.
    Used by the grounder layer-3 retry to bridge the comma-less canonical form
    HeyGen activity extractor emits (`open_issues_text="1678"`) against the
    sidebar's rendered "1,678". Returns None for inputs that aren't pure
    digits or are <=3 digits (no comma needed).
    """
    stripped = (text or "").strip()
    if len(stripped) < 4 or not stripped.isdigit():
        return None
    rev = stripped[::-1]
    chunks = [rev[i:i + 3] for i in range(0, len(rev), 3)]
    return ",".join(chunks)[::-1]


def _k_abbreviation_variants(text: str) -> list[str]:
    """Generate GitHub's k/M-abbreviated variants of a digit string.
    GitHub renders large sidebar/header counts as "1.7k", "12k", "1.5M"
    depending on magnitude, while the activity extractor often emits the
    canonical "1676" or "12345". Without these variants the grounder
    silently drops every sidebar metadata cue.

    Returns a list of plausible rendered forms — multiple because GitHub
    rounding is inconsistent across pages ("1.6k", "1.7k", and "2k" can
    all show up for 1676 depending on which counter element is rendering).
    Empty list if the input isn't a number that needs abbreviating.

    Examples:
      "1676"   -> ["1.7k", "1.6k", "2k"]
      "12345"  -> ["12k", "12.3k", "12.345k"]
      "412"    -> []  (already fits in three digits, no abbreviation)
      "1500000" -> ["1.5M", "2M"]
      "abc"    -> []
    """
    stripped = (text or "").strip()
    if not stripped.isdigit() or len(stripped) < 4:
        return []
    num = int(stripped)
    variants: list[str] = []
    if 1000 <= num < 10000:
        # 1676 → "1.7k" (round) / "1.6k" (truncate) / "2k" (integer round)
        rounded_one_decimal = round(num / 1000, 1)
        truncated_one_decimal = int(num / 100) / 10
        variants.append(f"{rounded_one_decimal:.1f}k")
        if truncated_one_decimal != rounded_one_decimal:
            variants.append(f"{truncated_one_decimal:.1f}k")
        variants.append(f"{round(num / 1000)}k")
    elif num < 1_000_000:
        # 12345 → "12k" (integer round) or "12.3k" (one decimal)
        variants.append(f"{round(num / 1000)}k")
        variants.append(f"{num / 1000:.1f}k")
    else:
        # 1500000 → "1.5M" / "2M"
        rounded_m = round(num / 1_000_000, 1)
        variants.append(f"{rounded_m:.1f}M")
        variants.append(f"{round(num / 1_000_000)}M")
    # Deduplicate while preserving order (earliest = most likely rendering).
    seen: set[str] = set()
    deduped: list[str] = []
    for v in variants:
        if v not in seen:
            seen.add(v)
            deduped.append(v)
    return deduped


def _shortest_unique_span(text: str, context: str, *, max_words: int = _MAX_TARGET_WORDS) -> str | None:
    """Shortest substring of `context` that starts at `text`, is <= max_words,
    and occurs exactly once. None if no such span exists. (The executor matches
    text= by first occurrence, so a non-unique span lands on the wrong element.)"""
    low_ctx = context.lower()
    low_text = text.strip().lower()
    if not low_text:
        return None
    start = low_ctx.find(low_text)
    if start < 0:
        return None
    if _count_overlapping(low_ctx, low_text) == 1 and len(low_text.split()) <= max_words:
        return context[start:start + len(low_text)]
    tail = context[start:]
    words = tail.split()
    for n in range(len(low_text.split()), min(max_words, len(words) - 1) + 1):
        span = " ".join(words[:n])
        if _count_overlapping(low_ctx, span.lower()) == 1:
            return span
    return None


def _line_of_snippet(source_text: str, snippet: str) -> int | None:
    """1-based line of `snippet` within `source_text`, or None.

    Resolves the snippet to a shortest-unique span first (the same span we'd
    otherwise have pointed at via text=), then maps the span's first occurrence
    to its line.

    2026-06-01: switched code-pointing from get_by_text(snippet) to line-anchor
    navigation. get_by_text is unreliable on GitHub's blob viewer — it's
    virtualized (off-screen lines aren't in the DOM) and syntax-highlighted
    (tokens split across many spans, so the snippet rarely exists as one text
    node). Verified live: navigating to blob#L<line> makes GitHub scroll to,
    highlight, AND render that line (even deep/virtualized lines, e.g. #L1500),
    and the code-content element css=#LC<line> then has a real box for the
    cursor to land on."""
    # 1. Best case: a shortest-UNIQUE span (also what we'd point at via text=).
    span = _shortest_unique_span(snippet, source_text)
    if span is not None:
        span = span.strip()
        if span and not span.isdigit():
            idx = source_text.lower().find(span.lower())
            if idx >= 0:
                return source_text.count("\n", 0, idx) + 1

    # 2/3. Fallbacks — by FAR the biggest drop reason was code_snippet_not_in_
    # source (74 across 25 runs), and most weren't really "not in source":
    #   • the line REPEATS (no unique span) — but "every check does X" IS the
    #     point, so landing on the first occurrence is correct; and
    #   • the host quotes a logical line that spans TWO physical lines or is
    #     re-indented ("if not params: return vulnerabilities" vs the file's
    #     "if not params:\n        return vulnerabilities") — a flat substring
    #     find() never matches across the newline + indent.
    # Guard against junk: need a real multi-char probe, not a bare number.
    probe = (snippet or "").strip()
    if len(probe) < 6 or probe.isdigit():
        return None
    # 2. Exact verbatim, first occurrence (recovers the repeated-line case).
    idx = source_text.lower().find(probe.lower())
    if idx >= 0:
        return source_text.count("\n", 0, idx) + 1
    # 3. Whitespace-normalized, first occurrence (recovers multi-line / re-
    #    indented quotes). Collapse every whitespace run to a single space in
    #    BOTH probe and source, match, then map back to the real source line.
    return _line_of_normalized_snippet(source_text, probe)


def _line_of_normalized_snippet(source_text: str, snippet: str) -> int | None:
    """1-based line of `snippet` in `source_text`, matching with every run of
    whitespace collapsed to one space (case-insensitive). Recovers a quote that
    spans multiple physical lines or differs only in indentation/spacing. Maps
    the normalized match position back to the real source line."""
    snip = " ".join(snippet.split()).lower()
    if len(snip) < 6:
        return None
    norm_chars: list[str] = []
    idx_map: list[int] = []  # idx_map[k] = original index of norm_chars[k]
    prev_space = False
    for i, ch in enumerate(source_text):
        if ch.isspace():
            if not prev_space:
                norm_chars.append(" ")
                idx_map.append(i)
                prev_space = True
        else:
            norm_chars.append(ch.lower())
            idx_map.append(i)
            prev_space = False
    pos = "".join(norm_chars).find(snip)
    if pos < 0:
        return None
    return source_text.count("\n", 0, idx_map[pos]) + 1


def _file_tree_selector(text: str, bundle: EvidenceBundle) -> str | None:
    """If `text` names a captured file-tree entry, return a CSS selector for
    THAT row's link element; else None.

    2026-06-01: file-tree point cues were silent no-ops. The LLM cites a
    top-level file/dir by name (e.g. "AGENTS.md", ".cursor"); the old grounder
    fell through to a shortest-unique span over the page's visible_text, but a
    GitHub file ROW renders as `<filename> <commit-message> <time>` on one line,
    so "AGENTS.md" wasn't unique (it also starts the commit message "AGENTS.md:
    …") and the span grew to "AGENTS.md AGENTS.md:" → get_by_text matched a
    junk/no-box element → cursor never moved (~7ms, result=ok).

    The fix targets the file's ROW. Verified live: the row's `<a>` and `<td>` are
    0×0 truncate containers, but `tr.react-directory-row` has a real ~814×41 box,
    and `:has(a[href$="/<name>"])` pins exactly the cited path's row (files use
    /blob/, dirs use /tree/)."""
    name = (text or "").strip().rstrip("/")
    if not name:
        return None
    low = name.lower()
    for e in getattr(bundle, "file_tree", ()) or ():
        ename = (getattr(e, "name", "") or "").strip().rstrip("/")
        if ename and ename.lower() == low:
            # Match the row by the cited path's href ENDING — works for files
            # (/blob/<name>) AND dirs (/tree/<name>). The old code hard-coded the
            # path segment from the entry's `kind`, but `kind` is unreliable for
            # directories (esp. dotfile dirs): live 2026-06-01, .claude/.codex/
            # JSTests/LayoutTests/benchmark all came through as `file`, so the
            # selector demanded /blob/ and matched NOTHING → no_box, dead cursor
            # (12 of 16 point skips). The href-suffix match is kind-agnostic; the
            # tr.react-directory-row scope keeps it pinned to this entry's row.
            suffix = json.dumps("/" + ename)  # double-quoted + escaped for CSS
            return f'css=tr.react-directory-row:has(a[href$={suffix}])'
    return None


def _pick_anchor(intent: CueIntent, narration: str) -> str | None:
    """The narration phrase the cue fires on. Must be a substring of the
    narration (compile_segment requires it)."""
    low = narration.lower()
    if intent.anchor and intent.anchor.lower() in low:
        return intent.anchor
    if intent.text and intent.text.lower() in low:
        return intent.text
    # Tolerant fallback (reason=anchor_not_in_narration was the 2nd-biggest
    # drop, 29/25 runs): the author's anchor usually NEAR-misses the narration
    # by whitespace / edge punctuation / case ("model names," vs "model names").
    # Recover the REAL narration substring (compile_segment needs a true
    # substring) by matching whitespace-collapsed + edge-punctuation-stripped.
    for cand in (intent.anchor, intent.text):
        real = _real_substring_normalized(cand, narration)
        if real is not None:
            return real
    return None


# Whitespace AND these punctuation chars are folded to a single separator when
# matching an anchor — so "under 2 minutes is aspirational" matches narration
# that reads "'under 2 minutes' is aspirational" (internal quotes), and
# "self improving agent" matches "self-improving agent". Matched on the FOLDED
# form; the RETURN is always a raw slice of the narration (see below).
_ANCHOR_FOLD_PUNCT = frozenset(" .,:;!?\"'`()[]{}—–-")


def _fold_with_map(s: str) -> "tuple[str, list[int]]":
    """Lowercase and collapse every run of whitespace-or-punctuation to a single
    space. Returns (folded, idx_map) where idx_map[k] is the ORIGINAL index of
    folded[k] (for a collapsed separator run, the index of its first char), so a
    match position in `folded` maps back to a real slice of `s`."""
    out: list[str] = []
    idx_map: list[int] = []
    prev_sep = False
    for i, ch in enumerate(s):
        if ch.isspace() or ch in _ANCHOR_FOLD_PUNCT:
            if not prev_sep:
                out.append(" ")
                idx_map.append(i)
                prev_sep = True
        else:
            out.append(ch.lower())
            idx_map.append(i)
            prev_sep = False
    return "".join(out), idx_map


def _real_substring_normalized(needle: str, hay: str) -> str | None:
    """Return the actual substring of `hay` that matches `needle` with whitespace
    AND punctuation folded (case-insensitive) — or None. The RETURN is a genuine
    slice of `hay` (so it remains a valid narration anchor), NOT the folded form;
    it may include internal punctuation that's literally in the narration."""
    nn, _ = _fold_with_map(needle or "")
    nn = nn.strip()
    if len(nn) < 4:
        return None
    folded_hay, idx_map = _fold_with_map(hay)
    pos = folded_hay.find(nn)
    if pos < 0:
        return None
    start = idx_map[pos]
    end = idx_map[pos + len(nn) - 1] + 1
    return hay[start:end]


def _outline_entry_for(text: str, bundle: EvidenceBundle) -> OutlineEntry | None:
    """Best outline match for an intent's text.

    Tiered to avoid the 2026-05-28 misplacement bug where a long quote like
    `"10-100x faster than existing linters like Flake8"` matched the
    Flake8 LINK outline entry (because "Flake8" is a substring of that
    quote) and highlight cues landed on the tiny FAQ link instead of the
    README hero text.

    1. Exact (case-insensitive) match — always safe.
    2. Forward containment (intent.text IS a substring of outline.text) —
       always safe; narrows intent ("Install") to a structurally larger
       outline label ("Installation").
    3. Reverse containment (outline.text IS a substring of intent.text) —
       ONLY for outline entries that are NOT links. Link labels are short
       and frequently appear as substrings of unrelated long quotes
       (e.g., "Flake8" inside a 10-100x quote). Headings + code blocks
       remain legitimate reverse-match targets.
    """
    low = text.strip().lower()
    if not low:
        return None
    # 1. exact
    for e in bundle.outline:
        if e.text.strip().lower() == low:
            return e
    # 2. forward containment (intent.text ⊆ outline.text)
    for e in bundle.outline:
        if low in e.text.strip().lower():
            return e
    # 3. reverse containment (outline.text ⊆ intent.text) — skip links
    for e in bundle.outline:
        if e.kind == "link":
            continue
        if e.text.strip().lower() in low:
            return e
    return None


def _norm_url(u: str) -> str:
    u = (u or "").strip().lower()
    for p in ("https://", "http://"):
        if u.startswith(p):
            u = u[len(p):]
            break
    return u.rstrip("/")


def _outline_link_for_url(url: str, bundle: EvidenceBundle) -> OutlineEntry | None:
    """The outline LINK entry whose destination matches `url` (the explicit
    visit_link_url). Matching by URL — peek.final_url, the href embedded in the
    selector, or the entry text — not by the intent's visible label.

    2026-05-31: grounding a visit by `intent.text="here"` grabbed the WRONG
    link (a `/sponsors/...` entry) when the LLM asked for the ReadTheDocs site.
    The explicit URL is the source of truth, so resolve it first."""
    norm = _norm_url(url)
    if not norm:
        return None
    for e in bundle.outline:
        if e.kind != "link" or not e.selector:
            continue
        peek = getattr(e, "peek", None)
        if peek is not None and _norm_url(getattr(peek, "final_url", "")) == norm:
            return e
        if norm in (e.selector or "").lower():
            return e
        if _norm_url(getattr(e, "text", "")) == norm:
            return e
    return None


def _anchor_by_id_or_label(key: str | None, bundle: EvidenceBundle):
    """Resolve a RepoAnchor by id, then by case-insensitive label."""
    if not key:
        return None
    for a in bundle.anchors:
        if a.id == key:
            return a
    low = key.strip().lower()
    for a in bundle.anchors:
        if a.label and a.label.strip().lower() == low:
            return a
    # also allow a section_id of the css=#id form to match an anchor's selector
    for a in bundle.anchors:
        if a.selector and a.selector == key:
            return a
    return None


def _earliest_section_anchor(intent: CueIntent, narration: str, fallback: str) -> str:
    """Pick the earliest narration phrase that signals the camera should
    move — so the scroll lands ON the section name, not after.

    Background: the LLM tends to place `section` cue anchors LATE in the
    narration (e.g., at the phrase "Scrolling past the file tree..."
    near the end of a scene), but the audience sees the page move
    BEFORE the avatar describes the move. The natural UX is the
    reverse: scroll AS the avatar first names the section, then let
    the avatar's narration play OVER the now-visible section. Verified
    live 2026-05-29: a testimonials scene said "Testimonials" at audio
    58.5s but the scroll fired at 72s — 13 seconds of dead camera
    while the audience waited.

    Order of preference:
      1. The FIRST occurrence of intent.text in the narration (the
         section name itself — what the audience hears).
      2. The first occurrence of the section name PLUS "section"
         (e.g., "Testimonials section" — common phrasing).
      3. The LLM-supplied anchor (fallback — backwards compatible).
    """
    low = narration.lower()
    text_low = (intent.text or "").lower()
    if text_low:
        idx_text = low.find(text_low)
        # "Testimonials section" (or "Rules section"): if both the
        # bare name and the name + " section" appear, prefer the
        # bare name (it appears first in normal English narration).
        if idx_text >= 0:
            return narration[idx_text:idx_text + len(intent.text)]
    return fallback


def _section_cue(intent: CueIntent, anchor_phrase: str, bundle: EvidenceBundle, narration: str = "") -> SegmentCue | None:
    """`section` intent -> scroll_to_anchor(target=id, value=selector). Landmine #2.

    Prefer the captured OUTLINE heading: its `css=#id` is resolved from GitHub's
    sibling anchor and verified robust against the live DOM. The scout's
    RepoAnchor reads the <h2>'s own id, which is EMPTY on current GitHub, so it
    falls back to a weak `text=` selector — use it only when the outline has no
    matching heading.

    The cue's NARRATION-SIDE anchor is overridden to fire AT the first
    mention of the section name (see `_earliest_section_anchor`). The
    audience must see the page move WHEN the section is named — not
    5-15 seconds later when the LLM's authored anchor phrase lands.
    Falls back to the LLM-supplied anchor when the section name isn't
    in the narration (rare but possible — the cue would be dropped by
    `_pick_anchor` upstream anyway in that case)."""
    fire_anchor = (
        _earliest_section_anchor(intent, narration, anchor_phrase)
        if narration
        else anchor_phrase
    )
    entry = _outline_entry_for(intent.text, bundle)
    if entry is not None and entry.kind == "heading" and entry.selector.startswith("css="):
        return SegmentCue(
            anchor=fire_anchor,
            cue=BrowserCue(
                op="scroll_to_anchor",
                target=(entry.section_id or entry.selector),
                value=entry.selector,
            ),
        )
    a = _anchor_by_id_or_label(intent.text, bundle)
    if a is not None and (a.selector or "").strip():
        return SegmentCue(
            anchor=fire_anchor,
            cue=BrowserCue(op="scroll_to_anchor", target=a.id, value=(a.selector or "").strip()),
        )
    # Text-search fallback (2026-06-01): the section isn't in the captured
    # outline/anchors (GitHub heading id missing, or a section the scout didn't
    # index), but if its name appears on the page we can STILL scroll to it by
    # text — the executor's scroll_to_anchor accepts any Playwright selector in
    # `value`. Every section the host NAMES must move the camera, or it
    # shouldn't be said; a by-text scroll beats a section_not_in_outline drop.
    ctx = "\n".join(
        s for s in (
            getattr(bundle, "readme_text", "") or "",
            getattr(getattr(bundle, "snapshot", None), "visible_text", "") or "",
        ) if s
    )
    span = _shortest_unique_span(intent.text, ctx)
    if span:
        return SegmentCue(
            anchor=fire_anchor,
            cue=BrowserCue(op="scroll_to_anchor", target=intent.text, value=f"text={span}"),
        )
    logger.warning("episode.scroll_anchor_dropped", extra={"text": intent.text})
    return None


def _degrade_to_section(intent: CueIntent, anchor_phrase: str, bundle: EvidenceBundle) -> SegmentCue | None:
    """Receipt won't ground uniquely -> point at the section heading it belongs
    to (a stable css=#id), so the cursor still lands somewhere meaningful."""
    entry = _outline_entry_for(intent.text, bundle)
    section_id = entry.section_id if entry is not None else None
    a = _anchor_by_id_or_label(section_id, bundle)
    if a is None or not (a.selector or "").strip():
        return None
    return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op="point", target=a.selector.strip()))


def _is_safe_visit_url(url: str) -> bool:
    """Reject mailto:, javascript:, data:, and other non-navigable schemes."""
    u = (url or "").strip().lower()
    if not u:
        return False
    if u.startswith(("mailto:", "javascript:", "data:", "tel:", "sms:")):
        return False
    return u.startswith(("http://", "https://", "/"))


# Video hosts whose pages are unreadable on stream — a playing video is dead air
# on a black/loading player (2026-06-03: the author opened a youtube demo link).
# The author prompt forbids opening these; this is the deterministic backstop.
_VIDEO_HOSTS: tuple[str, ...] = (
    "youtube.com", "youtu.be", "vimeo.com", "loom.com", "wistia.com",
    "dailymotion.com", "twitch.tv",
)


def _is_video_url(url: str) -> bool:
    """True when the URL is a video host we can't meaningfully SHOW (you can't
    read a playing video) — so an inspect_link to one is skipped, keeping the
    avatar on the readable repo page instead of a black player."""
    from urllib.parse import urlparse
    try:
        host = urlparse(url or "").netloc.lower()
    except Exception:  # noqa: BLE001 — malformed URL → not a video we can open
        return False
    return any(host == h or host.endswith("." + h) for h in _VIDEO_HOSTS)


def _is_off_host(url: str, current_repo_url: str) -> bool:
    """True if `url` opens a different host than `current_repo_url`."""
    from urllib.parse import urlparse
    try:
        target_host = urlparse(url).netloc.lower()
        current_host = urlparse(current_repo_url).netloc.lower()
    except Exception:  # noqa: BLE001
        return True
    return target_host != "" and target_host != current_host


def _source_file_for_ref(intent: CueIntent, bundle: EvidenceBundle):
    """Match an inspect/visit_link intent to a CAPTURED source file by PATH.

    The author is handed `source_files[].path` and `.blob_url` and clearly
    intends to open one of those files, but it routinely emits the path or bare
    filename (or a blob URL with the wrong branch / a guessed ref) instead of
    the exact captured `blob_url`. The exact-URL match then misses and the open
    drops — so the cursor goes dead on code scenes (verified 2026-06-01: minerva
    captured src/hooks/useTutorBrain.ts, authored a code beat citing it, but
    emitted no matching blob URL → silent drop → 0 cues, code quotes then
    no_visible_match). Match the intent's `visit_link_url` OR its `text` against
    each captured file's repo-relative path / filename; the caller navigates to
    the file's REAL `blob_url`. Returns the SourceFile or None."""
    files = [
        sf for sf in (getattr(bundle, "source_files", ()) or ())
        if getattr(sf, "path", "") and getattr(sf, "blob_url", "")
    ]
    if not files:
        return None
    refs = [intent.visit_link_url or "", intent.text or ""]
    for sf in files:
        path_l = sf.path.lower()
        fname = path_l.rsplit("/", 1)[-1]
        if not fname:
            continue
        for ref in refs:
            r = ref.strip().lower()
            if not r:
                continue
            # Full repo-relative path mentioned anywhere in the ref, OR a URL /
            # path that ends in the file, OR the filename as a standalone token
            # in free text (the token guard avoids matching inside another word).
            if (
                path_l in r
                or r.rstrip("/").endswith(path_l)
                or r.rstrip("/").endswith("/" + fname)
                or re.search(r"(?<![\w./-])" + re.escape(fname) + r"(?![\w])", r) is not None
            ):
                return sf
    return None


def _early_nav_anchor(narration: str) -> str:
    """An anchor phrase at the very START of the narration for a scene's
    page-change navigate — so the move fires as the scene opens (then the LED
    negative lead starts the load even a touch earlier).

    CRITICAL (2026-06-01): strip voice-control tags FIRST. Cue anchors are
    resolved by compile_segment against the tag-stripped alignment text, so if
    the narration opens with a mandatory `[curious]`/`[pause]` beat (the pacing
    prompt makes this common), a raw first-words anchor like "[curious] Orca
    claims" is NOT found post-strip → compile rejects the WHOLE scene → it's
    dropped before serving. That silently killed every off-README/code scene
    (scene_navigates fired, then scene_rejected). Use the stripped words so the
    anchor always resolves."""
    words = strip_voice_control_tags(narration or "").strip().split()
    return " ".join(words[:4]) if words else ""


def _late_nav_anchor(narration: str) -> str:
    """An anchor near the END of the narration — for a RETURN navigate back to
    the repo from an OFF-HOST page (a demo / homepage). Anchoring late keeps that
    page VISIBLE while the host describes it and returns only as the scene wraps
    (2026-06-03: a no-target reaction scene used to back-navigate at its FIRST
    words, closing the demo mid-description — the operator saw the site 'get
    closed while she keeps talking about it'). Tag-stripped so it resolves
    against the alignment text (see `_early_nav_anchor`)."""
    words = strip_voice_control_tags(narration or "").strip().split()
    if not words:
        return ""
    return " ".join(words[-3:])


def _same_host(a: str, b: str) -> bool:
    """True when two URLs share a host (so a github.com blob → github.com repo
    is NOT 'off-host', but thysrael.github.io → github.com IS). Used to time the
    return navigate: only an OFF-host return gets the late anchor."""
    from urllib.parse import urlparse
    try:
        return urlparse(a or "").netloc.lower() == urlparse(b or "").netloc.lower()
    except Exception:  # noqa: BLE001 — malformed URL → treat as different host
        return False


def _cue_links_to_page(target: str | None, page: str) -> bool:
    """True when a point/highlight target is an `<a>` LINK to `page` — i.e. a
    link to the page we're already ON (or just navigated/clicked to). Pointing
    at it is a no-op: the cursor lands on a link to where we already are, ~3s
    after the click that brought us here (live 2026-06-01: click BPB → point BPB
    at 3230ms). Handles both `css=a[href="<full>"]` and `css=a[href$="/suffix"]`."""
    t = (target or "")
    if "a[href" not in t:
        return False
    m = re.search(r'href\$?="([^"]+)"', t)
    if not m:
        return False
    href = _norm_page(m.group(1))
    page_n = _norm_page(page)
    if not href or not page_n:
        return False
    if "href$=" in t:  # suffix selector: page must END with the cited path
        return page_n.endswith(href if href.startswith("/") else "/" + href)
    return page_n == href


def _norm_page(url: str) -> str:
    """Normalize a page URL for "are we already on this page?" comparison: drop
    the #fragment (line anchor) and the ?plain=1 view flag, lowercase, strip a
    trailing slash. So `repo`, `repo/`, `blob/x?plain=1#L20` and `blob/x` compare
    as the same page (the cursor cues handle in-page scrolling)."""
    u = (url or "").split("#", 1)[0].strip()
    if u.endswith("?plain=1"):
        u = u[: -len("?plain=1")]
    return u.rstrip("/").lower()


def _scene_target_url(scene: Scene, bundle: EvidenceBundle) -> "tuple[str | None, str | None]":
    """The page THIS scene's cues reference, and (for a captured blob) its source.

    Content-driven navigation (2026-06-01): a scene that opens a file/destination
    declares it via an inspect_link/visit_link intent. Resolve that to a real
    URL — a captured source-file blob (matched by path, so the author needn't
    give the exact blob_url; ?plain=1 docs work too), else a safe explicit URL.
    Returns (target_url, source_text); target_url None means the scene's cues are
    README/page anchors → the repo's own page. `source_text` non-None puts the
    grounder in source-only mode for this scene's in-file cues."""
    # 1. An explicit inspect/visit_link declares the page.
    for it in scene.cue_intents:
        if it.kind not in ("visit_link", "inspect_link"):
            continue
        sf = _source_file_for_ref(it, bundle)
        if sf is not None:
            return sf.blob_url, (getattr(sf, "text", "") or "")
        url = (it.visit_link_url or "").strip()
        if url and _is_video_url(url):
            # Can't show a playing video — skip the open, stay on the readable
            # repo page (the scene's narration still mentions the demo). Backstop
            # to the NO VIDEO LINKS prompt rule.
            logger.info("episode.inspect_link_video_skipped url=%r", url[:80])
            continue
        if _is_safe_visit_url(url):
            return url, None
    # 2. No explicit open, but a cue NAMES a captured source file (its path or
    #    filename). Opening the file is what makes the quotes groundable — so we
    #    open it regardless of whether any individual snippet matches the excerpt.
    #    This is the marquee-feature fix (2026-06-01): the LLM routinely cites a
    #    path like `web/service/inbound.go` as an item, or elided code that isn't
    #    verbatim in the structural excerpt; gating the OPEN on a snippet match
    #    left the file dark. A named captured file is reason enough to open it.
    for it in scene.cue_intents:
        if it.kind in ("quote", "item", "link"):
            sf = _source_file_for_ref(it, bundle)
            if sf is not None:
                return getattr(sf, "blob_url", "") or None, (getattr(sf, "text", "") or "")
    # 3. Or a quote/item whose SNIPPET lives in a captured file's source → that
    #    file (e.g. better-auth's agents_quality cites three lines of AGENTS.md).
    for sf in getattr(bundle, "source_files", ()) or ():
        src = getattr(sf, "text", "") or ""
        if not src:
            continue
        for it in scene.cue_intents:
            if it.kind in ("quote", "item") and it.text and _line_of_snippet(src, it.text) is not None:
                return getattr(sf, "blob_url", "") or None, src
    return None, None


def _ground_intent(
    intent: CueIntent, *, narration: str, bundle: EvidenceBundle, source_text: str | None = None,
) -> SegmentCue | None:
    """Map ONE CueIntent to a SegmentCue, or None (degrade chain exhausted).

    On a SILENT drop (every fallback layer fails) we log one line at INFO
    level with `reason=` so the next post-run audit can grep
    `episode.cue_intent_dropped` and see exactly which intents fell off.
    Without this, an under_grounded scene reads as "0 cues" with no clue
    why — verified 2026-05-28 with the Lum1104/Understand-Anything claim
    scene (405 chars of narration, zero cues, no diagnostic trail)."""
    if intent.kind in ("visit_link", "inspect_link"):
        # visit/inspect_link don't produce a cursor cue — they DECLARE the page
        # the scene references (_scene_target_url), and _ground_scene emits the
        # single page-change navigate. Return None here.
        return None

    anchor_phrase = _pick_anchor(intent, narration)
    if anchor_phrase is None:
        logger.info(
            "episode.cue_intent_dropped reason=anchor_not_in_narration "
            "kind=%s text=%r anchor=%r",
            intent.kind, intent.text[:60], intent.anchor[:60],
        )
        return None

    if source_text is not None:
        # CODE SCENE (the scene opened a captured source file's blob page):
        # resolve ONLY against THAT file's source so the cursor lands on a real
        # code row. NEVER a README outline anchor / section heading (absent on a
        # blob page → action_failed). A `section` cue is meaningless here. Drop
        # (no README degrade) when the snippet isn't in the source.
        #
        # 2026-06-01: target the LINE element (css=#LC<line>) instead of
        # text=<snippet>. GitHub's blob viewer is virtualized + syntax-
        # highlighted, so get_by_text(snippet) is unreliable (off-screen lines
        # absent from the DOM; tokens split across spans → last run's code cue
        # action_failed). _ground_scene rewrites the blob OPEN to #L<line> so
        # GitHub scrolls/highlights/renders the line; the cursor then lands on
        # css=#LC<line>. Bare numbers are still rejected (no real snippet).
        if intent.kind == "section":
            logger.info(
                "episode.cue_intent_dropped reason=section_on_code_scene text=%r",
                intent.text[:60],
            )
            return None
        op = "highlight" if intent.kind == "quote" else "point"
        line = _line_of_snippet(source_text, intent.text)
        if line is not None:
            return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=f"css=#LC{line}"))
        logger.info(
            "episode.cue_intent_dropped reason=code_snippet_not_in_source kind=%s text=%r",
            intent.kind, intent.text[:60],
        )
        return None

    if intent.kind == "section":
        sec = _section_cue(intent, anchor_phrase, bundle, narration=narration)
        if sec is None:
            logger.info(
                "episode.cue_intent_dropped reason=section_not_in_outline "
                "kind=section text=%r",
                intent.text[:60],
            )
        return sec

    # FILE-TREE reference: the cited text names a captured top-level file/dir.
    # Ground to that row's link element (real box) instead of a fuzzy visible-
    # text span that swallows the adjacent commit-message column (2026-06-01).
    ft_selector = _file_tree_selector(intent.text, bundle)
    if ft_selector is not None:
        op = "highlight" if intent.kind == "quote" else "point"
        return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=ft_selector))

    op = "highlight" if intent.kind == "quote" else "point"

    # 1. Prefer a captured css= selector from the outline (unique by construction).
    entry = _outline_entry_for(intent.text, bundle)
    if entry is not None and entry.selector.startswith("css="):
        return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=entry.selector))

    # 2. Shortest-unique text= span from the README body.
    span = _shortest_unique_span(intent.text, bundle.readme_text)
    if span is not None:
        return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=f"text={span}"))
    # 2b. Comma-format retry against the README too. Symmetric with the 3b
    # path against visible_text — same reasoning, helps when a README quotes
    # benchmark numbers like "1678 stars" while the LLM cites "1,678".
    readme_comma_variant = _add_thousands_commas(intent.text)
    if readme_comma_variant and readme_comma_variant != intent.text:
        span_c = _shortest_unique_span(readme_comma_variant, bundle.readme_text)
        if span_c is not None:
            return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=f"text={span_c}"))
    # 2c. K-abbreviation retry against the README. Rare in README prose
    # but cheap to attempt — some READMEs cite their own star count as
    # "12k stars" while the LLM cites "12345".
    for k_variant in _k_abbreviation_variants(intent.text):
        span_k = _shortest_unique_span(k_variant, bundle.readme_text)
        if span_k is not None:
            return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=f"text={span_k}"))

    # 3. Activity/sidebar/chrome fallback (added 2026-05-28). The README outline
    # and README innerText together cover the article block — but the activity
    # numbers (releases, open issues, open PRs, last commit) live in GitHub's
    # right sidebar, NOT in the README. Without this fallback the LLM correctly
    # narrates "411 releases, 321 open PRs, exactly 1 open issue" and ALL three
    # cue_intents get silently dropped (verified live 2026-05-28 — activity
    # scene served with a stale 10-100x README quote as its only cue). The
    # full-page innerText DOES contain the sidebar numbers, so try a unique
    # span there before degrading to a heading-level pointer.
    visible_text = (bundle.snapshot.visible_text or "")
    if visible_text and intent.text:
        span2 = _shortest_unique_span(intent.text, visible_text)
        if span2 is not None:
            return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=f"text={span2}"))
        # 3b. Comma-format retry (added 2026-05-28). The activity payload
        # gives the LLM comma-less numbers (`open_issues_text="1678"`) but
        # GitHub's sidebar renders "1,678" with the thousands separator.
        # Substring search misses. Try the same lookup with a comma-grouped
        # variant of the LLM's number, and if THAT span is in visible_text
        # use it as the live target — the executor will substring-match it
        # against the actual page text. Same idea for `last_commit_text`:
        # the canonical form has a comma ("May 28, 2026") but the page may
        # render relative time; only the comma-stripped match helps when
        # the LLM cites a date the page renders without a comma.
        comma_variant = _add_thousands_commas(intent.text)
        if comma_variant and comma_variant != intent.text:
            span3 = _shortest_unique_span(comma_variant, visible_text)
            if span3 is not None:
                return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=f"text={span3}"))
        # 3c. K-abbreviation retry against visible_text. GitHub renders
        # large header/sidebar counts as "1.7k Issues", "12k stars",
        # "1.5M downloads" while activity.* gives us "1676", "12345",
        # "1500000". This catches the dominant sidebar drop case the
        # comma fix can't (GitHub abbreviates over ~1000 — "1,676" only
        # shows up in some elements, "1.7k" in others).
        for k_variant in _k_abbreviation_variants(intent.text):
            span_k = _shortest_unique_span(k_variant, visible_text)
            if span_k is not None:
                return SegmentCue(
                    anchor=anchor_phrase,
                    cue=BrowserCue(op=op, target=f"text={span_k}"),
                )

    # NOTE (2026-06-01): removed the off-blob "source-code fallback" that turned
    # a code snippet into a `text=<source span>` cue here. Code lives on a blob
    # page, not the README/visible page, so that selector resolved to nothing and
    # the cursor `action_failed` (the ×3 `text=def…` highlight errors). Code
    # citations are grounded ONLY on a real code scene — where the scene opened
    # the file's blob and `_ground_intent(..., source_text=...)` resolves them to
    # the `css=#LC<line>` line anchor (see the source_text branch above). A code
    # snippet cited WITHOUT opening its file now degrades/drops instead of
    # emitting a doomed text= cue.

    # 4. Degrade: point at the section heading the receipt belongs to.
    degraded = _degrade_to_section(intent, anchor_phrase, bundle)
    if degraded is None:
        # All four layers failed — the LLM cited text that isn't anywhere
        # on the page (paraphrased the README instead of quoting, named a
        # file that doesn't exist, made up a heading). Log loudly so the
        # next debug pass can spot the pattern.
        logger.info(
            "episode.cue_intent_dropped reason=no_visible_match "
            "kind=%s text=%r anchor=%r readme_chars=%s visible_chars=%s",
            intent.kind, intent.text[:60], anchor_phrase[:60],
            len(bundle.readme_text or ""), len(visible_text),
        )
    return degraded


_VERDICT_SCORE_RE = re.compile(r"\b\d{1,3}\s*(?:/|out\s+of)\s*100\b", re.IGNORECASE)


def _log_trimmed_cue_sentence(sentence: str, cue_anchors: "tuple[str, ...]") -> None:
    """Log when a sentence being trimmed carried a cue anchor, so the soak shows
    exactly what's being cut (the cue itself is dropped later by
    `_drop_stale_anchor_cues`; this is the proactive trim-side signal)."""
    low = sentence.lower()
    for a in cue_anchors:
        a = (a or "").strip().lower()
        if a and a in low:
            logger.info(
                "episode.trim_dropped_cue_sentence anchor=%r sentence=%r",
                a[:60], sentence.strip()[:80],
            )
            return


def _trim_narration_to_cap(narration: str, *, cues: "tuple[SegmentCue, ...]" = ()) -> str:
    """Drop sentences until under the speech cap (deterministic), PROTECTING the
    scene's payoff.

    Two strategies:
    1. VERDICT scenes — if a sentence matches the score pattern ("82 out of
       100", "48/100"), preserve it + everything after it and drop from the
       middle. The score is the entire point of a verdict scene (verified live
       2026-05-28: crawl4ai's tail-trim dropped "48 out of 100" → no rating).
    2. EVERY OTHER scene — the LAST sentence is the punchline (the payoff) and
       the one before it is usually its setup. Trim the EARLIEST / most-
       expendable sentences first, walking front-to-back, NEVER cutting the
       final sentence and keeping the penultimate as long as possible. This
       fixed the 2026-05-31 run where the tail-trim amputated closers like
       "content ouroboros" / "LinkedIn cover letter" and orphaned their cursor
       cues (9 cues dropped as anchor_trimmed).

    PAGE-CHANGING PROTECTION: a sentence carrying a page-changing cue anchor
    (a visit_link's click, a navigate) is ALSO protected — dropping it strands
    the browser (functional break), unlike losing a cosmetic point/highlight.

    Edge case: if the protected sentences still exceed the cap (a rare run-on),
    fall back to plain tail-trim so the scene never blows the 26s limit (and
    tail-trim keeps the early page-changing cue while sacrificing the closer).
    """
    all_anchors = tuple(c.anchor for c in cues)
    page_change_anchors = tuple(
        c.anchor for c in cues if getattr(c.cue, "op", None) in PAGE_CHANGING_OPS
    )

    parts = re.split(r"(?<=[.!?])\s+", narration.strip())
    if not parts:
        return narration
    if _within_caps(" ".join(parts)):
        return narration

    def _tail_trim() -> str:
        trimmed = list(parts)
        while len(trimmed) > 1 and not _within_caps(" ".join(trimmed)):
            trimmed.pop()
        return " ".join(trimmed).strip()

    # Strategy 1: verdict score line.
    score_idx = -1
    for i in range(len(parts) - 1, -1, -1):
        if _VERDICT_SCORE_RE.search(parts[i]):
            score_idx = i
            break
    if score_idx >= 0:
        first = parts[0]
        tail = list(parts[score_idx:])  # score line + any trailing tagline
        middle = list(parts[1:score_idx])  # sentences between setup and score

        def _is_cued(sentence: str) -> bool:
            low = sentence.lower()
            return any((a or "").strip().lower() in low for a in all_anchors if a)

        # Drop middle sentences UNcued-first (from the end), protecting cursor-cue
        # anchors the same way Strategy 2 does — a verdict scene with content cues
        # must not silently orphan them (regression 2026-06-01: a 59→24-word
        # verdict dropped 2 cue-anchored sentences under the 44-word cap). Only
        # when no UNcued middle sentence remains do we sacrifice a cued one.
        while middle and not _within_caps(" ".join([first, *middle, *tail])):
            drop_idx = next(
                (i for i in range(len(middle) - 1, -1, -1) if not _is_cued(middle[i])),
                len(middle) - 1,
            )
            _log_trimmed_cue_sentence(middle[drop_idx], all_anchors)
            middle.pop(drop_idx)
        assembled = [first, *middle, *tail]
        if not _within_caps(" ".join(assembled)) and first:
            _log_trimmed_cue_sentence(first, all_anchors)
            assembled = list(tail)
        if not _within_caps(" ".join(assembled)) and len(assembled) > 1:
            assembled = [parts[score_idx]]
        return " ".join(assembled).strip()

    # Strategy 2: protect the closer + any sentence carrying a cue anchor.
    n = len(parts)
    protected: set[int] = {n - 1}  # the final sentence (payoff) is never dropped
    for i, sentence in enumerate(parts):
        low = sentence.lower()
        if any((a or "").strip().lower() in low for a in page_change_anchors if a):
            protected.add(i)
        # 2026-06-01: protect EVERY sentence that carries a cursor-cue anchor, not
        # just the page-changing ones. Trimming a long scene should drop UNcued
        # filler first so it doesn't orphan the cursor cues (anchor_trimmed). Only
        # if filler-dropping isn't enough do we fall through to the run-on
        # tail-trim below. (The real fix is the author writing to the word cap;
        # this keeps an overshoot from silently killing the camera.)
        if any((a or "").strip().lower() in low for a in all_anchors if a):
            protected.add(i)

    # Drop the most-expendable sentences first: earliest → third-from-last,
    # THEN the penultimate (the punchline's setup) only as a last resort. Skip
    # protected indices entirely.
    drop_order = [i for i in range(0, max(0, n - 2)) if i not in protected]
    if n >= 2 and (n - 2) not in protected:
        drop_order.append(n - 2)  # penultimate dropped last
    dropped: set[int] = set()
    for idx in drop_order:
        kept_now = [parts[i] for i in range(n) if i not in dropped]
        if _within_caps(" ".join(kept_now)):
            break
        dropped.add(idx)
        _log_trimmed_cue_sentence(parts[idx], all_anchors)
    kept = [parts[i] for i in range(n) if i not in dropped]

    if _within_caps(" ".join(kept)):
        return " ".join(kept).strip()
    # The protected (cue-anchored + closer) sentences alone exceed the SOFT
    # 44-word cap. Do NOT tail-trim them away — dropping a cue-anchored sentence
    # ORPHANS its cursor cue and leaves the avatar talking over a dead cursor
    # (verified 2026-06-03: install_maze went 56w→2w, BOTH cues dropped, because
    # the cues lived in one long run-on sentence the soft cap couldn't fit). A
    # scene a few words over the soft target is FAR better than a dropped cue, so
    # keep the protected set as long as it's under the REAL hard speech cap (26s).
    # Only when even the protected set blows the HARD cap do we tail-trim.
    if estimate_speech_seconds(" ".join(kept)) <= MAX_SEGMENT_SPEECH_SEC:
        return " ".join(kept).strip()
    return _tail_trim()


def _drop_stale_anchor_cues(narration: str, cues: tuple[SegmentCue, ...]) -> tuple[SegmentCue, ...]:
    """Drop cues whose anchor was lost when the narration was trimmed to the
    speech cap. This was the last SILENT cue-loss path in the grounder — install
    scenes routinely went from ~5 LLM cue_intents to 1 SegmentCue with no log
    line explaining why, because the trim removed the late-narration sentences
    those cues were anchored to. Now we log each drop with reason=anchor_trimmed
    so postmortems can grep `episode.cue_intent_dropped` and see every loss.
    """
    low = narration.lower()
    kept: list[SegmentCue] = []
    for c in cues:
        if c.anchor.lower() in low:
            kept.append(c)
        else:
            logger.info(
                "episode.cue_intent_dropped reason=anchor_trimmed "
                "anchor=%r op=%s target=%r",
                c.anchor[:60], c.cue.op, (c.cue.target or "")[:60],
            )
    return tuple(kept)


def _ground_scene(
    scene: Scene, bundle: EvidenceBundle, *, current_page: str | None = None,
) -> SegmentPlan | None:
    """Ground ONE scene under the content-driven navigation model (2026-06-01).

    `current_page` is the URL the browser is on ENTERING this scene (defaults to
    the repo's own page — the episode opens there). The scene determines the page
    its cues reference; if that differs from `current_page` it emits ONE forward
    `navigate` at its start. There is no cutaway/return and no dwell-drop — a file
    that has content cues referencing it ALWAYS opens. `ground_episode` reads the
    emitted navigate's target to thread the page into the next scene."""
    narration = scene.narration.strip()
    if not narration:
        return None
    current_page = current_page if current_page is not None else (bundle.repo_url or "")

    # Narration safety net (reuse the director's banned-phrase guard).
    try:
        _reject_unsafe_narration(narration)
    except BrowserSceneError as e:
        logger.warning("episode.scene_unsafe", extra={"beat": scene.beat, "error": str(e)[:160]})
        return None

    cues: list[SegmentCue] = []
    # The page this scene's cues reference. A captured source blob (code/doc
    # scene) or a safe off-host URL → that page (and source-only grounding for
    # in-file cues); otherwise the repo's own README page. The blob target may
    # be refined to #L<primary> by the code-scene focus block below.
    target_url, opened_source_text = _scene_target_url(scene, bundle)
    scene_page = target_url or (bundle.repo_url or "")
    for intent in scene.cue_intents:
        # visit_link/inspect_link no longer produce a cue — they only DECLARE the
        # page (resolved above into scene_page/opened_source_text). The actual
        # open is the single forward navigate emitted at scene start (below).
        if intent.kind in ("visit_link", "inspect_link"):
            continue
        gc = _ground_intent(intent, narration=narration, bundle=bundle, source_text=opened_source_text)
        if gc is not None:
            cues.append(gc)

    # Dedup redundant cues (2026-06-01): when the host names the same link/receipt
    # twice, both intents ground to the SAME (op, target) — the cursor re-points
    # at a thing it's already on, which reads as twitchy (live: a point→…→point
    # again on /playcanvas/engine at 2.8s lag). Keep the FIRST (earliest spoken)
    # cue per (op, target), drop later duplicates. A point + a highlight on the
    # same target are different ops → both kept (the code-scene point+highlight
    # pair is intentional).
    _seen_op_target: set[tuple[str, str]] = set()
    _deduped: list[SegmentCue] = []
    for c in cues:
        key = (c.cue.op, (c.cue.target or ""))
        if key in _seen_op_target:
            logger.info(
                "episode.cue_intent_dropped reason=duplicate_cue scene_id=%s op=%s target=%r",
                scene.beat or "scene", c.cue.op, (c.cue.target or "")[:60],
            )
            continue
        _seen_op_target.add(key)
        _deduped.append(c)
    cues = _deduped

    # Drop a point/highlight whose target is a LINK to the page we're already on
    # (2026-06-01): the pick/previous beat clicked or navigated to this repo, so
    # pointing at a link to it now lands on nothing (we're there) — a no-op ~3s
    # after the click (live: click BPB → point BPB at 3230ms). A point at an
    # already-clicked link is dead motion.
    _self_link_kept: list[SegmentCue] = []
    for c in cues:
        if c.cue.op in ("point", "highlight") and _cue_links_to_page(c.cue.target, current_page):
            logger.info(
                "episode.cue_intent_dropped reason=point_at_current_page_link "
                "scene_id=%s target=%r page=%r",
                scene.beat or "scene", (c.cue.target or "")[:60], _norm_page(current_page),
            )
            continue
        _self_link_kept.append(c)
    cues = _self_link_kept

    # Code/doc scene line focus (2026-06-01, content-driven). Two cases:
    #  • The scene NAVIGATES to the file (we weren't on it): GitHub renders only
    #    the #L<primary> fragment we land on, so keep just the FIRST resolved
    #    line's cue(s) and open the blob AT that line. Other lines wouldn't be in
    #    the virtualized DOM yet.
    #  • The scene STAYS on the file (we're already there — e.g. better-auth's
    #    agents_quality after agents_md): keep ALL #LC cues; the executor
    #    scroll-into-views each one, so the three quotes can all land in sequence.
    if opened_source_text is not None:
        will_navigate = _norm_page(scene_page) != _norm_page(current_page)
        if will_navigate:
            primary_line: int | None = None
            focused: list[SegmentCue] = []
            for c in cues:
                m = re.fullmatch(r"css=#LC(\d+)", c.cue.target or "")
                if m is None:
                    focused.append(c)
                    continue
                line = int(m.group(1))
                if primary_line is None or line == primary_line:
                    primary_line = line if primary_line is None else primary_line
                    focused.append(c)
                else:
                    logger.info(
                        "episode.cue_intent_dropped reason=secondary_code_line "
                        "scene_id=%s line=%d primary=%d",
                        scene.beat or "scene", line, primary_line,
                    )
            if primary_line is not None and target_url:
                scene_page = f"{target_url.split('#')[0]}#L{primary_line}"
            cues = focused

    # Trim FIRST. The back cue (built below) MUST anchor against the
    # post-trim narration — otherwise the trim can chop off the tail
    # where we'd anchor it and `_drop_stale_anchor_cues` will silently
    # discard the back, stranding the browser on the visit_link
    # destination (verified live 2026-05-29: ruff's demo lost its back
    # cue this way and the show stalled on play.ruff.rs for 38s).
    # Enforce BOTH caps deterministically: the 26s speech cap AND the ≤50 spoken-
    # word cap (the model can't count words mid-generation — placement alone can't
    # hold it; verified: median in-target at 41w but the tail still hit 52/55/82w).
    # The trim protects cue-anchored sentences + the verdict score-closer and drops
    # un-cued filler first; any cue orphaned by the trim is logged by
    # `_drop_stale_anchor_cues` (reason=anchor_trimmed). One `scene_truncated`
    # line per fire shows the soak how often it's needed.
    if not _within_caps(narration):
        words_before = _spoken_word_count(narration)
        cues_before = len(cues)
        narration = _trim_narration_to_cap(narration, cues=tuple(cues))
        cues_after = sum(1 for c in cues if c.anchor.lower() in narration.lower())
        logger.info(
            "episode.scene_truncated title=%s words_before=%d words_after=%d "
            "cues_before=%d cues_kept=%d cue_dropped=%s",
            scene.beat or "scene", words_before, _spoken_word_count(narration),
            cues_before, cues_after, cues_after < cues_before,
        )

    # CONTENT-DRIVEN NAVIGATION (2026-06-01): if the page this scene's cues
    # reference differs from the page we're already on, navigate there ONCE at
    # the scene's start. No cutaway, no forward-return — the return to README
    # happens when a later README-referencing scene navigates back on its own.
    # A file with content cues referencing it ALWAYS opens (no dwell-drop). One
    # anti-thrash rule: skip the navigate if the scene is too short to stay (~2s),
    # so we never open a page and leave within ~2s.
    if _norm_page(scene_page) != _norm_page(current_page):
        if estimate_speech_seconds(narration) >= _MIN_NAV_DWELL_SEC:
            # RETURN vs FORWARD nav timing (2026-06-03). A FORWARD open (this
            # scene declares a destination → target_url set) anchors EARLY so the
            # page loads before the host describes it. But a pure REACTION scene
            # that declares NO destination (target_url is None → scene_page is the
            # repo fallback) sitting on an OFF-HOST page (a demo/homepage) with no
            # grounded repo cues of its own is the host still TALKING ABOUT the
            # demo — anchor the return to the repo LATE so the demo stays visible
            # through the description and returns only as the scene wraps. (A
            # README scene after a demo HAS grounded repo cues → `cues` is
            # non-empty → it keeps the EARLY return so its cues fire on the repo,
            # not on the demo. A same-host blob→repo return is also early.)
            is_offhost_reaction_return = (
                target_url is None
                and not cues
                and not _same_host(current_page, scene_page)
            )
            if is_offhost_reaction_return:
                nav_anchor = _late_nav_anchor(narration)
                nav_lead = 0
            else:
                nav_anchor = _early_nav_anchor(narration)
                nav_lead = _EPISODE_NAV_CUE_LEAD_MS
            cues.insert(0, SegmentCue(
                anchor=nav_anchor,
                cue=BrowserCue(op="navigate", target=scene_page, lead_ms=nav_lead),
            ))
            logger.info(
                "autonomous_loop.scene_navigates scene_id=%s from=%r to=%r source_mode=%s offhost_return=%s",
                scene.beat or "scene", _norm_page(current_page), scene_page,
                opened_source_text is not None, is_offhost_reaction_return,
            )
        else:
            logger.info(
                "episode.scene_nav_skipped_thrash scene_id=%s to=%r speech_sec=%.1f",
                scene.beat or "scene", scene_page, estimate_speech_seconds(narration),
            )

    safe_cues = _drop_stale_anchor_cues(narration, tuple(cues))

    # Travel-lead point/highlight cues (2026-06-01): fire them early by the
    # cursor's travel time so the move ARRIVES on the spoken word instead of
    # starting then. Only when the author left lead_ms unset (==0); navigate/
    # click/scroll keep their timing.
    safe_cues = tuple(
        replace(c, cue=replace(c.cue, lead_ms=_TRAVEL_LED_MS_BY_OP[c.cue.op]))
        if c.cue.op in _TRAVEL_LED_OPS and c.cue.lead_ms == 0
        else c
        for c in safe_cues
    )

    plan = SegmentPlan(
        title=scene.beat or "episode",
        narration=narration,
        cues=safe_cues,
        source="episode",
    )
    try:
        # drop_unresolved_cues: a single ungroundable cue (e.g. an anchor slice
        # spanning a [pause] tag) is dropped, not allowed to reject the whole
        # scene. accept_plan() (the real push compile) opts in the same way.
        compile_segment(plan, drop_unresolved_cues=True)
    except SegmentPlanError as e:
        logger.warning("episode.scene_rejected", extra={"beat": scene.beat, "error": str(e)[:160]})
        return None
    return plan


def _y_of_cue(cue: SegmentCue, bundle: EvidenceBundle) -> float | None:
    """Best-effort vertical position of a cue's target, from the outline."""
    target = (cue.cue.value or cue.cue.target or "").strip()
    if not target:
        return None
    # scroll_to_anchor carries the selector in `value`; others in `target`.
    for e in bundle.outline:
        if e.selector and (e.selector == target or e.selector == cue.cue.target):
            return e.y_offset
        if target.startswith("text=") and e.text and e.text.lower() in target[len("text="):].lower():
            return e.y_offset
    return None


_BACKWARD_JUMP_LOG_THRESHOLD_PX = 150   # log any upward move beyond this
# 2026-06-01: tightened 800 → 150 and made it EPISODE-wide (carried across
# scenes + cutaway-returns), not per-scene. The per-scene reset let cross-scene
# back-jumps through — the trace showed ai-engineering re-pointing the hero
# "485 lessons" 3× and taste-skill bouncing skills→disclaimer→skills while
# backward_jump=0. A genuine callback within ~150px is fine; anything further
# back than the last cue is the camera bouncing up — drop it.
_BACKWARD_JUMP_DROP_THRESHOLD_PX = 150  # drop cues that jump THIS far back


def _log_backward_jumps(plan: SegmentPlan, bundle: EvidenceBundle) -> None:
    last_y: float | None = None
    for c in plan.cues:
        y = _y_of_cue(c, bundle)
        if y is None:
            continue
        if last_y is not None and y < last_y - _BACKWARD_JUMP_LOG_THRESHOLD_PX:
            logger.info(
                "episode.backward_jump",
                extra={"title": plan.title, "from_y": last_y, "to_y": y, "anchor": c.anchor},
            )
        last_y = y


def _filter_backward_jumps(
    plan: SegmentPlan, bundle: EvidenceBundle, *, last_y: float | None = None
) -> "tuple[SegmentPlan, float | None]":
    """Backward jumps are ALLOWED — bouncing is fine (2026-06-02).

    This used to DROP any cue that jumped >150px upward so the camera glided
    strictly top-to-bottom across the whole episode. But that silently killed
    legitimate cues whose content was genuinely on the page, whenever the
    author's beat order wasn't the page's top-to-bottom order — e.g. hyperframes
    scrolled to the bottom "Packages" table in an early beat, so the later "How
    It Works" beat (near the top) had BOTH its cues dropped and narrated with no
    cursor at all. A bounce is strictly better than a blind beat.

    So this is now a PASS-THROUGH: every cue is kept. The author still PREFERS a
    clean downward glide (see the author prompt's top-to-bottom rule), and
    `_log_backward_jumps` still records a bounce for observability — but the
    grounder no longer drops cursor cues for going up. Returns the plan unchanged
    plus the last seen y (kept for caller threading; no longer gates anything)."""
    for c in plan.cues:
        y = _y_of_cue(c, bundle)
        if y is not None:
            last_y = y
    return plan, last_y


# ── Sequential README walk (2026-06-03) — the BACKSTOP to the author prompt ──
# The prompt is primary: it tells the host to walk the README section by
# section, generally top-to-bottom, only revisiting already-read sections. This
# is the grounder's LOOSE safety net for when the LLM slips badly: it drops only
# an EGREGIOUS forward jump — a cue to a section far below the frontier the walk
# has reached (more than ~half the README ahead). Forward movement that skips a
# few boring sections is the normal downward walk and is KEPT (it advances the
# frontier); backward jumps to an already-passed section are kept too. Keyed off
# `section_id` ranks (NOT y), so it's exact and ignores cues that don't resolve
# to a known section (text= spans, #LC code anchors, navigates) — those bypass
# the gate. The look-ahead is computed per-README (max(3, len(ranks)//2)) inside
# the filter — a strict +1 step deadlocked the walk (see the filter docstring).


def _section_ranks(bundle: EvidenceBundle) -> dict[str, int]:
    """Map each README section_id to its document-order rank (0 = first section).
    Rank = order of first appearance of each section_id down the outline."""
    ranks: dict[str, int] = {}
    for e in sorted(bundle.outline, key=lambda x: x.order):
        sid = e.section_id
        if sid and sid not in ranks:
            ranks[sid] = len(ranks)
    return ranks


def _cue_section_rank(cue: SegmentCue, bundle: EvidenceBundle, ranks: dict[str, int]) -> int | None:
    """The section rank of the outline entry a cue resolves to, or None when the
    cue doesn't resolve to a known section (text= span, #LC code, navigate)."""
    target = (cue.cue.value or cue.cue.target or "").strip()
    if not target:
        return None
    for e in bundle.outline:
        matched = (e.selector and (e.selector == target or e.selector == cue.cue.target)) or (
            target.startswith("text=") and e.text and e.text.lower() in target[len("text="):].lower()
        )
        if matched:
            return ranks.get(e.section_id) if e.section_id else None
    return None


def _filter_forward_section_jumps(
    plan: SegmentPlan, bundle: EvidenceBundle, ranks: dict[str, int], *, max_rank: int
) -> "tuple[SegmentPlan, int]":
    """Drop ONLY an EGREGIOUS forward jump — a cue to a section far below the
    frontier the walk has reached. Forward movement that SKIPS a few boring
    sections is the normal downward walk (the camera scrolls past them), so it's
    kept and advances the frontier; backward revisits are kept. Cues with no
    resolvable section are kept (ungated). No-op when the outline has no
    section_ids (e.g. unit fixtures).

    2026-06-03 rewrite — the previous `rank > max_reached + 1` rule DEADLOCKED:
    `max_reached` started at -1, so unless the very first cue was rank 0 it never
    advanced, and EVERY rank≥1 cue dropped for the whole episode (a live run
    dropped 7 cues, all `max_reached=-1` — the #1 cause of under-cueing). Fixed:
    the camera starts at the TOP (frontier 0), the look-ahead is GENEROUS (the
    author legitimately skips boring sections), and forward cues advance the
    frontier — so only a real "jumped to the end early" is dropped."""
    if not ranks:
        return plan, max_rank
    # VERY generous (2026-06-03 v2): allow a forward jump up to ~3/4 of the README
    # ahead of the frontier. The walk often has FEW README stops (a repo with 2
    # README scenes then a code finale), so the frontier can sit near the top
    # while the author legitimately scrolls DOWN to a section at 70% of the page —
    # a monotonic read-down, not an erratic jump. The half-README cap dropped
    # exactly that (live 2026-06-03: ECC's `naming_chaos` scroll to rank 18 of 25
    # was dropped at frontier 1, so the host said "there's a whole section…" and
    # the camera never moved). Only a true top→very-bottom TELEPORT is dropped now;
    # backward revisits are a pass-through (see _filter_backward_jumps).
    lookahead = max(6, int(len(ranks) * 0.75))
    kept: list[SegmentCue] = []
    for c in plan.cues:
        r = _cue_section_rank(c, bundle, ranks)
        if r is None:
            kept.append(c)
            continue
        frontier = max_rank if max_rank >= 0 else 0   # camera starts at the top
        if r <= frontier + lookahead:
            kept.append(c)
            if r > max_rank:
                max_rank = r          # forward (incl. skipped sections) advances the frontier
        else:
            logger.info(
                "episode.cue_intent_dropped reason=forward_section_jump "
                "rank=%d frontier=%d lookahead=%d target=%r",
                r, frontier, lookahead, (c.cue.target or c.cue.value or "")[:60],
            )
    if len(kept) != len(plan.cues):
        plan = replace(plan, cues=tuple(kept))
    return plan, max_rank


def _log_density(scene: Scene, plan: SegmentPlan) -> None:
    passive = sum(1 for c in plan.cues if c.cue.op in ("point", "highlight"))
    named = len(scene.cue_intents)
    if named >= 2 and passive < named - 1:
        logger.warning(
            "episode.under_grounded",
            extra={"title": plan.title, "named_receipts": named, "passive_cues": passive},
        )


def ground_episode(plan: EpisodePlan, bundle: EvidenceBundle) -> list[SegmentPlan]:
    """EpisodePlan -> ordinary SegmentPlans the reactive runtime consumes.

    The verdict (plan.verdict) travels separately with the EpisodePlan; the
    grounder only produces the scenes. Scenes that can't be grounded/compiled
    are skipped (the caller falls back to reactive if the result is empty)."""
    segments: list[SegmentPlan] = []
    episode_last_y: float | None = None
    # Sequential README walk (2026-06-03): the highest section rank the camera
    # has reached, threaded across scenes. A cue to a section beyond max+1 (an
    # UNREAD section further down) is dropped; backward revisits are kept. This
    # is the grounder backstop to the author prompt's walk rule.
    section_ranks = _section_ranks(bundle)
    episode_max_rank = -1
    # Greppable: is the sequential-walk gate ARMED for this episode, and over how
    # many README sections? (Inert when the outline has no section_ids — then this
    # logs sections=0 and the gate drops nothing, so a run can tell "gate off" from
    # "gate on, nothing skipped".)
    logger.info("episode.section_walk_armed sections=%s", len(section_ranks))
    # Content-driven navigation (2026-06-01): thread the page the browser is on
    # ACROSS scenes. The episode opens on the repo's own page; each scene may
    # navigate forward to the page its cues reference, and the next scene starts
    # from wherever this one left the browser. A scene's emitted page-change
    # navigate (at most one, at its start) tells us the page it ends on.
    current_page = bundle.repo_url or ""
    for scene in plan.scenes:
        seg = _ground_scene(scene, bundle, current_page=current_page)
        if seg is None:
            continue
        _nav = next((c for c in seg.cues if c.cue.op == "navigate" and c.cue.target), None)
        if _nav is not None:
            current_page = _nav.cue.target or current_page
        # Enforce top-to-bottom across the WHOLE episode (operator feedback
        # 2026-05-28, hardened 2026-06-01): carry last_y across scenes so a
        # cross-scene back-jump (re-pointing the hero in a later scene) is
        # dropped, not just intra-scene ones.
        seg, episode_last_y = _filter_backward_jumps(seg, bundle, last_y=episode_last_y)
        # Backstop the prompt's sequential walk: drop cues that jump to an unread
        # section further down (keeps backward revisits). Inert when the outline
        # carries no section_ids.
        seg, episode_max_rank = _filter_forward_section_jumps(
            seg, bundle, section_ranks, max_rank=episode_max_rank
        )
        _log_density(scene, seg)
        _log_backward_jumps(seg, bundle)
        # Per-scene cue targets — so a live run shows EXACTLY what each
        # episode scene will point/highlight/scroll at, to cross-reference
        # against the executor's fire-time logs when a cursor lands wrong.
        logger.info(
            "episode.scene_grounded title=%s cue_count=%s cue_targets=%s",
            seg.title,
            len(seg.cues),
            [f"{c.cue.op}:{(c.cue.target or c.cue.value or '')}" for c in seg.cues],
        )
        segments.append(seg)
    # How far down the README the walk actually reached (section rank, 0-based)
    # vs the total — so a run shows whether the host walked the WHOLE README
    # (reached ~last section) or stopped early / never advanced.
    logger.info(
        "episode.grounded url=%s scenes_in=%s scenes_out=%s verdict_score=%s "
        "walk_reached=%s of %s sections",
        bundle.repo_url, len(plan.scenes), len(segments), plan.verdict.score,
        episode_max_rank + 1, len(section_ranks),
    )
    return segments
