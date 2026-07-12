"""Entrypoint — `python -m stream_orchestrator`.

Wires the config, logger, client, corpus, persistence layer, supervisor, and
HTTP server together. Phase 1 lifecycle: open one session, run feeder + poller
until session ends or SIGINT, then exit.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from . import config as config_module
from . import logging_setup
from .activity_state import ActivityState
from .client import ApiClient
from .corpus import load_corpus, sentence_iterator
from .http_server import build_app
from .obslog import ObsLog
from .pacing_v2 import RegimeTracker
from .persistence import Persistence
from .producer_queue import ScriptIngestor, SentenceSource
from .sampler import run_sampler
from .session_clock import SessionClock
from .starvation_watchdog import StarvationWatchdog  # noqa: F401 — disabled 2026-06-04, kept for one-line re-enable
from .supervisor import SessionSupervisor


logger = logging.getLogger("stream_orchestrator")


async def _amain(config_path: Path | None = None) -> int:
    # Load .env from the project root if present. Real-shell env vars win,
    # so a developer can override .env with `HEYGEN_API_KEY=... python -m ...`
    # without editing the file.
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(project_root / ".env", override=False)

    cfg = config_module.load(config_path)
    logging_setup.setup(cfg.log_dir, level=cfg.log_level)

    logger.info(
        "boot",
        extra={
            "api_base_url": cfg.api_base_url,
            "avatar_id": cfg.avatar_id,
            "voice_id": cfg.voice_id,
            "wrapper_server_host": cfg.wrapper_server_host,
            "wrapper_server_port": cfg.wrapper_server_port,
            "max_session_time_sec": cfg.max_session_time_sec,
            "target_low_sec": cfg.target_low_sec,
            "target_high_sec": cfg.target_high_sec,
            "warmup_cap_sec": cfg.warmup_cap_sec,
            "max_silent_sec": cfg.max_silent_sec,
            "max_consecutive_bootstrap_failures": cfg.max_consecutive_bootstrap_failures,
            "corpus_fallback_alarm_threshold_sec": cfg.corpus_fallback_alarm_threshold_sec,
            "external_producer_mode_on_start": cfg.external_producer_mode_on_start,
            "recover_on_session_death": cfg.recover_on_session_death,
            "starvation_watchdog": "disabled",  # 2026-06-04: not started (see watchdog_task=None below)
            "activity_cache_dir": str(cfg.activity_cache_dir),
            "log_dir": str(cfg.log_dir),
            "log_level": cfg.log_level,
        },
    )

    paragraphs = load_corpus(cfg.placeholder_corpus_path)
    corpus_iter = sentence_iterator(paragraphs)

    # Module 2 contract: the feeder reads from a SentenceSource that prefers
    # the producer queue and falls back to the placeholder corpus. The
    # ingestor exposes the producer-push side to /producer/append.
    # See MODULE_2_ARCHITECTURE.md §2.
    sentence_source = SentenceSource(corpus_iter=corpus_iter)
    ingestor = ScriptIngestor(sentence_source)

    # Observability store (docs/OBSERVABILITY_DESIGN.md §3): lives in the
    # repo-level state/ next to the showrunner's stores, NOT M1's private
    # state.db. open() also reads + clears the restart-cause flag written by
    # restart-stack.sh and crash-finalizes any orphan session_summary row.
    repo_state = cfg.project_root.parent / "state"
    obslog = ObsLog(repo_state / "observability.sqlite", flag_path=repo_state / "planned_restart.flag")
    await obslog.open()

    persistence = Persistence(cfg.state_db_path, obslog=obslog)
    await persistence.open()

    async with ApiClient(cfg.api_base_url, cfg.api_key) as client:
        # Audio-anchor surface (path A timing). Wrapper POSTs the latest
        # video→wall-clock calibration here; Module 2 word_tracker subscribes
        # via /producer/session_clock SSE for marker-fire scheduling. Created
        # before the supervisor so the per-session audit task can read the
        # player clock for its runway_sec (same player_backlog calc as the push
        # gate + /healthz).
        session_clock = SessionClock()

        supervisor = SessionSupervisor(
            cfg,
            client,
            sentence_source,
            persistence,
            # On SessionDeath, drop in-flight script markers in tandem with the
            # supervisor clearing the sentence queue. Matches §9's
            # "discard in-flight" recovery semantics.
            on_recovery=ingestor.clear_all_segments,
            session_clock=session_clock,
        )
        # Module 3 integration surface. ActivityState buffers the most
        # recent SEG_START/SEG_END marker and broadcasts to
        # /activity/segments SSE subscribers. Module 2 POSTs into
        # /producer/marker_fired which writes here.
        activity_state = ActivityState()

        # Pacing v2 SHADOW (PACING_REDESIGN.md): the regime tracker runs
        # alongside the live gates, logging what it WOULD decide. Behavior
        # changes only when a future pacing_v2_enabled config flag flips.
        pacing_tracker = RegimeTracker()

        app = build_app(
            supervisor, ingestor, cfg, activity_state, session_clock,
            obslog=obslog, pacing_tracker=pacing_tracker,
        )

        server_cfg = uvicorn.Config(
            app,
            host=cfg.wrapper_server_host,
            port=cfg.wrapper_server_port,
            log_level="warning",     # we own our log format; uvicorn's stays muted
            access_log=False,
            lifespan="on",
        )
        server = uvicorn.Server(server_cfg)

        # SIGINT / SIGTERM handlers — graceful stop. The supervisor's stop()
        # cancels its child tasks; uvicorn's server.should_exit drains
        # in-flight HTTP requests.
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, lambda s=sig: _initiate_shutdown(s, supervisor, server))
            except NotImplementedError:
                # Windows-only fallback; we're on Linux per the user's setup
                # but keep the guard so dev on macOS doesn't crash at boot.
                signal.signal(sig, lambda *_: _initiate_shutdown(sig, supervisor, server))

        # Bind the HTTP server BEFORE starting the supervisor. If the bind
        # fails (port in use, permission denied, etc.) we abort here without
        # ever calling POST /v3/avatar-realtime — otherwise we'd leak orphaned
        # canary sessions on every failed startup.
        srv_task = asyncio.create_task(server.serve(), name="uvicorn")
        bind_ok = await _wait_for_server_bound(server, srv_task, timeout_sec=10.0)
        if not bind_ok:
            # serve() has already logged the bind error. Drain the task so the
            # exception isn't swallowed, then exit cleanly.
            await asyncio.gather(srv_task, return_exceptions=True)
            await persistence.close()
            await obslog.close()
            return 1

        # Bind succeeded — safe to start the supervisor.
        sup_task = asyncio.create_task(supervisor.run(), name="supervisor")

        # Flight recorder (Phase 2, OBSERVABILITY_DESIGN.md §3.2): samples the
        # player clock / runway into observability.sqlite every ~10 s and emits
        # stall-transition events. Same stop event as the SSE generators.
        sampler_task = asyncio.create_task(
            run_sampler(
                supervisor, session_clock, obslog, supervisor._stop,  # noqa: SLF001
                pacing_tracker=pacing_tracker,
            ),
            name="obs-sampler",
        )

        # Starvation watchdog DISABLED 2026-06-04 (operator decision). It used to
        # finalize a session whose playback froze >12s — which made the supervisor
        # ROTATE to a NEW session. But we run ONE long-lived session and idle is
        # effectively unlimited, so a feed-gap freeze SELF-RECOVERS the instant the
        # producer pushes again (verified: 0 idle_timeout ends; the player thaws
        # when text resumes). The 12s kill was converting recoverable brief freezes
        # into ~46s cold rotations and spawning new sessions we didn't want — we'd
        # rather wait out a stall on the single session. GENUINE death is still
        # recovered (you can't "wait" for a session HeyGen has actually ended): the
        # poller rotates on terminal status, and Session.remote_gone rotates on a
        # 404. To re-enable, uncomment the block below + restore watchdog_task in
        # the `finally` cleanup.
        # watchdog = StarvationWatchdog.from_env(
        #     supervisor=supervisor,
        #     session_clock=session_clock,
        #     stop_event=supervisor._stop,  # noqa: SLF001 — same pattern as the SSE generators
        # )
        # watchdog_task = asyncio.create_task(watchdog.run(), name="starvation-watchdog")
        watchdog_task = None
        # 2026-06-04: track whether the daemon is exiting because a core task
        # FAILED (vs a clean shutdown). On a terminal bootstrap failure
        # (e.g. a HeyGen provisioning outage) the supervisor task raises; we
        # must exit NON-ZERO so a launchd KeepAlive (SuccessfulExit=false)
        # actually respawns M1 until HeyGen recovers. Previously this path
        # logged the error then `return 0`, which read as a clean exit and was
        # never respawned.
        exit_code = 0
        try:
            done, pending = await asyncio.wait({sup_task, srv_task}, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                if t.cancelled():
                    continue
                exc = t.exception()
                if exc is not None:
                    logger.error(
                        "main.task_failed",
                        extra={"task": t.get_name(), "error_type": type(exc).__name__, "error": str(exc)},
                        exc_info=exc,
                    )
                    exit_code = 1
        finally:
            supervisor.stop()
            server.should_exit = True
            if not sup_task.done():
                sup_task.cancel()
            if watchdog_task is not None and not watchdog_task.done():
                watchdog_task.cancel()
            if not sampler_task.done():
                sampler_task.cancel()
            _shutdown_tasks = [sup_task, sampler_task] + ([watchdog_task] if watchdog_task is not None else [])
            await asyncio.gather(*_shutdown_tasks, return_exceptions=True)
            await _drain_server_task(server, srv_task, timeout_sec=10.0)
            await persistence.close()
            await obslog.close()

    logger.info("shutdown.complete", extra={"exit_code": exit_code})
    return exit_code


def _initiate_shutdown(sig: signal.Signals, supervisor: SessionSupervisor, server: uvicorn.Server) -> None:
    logger.info("signal.received", extra={"signal": sig.name})
    supervisor.stop()
    server.should_exit = True


async def _wait_for_server_bound(server: uvicorn.Server, srv_task: asyncio.Task[None], timeout_sec: float) -> bool:
    """Wait until uvicorn flips `server.started=True` (bind succeeded) OR
    until `srv_task` exits (bind failed). Returns True iff the bind succeeded.

    Polling is fine here — uvicorn sets `started` once per lifetime and we
    only watch for a few hundred milliseconds in the happy path. uvicorn 0.30+
    exposes `started` as a public attribute for exactly this purpose.
    """
    deadline = asyncio.get_event_loop().time() + timeout_sec
    while True:
        if server.started:
            return True
        if srv_task.done():
            # serve() returned without ever setting started — bind failed.
            exc = srv_task.exception()
            if exc is not None:
                logger.error(
                    "main.server_bind_failed",
                    extra={"error_type": type(exc).__name__, "error": str(exc)},
                )
            else:
                logger.error("main.server_exited_before_started")
            return False
        if asyncio.get_event_loop().time() > deadline:
            logger.error("main.server_bind_timeout", extra={"timeout_sec": timeout_sec})
            server.should_exit = True
            srv_task.cancel()
            return False
        await asyncio.sleep(0.05)


async def _drain_server_task(server: uvicorn.Server, srv_task: asyncio.Task[None], timeout_sec: float) -> None:
    """Let uvicorn observe `should_exit` and close streaming responses.

    Directly cancelling `server.serve()` while SSE responses are alive makes
    Starlette log noisy `CancelledError` tracebacks. Cancellation remains the
    fallback if uvicorn does not exit inside the bounded grace window.
    """
    if srv_task.done():
        await asyncio.gather(srv_task, return_exceptions=True)
        return
    server.should_exit = True
    try:
        await asyncio.wait_for(asyncio.shield(srv_task), timeout=timeout_sec)
    except asyncio.TimeoutError:
        logger.warning("main.server_shutdown_timeout", extra={"timeout_sec": timeout_sec})
        srv_task.cancel()
        await asyncio.gather(srv_task, return_exceptions=True)


def main() -> int:
    # Allow `python -m stream_orchestrator path/to/config.toml` as an override.
    config_path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    try:
        return asyncio.run(_amain(config_path))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
