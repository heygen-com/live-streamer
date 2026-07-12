"""Standalone dry-run for the autonomous slop source.

Runs the validated query bank against the LIVE GitHub repo-search API and
prints what the source WOULD surface — no HeyGen, no show, just the source
logic. This is the primary test tool: it verifies the queries, the stars-floor
+ safety-blocklist filters, and the token in ~10 seconds.

    python -m tools.slop_finder --dry-run [--limit 20]

For each candidate it prints: slug, stars, description, which query matched,
and whether it PASSED the filters (rejected rows are shown too, with the
reason — e.g. `stars<10`, `safety:rat`).

Toggle the source AHEAD of trending for a live run (so the show roasts a
slop-finder repo immediately, instead of waiting for trending to drain):

    SHOWRUNNER_SLOP_SOURCE_FIRST=true scripts/03-run-autonomous-show.sh
    # or:  --slop-source-first  on tools/run_autonomous_loop

Default is OFF — normal operation keeps slop as the fallback BELOW trending.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

# Make `showrunner` importable when run as `python -m tools.slop_finder` from
# the package root, and load the GITHUB_TOKEN from the neighbor .env files the
# rest of the project uses (script_producer/.env holds it).
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_REPO_ROOT / "showrunner"))


def _load_env_from_neighbors() -> None:
    candidates = (
        _REPO_ROOT / ".env",
        _REPO_ROOT / "showrunner" / ".env",
        _REPO_ROOT / "script_producer" / ".env",
        _REPO_ROOT / "stream_orchestrator" / ".env",
    )
    for env_path in candidates:
        if not env_path.is_file():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_env_from_neighbors()

from showrunner.slop_source import SlopSource  # noqa: E402


def _truncate(text: str, width: int) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= width else text[: width - 1] + "…"


async def _run_dry_run(limit: int, stars_floor: int) -> int:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print(
            "ERROR: GITHUB_TOKEN not set (checked env + neighbor .env files).\n"
            "The slop source needs it to call the GitHub search API.",
            file=sys.stderr,
        )
        return 2

    source = SlopSource(token=token, stars_floor=stars_floor, per_page=min(50, max(10, limit)))
    candidates = await source.survey(limit=limit)

    kept = [c for c in candidates if c.kept]
    rejected = [c for c in candidates if not c.kept]

    print(f"\nSLOP SOURCE DRY-RUN  (stars_floor={stars_floor}, limit={limit})")
    print("=" * 100)
    print(f"surveyed {len(candidates)} candidates → {len(kept)} kept, {len(rejected)} rejected\n")

    def _row(c) -> None:
        mark = "KEEP" if c.kept else "DROP"
        reason = "" if c.kept else f"  [{c.reason}]"
        q = _truncate(c.query, 46)
        print(f"  {mark} {c.slug:<42} ★{c.stars:<5}{reason}")
        print(f"       q: {q}")
        print(f"       » {_truncate(c.description, 84)}")

    print("── KEPT (would feed the picker) " + "─" * 67)
    for c in kept[:limit]:
        _row(c)
    if not kept:
        print("  (none — try widening the queries or lowering --stars-floor)")

    print("\n── REJECTED (filtered out) " + "─" * 72)
    for c in rejected:
        _row(c)
    if not rejected:
        print("  (none)")

    # Surface any safety-blocklist hits prominently — the headline check.
    blocked = [c for c in rejected if (c.reason or "").startswith("safety:")]
    print("\n" + "=" * 100)
    print(f"safety-blocklist drops: {len(blocked)}")
    for c in blocked:
        print(f"  ⛔ {c.slug}  [{c.reason}]  — {_truncate(c.description, 70)}")
    print()
    return 0


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="Dry-run the autonomous slop source.")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Run the query bank against the live API and print candidates (default action).",
    )
    parser.add_argument(
        "--limit", type=int, default=20,
        help="Approx. number of KEPT candidates to collect/show (default 20).",
    )
    parser.add_argument(
        "--stars-floor", type=int, default=10,
        help="Minimum stars to keep a candidate (default 10).",
    )
    args = parser.parse_args(argv)
    # --dry-run is the only mode; it's the default so bare invocation works too.
    return asyncio.run(_run_dry_run(max(1, args.limit), max(0, args.stars_floor)))


if __name__ == "__main__":
    raise SystemExit(main())
