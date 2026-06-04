"""Per-run VERDICT analyzer — stop hand-auditing every live run.

Reads a finished run's logs and prints a sectioned report: per-episode
repo / README-size / scene sequence / verdict+score, cue ops + per-op
cursor lag, drops-by-reason WITH the dropped text, read_scan health,
runway/buffer stats + stalls + push band, top-to-bottom violations,
truncation, and narration heuristics (repetition / banned phrases /
spelled-out code). Ends on a PASS/WARN/FAIL run health with the worst
offenders named.

    uv run python -m tools.analyze_run [run_dir] [--json]

`run_dir` defaults to the NEWEST `logs/live-run*` directory that actually
has `trace/summary.json` (the bare `logs/live-run/` is often a fresh boot
with only avatar.log). Pure stdlib — no showrunner imports — so it runs on
any machine against any archived run.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# Cited from episode_capture.py:48 (EPISODE_README_CHAR_BUDGET). Inlined so this
# tool stays zero-dependency; a README at/above this was truncated before the LLM.
_README_CHAR_BUDGET = 80_000

# Generic AI-slop / filler the host shouldn't lean on (heuristic, substring).
_BANNED_PHRASES = (
    "at the end of the day", "in conclusion", "game-changer", "game changer",
    "leverage", "seamless", "cutting-edge", "let's dive", "dive in", "delve",
    "it's worth noting", "in the realm of", "tapestry", "robust", "comprehensive",
    "needless to say", "without further ado",
)

_TS = re.compile(r"^\d{2}:\d{2}:\d{2}\.\d{3} ")  # real log lines carry this prefix


# ── resolution ───────────────────────────────────────────────────────────────
def resolve_run_dir(arg: str | None) -> Path | None:
    if arg:
        p = Path(arg).expanduser()
        return p if p.exists() else None
    logs = _REPO_ROOT / "logs"
    cands = [d for d in logs.glob("live-run*") if (d / "trace" / "summary.json").is_file()]
    if not cands:
        return None
    return max(cands, key=lambda d: d.stat().st_mtime)


# ── loaders (every read guarded) ─────────────────────────────────────────────
def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_jsonl(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        pass
    return out


def load_log(path: Path) -> list[str]:
    try:
        return [ln for ln in path.read_text(encoding="utf-8").splitlines() if _TS.match(ln)]
    except Exception:
        return []


def kv(line: str, key: str) -> str | None:
    m = re.search(rf"\b{re.escape(key)}=(?:'([^']*)'|\"([^\"]*)\"|(\S+))", line)
    if not m:
        return None
    return next((g for g in m.groups() if g is not None), None)


def _strip_fence(raw: str) -> str:
    raw = raw.strip()
    raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    return raw.strip()


def load_episodes(llm_rows: list[dict]) -> list[dict]:
    """Parse episode_author chunks/verdict out of llm_responses.jsonl (file order)."""
    eps: list[dict] = []
    for r in llm_rows:
        if r.get("kind") != "episode_author":
            continue
        try:
            d = json.loads(_strip_fence(r.get("raw", "")))
        except Exception:
            eps.append({"_malformed": True, "chunks": [], "verdict": {}})
            continue
        eps.append(d)
    return eps


# ── small fmt helpers ────────────────────────────────────────────────────────
def stat(vals: list[float]) -> str:
    if not vals:
        return "n=0"
    return (f"n={len(vals)} min={min(vals):.0f} mean={statistics.mean(vals):.0f} "
            f"median={statistics.median(vals):.0f} max={max(vals):.0f}")


def hdr(title: str) -> None:
    print("\n" + "=" * 92)
    print(title)
    print("=" * 92)


def short(s: str, n: int = 90) -> str:
    s = (s or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


# ── report ───────────────────────────────────────────────────────────────────
def analyze(run: Path) -> dict:
    summary = load_json(run / "trace" / "summary.json")
    showlog = load_log(run / "showrunner.log")
    llm = load_jsonl(run / "llm_responses.jsonl")
    episodes = load_episodes(llm)

    warnings: list[str] = []  # collected for the final verdict

    # ── header ──
    dur = summary.get("duration_sec", 0)
    cues = summary.get("cues", {})
    sh = summary.get("showrunner", {})
    print(f"RUN: {run.name}")
    print(f"duration={dur:.0f}s  pushes={summary.get('pushes', {}).get('count', 0)}  "
          f"cues_fired={cues.get('count', 0)}  browser_errors={sh.get('browser_error_count', 0)}")
    ops = cues.get("ops", {})
    if ops:
        print("cue ops: " + ", ".join(f"{k}={v}" for k, v in sorted(ops.items())))
    if sh.get("browser_error_count", 0):
        warnings.append(f"{sh['browser_error_count']} browser error(s)")

    # ── runway / buffer ──
    hdr("RUNWAY / BUFFER")
    rw = summary.get("runway", {})
    rs = rw.get("runway_sec", {})
    print(f"runway_sec: min={rs.get('min')}  mean={rs.get('mean')}  median={rs.get('median')}  max={rs.get('max')}")
    src = rw.get("source_counts", {})
    tot = sum(src.values()) or 1
    print(f"clock source: player_clock={src.get('player_clock', 0)} "
          f"({100*src.get('player_clock',0)//tot}%)  producer_estimate={src.get('producer_estimate', 0)}")
    an = rw.get("player_clock_anomalies", {})
    print(f"resets={an.get('reset_count', 0)}  stalls={an.get('stall_run_count', 0)}  "
          f"stall_dur={an.get('stall_duration_sec', {})}")
    if an.get("reset_count", 0):
        warnings.append(f"{an['reset_count']} player-clock RESET(s) — anchor poisoned")
    if isinstance(rs.get("min"), (int, float)) and rs["min"] < 10:
        warnings.append(f"runway dipped to {rs['min']:.0f}s (near starvation)")
    pushes = summary.get("pushes", {}).get("segments", [])
    if pushes:
        before = [p.get("runway_before_sec", 0) for p in pushes]
        after = [p.get("runway_after_sec", 0) for p in pushes]
        print(f"push band: before {min(before):.0f}-{max(before):.0f} (gate~{statistics.median(before):.0f})  "
              f"after {min(after):.0f}-{max(after):.0f}  | {len(pushes)} pushes")
    lat = sh.get("llm_latency_sec", {})
    print(f"llm latency: mean={lat.get('mean')}  max={lat.get('max')}")

    # ── read_scan ──
    hdr("READ_SCAN (the reading beat)")
    scans = [ln for ln in showlog if "browser_executor.read_scan scanned_lines=" in ln]
    fallbacks = [ln for ln in showlog if "read_scan_fallback" in ln]
    lifeq = {}
    for ln in showlog:
        if "cue_lifecycle" in ln and "op=read_scan" in ln:
            sid = kv(ln, "segment_id")
            lifeq[sid] = (kv(ln, "exec_ms"), kv(ln, "lag_ms"), kv(ln, "detail"))
    for ln in scans:
        sl = kv(ln, "scanned_lines")
        bm = kv(ln, "budget_ms")
        print(f"  scanned_lines={sl} budget_ms={bm}")
    for sid, (ex, lg, det) in lifeq.items():
        print(f"  exec_ms={ex} lag_ms={lg} detail={det}")
    if fallbacks:
        print(f"  read_scan_fallback x{len(fallbacks)} (scanned CHROME, not README)")
        warnings.append(f"read_scan fell back {len(fallbacks)}x (no README prose read)")
    thin = [ln for ln in scans if (kv(ln, "scanned_lines") or "9").isdigit() and int(kv(ln, "scanned_lines") or 9) <= 2]
    if thin:
        warnings.append(f"{len(thin)} thin read_scan(s) (<=2 lines)")

    # ── drops by reason WITH text ──
    hdr("DROPPED CUES (by reason, with text)")
    drop_re = re.compile(r"cue_intent_dropped reason=([a-z_]+)")
    by_reason: dict[str, list[str]] = defaultdict(list)
    for ln in showlog:
        m = drop_re.search(ln)
        if not m:
            continue
        reason = m.group(1)
        txt = kv(ln, "text") or kv(ln, "anchor") or ""
        extra = ""
        if reason == "forward_section_jump":
            # post-2026-06-03 the gate logs frontier=/lookahead=; older runs logged max_reached=
            frontier = kv(ln, "frontier") or kv(ln, "max_reached")
            la = kv(ln, "lookahead")
            extra = f" (rank={kv(ln,'rank')} frontier={frontier}" + (f" lookahead={la}" if la else "") + ")"
        by_reason[reason].append(short(txt, 60) + extra)
    total_drops = sum(len(v) for v in by_reason.values())
    print(f"total dropped: {total_drops}")
    for reason, items in sorted(by_reason.items(), key=lambda kv_: -len(kv_[1])):
        print(f"  {len(items):2}  {reason}")
        for t in items[:6]:
            print(f"        - {t}")
    # forward_section_jump is the real walk violation; backward is informational.
    fwd = len(by_reason.get("forward_section_jump", []))
    if fwd:
        warnings.append(f"{fwd} forward-section-jump(s) — host tried to skip ahead to unread sections")
    mis = len(by_reason.get("section_on_code_scene", [])) + len(by_reason.get("code_snippet_not_in_source", []))
    if mis >= 4:
        warnings.append(f"{mis} code-scene mis-routed/unmatched cues (README cited on a code scene?)")

    # ── top-to-bottom (informational vs violation) ──
    hdr("WALK ORDER")
    backward = sum(1 for ln in showlog if "episode.backward_jump" in ln)
    print(f"forward_section_jumps (VIOLATION, dropped): {fwd}")
    print(f"backward_jumps (informational bounce, ALLOWED): {backward}")
    # section-walk gate: armed? and how far each episode walked
    for ln in showlog:
        if "section_walk_armed" in ln:
            print(f"  gate armed: sections={kv(ln, 'sections')}")
    for ln in showlog:
        if "episode.grounded" in ln and "walk_reached=" in ln:
            print(f"  walked {kv(ln, 'walk_reached')} of {kv(ln, 'of') or '?'} sections"
                  f"  ({(kv(ln,'url') or '').replace('https://github.com/','')})")
    armed = [kv(ln, "sections") for ln in showlog if "section_walk_armed" in ln]
    if armed and all((s or "0") == "0" for s in armed):
        warnings.append("section-walk gate INERT (no section_ids captured) — walk unenforced")
    # code-is-the-finale: code/file scenes deferred to after the README walk
    deferred = sum(1 for ln in showlog if "code_scene_deferred" in ln)
    flushed = sum(1 for ln in showlog if "code_finale_flush" in ln)
    if deferred or flushed:
        print(f"  code scenes deferred to finale: {deferred} (flushed {flushed}x before verdict)")

    # ── episodes ──
    hdr("EPISODES")
    caps = [ln for ln in showlog if "episode.capture url=" in ln and "readme_chars=" in ln]
    navs = [ln for ln in showlog if "scene_navigates" in ln]
    degraded = sum(1 for ln in showlog if "source_degraded_to_readme" in ln)
    for i, ln in enumerate(caps):
        url = kv(ln, "url") or "?"
        rc = int(kv(ln, "readme_chars") or 0)
        oe = kv(ln, "outline_entries")
        imgs = kv(ln, "images") or "0"
        vids = kv(ln, "videos") or "0"
        cap_flag = "  ⚠ HIT CAP (truncated)" if rc >= _README_CHAR_BUDGET else ""
        slug = url.replace("https://github.com/", "")
        print(f"  [{i+1}] {slug}  readme={rc}{cap_flag}  outline={oe}  visuals: img={imgs} video={vids}")
        if rc >= _README_CHAR_BUDGET:
            warnings.append(f"{slug} README hit the {_README_CHAR_BUDGET} cap (tail cut)")
    if degraded:
        print(f"  source_degraded_to_readme x{degraded} (no code candidates)")
    # verdicts from llm episodes
    for i, ep in enumerate(episodes):
        v = ep.get("verdict", {}) or {}
        beats = [c.get("beat") for c in ep.get("chunks", [])]
        mal = " [MALFORMED]" if ep.get("_malformed") else ""
        print(f"  ep{i+1}{mal}: score={v.get('score')}  beats={beats}")
        if ep.get("_malformed"):
            warnings.append(f"episode {i+1} LLM response malformed")
    # nav sequence (code-before-readme smell)
    if navs:
        print("  scene_navigates:")
        for ln in navs:
            sid = kv(ln, "scene_id")
            to = (kv(ln, "to") or "").replace("https://github.com/", "")
            print(f"    {sid} -> {short(to, 70)}")

    # ── narration heuristics ──
    hdr("NARRATION HEURISTICS")
    narrs: list[tuple[str, str]] = []
    for i, ep in enumerate(episodes):
        for c in ep.get("chunks", []):
            narrs.append((c.get("beat", f"ep{i+1}"), c.get("narration", "")))
    all_text = " ".join(n for _, n in narrs)
    # repetition: 4-gram shingles repeated across scenes
    def words(s: str) -> list[str]:
        return re.findall(r"[a-z0-9']+", s.lower())
    shingles = Counter()
    for _, n in narrs:
        w = words(n)
        for j in range(len(w) - 3):
            shingles[" ".join(w[j:j+4])] += 1
    repeats = [(g, c) for g, c in shingles.items() if c >= 2]
    print(f"repeated 4-gram phrases: {len(repeats)}")
    for g, c in sorted(repeats, key=lambda x: -x[1])[:8]:
        print(f"    {c}x  {g!r}")
    if len(repeats) >= 5:
        warnings.append(f"{len(repeats)} repeated 4-gram phrases (staleness)")
    # banned phrases
    banned_hits = [(p, all_text.lower().count(p)) for p in _BANNED_PHRASES if p in all_text.lower()]
    print(f"banned/filler phrases: {sum(c for _, c in banned_hits)}")
    for p, c in banned_hits:
        print(f"    {c}x  {p!r}")
    if banned_hits:
        warnings.append(f"{sum(c for _,c in banned_hits)} AI-filler phrase hit(s)")
    # spelled-out code in prose (reads badly aloud)
    code_re = re.compile(r"\b\w+_\w+\b|\b[a-z][a-zA-Z0-9]*\([^)]*\)|\b\w+\.(?:py|js|ts|go|java|md|json|toml)\b")
    code_sent = []
    for beat, n in narrs:
        for sent in re.split(r"(?<=[.!?]) ", n):
            if code_re.search(sent):
                code_sent.append((beat, sent))
    print(f"sentences with spelled-out code/paths: {len(code_sent)}")
    for beat, s in code_sent[:6]:
        print(f"    [{beat}] {short(s, 80)}")
    if len(code_sent) >= 4:
        warnings.append(f"{len(code_sent)} sentences spell out code/paths (translate, don't recite)")

    # ── per-op cursor lag (cue_lifecycle join) ──
    hdr("CURSOR LAG (marker_fired -> exec_started, per op)")
    lag_by_op: dict[str, list[float]] = defaultdict(list)
    errors = 0
    for ln in showlog:
        if "cue_lifecycle" not in ln:
            continue
        op = kv(ln, "op")
        lg = kv(ln, "lag_ms")
        if op and lg:
            try:
                lag_by_op[op].append(float(lg))
            except ValueError:
                pass
        if "result=error" in ln or kv(ln, "result") == "error":
            errors += 1
    for op, v in sorted(lag_by_op.items()):
        print(f"  {op:16} {stat(v)}")
    agg = sh.get("cue_to_browser_lag_ms", {})
    print(f"  (summary aggregate: mean={agg.get('mean')} median={agg.get('median')} max={agg.get('max')})")
    if errors:
        warnings.append(f"{errors} cue(s) errored at execute time")

    # ── VERDICT ──
    hdr("RUN HEALTH")
    level = "PASS" if not warnings else ("WARN" if len(warnings) <= 3 else "FAIL")
    print(f"  {level}")
    for w in warnings:
        print(f"   • {w}")
    if not warnings:
        print("   • no flags — clean run")

    return {
        "run": run.name, "level": level, "warnings": warnings,
        "drops_total": total_drops, "drops_by_reason": {k: len(v) for k, v in by_reason.items()},
        "forward_section_jumps": fwd, "backward_jumps": backward,
        "read_scan_fallbacks": len(fallbacks), "repeated_4grams": len(repeats),
        "banned_phrase_hits": sum(c for _, c in banned_hits), "code_spell_sentences": len(code_sent),
        "runway_min": rs.get("min"), "browser_errors": sh.get("browser_error_count", 0),
    }


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="Per-run VERDICT analyzer for a Repo Roast live run.")
    parser.add_argument("run_dir", nargs="?", default=None,
                        help="Run dir (default: newest logs/live-run* with trace/summary.json).")
    parser.add_argument("--json", action="store_true", help="Emit the structured summary as JSON instead of text.")
    args = parser.parse_args(argv)

    run = resolve_run_dir(args.run_dir)
    if run is None:
        print("ERROR: no run dir found (need one with trace/summary.json). Pass a path explicitly.")
        return 2
    if args.json:
        # still compute, but suppress the text report
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = analyze(run)
        print(json.dumps(result, indent=2))
    else:
        analyze(run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
