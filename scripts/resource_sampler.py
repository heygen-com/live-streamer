#!/usr/bin/env python3
"""Host resource sampler — local CPU / memory / swap / load telemetry.

WHY THIS EXISTS
===============
When the avatar stream froze on 2026-06-05 (a "decoded buffer empty +
currentTime frozen" stall), we could not tell whether the player froze
because the Mac ran out of *local* decode headroom (CPU/GPU contention) or
because of a stream-side problem — there was NO local resource telemetry
captured during the run. macOS Activity Monitor shows live values but logs
no history, and the unified log only carries hard events (thermal, jetsam),
not a soft real-time-decode miss.

This sampler closes that gap: every interval it appends one greppable line
of per-process CPU% + RSS for the heavy hitters (OBS, the Chromium players,
the stream Python services), plus system load, swap, and pageouts. Cross-
referenced against a wrapper stall/rewind event (see wrapper.html →
/debug/showrunner_event), it tells you whether the box was saturated at the
moment of a freeze.

SCOPE / CAVEAT
==============
`ps`-based CPU% does NOT capture GPU saturation. On Apple Silicon, HLS decode
is usually hardware (VideoToolbox/GPU), so a purely GPU-bound decode stall may
not show high CPU here. For GPU you need `powermetrics --samplers gpu_power`
(requires sudo); set RESOURCE_SAMPLER_GPU=1 to attempt it (skipped silently if
it can't run without a password). Memory pressure (swap growth + pageouts) and
CPU saturation — the cases we already have evidence for — ARE captured.

Dependency-free; runs under the system /usr/bin/python3 (3.9). Output goes to
stdout (captured by the launchd plist's StandardOutPath).

ENV VARS
========
  RESOURCE_SAMPLER_INTERVAL_SEC   sampling period, default 5
  RESOURCE_SAMPLER_TOP_N          processes per sample, default 8
  RESOURCE_SAMPLER_GPU            "1" to also sample GPU via powermetrics (sudo)
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time

INTERVAL_SEC = float(os.environ.get("RESOURCE_SAMPLER_INTERVAL_SEC", "5"))
TOP_N = int(os.environ.get("RESOURCE_SAMPLER_TOP_N", "8"))
GPU = os.environ.get("RESOURCE_SAMPLER_GPU", "0") == "1"

# Processes worth always surfacing even if they're not in the top-N by CPU,
# so a sample always shows the stream's own footprint.
_KEY_PROC_RE = re.compile(
    r"obs|chrome|chromium|playwright|node|run_autonomous_loop|stream_orchestrator|"
    r"chat_ingester|disk_watchdog|obs_heartbeat|ffmpeg|VTDecoder",
    re.IGNORECASE,
)


def _run(cmd: list[str], timeout: float = 5.0) -> str:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        ).stdout
    except Exception:  # noqa: BLE001 — sampler must never crash on a probe
        return ""


def _now_iso() -> str:
    # Local time with offset, matching the showrunner stderr convention.
    t = time.localtime()
    off = -(time.altzone if t.tm_isdst else time.timezone)
    sign = "+" if off >= 0 else "-"
    off = abs(off)
    return time.strftime("%Y-%m-%dT%H:%M:%S", t) + f"{sign}{off // 3600:02d}:{(off % 3600) // 60:02d}"


def _load() -> str:
    out = _run(["sysctl", "-n", "vm.loadavg"])  # e.g. "{ 2.94 2.94 2.83 }"
    nums = re.findall(r"[0-9]+\.[0-9]+", out)
    return "/".join(nums[:3]) if nums else "?"


def _swap_used_mb() -> str:
    out = _run(["sysctl", "-n", "vm.swapusage"])  # "... used = 635.31M ..."
    m = re.search(r"used\s*=\s*([0-9.]+)M", out)
    return m.group(1) if m else "?"


def _pageouts() -> str:
    out = _run(["vm_stat"])
    m = re.search(r"Pageouts:\s*([0-9]+)", out)
    return m.group(1) if m else "?"


def _ncpu() -> int:
    out = _run(["sysctl", "-n", "hw.ncpu"]).strip()
    try:
        return int(out)
    except ValueError:
        return 1


def _top_procs(top_n: int) -> list[tuple[float, float, str]]:
    """Return [(cpu_pct, rss_mb, label), ...] for top-N by CPU plus key procs."""
    out = _run(["ps", "-A", "-o", "pid,%cpu,rss,comm"])
    rows: list[tuple[float, float, str]] = []
    for line in out.splitlines()[1:]:
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            cpu = float(parts[1])
            rss_mb = float(parts[2]) / 1024.0
        except ValueError:
            continue
        comm = parts[3].strip()
        # Compact the long Chrome/OBS helper paths to a readable tail.
        label = comm.split("/")[-1][:28]
        rows.append((cpu, rss_mb, label))
    rows.sort(key=lambda r: r[0], reverse=True)
    top = rows[:top_n]
    # Ensure the stream's own processes appear even if below the top-N CPU line.
    seen = {id(r) for r in top}
    for r in rows:
        if len(top) >= top_n + 6:
            break
        if r in top:
            continue
        if _KEY_PROC_RE.search(r[2]) and id(r) not in seen and r[0] >= 1.0:
            top.append(r)
    return top


def _gpu_sample() -> str:
    if not GPU:
        return ""
    # powermetrics needs sudo; -n 1 takes a single sample. Skip silently on fail.
    out = _run(
        ["powermetrics", "--samplers", "gpu_power", "-n", "1", "-i", "200"],
        timeout=4.0,
    )
    m = re.search(r"GPU (?:HW )?active(?:\s+residency)?:\s*([0-9.]+)%", out)
    return f" gpu_active_pct={m.group(1)}" if m else ""


def main() -> int:
    ncpu = _ncpu()
    print(
        f"# resource_sampler start interval={INTERVAL_SEC}s ncpu={ncpu} "
        f"top_n={TOP_N} gpu={GPU}",
        flush=True,
    )
    while True:
        try:
            procs = _top_procs(TOP_N)
            proc_str = "  ".join(
                f"{label}={cpu:.0f}%/{rss:.0f}MB" for cpu, rss, label in procs
            )
            line = (
                f"{_now_iso()} load={_load()} (ncpu={ncpu}) "
                f"swap_used_mb={_swap_used_mb()} pageouts={_pageouts()}"
                f"{_gpu_sample()} | {proc_str}"
            )
            print(line, flush=True)
        except Exception as e:  # noqa: BLE001 — never die on a bad sample
            print(f"{_now_iso()} sampler_error={str(e)[:120]}", flush=True)
        time.sleep(INTERVAL_SEC)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
