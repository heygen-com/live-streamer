"""Pacing v2 state machine — archetype replays + properties.

The three archetypes mirror REAL recorded sessions from the 2026-07-11/12
flight recorder (docs/PACING_REDESIGN.md §3):
  healthy     — ac77d930: words fresh, ct advancing, B in the 20-35 band
  KVS wedge   — f4906cb5: ct resets to ~10 on recovery while word_end grows
                (v1 produced 200-450s garbage readings from exactly this)
  quota kill  — da1189d4: render dies at ~90s, words go stale, ct loops the
                stale tail; session age - ct grows without bound
"""

from __future__ import annotations

import itertools
import random

from stream_orchestrator.pacing_v2 import (
    B_MAX_SEC,
    CEILING_SEC,
    DEAD_EDGE_LAG_SEC,
    DRIP_INTERVAL_SEC,
    FLOOR_SEC,
    Inputs,
    Regime,
    RegimeTracker,
)


def mk(now, *, sid="s1", age=None, status="streaming", word_end=0.0, words_age=0.0,
       ct=None, clock_age=0.5, client="c1", pending=0.0) -> Inputs:
    return Inputs(
        now=now, session_id=sid, session_age_sec=age if age is not None else now,
        status=status, word_end_sec=word_end, words_age_sec=words_age,
        ct_sec=ct, clock_age_sec=clock_age, client_id=client, pending_speech_sec=pending,
    )


# ── archetype 1: healthy (ac77d930 profile) ──────────────────────────

def test_healthy_session_stays_measured_and_respects_band():
    tr = RegimeTracker()
    pushes = 0
    ct, word_end = 0.0, 28.0
    for t in range(10, 3000, 10):
        ct += 10.0                       # real-time playback
        # backlog oscillates in the band: drains, gets topped up on push
        d = tr.decide(mk(float(t), age=float(t), word_end=word_end, words_age=2.0, ct=ct))
        if d.would_push:
            pushes += 1
            word_end = ct + 30.0         # push tops the buffer back up
        else:
            word_end = max(word_end, ct + 5.0)  # trickle of word events keeps feed fresh
    assert tr.regime is Regime.MEASURED
    assert pushes > 50                    # fed steadily all session


def test_measured_never_pushes_at_or_above_ceiling():
    tr = RegimeTracker()
    # warm up to MEASURED
    for t in (10.0, 20.0):
        tr.observe(mk(t, word_end=60.0, words_age=1.0, ct=30.0 + t))
    d = tr.decide(mk(30.0, word_end=100.0, words_age=1.0, ct=100.0 - CEILING_SEC))
    assert tr.regime is Regime.MEASURED
    assert d.b_sec is not None and d.b_sec >= CEILING_SEC
    assert not d.would_push


def test_measured_pushes_at_floor():
    tr = RegimeTracker()
    for t in (10.0, 20.0):
        tr.observe(mk(t, word_end=60.0, words_age=1.0, ct=40.0))
    d = tr.decide(mk(30.0, word_end=60.0, words_age=1.0, ct=60.0 - FLOOR_SEC))
    assert d.would_push and d.regime is Regime.MEASURED


# ── archetype 2: KVS wedge (f4906cb5 profile) ────────────────────────

def test_player_rebuild_never_yields_implausible_b():
    """The v1 bug: ct resets to ~10 while word_end is at 340 → B=330 garbage.
    v2 must never surface a valid B > B_MAX, and must re-pin via a new epoch."""
    tr = RegimeTracker()
    for t in (10.0, 20.0, 30.0):
        tr.observe(mk(t, age=400 + t, word_end=400.0 + t, words_age=1.0, ct=375.0 + t))
    assert tr.regime is Regime.MEASURED
    epoch_before = tr.epoch
    # recovery: fresh player, ct resets to 10, words keep growing
    d = tr.decide(mk(40.0, age=440.0, word_end=441.0, words_age=1.0, ct=10.0))
    assert tr.epoch == epoch_before + 1          # back-jump detected
    assert d.b_sec is None                        # no garbage measurement
    assert d.regime is Regime.REPINNING and not d.would_push


def test_client_id_change_starts_new_epoch():
    tr = RegimeTracker()
    tr.observe(mk(10.0, word_end=50.0, words_age=1.0, ct=30.0, client="c1"))
    e = tr.epoch
    tr.observe(mk(20.0, word_end=51.0, words_age=1.0, ct=31.0, client="c2"))
    assert tr.epoch == e + 1


def test_repinning_recovers_to_measured_after_two_valid_reads():
    tr = RegimeTracker()
    for t in (10.0, 20.0, 30.0):
        tr.observe(mk(t, word_end=100.0, words_age=1.0, ct=80.0))
    tr.observe(mk(40.0, word_end=101.0, words_age=1.0, ct=10.0))   # rebuild
    assert tr.regime is Regime.REPINNING
    # words re-pin onto the new timeline: plausible B again
    tr.observe(mk(50.0, word_end=35.0, words_age=1.0, ct=12.0))
    tr.observe(mk(60.0, word_end=40.0, words_age=1.0, ct=22.0))
    assert tr.regime is Regime.MEASURED


def test_prolonged_invalidity_degrades_to_blind_and_drips():
    tr = RegimeTracker()
    tr.observe(mk(10.0, word_end=50.0, words_age=1.0, ct=30.0))
    blind_pushes_at = []
    for t in range(20, 200, 10):
        d = tr.decide(mk(float(t), word_end=50.0, words_age=float(t) - 10.0, ct=45.0))
        if d.would_push and d.regime is Regime.BLIND:
            blind_pushes_at.append(t)
    assert tr.regime is Regime.BLIND
    assert blind_pushes_at, "blind must drip, never fully starve (June regression)"
    assert all(b - a >= DRIP_INTERVAL_SEC for a, b in itertools.pairwise(blind_pushes_at))


def test_blind_respects_pending_cap():
    tr = RegimeTracker()
    tr.observe(mk(10.0, word_end=50.0, words_age=100.0, ct=45.0))
    tr.observe(mk(40.0, word_end=50.0, words_age=130.0, ct=45.0))
    assert tr.regime is Regime.BLIND
    d = tr.decide(mk(80.0, word_end=50.0, words_age=170.0, ct=45.0, pending=95.0))
    assert not d.would_push and "cap" in d.why


# ── archetype 3: quota kill (da1189d4 profile) ───────────────────────

def test_quota_kill_reaches_dead_and_stops_pushing():
    tr = RegimeTracker()
    # first 90s healthy-ish
    for t in range(10, 90, 10):
        tr.observe(mk(float(t), age=float(t), word_end=float(t) + 20, words_age=1.0, ct=float(t)))
    # render dies: ct loops 0-90 (stale tail), words stop
    decisions = []
    for t in range(90, 1200, 10):
        ct = float(t % 90)  # stale-tail loop, resets included
        decisions.append(tr.decide(mk(float(t), age=float(t), word_end=110.0,
                                      words_age=float(t) - 90.0, ct=ct)))
    assert tr.regime is Regime.DEAD
    # after DEAD is declared, zero pushes
    dead_from = next(i for i, d in enumerate(decisions) if d.regime is Regime.DEAD)
    assert all(not d.would_push for d in decisions[dead_from:])
    # sanity: DEAD only after the dead-edge lag, not during warmup
    assert 90 + 10 * dead_from > DEAD_EDGE_LAG_SEC


def test_transient_words_blip_with_rebuild_lag_does_not_enter_dead():
    tr = RegimeTracker()
    for t in (10.0, 20.0):
        tr.observe(mk(t, age=2500 + t, word_end=525.0 + t, words_age=1.0, ct=500.0 + t))
    assert tr.regime is Regime.MEASURED
    tr.observe(mk(30.0, age=2530.0, word_end=545.0, words_age=30.0, ct=530.0))
    assert tr.regime is not Regime.DEAD


def test_dead_exits_when_words_return():
    tr = RegimeTracker()
    for t in range(10, 800, 10):
        tr.observe(mk(float(t), age=float(t), word_end=80.0, words_age=float(t), ct=30.0))
    assert tr.regime is Regime.DEAD
    tr.observe(mk(810.0, age=810.0, word_end=60.0, words_age=1.0, ct=40.0))
    tr.observe(mk(820.0, age=820.0, word_end=70.0, words_age=1.0, ct=50.0))
    assert tr.regime is Regime.MEASURED


def test_new_session_leaves_dead():
    tr = RegimeTracker()
    for t in range(10, 800, 10):
        tr.observe(mk(float(t), age=float(t), word_end=80.0, words_age=float(t), ct=30.0))
    assert tr.regime is Regime.DEAD
    tr.observe(mk(810.0, sid="s2", age=5.0, word_end=0.0, words_age=float("inf"), ct=None))
    assert tr.regime is Regime.REPINNING


# ── properties ───────────────────────────────────────────────────────

def test_property_no_push_with_valid_b_at_ceiling_random_walk():
    rng = random.Random(7)
    tr = RegimeTracker()
    now = 0.0
    ct = 0.0
    word_end = 0.0
    for _ in range(2000):
        now += rng.choice([5.0, 10.0, 15.0])
        ct += rng.choice([0.0, 5.0, 10.0, 12.0])
        word_end = max(word_end, ct + rng.choice([0.0, 10.0, 25.0, 40.0, 60.0]))
        i = mk(now, age=now, word_end=word_end, words_age=rng.choice([1.0, 5.0, 40.0]),
               ct=ct if rng.random() > 0.05 else ct - 30.0,  # occasional back-jump
               clock_age=rng.choice([0.5, 1.0, 8.0]))
        d = tr.decide(i)
        if d.b_sec is not None:
            assert 0.0 <= d.b_sec <= B_MAX_SEC          # never implausible
            if d.b_sec >= CEILING_SEC:
                assert not d.would_push                  # ceiling is absolute
        if d.regime is Regime.DEAD:
            assert not d.would_push


def test_property_blind_never_pushes_faster_than_drip():
    tr = RegimeTracker()
    tr.observe(mk(1.0, word_end=50.0, words_age=100.0, ct=40.0))
    tr.observe(mk(30.0, word_end=50.0, words_age=130.0, ct=40.0))
    last = None
    for t in range(31, 400):
        d = tr.decide(mk(float(t), word_end=50.0, words_age=float(t) + 90, ct=40.0))
        if d.would_push:
            if last is not None:
                assert t - last >= DRIP_INTERVAL_SEC
            last = t
