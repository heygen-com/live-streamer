"""PlaceholderFeeder — pushes placeholder corpus sentences paced by the runway estimator.

One feeder per active session. Runs until cancelled by the supervisor or the
session is finalized.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Iterator

from .client import ApiError, TransientError
from .config import Config
from .pacing import build_batch, decide
from .session import Session


logger = logging.getLogger(__name__)

class PlaceholderFeeder:
    """Loops: read runway → decide push/wait → execute → repeat.

    The feeder never throws upward on transient append failures — `ApiClient`
    has already retried. A persistent failure (ApiError) propagates so the
    supervisor can treat the session as dead and rotate / recover.
    """

    def __init__(self, session: Session, sentences: Iterator[str], cfg: Config):
        self._session = session
        self._sentences = sentences
        self._cfg = cfg
        self._stop = asyncio.Event()
        self._paused = asyncio.Event()
        self._bootstrap_continuation_sent = False

    def stop(self) -> None:
        self._stop.set()

    def pause(self) -> None:
        self._paused.set()
        logger.info("feeder.paused", extra={"stream_id": self._session.stream_id})

    def resume(self) -> None:
        self._paused.clear()
        logger.info("feeder.resumed", extra={"stream_id": self._session.stream_id})

    async def run(self) -> None:
        logger.info("feeder.start", extra={"stream_id": self._session.stream_id})
        try:
            while not self._stop.is_set() and not self._session.finalized:
                if self._paused.is_set():
                    if self._should_send_bootstrap_continuation():
                        await self._append_bootstrap_continuation_text()
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=0.25)
                        break
                    except asyncio.TimeoutError:
                        continue

                now_mono = time.monotonic()
                runway = self._session.runway_sec(now_mono)
                streaming = self._session.last_status == "streaming"
                silent_for_sec = now_mono - self._session.last_push_at_monotonic
                decision = decide(
                    runway=runway,
                    streaming=streaming,
                    cfg=self._cfg,
                    silent_for_sec=silent_for_sec,
                )

                if decision.action == "push":
                    await self._append_next_batch()

                # Sleep gates both branches. Using wait_for on _stop means a
                # cancel from the supervisor wakes us within ~ms instead of
                # waiting out the full sleep — important for fast rotation.
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=decision.sleep_sec)
                    # _stop was set — exit cleanly.
                    break
                except asyncio.TimeoutError:
                    pass
        finally:
            logger.info(
                "feeder.stop",
                extra={
                    "stream_id": self._session.stream_id,
                    "append_count": self._session.append_count,
                    "cumulative_speech_seconds": round(self._session.cumulative_speech_seconds, 2),
                },
            )

    def _should_send_bootstrap_continuation(self) -> bool:
        """One extra seed fragment while HLS is still pending.

        External-producer mode still means M1 owns no speech after streaming.
        During bootstrap, though, showrunner cannot push yet because M1 has no
        HLS-ready session. This one-shot continuation keeps the producer idle
        timer alive during unusually slow HLS warmup without becoming a general
        keepalive loop.
        """
        if self._bootstrap_continuation_sent:
            return False
        if self._session.last_status == "streaming":
            return False
        text = getattr(self._cfg, "bootstrap_continuation_text", "")
        if not text or not text.strip():
            return False
        silence_sec = time.monotonic() - self._session.last_push_at_monotonic
        threshold = float(getattr(self._cfg, "bootstrap_continuation_silence_sec", 20.0))
        return silence_sec >= threshold

    async def _append_bootstrap_continuation_text(self) -> None:
        try:
            text = self._cfg.bootstrap_continuation_text
            await self._session.append_text(text)
            self._bootstrap_continuation_sent = True
            logger.info(
                "feeder.bootstrap_continuation_sent",
                extra={
                    "stream_id": self._session.stream_id,
                    "text_chars": len(text),
                },
            )
        except ApiError as e:
            logger.error(
                "feeder.bootstrap_continuation.api_error",
                extra={
                    "stream_id": self._session.stream_id,
                    "code": e.code,
                    "status": e.status_code,
                    "api_message": e.message,
                },
            )
            raise
        except TransientError as e:
            logger.error(
                "feeder.bootstrap_continuation.transient_giveup",
                extra={"stream_id": self._session.stream_id, "error": str(e)},
            )
            raise

    async def _append_next_batch(self) -> None:
        batch = build_batch(lambda: next(self._sentences))
        try:
            await self._session.append_text(batch)
        except ApiError as e:
            # Permanent (4xx) — usually means session is dead / closed.
            logger.error(
                "feeder.append.api_error",
                extra={
                    "stream_id": self._session.stream_id,
                    "code": e.code,
                    "status": e.status_code,
                    "api_message": e.message,
                },
            )
            raise
        except TransientError as e:
            logger.error(
                "feeder.append.transient_giveup",
                extra={"stream_id": self._session.stream_id, "error": str(e)},
            )
            raise
