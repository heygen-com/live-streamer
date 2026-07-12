"""Pacing v2 — honest instruments, explicit regimes.

A PURE state machine: no I/O, no globals, injectable clock — so it can be
unit-tested, property-tested, and replayed against recorded flight-recorder
samples. In shadow mode (Phase 1 of the rollout) M1 feeds it live inputs and
logs what it WOULD decide next to what the v1 gates actually did; behavior
changes nothing until `pacing_v2_enabled` flips.

Design deltas vs v1:
- No sentinel values: the backlog B is either VALID (with the measurement) or
  INVALID (with a reason). The fuse's fake 60 does not exist here.
- Timeline epochs: B is only computed when both counters (words feed edge,
  player position) belong to the same epoch. A player rebuild / backward jump
  starts a new epoch → B goes invalid ("repinning") instead of corrupting to
  200-450s (observed live 2026-07-11, session f4906cb5).
- Explicit regimes with hysteresis: MEASURED / REPINNING / BLIND / DEAD.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


# ── Constants ────────────────────────────────────────────────────────
FLOOR_SEC = 20.0            # MEASURED: push when B ≤ floor
CEILING_SEC = 35.0          # MEASURED: hold when B ≥ ceiling
B_MAX_SEC = 120.0           # physically plausible backlog bound
WORDS_STALE_SEC = 25.0      # words-feed freshness bound
CLOCK_STALE_SEC = 5.0       # player-anchor freshness bound
EPOCH_BACKJUMP_SEC = 5.0    # ct drop bigger than this = player rebuild
REPIN_VALID_READS = 2       # consecutive valid B reads to re-enter MEASURED
REPIN_MAX_SEC = 20.0        # REPINNING longer than this → BLIND
DRIP_INTERVAL_SEC = 30.0    # BLIND: metronome push cadence
PENDING_CAP_SEC = 90.0      # BLIND: max estimated unspoken speech outstanding
DEAD_EDGE_LAG_SEC = 300.0   # session age − played edge beyond this = DEAD
DEAD_MIN_AGE_SEC = 300.0    # never declare DEAD during warmup
DEAD_WORDS_SILENT_SEC = 120.0


class Regime(str, Enum):
    MEASURED = "measured"
    REPINNING = "repinning"
    BLIND = "blind"
    DEAD = "dead"


@dataclass(frozen=True)
class Inputs:
    """One observation. All ages in seconds; media positions in media-seconds."""
    now: float                      # monotonic-ish clock (injectable)
    session_id: str
    session_age_sec: float
    status: str                     # HeyGen session status ("streaming", ...)
    word_end_sec: float             # words-feed edge (0 = none yet)
    words_age_sec: float            # since last word event (inf = never)
    ct_sec: float | None            # player position (None = no anchor)
    clock_age_sec: float            # since last player anchor
    client_id: str | None = None    # wrapper player identity (rebuild detector)
    pending_speech_sec: float = 0.0  # estimated pushed-but-unspoken speech


@dataclass(frozen=True)
class Decision:
    regime: Regime
    b_sec: float | None             # valid backlog, or None
    invalid_reason: str | None      # why B is None
    would_push: bool
    why: str                        # one-line explanation, log-ready
    epoch: int


def build_inputs(session, snapshot: dict, *, now: float, pending_speech_sec: float = 0.0) -> Inputs:
    """Assemble Inputs from a live Session + a direct_runway_snapshot dict.
    Duck-typed on purpose — keeps this module import-free and replayable."""
    import time as _time

    word_at = float(getattr(session, "latest_word_end_at_monotonic", 0.0) or 0.0)
    age_ms = snapshot.get("player_clock_age_ms")
    return Inputs(
        now=now,
        session_id=str(getattr(session, "stream_id", "?")),
        session_age_sec=float(session.age_sec()) if hasattr(session, "age_sec") else 0.0,
        status=str(getattr(session, "last_status", "?")),
        word_end_sec=float(getattr(session, "latest_word_end_sec", 0.0) or 0.0),
        words_age_sec=(_time.monotonic() - word_at) if word_at > 0 else float("inf"),
        ct_sec=snapshot.get("player_clock_current_time_sec"),
        clock_age_sec=(float(age_ms) / 1000.0) if isinstance(age_ms, (int, float)) else float("inf"),
        client_id=snapshot.get("player_clock_client_id"),
        pending_speech_sec=pending_speech_sec,
    )


@dataclass
class RegimeTracker:
    """Feed observations via observe(); ask push decisions via decide().

    observe() must be called on a steady cadence (the 10s sampler) AND at
    each decision point; both paths go through _update().
    """

    _session_id: str | None = None
    _client_id: str | None = None
    _epoch: int = 0
    _last_ct: float | None = None
    _regime: Regime = Regime.REPINNING     # conservative boot state
    _regime_since: float = 0.0
    _valid_streak: int = 0
    _invalid_since: float | None = None
    _last_drip_at: float = float("-inf")

    # ── core ─────────────────────────────────────────────────────────

    def _bump_epoch(self, now: float, reason: str) -> None:
        self._epoch += 1
        self._valid_streak = 0
        self._invalid_since = now
        if self._regime is Regime.MEASURED:
            self._set_regime(Regime.REPINNING, now)
        self._last_ct = None
        self._epoch_reason = reason  # informational only

    def _set_regime(self, regime: Regime, now: float) -> None:
        if regime is not self._regime:
            self._regime = regime
            self._regime_since = now

    def _compute_b(self, i: Inputs) -> tuple[float | None, str | None]:
        if i.word_end_sec <= 0:
            return None, "warmup_no_words"
        if i.words_age_sec > WORDS_STALE_SEC:
            return None, "words_stale"
        if i.ct_sec is None:
            return None, "no_player_anchor"
        if i.clock_age_sec > CLOCK_STALE_SEC:
            return None, "player_anchor_stale"
        b = i.word_end_sec - i.ct_sec
        if b < 0.0 or b > B_MAX_SEC:
            return None, f"implausible_b={b:.0f}"
        return b, None

    def _update(self, i: Inputs) -> tuple[float | None, str | None]:
        # Epoch detection — the two counters must share one timeline.
        if i.session_id != self._session_id:
            self._session_id = i.session_id
            self._client_id = i.client_id
            self._epoch += 1
            self._valid_streak = 0
            self._invalid_since = i.now
            self._set_regime(Regime.REPINNING, i.now)
            self._last_ct = None
        elif i.client_id is not None and self._client_id is not None and i.client_id != self._client_id:
            self._client_id = i.client_id
            self._bump_epoch(i.now, "client_rebuild")
        elif (
            i.ct_sec is not None
            and self._last_ct is not None
            and i.ct_sec < self._last_ct - EPOCH_BACKJUMP_SEC
        ):
            self._bump_epoch(i.now, "ct_backjump")
        if i.client_id is not None:
            self._client_id = i.client_id
        if i.ct_sec is not None:
            self._last_ct = i.ct_sec

        b, reason = self._compute_b(i)

        # DEAD dominates only when the viewer is far behind wall time and
        # speech has been silent for minutes. A short words-feed blip during
        # a player rebuild should not latch the regime into DEAD.
        played = i.ct_sec if i.ct_sec is not None else 0.0
        if (
            i.session_age_sec > DEAD_MIN_AGE_SEC
            and (i.session_age_sec - played) > DEAD_EDGE_LAG_SEC
            and i.words_age_sec > DEAD_WORDS_SILENT_SEC
        ):
            self._set_regime(Regime.DEAD, i.now)
            return b, reason
        if self._regime is Regime.DEAD:
            if i.words_age_sec > WORDS_STALE_SEC:
                return b, reason
            if self._invalid_since is None and b is None:
                self._invalid_since = i.now

        if b is not None:
            self._valid_streak += 1
            self._invalid_since = None
            if self._valid_streak >= REPIN_VALID_READS:
                self._set_regime(Regime.MEASURED, i.now)
        else:
            self._valid_streak = 0
            if self._invalid_since is None:
                self._invalid_since = i.now
                if self._regime is Regime.MEASURED:
                    self._set_regime(Regime.REPINNING, i.now)
            if i.now - self._invalid_since > REPIN_MAX_SEC:
                self._set_regime(Regime.BLIND, i.now)
        return b, reason

    # ── public API ───────────────────────────────────────────────────

    @property
    def regime(self) -> Regime:
        return self._regime

    @property
    def epoch(self) -> int:
        return self._epoch

    def observe(self, i: Inputs) -> Regime:
        """Steady-cadence tick (the sampler). Returns the current regime."""
        self._update(i)
        return self._regime

    def decide(self, i: Inputs) -> Decision:
        """A pusher is asking: may I push now?"""
        b, reason = self._update(i)
        r = self._regime
        if r is Regime.DEAD:
            d = Decision(r, b, reason, False, "dead: no fresh content reaching viewer", self._epoch)
        elif r is Regime.REPINNING:
            d = Decision(r, b, reason, False, f"repinning after epoch change ({reason})", self._epoch)
        elif r is Regime.BLIND:
            if b is not None and b >= CEILING_SEC:
                d = Decision(r, b, reason, False,
                             f"blind: valid B={b:.1f}≥{CEILING_SEC:.0f} ceiling", self._epoch)
            elif i.pending_speech_sec >= PENDING_CAP_SEC:
                d = Decision(r, b, reason, False,
                             f"blind: pending cap {i.pending_speech_sec:.0f}≥{PENDING_CAP_SEC:.0f}s", self._epoch)
            elif i.now - self._last_drip_at >= DRIP_INTERVAL_SEC:
                d = Decision(r, b, reason, True, "blind: metronome drip", self._epoch)
            else:
                d = Decision(r, b, reason, False,
                             f"blind: drip in {DRIP_INTERVAL_SEC - (i.now - self._last_drip_at):.0f}s", self._epoch)
        else:  # MEASURED
            assert b is not None
            if b <= FLOOR_SEC:
                d = Decision(r, b, reason, True, f"measured: B={b:.1f}≤{FLOOR_SEC:.0f} floor", self._epoch)
            elif b >= CEILING_SEC:
                d = Decision(r, b, reason, False, f"measured: B={b:.1f}≥{CEILING_SEC:.0f} ceiling", self._epoch)
            else:
                d = Decision(r, b, reason, False, f"measured: B={b:.1f} in band, not hungry", self._epoch)
        if d.would_push and r is Regime.BLIND:
            self._last_drip_at = i.now
        return d
