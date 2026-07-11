"""Cross-episode speech-freshness controls for the host.

Two jobs, shared by the episode author AND the chat reactor (2026-06-01,
operator-confirmed de-banalize direction):

1. **Banned house-style stock lines** — `BANNED_HOST_PHRASES`. Signature
   reactions the host overused across episodes until they read as a tic
   rather than a take (harvested from live runs). Fed into both prompts as
   "do NOT reuse" and enforced as a hard drop on chat reactions. This is the
   ONE canonical ENFORCED list of literal banned phrases (2026-06-03). The
   prompt-side guidance in SHOW_VOICE additionally carries WILDCARD frames
   ("pick a ___ lane", "X with a logo") that a substring matcher can't
   express — keep the literal tics here in sync with SHOW_VOICE's list.

2. **Metadata-beat kill** — `is_metadata_beat`. GitHub chrome (stars /
   releases / issues / PRs / commit dates / "activity check") is NEVER a
   beat or a stat-recitation; the scene parser drops any scene whose beat
   is metadata. A metadata fact may appear only as a one-line jab proving a
   substance point, never as its own scene.

3. **Verdict-wrapper ban** — `verdict_wrapper_banned`. The number is still
   spoken, but the verbatim "I'm giving this a N out of 100" wrapper and the
   formulaic "[serious] Look —" opener are banned so the verdict varies.

Phrase matching is lowercased substring — deliberately broad. A false
positive only costs one dropped atmospheric reaction or one nudged prompt;
a false negative ships a stale tic.
"""

from __future__ import annotations

import re

# Seed offenders — the actual recurring lines from the 2026-06-01 run, plus
# the operator's named stock phrases. Lowercased; matched as substrings.
BANNED_HOST_PHRASES: tuple[str, ...] = (
    "that's the pitch",
    "thats the pitch",
    "that's dope",
    "thats dope",
    "hell of a move",
    "receipts cash",
    "receipts hold",
    "if the receipts",
    "heavy lifting",
    "just vibes",
    "structurally",
    "the lights are on",
    "software or theater",
    "software or theatre",
    "bones are real",
    "too much talking",
    "skin's doing",
    "skins doing",
    "clean up the storefront",
    "earns it",
    "[serious] look",
    # 2026-06-03 consolidation: the LITERAL stock tics that previously lived
    # ONLY in SHOW_VOICE's prompt-side banned list and were therefore never
    # actually ENFORCED. Folded in here (the single enforced source) so a tic
    # banned in the prompt is also dropped at runtime. SHOW_VOICE keeps the
    # WILDCARD frames ("pick a ___ lane", "X with a logo", "the AI-powered X of
    # Y") that a substring matcher can't express — those stay prompt-only.
    "math ain't mathing",
    "math isn't mathing",
    "pick a lane",
    "chef's kiss",
    "chefs kiss",
    "no notes",
    "vibe check",
    "let it cook",
    "let him cook",
    "this ain't it",
    "revolutionizing",
    # 2026-06-03: stale REACTION-filler interjections that recurred across the
    # 06-03 run (8 repeated 4-grams) and read as a tic, not a take. The deeper
    # fix is the author prompt (a reaction is a setup, never the payload — it
    # must be followed by a real cut); these are the freshness backstop.
    "did not expect that",
    "okay that's a real",
    "okay thats a real",
    "that's a real one",
    "thats a real one",
)

# Single words the host overuses as intensifiers. NOT hard-banned (they're
# ordinary words — a hard ban would mangle real sentences); listed in the
# prompt as "don't lean on these" only.
OVERUSED_INTENSIFIERS: tuple[str, ...] = ("real", "genuinely", "actually")

# Beat labels that are GitHub metadata/chrome rather than product substance.
# A scene whose beat matches any of these is dropped by the parser.
_METADATA_BEAT_MARKERS: tuple[str, ...] = (
    "activity",
    "metadata",
    "stars",
    "star-count",
    "starcount",
    "sponsor",
    "contributor",
    "commit",
    "release",
    "issue",
    "open-prs",
    "prs",
    "last-commit",
    "lights-are-on",
)

_VERDICT_WRAPPER_RE = re.compile(r"giving (?:this|it) (?:a |an )?\d+\s*out of 100", re.IGNORECASE)

# Curse vocabulary for the density monitor (2026-06-03). Word-boundary matched
# so "ass" doesn't fire inside "class"/"pass" and "hell" doesn't fire inside
# "shell"/"hello". This is a MONITOR (log/flag), not an enforcement gate — the
# show needs cursing (see SHOW_VOICE) but a hard drop on profanity would be
# brittle, so we only surface a too-clean episode for the operator/next prompt.
_CURSE_RE = re.compile(
    r"\b(?:fuck(?:ing|er|ed|s)?|motherfucker|shit(?:ty|s|e)?|bullshit|ass|asshole|"
    r"dumbass|jackass|dipshit|damn(?:ed)?|goddamn|hell|crap(?:py)?|piss(?:ed)?|"
    r"bastard|trash|garbage)\b",
    re.IGNORECASE,
)


def curse_count(text: str) -> int:
    """Count curse-vocabulary words in `text` (word-boundary matched). Used as a
    per-episode density MONITOR — SHOW_VOICE asks for ~4-8 curses/episode and a
    neutered (near-zero) episode is a known failure mode worth logging."""
    return len(_CURSE_RE.findall(text or ""))


def find_banned_phrases(text: str, extra: tuple[str, ...] = ()) -> list[str]:
    """Banned/recent phrases present in `text` (lowercased substring match).
    `extra` lets a caller add the host's recent dynamic phrases on top of the
    static seed list (e.g. recent verdict lines / its own last reaction)."""
    low = (text or "").lower()
    out: list[str] = []
    for p in (*BANNED_HOST_PHRASES, *extra):
        pl = p.lower().strip()
        if pl and pl in low and pl not in out:
            out.append(pl)
    return out


def contains_banned_phrase(text: str, extra: tuple[str, ...] = ()) -> bool:
    return bool(find_banned_phrases(text, extra))


def is_metadata_beat(beat: str | None) -> bool:
    """True if `beat` names a GitHub metadata/chrome scene (which is never a
    beat). Normalizes underscores→hyphens so `open_issues`/`open-issues` both
    match. `claim`/`verdict` never match (they carry no metadata marker)."""
    b = (beat or "").strip().lower().replace("_", "-")
    if not b:
        return False
    return any(marker in b for marker in _METADATA_BEAT_MARKERS)


def verdict_wrapper_banned(line: str) -> bool:
    """True if the verdict `line` uses the banned verbatim wrapper
    ("I'm giving this a N out of 100") or the formulaic "[serious] Look —"
    opener. The score must still be SPOKEN — just not in these stale frames."""
    low = (line or "").strip().lower()
    if not low:
        return False
    if low.startswith("[serious] look"):
        return True
    return bool(_VERDICT_WRAPPER_RE.search(low))


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def score_in_last_sentence(narration: str, score: int) -> bool:
    """True if the verdict score (its digits) appears in the LAST sentence of
    the narration — i.e. the score is the CLOSING beat, not buried mid-verdict
    or trailed by commentary. The avatar must end the verdict on the number
    ("…N out of 100.") so viewers hear a rating at the end (2026-06-01)."""
    text = (narration or "").strip()
    if not text:
        return False
    parts = [p for p in _SENTENCE_SPLIT_RE.split(text) if p.strip()]
    if not parts:
        return False
    return str(int(score)) in parts[-1]


def render_avoid_block(phrases: tuple[str, ...]) -> str:
    """Markdown block listing phrases the host recently used / must not reuse.
    Empty string when there's nothing to avoid (keeps the prompt clean)."""
    seen: list[str] = []
    for p in phrases:
        p = (p or "").strip()
        if p and p not in seen:
            seen.append(p)
    if not seen:
        return ""
    bullets = "\n".join(f"- {p}" for p in seen)
    return (
        "PHRASES YOU RECENTLY USED OR THAT ARE BANNED HOUSE-STYLE — do NOT "
        "reuse any of these; reach for fresh language every episode:\n"
        f"{bullets}"
    )
