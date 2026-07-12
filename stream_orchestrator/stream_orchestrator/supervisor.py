"""SessionSupervisor — owns the lifecycle of the current session.

Phase 3 scope: indefinite recovery loop. The supervisor opens a session,
runs it through bootstrap + steady-state, and on any termination (planned
stop signal, terminal-status from poller, ApiError from feeder, transient
exhaustion) it either exits cleanly (stop) or opens a replacement session
(any death). Bootstrap failures are bounded — N in a row → exit 1.

The audit task runs alongside feeder + poller but is NOT a death signal:
SQLite hiccups must not kill a streaming session. See PHASE_3_DESIGN.md §4.4.1.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections import deque
from typing import Callable

from .client import ApiClient, ApiError, TransientError
from .config import Config
from .feeder import PlaceholderFeeder
from .persistence import Persistence
from .poller import BootstrapTimeout, StatusPoller
from .producer_queue import SOURCE_PLACEHOLDER_FALLBACK, SOURCE_PRODUCER_QUEUE, SentenceSource
from .session import Session
from .session_clock import SessionClock, direct_runway_snapshot


logger = logging.getLogger(__name__)


# In-memory fallback for audit events when SQLite fails. Bounded so a long
# outage can't OOM the process. Dumped to stderr on shutdown.
_AUDIT_INMEM_BUFFER_SIZE = 1000
_TERMINAL_SESSION_STATUSES = {"completed", "error"}
_TEARDOWN_FINAL_GRACE_SEC = 5.0
_TEARDOWN_FINAL_POLL_SEC = 0.5
# Churn backoff (OBSERVABILITY_DESIGN.md §3.3): a session dying before
# _CHURN_SHORT_SESSION_SEC is "short"; _CHURN_BACKOFF_AFTER consecutive
# shorts engage a recreate delay of BASE doubling to MAX.
_CHURN_SHORT_SESSION_SEC = 600.0
_CHURN_BACKOFF_AFTER = 3
_CHURN_BACKOFF_BASE_SEC = 30.0
_CHURN_BACKOFF_MAX_SEC = 600.0
# Hard deadline for the shielded teardown invoked by `run`'s finally. We give
# the HTTP /cancel a fair window (final's 5s grace + cancel's 5s + slack) but
# never block process exit indefinitely if the network is wedged.
_TEARDOWN_HARD_DEADLINE_SEC = 15.0


class SessionDeath(Exception):
    """Raised inside `_run_until_terminal` when a session has died for any
    reason. The outer `run()` loop catches it and decides whether to recover.

    Carries diagnostic fields populated from the dying session's state, so the
    recovery log line has the full context without follow-up reads.
    """

    def __init__(
        self,
        *,
        prev_stream_id: str,
        prev_last_status: str,
        prev_end_reason: str | None,
        signal: str,
        reason: str,
        lifetime_sec: float,
    ) -> None:
        super().__init__(f"Session {prev_stream_id} died: signal={signal} reason={reason}")
        self.prev_stream_id = prev_stream_id
        self.prev_last_status = prev_last_status
        self.prev_end_reason = prev_end_reason
        self.signal = signal
        self.reason = reason
        self.lifetime_sec = lifetime_sec


class SessionSupervisor:
    """Single source of truth for `current_session` and `current_hls_url`.

    The HTTP server reads from this object via the `current_session`/
    `current_hls_url`/`hls_version` properties. Mutation happens only from
    `run()` and its callees, on the same event loop.
    """

    def __init__(
        self,
        cfg: Config,
        client: ApiClient,
        sentence_source: SentenceSource,
        persistence: Persistence,
        *,
        on_recovery: Callable[[], None] | None = None,
        session_clock: SessionClock | None = None,
    ):
        """
        on_recovery: optional zero-arg callback fired on SessionDeath, before
        _teardown_current. Used by __main__ to wire ingestor.clear_all_segments()
        in tandem with sentence_source.clear_queue(). Kept as a callback so the
        supervisor doesn't need to know about ScriptIngestor.
        """
        self._cfg = cfg
        self._client = client
        # The feeder calls `next(self._sentences)` exactly once per push.
        # SentenceSource implements __next__; backward compatible with the
        # bare-iterator path because both are next()-able. See
        # MODULE_2_ARCHITECTURE.md §2.3.
        self._sentence_source = sentence_source
        self._sentences = sentence_source
        self._persistence = persistence
        self._on_recovery = on_recovery
        # Passed to each per-session audit task so its runway_sec matches the
        # gate/healthz player_backlog instead of the legacy wall estimate.
        self._session_clock = session_clock

        self._current: Session | None = None
        self._hls_version = 0
        self._stop = asyncio.Event()

        # The feeder starts at session-create (before streaming) and runs
        # through both warmup and steady-state. _run_until_terminal
        # inherits this task; we don't create a second feeder.
        self._active_feeder: PlaceholderFeeder | None = None
        self._active_feeder_task: asyncio.Task[None] | None = None
        self._external_producer_mode = bool(getattr(cfg, "external_producer_mode_on_start", False))

        # Public read-only state for the HTTP server.
        self._started_at_wall = time.monotonic()

    # ─── Public read accessors (called by http_server) ──────────────────

    @property
    def current_session(self) -> Session | None:
        return self._current

    @property
    def current_hls_url(self) -> str | None:
        return self._current.hls_url if self._current else None

    @property
    def hls_version(self) -> int:
        return self._hls_version

    @property
    def uptime_sec(self) -> float:
        return time.monotonic() - self._started_at_wall

    @property
    def sentence_source(self) -> SentenceSource:
        """Exposed so the HTTP server can populate /healthz fields and
        the /producer/runway endpoint reads queue depth + last source."""
        return self._sentence_source

    @property
    def external_producer_mode(self) -> bool:
        return self._external_producer_mode

    def set_external_producer_mode(self, enabled: bool) -> None:
        self._external_producer_mode = enabled
        if self._active_feeder is None:
            return
        if enabled:
            self._active_feeder.pause()
        else:
            self._active_feeder.resume()

    def stop(self) -> None:
        self._stop.set()

    # ─── Lifecycle ──────────────────────────────────────────────────────

    async def run(self) -> None:
        """Outer recovery loop. Opens sessions back-to-back, recovers on any
        unplanned death. Exits only on the stop signal or after exhausting
        the consecutive-bootstrap-failure cap.

        Wrapped in try/finally that guarantees `_teardown_current` runs even
        if our task is cancelled mid-bootstrap (Ctrl-C while session is
        status=pending). Without this, the HeyGen server-side session is
        left orphaned because the cooperative stop signal is never observed
        and the CancelledError bypasses the in-loop teardown paths.

        See PHASE_3_DESIGN.md §4.2 for the state machine.
        """
        cancelled_during_run = False
        try:
            await self._run_outer_loop()
        except asyncio.CancelledError:
            cancelled_during_run = True
            raise
        finally:
            if self._current is not None:
                end_reason = "supervisor_cancelled" if cancelled_during_run else "supervisor_exit"
                await self._safe_teardown_current(end_reason=end_reason)

    async def _safe_teardown_current(self, *, end_reason: str) -> None:
        """Wrap `_teardown_current` so it survives outer cancellation.

        Runs the teardown coroutine inside a separately-scheduled task and
        shields the await. If our outer await is cancelled, the shielded
        task keeps running; we wait once more for it to finish (also
        shielded) before giving up. Cap the total wait so we never hang
        indefinitely.
        """
        if self._current is None:
            return
        teardown_task = asyncio.create_task(
            self._teardown_current(end_reason=end_reason),
            name="supervisor-teardown-shielded",
        )
        try:
            await asyncio.shield(asyncio.wait_for(teardown_task, timeout=_TEARDOWN_HARD_DEADLINE_SEC))
        except asyncio.CancelledError:
            # Outer cancellation arrived during cleanup. Best-effort wait for
            # the shielded task to finish so the HeyGen /cancel HTTP request
            # actually lands. If we get cancelled again, give up but let the
            # task continue in the background until process exit.
            try:
                await asyncio.shield(asyncio.wait_for(teardown_task, timeout=_TEARDOWN_HARD_DEADLINE_SEC))
            except (asyncio.CancelledError, asyncio.TimeoutError):
                logger.warning(
                    "supervisor.teardown_shielded_abandoned",
                    extra={"end_reason": end_reason},
                )
            raise
        except asyncio.TimeoutError:
            logger.warning(
                "supervisor.teardown_shielded_timeout",
                extra={"end_reason": end_reason, "deadline_sec": _TEARDOWN_HARD_DEADLINE_SEC},
            )
        except Exception:
            logger.exception(
                "supervisor.teardown_shielded_unhandled",
                extra={"end_reason": end_reason},
            )

    async def _run_outer_loop(self) -> None:
        """The actual recovery loop body. Extracted from `run` so the outer
        try/finally only has to wrap one coroutine call site."""
        session_index = 0
        consecutive_bootstrap_failures = 0
        last_death_monotonic: float | None = None
        # Churn backoff (OBSERVABILITY_DESIGN.md §3.3): when sessions keep
        # dying young (backend mid-outage: every fresh session zombies or
        # stalls too), instant recreation hammers HeyGen with a new render
        # job every few minutes and burns credits for nothing — Jul 2 ran
        # 167 sessions averaging 7.6 min and drained the balance toward the
        # 38 h blackout. Three consecutive short-lived sessions ⇒ delay the
        # recreate, doubling 30 s → 600 s cap; reset by the first session
        # that survives past the threshold.
        consecutive_short_sessions = 0

        while not self._stop.is_set():
            # ─── Phase A: open a session ─────────────────────────────
            try:
                # Bug 3 fix: a TransientError raised by _open_session
                # (network exhaustion during create / status-poll / first
                # appends) is structurally identical to BootstrapTimeout —
                # we never reached streaming, the cap and backoff should
                # apply. Convert here so the outer except vocabulary stays
                # at {BootstrapTimeout, SessionDeath}. See PHASE_3_DESIGN.md
                # §10 (Bug 3).
                try:
                    await self._open_session(session_index)
                except TransientError as e:
                    raise BootstrapTimeout(
                        f"Network exhaustion during bootstrap (session_index={session_index}): {e}"
                    ) from e
            except BootstrapTimeout as e:
                consecutive_bootstrap_failures += 1
                logger.error(
                    "supervisor.bootstrap_failed",
                    extra={
                        "session_index": session_index,
                        "failures": consecutive_bootstrap_failures,
                        "max": self._cfg.max_consecutive_bootstrap_failures,
                        "error": str(e),
                    },
                )
                if self._current is not None:
                    # _open_session exposed `self._current` before failing;
                    # record the dead session and clear it.
                    await self._teardown_current(end_reason="bootstrap_timeout")

                if not getattr(self._cfg, "recover_on_session_death", True):
                    # Single-session mode (operator): one create request, no
                    # abandon-and-retry. The one session didn't come up — do NOT
                    # spin another. Stop and page the operator.
                    logger.error(
                        "supervisor.single_session_no_retry",
                        extra={"session_index": session_index, "reason": "bootstrap_timeout", "error": str(e)},
                    )
                    from .notify import notify_operator
                    notify_operator(
                        "Repo Roast M1: session failed to start — auto-retry is OFF",
                        f"recover_on_session_death=false and bootstrap failed: {str(e)[:300]}. "
                        f"Stream is dark until a manual restart.",
                    )
                    break

                if consecutive_bootstrap_failures > self._cfg.max_consecutive_bootstrap_failures:
                    # 24/7 resilience (2026-06-04): we used to `raise` here, which
                    # exits the process so launchd respawns M1 — but that respawn
                    # tears down the showrunner's /producer/words SSE and
                    # runtime-status connections, stranding word_tracker (frozen
                    # browser, connection_failed). Verified: canary bootstrap
                    # flakiness churned M1 ~12x in one evening this way, each
                    # restart a cue outage. Stay alive instead — keep the HTTP
                    # server + SSE up and keep retrying session creation with
                    # capped backoff. Page the operator on the first exhaustion
                    # and every ~10 failures after, but DO NOT exit the process.
                    over_cap = consecutive_bootstrap_failures - self._cfg.max_consecutive_bootstrap_failures
                    if over_cap == 1 or over_cap % 10 == 0:
                        logger.error(
                            "supervisor.bootstrap_exhausted_retrying",
                            extra={"failures": consecutive_bootstrap_failures},
                        )
                        from .notify import notify_operator
                        notify_operator(
                            "Repo Roast M1: HeyGen session provisioning FAILING",
                            f"{consecutive_bootstrap_failures} consecutive bootstrap failures "
                            f"(deadline {self._cfg.hls_provision_deadline_sec:.0f}s/session). "
                            f"Stream is dark; M1 stays up and keeps retrying — "
                            f"last error: {str(e)[:300]}",
                        )
                    # fall through to backoff + continue — no process exit.

                session_index += 1
                # Operator (2026-06-07): floor the backoff at 60s so recovery
                # fires ~1-2 min AFTER giving up on a dead session, not 2s later.
                # A failed-to-provision session is dead-not-slow; spacing retries
                # 1-2 min apart avoids hammering HeyGen with rapid re-creates
                # while it works through whatever provisioning issue killed it.
                # Floor 60s + bootstrap_backoff_cap_sec (120s) ⇒ 60-120s spacing.
                backoff = min(
                    max(60.0, 2.0 ** min(consecutive_bootstrap_failures, 16)),
                    float(self._cfg.bootstrap_backoff_cap_sec),
                )
                logger.info("supervisor.bootstrap_retry_backoff", extra={"backoff_sec": round(backoff, 2)})
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                    break  # stop fired during backoff → exit loop
                except asyncio.TimeoutError:
                    continue

            # ─── Phase A succeeded ──────────────────────────────────
            consecutive_bootstrap_failures = 0
            if session_index > 0 and last_death_monotonic is not None and self._current is not None:
                gap_sec = time.monotonic() - last_death_monotonic
                logger.info(
                    "supervisor.recovery_succeeded",
                    extra={
                        "new_stream_id": self._current.stream_id,
                        "gap_sec": round(gap_sec, 2),
                        "session_index": session_index,
                    },
                )

            # ─── Phase B: run until session dies or stop fires ──────
            try:
                await self._run_until_terminal()
            except SessionDeath as e:
                last_death_monotonic = time.monotonic()
                logger.info(
                    "supervisor.recovery_triggered",
                    extra={
                        "prev_stream_id": e.prev_stream_id,
                        "prev_last_status": e.prev_last_status,
                        "prev_end_reason": e.prev_end_reason,
                        "death_signal": e.signal,
                        "death_reason": e.reason,
                        "session_index_next": session_index + 1,
                        "session_lifetime_sec": round(e.lifetime_sec, 2),
                    },
                )
                # Per MODULE_2_ARCHITECTURE.md §9: discard the in-flight
                # producer script. New session shouldn't pick up sentences
                # from the dead one. The on_recovery callback (typically
                # wired to ScriptIngestor.clear_all_segments) drops
                # marker bookkeeping in tandem.
                dropped = self._sentence_source.clear_queue()
                if dropped > 0:
                    logger.info(
                        "supervisor.producer_queue_cleared_on_recovery",
                        extra={"sentences_dropped": dropped, "prev_stream_id": e.prev_stream_id},
                    )
                if self._on_recovery is not None:
                    try:
                        self._on_recovery()
                    except Exception:
                        # on_recovery is best-effort cleanup; never let it
                        # break recovery itself.
                        logger.exception("supervisor.on_recovery_callback_failed")
                await self._teardown_current(end_reason=e.reason)
                if not getattr(self._cfg, "recover_on_session_death", True):
                    # Single-session mode (operator): wait on the one session; do
                    # NOT create a replacement when it dies. Stream goes dark —
                    # page the operator; resume needs a manual `kickstart -k m1`.
                    logger.error(
                        "supervisor.single_session_no_recreate",
                        extra={"prev_stream_id": e.prev_stream_id, "death_reason": e.reason},
                    )
                    from .notify import notify_operator
                    notify_operator(
                        "Repo Roast M1: session ended — auto-recovery is OFF",
                        f"recover_on_session_death=false; session {e.prev_stream_id} ended ({e.reason}). "
                        f"Stream is dark until a manual `kickstart -k m1`.",
                    )
                    break
                if self._external_producer_mode and e.reason == "idle_timeout":
                    logger.info(
                        "supervisor.external_producer_idle_timeout_recover",
                        extra={
                            "prev_stream_id": e.prev_stream_id,
                            "session_lifetime_sec": round(e.lifetime_sec, 2),
                            "session_index_next": session_index + 1,
                        },
                    )
                # Churn backoff — see the state-init comment above.
                if e.lifetime_sec < _CHURN_SHORT_SESSION_SEC:
                    consecutive_short_sessions += 1
                else:
                    consecutive_short_sessions = 0
                if consecutive_short_sessions >= _CHURN_BACKOFF_AFTER:
                    delay = min(
                        _CHURN_BACKOFF_BASE_SEC * (2 ** (consecutive_short_sessions - _CHURN_BACKOFF_AFTER)),
                        _CHURN_BACKOFF_MAX_SEC,
                    )
                    logger.warning(
                        "supervisor.churn_backoff",
                        extra={
                            "consecutive_short_sessions": consecutive_short_sessions,
                            "prev_lifetime_sec": round(e.lifetime_sec, 2),
                            "backoff_sec": delay,
                        },
                    )
                    if consecutive_short_sessions == _CHURN_BACKOFF_AFTER:
                        from .notify import notify_operator
                        notify_operator(
                            "Repo Roast M1: session churn — recreate backoff engaged",
                            f"{consecutive_short_sessions} consecutive sessions died in under "
                            f"{_CHURN_SHORT_SESSION_SEC / 60:.0f} min (last: {e.reason}). Backend likely "
                            f"mid-outage; delaying recreates ({delay:.0f}s, doubling to "
                            f"{_CHURN_BACKOFF_MAX_SEC / 60:.0f} min cap) instead of burning credits on churn.",
                        )
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=delay)
                        break  # stop fired during backoff → exit loop
                    except asyncio.TimeoutError:
                        pass
                session_index += 1
                continue

            # Returned normally → stop signal received during steady-state.
            if self._current is not None:
                await self._teardown_current(end_reason="supervisor_exit")
            break

    async def _open_session(self, session_index: int) -> None:
        """Create a session and bootstrap to status=streaming.

        Raises BootstrapTimeout if the session never reached streaming, or
        any feeder exception if the first append failed permanently.
        On any error path, the supervisor's `self._current` may still be set;
        the outer loop is responsible for calling `_teardown_current`.
        """
        stream_id = await self._client.create_text_stream_session(
            avatar_id=self._cfg.avatar_id,
            voice_id=self._cfg.voice_id,
            seed_text=self._cfg.seed_text,
        )
        session = Session.new(stream_id, max_session_time_sec=self._cfg.max_session_time_sec)
        session.bind_client(self._client)
        # Count the seed text on our side. The server has already received it
        # as part of the create call (service injects it into the Redis stream
        # at avatar_realtime_v3.py:431), so our cumulative counter must reflect it.
        from .pacing import estimate_audio_seconds
        session.cumulative_speech_seconds += estimate_audio_seconds(self._cfg.seed_text)
        session.bytes_pushed_by_us += len(self._cfg.seed_text.encode("utf-8"))

        await self._persistence.record_session_start(session, rotation_index=session_index)
        # Expose the session to the HTTP layer immediately. /current_hls still
        # returns 503 until status=streaming, so this is safe — but health
        # probes can see the in-flight session.
        self._current = session

        # Start the feeder before waiting for streaming. In external-producer
        # mode it stays paused; the long seed_text is the startup bridge.
        # In legacy placeholder mode, pre-streaming pacing is governed by
        # warmup_cap_sec (see pacing.decide).
        feeder = PlaceholderFeeder(session, self._sentences, self._cfg)
        if self._external_producer_mode:
            feeder.pause()
        feeder_task = asyncio.create_task(feeder.run(), name=f"feeder-{session.stream_id[:8]}")
        self._active_feeder = feeder
        self._active_feeder_task = feeder_task

        # Bootstrap poll, in parallel with the feeder. If the feeder fails
        # before bootstrap (e.g. first append returned a permanent 4xx),
        # surface that instead of the bootstrap-timeout.
        poller = StatusPoller(session, self._client, self._cfg)
        bootstrap_task = asyncio.create_task(
            poller.wait_for_streaming(),
            name=f"bootstrap-{session.stream_id[:8]}",
        )
        try:
            done, _pending = await asyncio.wait(
                {bootstrap_task, feeder_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if feeder_task in done and bootstrap_task not in done:
                # Feeder died before bootstrap finished — append failed permanently.
                bootstrap_task.cancel()
                await asyncio.gather(bootstrap_task, return_exceptions=True)
                exc = feeder_task.exception() or RuntimeError("feeder exited during bootstrap with no exception")
                self._active_feeder = None
                self._active_feeder_task = None
                raise exc
            # Bootstrap completed first (success or BootstrapTimeout).
            exc = bootstrap_task.exception()
            if exc is not None:
                feeder.stop()
                await asyncio.gather(feeder_task, return_exceptions=True)
                self._active_feeder = None
                self._active_feeder_task = None
                raise exc
        except BaseException:
            # Defensive: any unexpected error tears down both children.
            if not feeder_task.done():
                feeder.stop()
            if not bootstrap_task.done():
                bootstrap_task.cancel()
            await asyncio.gather(feeder_task, bootstrap_task, return_exceptions=True)
            raise

        self._hls_version += 1
        if self._external_producer_mode:
            feeder.pause()
        logger.info(
            "supervisor.session_ready",
            extra={
                "stream_id": session.stream_id,
                "hls_url": session.hls_url,
                "hls_version": self._hls_version,
                "warmup_sec": round(time.monotonic() - session.started_at_monotonic, 2),
                "preroll_speech_sec": round(session.cumulative_speech_seconds, 2),
                "preroll_appends": session.append_count,
            },
        )
        # Explicit, greppable Datadog join key. `stream_id` IS the id in the
        # `/v3/avatar-realtime/<id>/text` and `/words` paths — i.e. HeyGen's
        # realtime workflow id, the key their api_service/TTS/inference logs
        # are tagged by. Local logs otherwise surface it only as the
        # ambiguous "session_id" (which downstream consumers also use for the
        # HLS anchor), so naming it here makes the local↔Datadog correlation a
        # one-paste lookup instead of a username+time-window hunt.
        logger.info(
            "supervisor.heygen_realtime_workflow_id",
            extra={
                "realtime_workflow_id": session.stream_id,
                "datadog_join_key": session.stream_id,
                "avatar_realtime_path": f"/v3/avatar-realtime/{session.stream_id}",
            },
        )

    async def _run_until_terminal(self) -> None:
        """Run feeder + poller + audit until session dies or stop fires.

        Audit is NOT in the death-detection wait set — its failures must not
        kill the streaming session (see PHASE_3_DESIGN.md §4.4.1). Returns
        normally only on stop_task completion. Raises SessionDeath otherwise.
        """
        assert self._current is not None
        assert self._active_feeder is not None
        assert self._active_feeder_task is not None
        session = self._current

        poller = StatusPoller(session, self._client, self._cfg)
        audit = _PeriodicAudit(session, self._persistence, session_clock=self._session_clock)
        # Per MODULE_2_ARCHITECTURE.md §8.1: fires supervisor.corpus_fallback_alarm
        # at ERROR when placeholder-corpus fallback persists past the configured
        # threshold. Like audit, NOT in the death wait set.
        fallback_monitor = _FallbackMonitor(
            session,
            self._sentence_source,
            self._cfg.corpus_fallback_alarm_threshold_sec,
            suppress_alarm=lambda: self._external_producer_mode,
        )

        feeder = self._active_feeder
        feeder_task = self._active_feeder_task
        poller_task = asyncio.create_task(poller.run_steady(), name=f"poller-{session.stream_id[:8]}")
        audit_task = asyncio.create_task(audit.run(), name=f"audit-{session.stream_id[:8]}")
        fallback_task = asyncio.create_task(
            fallback_monitor.run(),
            name=f"fallback-monitor-{session.stream_id[:8]}",
        )
        stop_task = asyncio.create_task(self._stop.wait(), name="supervisor-stop")

        death: SessionDeath | None = None
        try:
            done, _pending = await asyncio.wait(
                {feeder_task, poller_task, stop_task},  # audit + fallback deliberately excluded
                return_when=asyncio.FIRST_COMPLETED,
            )

            if stop_task in done:
                # Clean stop. Fall through to finally, return normally.
                pass
            else:
                # A death-signal task ended → session is dead.
                death = self._classify_death(done, session)
        finally:
            # Tear down all five tasks. Audit's finally clause dumps the
            # in-memory fallback deque if it's non-empty.
            feeder.stop()
            for t in (feeder_task, poller_task, audit_task, fallback_task, stop_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(
                feeder_task, poller_task, audit_task, fallback_task, stop_task,
                return_exceptions=True,
            )
            self._active_feeder = None
            self._active_feeder_task = None

        if death is not None:
            raise death
        # Stop path: return normally.

    def _classify_death(self, done: set[asyncio.Task[object]], session: Session) -> SessionDeath:
        """Map the asyncio.wait result to a SessionDeath with diagnostic info.

        Prefer the poller signal when present (it carries `end_reason` from
        the server, which is more diagnostic than feeder's 410). Fall back
        to feeder's exception type when poller didn't fire.
        """

        def _build(signal: str, reason: str) -> SessionDeath:
            return SessionDeath(
                prev_stream_id=session.stream_id,
                prev_last_status=session.last_status,
                prev_end_reason=session.end_reason,
                signal=signal,
                reason=reason,
                lifetime_sec=session.age_sec(),
            )

        poller_done = next((t for t in done if t.get_name().startswith("poller-")), None)
        feeder_done = next((t for t in done if t.get_name().startswith("feeder-")), None)

        if poller_done is not None:
            exc = poller_done.exception()
            if exc is None:
                # Poller observed terminal status cleanly.
                return _build("poller_terminal", session.end_reason or session.last_status)
            if isinstance(exc, ApiError):
                return _build("poller_api_error", f"status={exc.status_code} code={exc.code}")
            return _build("poller_unexpected", f"{type(exc).__name__}: {str(exc)[:200]}")

        if feeder_done is not None:
            exc = feeder_done.exception()
            if isinstance(exc, ApiError):
                if exc.status_code == 410:
                    return _build("feeder_api_error", "input_closed")
                if exc.status_code == 404:
                    return _build("feeder_api_error", "session_not_found")
                return _build("feeder_api_error", f"status={exc.status_code} code={exc.code}")
            if isinstance(exc, TransientError):
                return _build("feeder_transient_exhausted", str(exc)[:200])
            if exc is None:
                return _build("feeder_unexpected", "exited_without_exception")
            return _build("feeder_unexpected", f"{type(exc).__name__}: {str(exc)[:200]}")

        # Defensive: a non-stop task is in `done` but it's neither feeder
        # nor poller. Shouldn't happen since audit is excluded from the
        # wait set; if it does, treat as unrecoverable mystery.
        return _build("unknown", "no_known_task_in_done_set")

    async def _teardown_current(self, end_reason: str) -> None:
        if self._current is None:
            return
        session = self._current
        # Tell canary we're done so the server-side workflow finalizes
        # promptly. Dedicated queue sessions can otherwise live a long time.
        # Three teardown shapes:
        #   - streaming session, clean stop: append_text("", final=True) is
        #     preferred so buffered audio can play out. /cancel is the
        #     fallback if final doesn't take the session terminal.
        #   - pending session (no HLS yet / never reached streaming): skip
        #     final entirely. The /text endpoint may not accept appends
        #     while pending, and there's no audio to flush. Go straight to
        #     /cancel.
        #   - session whose feeder already sent final=True earlier (idle
        #     timeout, etc.): skip everything, just record the end.
        triggers_cleanup = end_reason in (
            "supervisor_exit",
            "supervisor_cancelled",
            "bootstrap_timeout",
        )
        if triggers_cleanup and not session.finalized:
            session_is_pending = (
                session.last_status != "streaming"
                or session.hls_url is None
            )
            if session_is_pending:
                # Pending session: skip final, go straight to /cancel so the
                # server-side workflow releases the canary slot immediately.
                # This is the path that Ctrl-C during bootstrap takes.
                try:
                    cancelled = await asyncio.wait_for(session.cancel(), timeout=5.0)
                    logger.info(
                        "supervisor.teardown_cancel_sent",
                        extra={
                            "stream_id": session.stream_id,
                            "end_reason": end_reason,
                            "cancelled": cancelled,
                            "session_was_pending": True,
                            "last_status": session.last_status,
                        },
                    )
                except Exception as e:
                    logger.warning(
                        "supervisor.teardown_cancel_failed",
                        extra={
                            "stream_id": session.stream_id,
                            "end_reason": end_reason,
                            "session_was_pending": True,
                            "last_status": session.last_status,
                            "error_type": type(e).__name__,
                            "error": str(e),
                        },
                    )
            else:
                # Streaming session: final first, /cancel as fallback if final
                # didn't take terminal within the grace window.
                final_sent = False
                final_terminal = False
                try:
                    await asyncio.wait_for(
                        session.append_text("", final=True),
                        timeout=3.0,
                    )
                    final_sent = True
                    logger.info(
                        "supervisor.teardown_final_sent",
                        extra={"stream_id": session.stream_id, "end_reason": end_reason},
                    )
                except Exception as e:
                    logger.warning(
                        "supervisor.teardown_final_failed",
                        extra={
                            "stream_id": session.stream_id,
                            "end_reason": end_reason,
                            "error_type": type(e).__name__,
                            "error": str(e),
                        },
                    )
                if final_sent:
                    final_terminal = await self._wait_for_teardown_terminal_status(
                        session,
                        timeout_sec=_TEARDOWN_FINAL_GRACE_SEC,
                    )
                if not final_sent or not final_terminal:
                    try:
                        cancelled = await asyncio.wait_for(session.cancel(), timeout=5.0)
                        logger.info(
                            "supervisor.teardown_cancel_sent",
                            extra={
                                "stream_id": session.stream_id,
                                "end_reason": end_reason,
                                "cancelled": cancelled,
                                "session_was_pending": False,
                            },
                        )
                    except Exception as e:
                        logger.warning(
                            "supervisor.teardown_cancel_failed",
                            extra={
                                "stream_id": session.stream_id,
                                "end_reason": end_reason,
                                "session_was_pending": False,
                                "error_type": type(e).__name__,
                                "error": str(e),
                            },
                        )
        try:
            await self._persistence.record_session_end(session, end_reason=end_reason)
        except Exception:
            # Persistence failure must not block recovery. Log and continue.
            logger.exception("supervisor.teardown_persistence_failed", extra={"stream_id": session.stream_id})
        logger.info(
            "supervisor.session_end",
            extra={
                "stream_id": session.stream_id,
                "end_reason": end_reason,
                "last_status": session.last_status,
                "lifetime_sec": round(session.age_sec(), 2),
                "total_appends": session.append_count,
                "total_bytes_pushed": session.bytes_pushed_by_us,
                "total_speech_sec": round(session.cumulative_speech_seconds, 2),
            },
        )
        self._current = None

    async def _wait_for_teardown_terminal_status(self, session: Session, *, timeout_sec: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_sec)
        while time.monotonic() < deadline:
            try:
                status = await self._client.get_session_status(session.stream_id)
            except Exception as e:  # noqa: BLE001 - cleanup must keep moving
                logger.warning(
                    "supervisor.teardown_status_check_failed",
                    extra={
                        "stream_id": session.stream_id,
                        "error_type": type(e).__name__,
                        "error": str(e),
                    },
                )
                return False
            session.observe_status(
                status.status,
                hls_url=status.hls_url,
                error_message=status.error_message,
                end_reason=status.end_reason,
            )
            if status.status in _TERMINAL_SESSION_STATUSES:
                logger.info(
                    "supervisor.teardown_terminal_observed",
                    extra={
                        "stream_id": session.stream_id,
                        "status": status.status,
                        "end_reason": status.end_reason,
                    },
                )
                return True
            await asyncio.sleep(min(_TEARDOWN_FINAL_POLL_SEC, max(0.0, deadline - time.monotonic())))
        logger.info(
            "supervisor.teardown_final_grace_expired",
            extra={"stream_id": session.stream_id, "timeout_sec": timeout_sec},
        )
        return False


class _PeriodicAudit:
    """Emits a `supervisor.audit` INFO line every 60s and persists counters
    to SQLite. Fail-soft on persistence errors: stdout audit always fires,
    SQLite failures land in an in-memory deque that gets dumped to stderr
    at shutdown. See PHASE_3_DESIGN.md §4.4.1.
    """

    _INTERVAL_SEC = 60.0

    def __init__(self, session: Session, persistence: Persistence, session_clock: SessionClock | None = None):
        self._session = session
        self._persistence = persistence
        self._session_clock = session_clock
        self._stop = asyncio.Event()
        # Bounded ring buffer of audit events that we couldn't persist.
        # Dumped to stderr on shutdown so the operator has a record of
        # what was missed.
        self._fallback: deque[dict[str, object]] = deque(maxlen=_AUDIT_INMEM_BUFFER_SIZE)
        self._persistence_healthy = True

    async def run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self._INTERVAL_SEC)
                    return
                except asyncio.TimeoutError:
                    pass

                # Report the REAL player_backlog runway (same calc as the push
                # gate + /healthz) when a session clock is wired; fall back to the
                # legacy wall estimate otherwise. A runway calc error must never
                # kill the audit line.
                runway_val = round(self._session.runway_sec(), 2)
                runway_src = "producer_estimate"
                if self._session_clock is not None:
                    try:
                        snap = direct_runway_snapshot(self._session, self._session_clock)
                        runway_val = snap["runway_sec"]
                        runway_src = snap["runway_clock_source"]
                    except Exception:  # noqa: BLE001 — audit must never crash on a runway calc
                        pass
                event: dict[str, object] = {
                    "stream_id": self._session.stream_id,
                    "status": self._session.last_status,
                    "age_sec": round(self._session.age_sec(), 1),
                    "runway_sec": runway_val,
                    "runway_clock_source": runway_src,
                    "appends": self._session.append_count,
                    "bytes_pushed": self._session.bytes_pushed_by_us,
                    "server_buffered_bytes": self._session.last_server_buffered_bytes,
                    "byte_drift": self._session.last_server_buffered_bytes - self._session.bytes_pushed_by_us,
                }
                # Stdout is the primary audit trail and not gated on SQLite health.
                logger.info("supervisor.audit", extra=event)

                # SQLite side, fail-soft.
                try:
                    await self._persistence.update_counters(self._session)
                    await self._persistence.append_status(self._session)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if self._persistence_healthy:
                        # Log once per healthy → unhealthy transition.
                        # Subsequent failures within the same outage are silent
                        # on stdout but still go into the fallback deque.
                        logger.error(
                            "supervisor.audit_failed",
                            extra={
                                "stream_id": self._session.stream_id,
                                "error_type": type(e).__name__,
                                "error": str(e)[:200],
                            },
                        )
                        self._persistence_healthy = False
                    self._fallback.append({**event, "fallback_ts": time.time()})
                else:
                    if not self._persistence_healthy:
                        logger.info(
                            "supervisor.audit_recovered",
                            extra={
                                "stream_id": self._session.stream_id,
                                "fallback_buffered_events": len(self._fallback),
                            },
                        )
                        self._persistence_healthy = True
        except asyncio.CancelledError:
            # Graceful cancellation — fall through to finally to dump.
            pass
        finally:
            self._dump_fallback_to_stderr()

    def _dump_fallback_to_stderr(self) -> None:
        """One JSON line per missed audit event, framed by a clear header so
        an operator scanning stderr sees the gap immediately. Not a write-ahead
        log — the deque is bounded and is the record-of-what-was-missed, not
        a recovery mechanism for SQLite."""
        if not self._fallback:
            return
        try:
            sys.stderr.write(
                f"\n--- _PeriodicAudit in-memory fallback for {self._session.stream_id}: "
                f"{len(self._fallback)} missed audit events ---\n"
            )
            for event in self._fallback:
                sys.stderr.write(json.dumps(event, default=str) + "\n")
            sys.stderr.write("--- end fallback dump ---\n")
            sys.stderr.flush()
        except Exception:
            # Last-resort: stderr unavailable. Nothing we can do; don't crash.
            pass


class _FallbackMonitor:
    """Watches the SentenceSource for prolonged placeholder-corpus fallback
    periods. Emits supervisor.corpus_fallback_alarm at ERROR when fallback
    persists past `max_age_sec`. Emits supervisor.producer_queue_resumed at
    INFO when an alarm-fired episode ends (Module 2 caught back up).

    One alarm per episode (a transition out of fallback resets the flag).
    Like _PeriodicAudit, this task is NOT in the supervisor's death-detection
    wait set — its failure must never kill a streaming session. See
    MODULE_2_ARCHITECTURE.md §8.1.
    """

    _CHECK_INTERVAL_SEC = 5.0

    def __init__(
        self,
        session: Session,
        sentence_source: SentenceSource,
        max_age_sec: float,
        *,
        suppress_alarm: Callable[[], bool] | None = None,
    ):
        self._session = session
        self._source = sentence_source
        self._max_age_sec = max_age_sec
        self._suppress_alarm = suppress_alarm
        self._stop = asyncio.Event()

        # Tracks the start of the current fallback episode independently of
        # SentenceSource.last_source_changed_at — that field resets the moment
        # we flip back to producer_queue, which would zero out our duration
        # before the resumed-log line runs. By holding our own timestamp we
        # can log the full fallback duration on transition.
        self._fallback_started_at: float | None = None
        self._alarm_fired_this_episode = False

    async def run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self._CHECK_INTERVAL_SEC)
                    return
                except asyncio.TimeoutError:
                    pass
                self._tick()
        except asyncio.CancelledError:
            pass

    def _tick(self) -> None:
        current = self._source.last_source
        now = time.monotonic()

        if self._suppress_alarm is not None and self._suppress_alarm():
            self._fallback_started_at = None
            self._alarm_fired_this_episode = False
            return

        if current == SOURCE_PLACEHOLDER_FALLBACK:
            if self._fallback_started_at is None:
                # Just transitioned into fallback. Don't alarm immediately —
                # a 1–2s blip while the producer regenerates is normal.
                self._fallback_started_at = now
                return
            age = now - self._fallback_started_at
            if age >= self._max_age_sec and not self._alarm_fired_this_episode:
                logger.error(
                    "supervisor.corpus_fallback_alarm",
                    extra={
                        "stream_id": self._session.stream_id,
                        "fallback_age_sec": round(age, 2),
                        "threshold_sec": self._max_age_sec,
                    },
                )
                self._alarm_fired_this_episode = True
            return

        # current == SOURCE_PRODUCER_QUEUE
        if self._fallback_started_at is not None:
            duration = now - self._fallback_started_at
            if self._alarm_fired_this_episode:
                logger.info(
                    "supervisor.producer_queue_resumed",
                    extra={
                        "stream_id": self._session.stream_id,
                        "last_fallback_duration_sec": round(duration, 2),
                    },
                )
            self._fallback_started_at = None
            self._alarm_fired_this_episode = False
