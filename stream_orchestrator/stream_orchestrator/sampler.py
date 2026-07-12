"""Flight-recorder sampler — persists the playback truth every few seconds.

This task samples the same snapshot the push gate uses into the observability
DB (`samples` kind='player'), and emits `player.stall_started` /
`player.stall_ended` events on transitions so stall forensics are one indexed
query instead of a scan.

Runs inside M1 (it owns the session + clock). Fail-soft: sampling errors are
logged and skipped; the task must never take down the supervisor.
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from .notify import notify_operator
from .obslog import ObsLog
from .pacing_v2 import RegimeTracker, build_inputs
from .session_clock import SessionClock, direct_runway_snapshot
from .supervisor import SessionSupervisor

logger = logging.getLogger(__name__)

_INTERVAL_SEC = 10.0
_STALL_AFTER_SEC = 15.0     # ct static this long while status=streaming → stall
_PRUNE_EVERY_SEC = 3600.0   # hourly raw-sample pruning (48 h window)

# Zombie auto-rotate. The precise signature that separates a TRUE zombie from
# the recoverable
# feed-gap freeze that got the 2026-06-04 starvation watchdog disabled:
# the clock has been frozen this long WHILE appends kept landing (bytes
# grew) — content is flowing but nothing renders, which never self-heals
# (HeyGen keeps reporting status=streaming on a dead render; previously
# only a manual `kickstart -k m1` recovered it). A feed-gap freeze, by
# contrast, has NO byte growth and thaws when text resumes — it never
# trips this.
_ZOMBIE_FROZEN_SEC = 180.0
_ZOMBIE_MIN_BYTES = 1

# HLS playlist prober (2026-07-12): every ~30 s fetch the session's HLS
# media playlist DIRECTLY (bypassing the player entirely) and record its
# media-sequence number. If the sequence stops advancing, HeyGen/KVS has
# stopped PRODUCING video — a recorded fact that separates "backend stopped
# making segments" from "our player failed to play them", independent of
# any of our playback code.
_HLS_PROBE_EVERY_TICKS = 3  # × _INTERVAL_SEC = ~30 s


async def _probe_hls(client: httpx.AsyncClient, hls_url: str, variant_cache: dict) -> dict | None:
    """Fetch the media playlist and return {media_seq, seg_count}. Resolves
    a master playlist's first variant once per URL (cached)."""
    url = variant_cache.get(hls_url, hls_url)
    r = await client.get(url, timeout=5.0)
    r.raise_for_status()
    text = r.text
    if "#EXT-X-STREAM-INF" in text:  # master playlist → resolve first variant
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                variant = str(httpx.URL(url).join(line))
                variant_cache[hls_url] = variant
                r = await client.get(variant, timeout=5.0)
                r.raise_for_status()
                text = r.text
                break
    seq = None
    tail = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line and not line.startswith("#"):
            tail = line
    return {"media_seq": seq, "seg_count": text.count("#EXTINF"), "tail": tail}


async def run_sampler(
    supervisor: SessionSupervisor,
    session_clock: SessionClock,
    obslog: ObsLog,
    stop_event: asyncio.Event,
    *,
    interval_sec: float = _INTERVAL_SEC,
    pacing_tracker: RegimeTracker | None = None,
) -> None:
    last_ct: float | None = None
    last_ct_changed_mono = time.monotonic()
    last_session_id: str | None = None
    stalled = False
    stall_bytes_at_start = 0
    zombie_fired = False
    last_prune_mono = time.monotonic()
    # HLS prober state
    tick = 0
    variant_cache: dict = {}
    last_probe: tuple[str, str] | None = None
    http = httpx.AsyncClient()

    while not stop_event.is_set():
        tick += 1
        try:
            session = supervisor.current_session
            if session is not None:
                sid = session.stream_id
                if sid != last_session_id:
                    # New session → new clock domain; never compare ct across.
                    last_session_id = sid
                    last_ct = None
                    last_ct_changed_mono = time.monotonic()
                    stalled = False
                    zombie_fired = False
                snap = direct_runway_snapshot(session, session_clock)
                ct = snap.get("player_clock_current_time_sec")
                # Pacing v2 shadow: feed the regime tracker on the sampler
                # cadence and log transitions. Zero behavior change —
                # observation only.
                if pacing_tracker is not None:
                    prev_regime = pacing_tracker.regime
                    regime = pacing_tracker.observe(
                        build_inputs(session, snap, now=time.monotonic())
                    )
                    if regime is not prev_regime:
                        await obslog.event(
                            "pacing.v2_shadow_regime", session_id=sid,
                            attrs={"from": prev_regime.value, "to": regime.value,
                                   "epoch": pacing_tracker.epoch},
                        )
                await obslog.sample(
                    "player",
                    sid,
                    {
                        "status": session.last_status,
                        "ct": ct,
                        "age_ms": snap.get("player_clock_age_ms"),
                        "clock_ready": snap.get("player_clock_ready"),
                        "runway_sec": snap.get("runway_sec"),
                        "clock_source": snap.get("runway_clock_source"),
                        "queue_depth": supervisor.sentence_source.queue_depth(),
                    },
                )
                # Stall-transition detection (streaming sessions only — a
                # pending session legitimately has no advancing clock).
                now_mono = time.monotonic()
                if isinstance(ct, (int, float)):
                    if last_ct is None or abs(float(ct) - last_ct) > 0.25:
                        last_ct = float(ct)
                        last_ct_changed_mono = now_mono
                        if stalled:
                            stalled = False
                            await obslog.event(
                                "player.stall_ended", severity="warning", session_id=sid,
                                attrs={"ct": ct},
                            )
                    elif (
                        not stalled
                        and session.last_status == "streaming"
                        and now_mono - last_ct_changed_mono > _STALL_AFTER_SEC
                    ):
                        stalled = True
                        stall_bytes_at_start = session.bytes_pushed_by_us
                        await obslog.event(
                            "player.stall_started", severity="error", session_id=sid,
                            attrs={"ct": ct, "frozen_for_sec": round(now_mono - last_ct_changed_mono, 1)},
                        )
                    elif (
                        stalled
                        and not zombie_fired
                        and session.last_status == "streaming"
                        and now_mono - last_ct_changed_mono > _ZOMBIE_FROZEN_SEC
                        and session.bytes_pushed_by_us - stall_bytes_at_start >= _ZOMBIE_MIN_BYTES
                    ):
                        zombie_fired = True
                        frozen_for = round(now_mono - last_ct_changed_mono, 1)
                        bytes_during = session.bytes_pushed_by_us - stall_bytes_at_start
                        logger.error(
                            "sampler.zombie_rotate_triggered",
                            extra={"stream_id": sid, "frozen_for_sec": frozen_for, "bytes_during_stall": bytes_during},
                        )
                        await obslog.event(
                            "zombie.rotate_triggered", severity="error", session_id=sid,
                            attrs={"frozen_for_sec": frozen_for, "bytes_during_stall": bytes_during},
                        )
                        obslog.set_pending_end_cause(sid, "zombie_rotate")
                        notify_operator(
                            "Repo Roast M1: zombie session auto-rotated",
                            f"Session {sid} was status=streaming with the player clock frozen "
                            f"{frozen_for:.0f}s while {bytes_during} bytes of script kept landing — "
                            f"the zombie. Finalizing to force a fresh session (no action needed "
                            f"unless this repeats: repeated zombies = the GPU worker is mid-outage).",
                        )
                        try:
                            # Same proven hook as POST /debug/rotate_session and
                            # the old starvation watchdog: finalize at HeyGen →
                            # poller sees terminal → SessionDeath → recreate.
                            await session.append_text("", final=True)
                        except Exception as e:  # noqa: BLE001 — best-effort
                            logger.warning(
                                "sampler.zombie_finalize_failed",
                                extra={"stream_id": sid, "error": str(e)[:160]},
                            )
            # HLS playlist probe — independent evidence of segment production.
            if (
                session is not None
                and tick % _HLS_PROBE_EVERY_TICKS == 0
                and getattr(session, "hls_url", None)
            ):
                try:
                    probe = await _probe_hls(http, session.hls_url, variant_cache)
                except Exception as e:  # noqa: BLE001 — probe is evidence, not control
                    probe = {"error": str(e)[:120]}
                if probe is not None:
                    tail = probe.get("tail")
                    advancing = None
                    if isinstance(tail, str) and tail:
                        if last_probe is not None and last_probe[0] == session.stream_id:
                            advancing = tail != last_probe[1]
                        last_probe = (session.stream_id, tail)
                    await obslog.sample(
                        "hls", session.stream_id,
                        {
                            "media_seq": probe.get("media_seq"),
                            "seg_count": probe.get("seg_count"),
                            "tail_tail": tail[-40:] if isinstance(tail, str) and tail else None,
                            "advancing": advancing,
                        },
                    )
            if time.monotonic() - last_prune_mono > _PRUNE_EVERY_SEC:
                last_prune_mono = time.monotonic()
                await obslog.prune_samples()
        except Exception as e:  # noqa: BLE001 — fail-soft by contract
            logger.warning("sampler.tick_failed error=%s", str(e)[:200])
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
        except asyncio.TimeoutError:
            continue
    await http.aclose()
