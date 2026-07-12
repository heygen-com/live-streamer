"""Boot Module 1's HTTP surface without creating a live HeyGen session.

Use when HeyGen API credit is exhausted but you still want to exercise
the Module 3 integration end-to-end (activity HTML + /activity/segments
SSE + /activity/screenshot caching + POST /producer/marker_fired).

The supervisor and producer-queue endpoints are stubbed — anything that
would require a streaming HeyGen session returns 503. The activity-screen
path doesn't need a live session, so /activity/* works fully.

Usage (from stream_orchestrator/):
    uv run python -m tools.demo_no_heygen

Then in another terminal, simulate Module 2's marker_fired events:
    curl -X POST http://127.0.0.1:8765/producer/marker_fired -H 'content-type: application/json' \\
         -d '{"marker_type":"SEG_START","payload":"astral-sh/ruff","repo_url":"https://github.com/astral-sh/ruff","segment_id":"demo-1"}'
"""

from __future__ import annotations

import asyncio
import signal
import sys
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from stream_orchestrator import config as config_module
from stream_orchestrator import logging_setup
from stream_orchestrator.activity_state import ActivityState
from stream_orchestrator.http_server import build_app
from stream_orchestrator.session_clock import SessionClock


class _StubSentenceSource:
    """Minimal stub. /producer/append + /producer/runway will both
    return non-streaming responses since there's no real session, but
    they don't crash."""
    last_source = "none"
    def last_source_age_sec(self) -> float: return 0.0
    def queue_depth(self) -> int: return 0


class _StubIngestor:
    def ingest(self, **kwargs): raise RuntimeError("no session in demo mode")
    def clear_all_segments(self) -> None: pass


class _StubSupervisor:
    """Pretends to be a SessionSupervisor with no session. Activity-screen
    endpoints don't touch this; producer endpoints all early-out on
    `current_session is None`."""
    current_session = None
    hls_version = 0
    uptime_sec = 0.0
    external_producer_mode = False
    sentence_source = _StubSentenceSource()

    def __init__(self):
        # http_server's SSE generator reads supervisor._stop in some
        # paths. Provide an event that fires on local demo shutdown.
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    def set_external_producer_mode(self, enabled: bool) -> None:
        self.external_producer_mode = enabled


async def _amain() -> int:
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(project_root / ".env", override=False)

    cfg = config_module.load()
    logging_setup.setup(cfg.log_dir, level=cfg.log_level)

    activity_state = ActivityState()
    session_clock = SessionClock()
    supervisor = _StubSupervisor()
    app = build_app(supervisor, _StubIngestor(), cfg, activity_state, session_clock)

    server_cfg = uvicorn.Config(
        app, host=cfg.wrapper_server_host, port=cfg.wrapper_server_port,
        log_level="warning", access_log=False, lifespan="on",
    )
    server = uvicorn.Server(server_cfg)
    print(f"\n=== demo_no_heygen up on http://{cfg.wrapper_server_host}:{cfg.wrapper_server_port}/ ===")
    print(f"=== activity screen at:    http://{cfg.wrapper_server_host}:{cfg.wrapper_server_port}/activity ===")
    print(f"=== POST markers to:       http://{cfg.wrapper_server_host}:{cfg.wrapper_server_port}/producer/marker_fired\n")

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda s=sig: _initiate_shutdown(s, supervisor, server))
        except NotImplementedError:
            signal.signal(sig, lambda *_: _initiate_shutdown(sig, supervisor, server))

    await server.serve()
    return 0


def _initiate_shutdown(_sig: signal.Signals, supervisor: _StubSupervisor, server: uvicorn.Server) -> None:
    supervisor.stop()
    server.should_exit = True


if __name__ == "__main__":
    sys.exit(asyncio.run(_amain()))
