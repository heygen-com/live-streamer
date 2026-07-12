"""Placeholder corpus loader.

Reads a text file of paragraphs separated by `---` lines. Splits paragraphs
into sentences using the same regex the emitter uses, so our flush boundaries
match the server's expected sentence cadence. Returns an infinite iterator
that shuffles paragraphs once at startup and loops forever.
"""

from __future__ import annotations

import logging
import random
import re
from pathlib import Path
from typing import Iterator


logger = logging.getLogger(__name__)


# Mirror of emitter's _SENTENCE_END_PATTERN at avatar_realtime_emitter.py:56.
# Keeping the regex identical here ensures that when we POST one sentence as
# one delta, the server's batcher sees a clean boundary and runs TTS on
# whole sentences (the natural cadence for the avatar).
_SENTENCE_END_RE = re.compile(r"[.!?。！？；;]+\s*|\n+")


def _split_into_sentences(paragraph: str) -> list[str]:
    """Split paragraph into sentences, preserving end punctuation.

    Uses re.finditer to consume one boundary at a time, including the
    matched punctuation+trailing-whitespace in the sentence that just ended.
    Empty / whitespace-only segments are filtered out.
    """
    out: list[str] = []
    pos = 0
    for m in _SENTENCE_END_RE.finditer(paragraph):
        chunk = paragraph[pos:m.end()].strip()
        if chunk:
            out.append(chunk)
        pos = m.end()
    tail = paragraph[pos:].strip()
    if tail:
        # Trailing fragment with no terminating punctuation — still emit it
        # so a paragraph that ends mid-sentence isn't silently dropped.
        out.append(tail)
    return out


def load_corpus(path: Path) -> list[list[str]]:
    """Load and parse the corpus file. Returns a list of paragraphs, each
    a list of sentences. Raises if the file is empty or yields no sentences."""
    text = path.read_text(encoding="utf-8")

    paragraphs: list[list[str]] = []
    for block in text.split("\n---\n"):
        # Strip a leading-of-file `---` artifact, and skip comment-only blocks.
        block = block.strip()
        if not block:
            continue
        # Drop lines that are entirely comments (lines starting with '#'),
        # so the file header doesn't get spoken by the avatar.
        lines = [ln for ln in block.splitlines() if not ln.lstrip().startswith("#")]
        cleaned = "\n".join(lines).strip()
        if not cleaned:
            continue
        sentences = _split_into_sentences(cleaned)
        if sentences:
            paragraphs.append(sentences)

    if not paragraphs:
        raise ValueError(f"Placeholder corpus at {path} contains no sentences.")

    total_sentences = sum(len(p) for p in paragraphs)
    logger.info(
        "corpus.loaded",
        extra={"path": str(path), "paragraphs": len(paragraphs), "sentences": total_sentences},
    )
    return paragraphs


def sentence_iterator(paragraphs: list[list[str]], seed: int | None = None) -> Iterator[str]:
    """Yield sentences forever. Paragraphs shuffled once at startup so we
    don't always start with the same line after a restart, but ordering is
    deterministic per session given a seed."""
    if not paragraphs:
        raise ValueError("Cannot iterate an empty corpus.")
    rng = random.Random(seed)
    shuffled = list(paragraphs)
    rng.shuffle(shuffled)
    while True:
        for paragraph in shuffled:
            for sentence in paragraph:
                yield sentence
        # Re-shuffle for the next pass so a long-running session doesn't
        # cycle in the exact same order forever.
        rng.shuffle(shuffled)
