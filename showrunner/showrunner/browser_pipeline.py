"""Event-driven browser action pipeline."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterable, Callable

from .browser_director import BrowserDirector, DirectorAction, choose_cookie_dismiss_target, choose_overlay_dismiss_target
from .browser_executor import BrowserActionError, BrowserExecutor
from .cue_events import cue_event_from_marker
from .cues import PAGE_CHANGING_OPS, BrowserCue, CuePayloadError
from .event_log import EventLog
from .events import EventType, StreamEvent


logger = logging.getLogger(__name__)


def _coerce_ms(value: object) -> float | None:
    """Best-effort coerce a wall-clock-ms field to float; None if absent/bad."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class BrowserPipeline:
    """Consumes marker events and executes browser cues.

    The event source can be Module 1's `/activity/segments` SSE, a test
    generator, or later the showrunner's internal event bus.
    """

    def __init__(
        self,
        *,
        executor: BrowserExecutor,
        event_log: EventLog | None = None,
        director: BrowserDirector | None = None,
        auto_dismiss_cookies: bool = True,
        on_debug_event: Callable[[StreamEvent], None] | None = None,
        max_cue_lag_ms: float = 2500.0,
        post_nav_cue_lag_ms: float = 8000.0,
        post_nav_grace_sec: float = 12.0,
        cue_log=None,
    ):
        self._executor = executor
        self._event_log = event_log
        self._cue_log = cue_log
        self._director = director or BrowserDirector()
        self._auto_dismiss_cookies = auto_dismiss_cookies
        self._blocked_segments: set[str] = set()
        self._on_debug_event = on_debug_event
        # Freshness cap (2026-05-31): only a HIGH threshold, to catch pathological
        # serial-backlog bursts. A NON-page-changing cue this far behind its
        # spoken word is skipped (recorded + logged), so a runaway backlog can't
        # cascade the cursor seconds behind the audio. Page-changing cues are
        # NEVER skipped. The primary backlog fix is the faster cue cursor.
        self._max_cue_lag_ms = float(max_cue_lag_ms)
        # Post-navigation grace (2026-06-01, FIX 1 #2): a full-page GitHub load
        # takes 2-7s under live load, so the FIRST point cue after a page change
        # legitimately arrives late — at the 2.5s cap it insta-skips and the
        # cursor points at nothing while the host names the new page's receipts
        # (cue_skipped_stale ×3 in the 15:32 run). For `post_nav_grace_sec` after
        # any page-changing op, raise the skip threshold to `post_nav_cue_lag_ms`
        # so that first cursor move still lands instead of being dropped.
        self._post_nav_cue_lag_ms = float(post_nav_cue_lag_ms)
        self._post_nav_grace_sec = float(post_nav_grace_sec)
        self._last_page_change_mono: float | None = None

    async def run(self, events: AsyncIterable[dict]) -> None:
        async for event in events:
            # INVARIANT: a cue failure is COSMETIC — it must never stop the
            # pipeline (which would freeze the cursor for the rest of the run
            # while audio keeps playing). `handle_event` already catches the
            # expected cue errors; this is the last-resort guard for anything
            # unexpected (a raw Playwright error, an overlay eval blowing up).
            # Log and move to the next marker; the show goes on.
            try:
                await self.handle_event(event)
            except Exception as e:  # noqa: BLE001 - cosmetic: never kill the pipeline
                logger.warning(
                    "browser_pipeline.handle_event_crashed error=%s",
                    f"{type(e).__name__}: {e}"[:200],
                )

    async def handle_event(self, event: dict) -> bool:
        try:
            cue_event = cue_event_from_marker(event)
        except CuePayloadError as e:
            self._append(
                StreamEvent(
                    type=EventType.ERROR,
                    segment_id=event.get("segment_id") if isinstance(event.get("segment_id"), str) else None,
                    payload={
                        "source": "browser_pipeline",
                        "marker_type": event.get("marker_type"),
                        "payload": event.get("payload"),
                        "error": str(e),
                    },
                )
            )
            logger.warning("browser_pipeline.bad_cue", extra={"error": str(e), "event": event})
            return False
        if cue_event is None:
            return False
        if cue_event.cue.op != "navigate" and cue_event.segment_id is not None and cue_event.segment_id in self._blocked_segments:
            self._append(
                StreamEvent(
                    type=EventType.ERROR,
                    segment_id=cue_event.segment_id,
                    payload={
                        "source": "browser_pipeline",
                        "kind": "skipped_blocked_segment",
                        "marker_type": cue_event.marker_type,
                        "cue": cue_event.cue.to_payload(),
                    },
                )
            )
            logger.warning("browser_pipeline.skipped_blocked_segment", extra={"event": event})
            return False

        # Cue lifecycle timing. `fired_wall_ms` is the wall-clock instant the
        # word_tracker fired this marker (when present on the event). We stamp
        # the exec-start BEFORE the intended lead wait below, so:
        #   lag_ms  = exec_start - fired   → ONLY the serial-backlog/arrival lag
        #   exec_ms = (after execute) - exec_start → cursor cost + the lead wait
        # (Previously the positive lead wait was counted as lag, inflating the
        # soak numbers. The lead wait is intended delay, not lag.)
        fired_wall_ms = _coerce_ms(
            event.get("at_wall_ms")
            or event.get("fired_at_wall_ms")
            or event.get("fired_at_ms")
        )
        exec_start_wall_ms = time.time() * 1000.0
        exec_start_mono = time.monotonic()

        # Freshness cap: if a NON-page-changing cue has fallen too far behind its
        # spoken word (serial backlog), skip the cursor move rather than perform
        # it seconds late and cascade the next cues further behind. Record it as
        # resolved (so segment accounting completes) and log it. Page-changing
        # cues (navigate/click/back/close_tab) are NEVER skipped — they move the
        # page, not just the cursor.
        # Within the post-navigation grace window, the page is still settling, so
        # a late first cue is expected — use the higher cap so it isn't dropped.
        cap_ms = self._max_cue_lag_ms
        if (
            self._last_page_change_mono is not None
            and (exec_start_mono - self._last_page_change_mono) <= self._post_nav_grace_sec
        ):
            cap_ms = max(cap_ms, self._post_nav_cue_lag_ms)
        if (
            fired_wall_ms is not None
            and cue_event.cue.op not in PAGE_CHANGING_OPS
            and (exec_start_wall_ms - fired_wall_ms) > cap_ms
        ):
            lag_ms = round(exec_start_wall_ms - fired_wall_ms, 1)
            self._append(
                StreamEvent(
                    type=EventType.BROWSER_ACTION,
                    segment_id=cue_event.segment_id,
                    payload={
                        "marker_type": cue_event.marker_type,
                        "cue": cue_event.cue.to_payload(),
                        "ok": True,
                        "detail": "skipped_stale",
                        "lag_ms": lag_ms,
                    },
                )
            )
            logger.info(
                "browser_pipeline.cue_skipped_stale segment_id=%s op=%s target=%r lag_ms=%s cap_ms=%s",
                cue_event.segment_id, cue_event.cue.op,
                (cue_event.cue.target or "")[:80], lag_ms, cap_ms,
            )
            return True

        if cue_event.cue.lead_ms > 0:
            await self._executor.page.wait_for_timeout(cue_event.cue.lead_ms)

        try:
            result = await self._executor.execute(cue_event.cue)
        except BrowserActionError as e:
            self._log_cue_lifecycle(
                cue_event, fired_wall_ms=fired_wall_ms,
                exec_start_wall_ms=exec_start_wall_ms, exec_start_mono=exec_start_mono,
                result="error",
            )
            # Capture the LIVE page URL at fire time. When a content cue
            # (click text=X / highlight / point) fails with "no visible
            # box", the usual cause is page divergence: the scene was
            # authored against page P, but an intervening scene's
            # navigation moved the visible browser to page Q before this
            # cue fired, so the target isn't present. Recording the
            # current URL here makes that mismatch grep-able instead of
            # a silent miss (Issue 3, 2026-05-26).
            try:
                current_url = self._executor.page.url
            except Exception:
                current_url = "?"
            self._append(
                StreamEvent(
                    type=EventType.ERROR,
                    segment_id=cue_event.segment_id,
                    payload={
                        "source": "browser_pipeline",
                        "marker_type": cue_event.marker_type,
                        "cue": cue_event.cue.to_payload(),
                        "error": str(e),
                        "current_url": current_url,
                    },
                )
            )
            logger.warning(
                "browser_pipeline.action_failed",
                extra={"error": str(e), "current_url": current_url, "event": event},
            )
            return False

        # Stamp the page-change time so the next point cues get the post-nav
        # grace window (the heavy GitHub load that follows is what makes the
        # first cursor move arrive late).
        if cue_event.cue.op in PAGE_CHANGING_OPS:
            self._last_page_change_mono = time.monotonic()
        self._append(
            StreamEvent(
                type=EventType.BROWSER_ACTION,
                segment_id=cue_event.segment_id,
                payload={
                    "marker_type": cue_event.marker_type,
                    "cue": cue_event.cue.to_payload(),
                    "ok": result.ok,
                    "detail": result.detail,
                    "skipped": getattr(result, "skipped", False),
                },
            )
        )
        self._log_cue_lifecycle(
            cue_event, fired_wall_ms=fired_wall_ms,
            exec_start_wall_ms=exec_start_wall_ms, exec_start_mono=exec_start_mono,
            result=(
                "skipped" if getattr(result, "skipped", False)
                else ("ok" if result.ok else "fail")
            ),
            detail=getattr(result, "detail", None),
        )
        if cue_event.cue.op == "navigate":
            await self._guard_after_navigation(cue_event.segment_id)
        return True

    def _log_cue_lifecycle(
        self,
        cue_event,
        *,
        fired_wall_ms: float | None,
        exec_start_wall_ms: float,
        exec_start_mono: float,
        result: str,
        detail: str | None = None,
    ) -> None:
        """One structured line per cue: marker→exec lag, exec duration, op,
        target, result, detail. Best-effort — diagnostics must never break a cue.
        `detail` carries the executor's outcome string (e.g. read_scan's
        `scanned:5` vs `scan_fallback`, or a point's `point_no_box`)."""
        try:
            exec_ms = round((time.monotonic() - exec_start_mono) * 1000.0, 1)
            lag_ms = (
                round(exec_start_wall_ms - fired_wall_ms, 1)
                if fired_wall_ms is not None else None
            )
            exec_end_wall_ms = time.time() * 1000.0
            if self._cue_log is not None:
                self._cue_log.record_result(
                    cue_event.segment_id,
                    op=cue_event.cue.op,
                    target=cue_event.cue.target,
                    fired_wall_ms=fired_wall_ms,
                    exec_started_wall_ms=exec_start_wall_ms,
                    exec_ended_wall_ms=exec_end_wall_ms,
                    lag_ms=lag_ms,
                    exec_ms=exec_ms,
                    result=result,
                    detail=detail,
                )
            logger.info(
                "browser_pipeline.cue_lifecycle segment_id=%s op=%s target=%r "
                "marker_fired_at=%s exec_started_at=%.0f exec_ended_at=%.0f "
                "lag_ms=%s exec_ms=%s result=%s detail=%s",
                cue_event.segment_id,
                cue_event.cue.op,
                (cue_event.cue.target or "")[:80],
                f"{fired_wall_ms:.0f}" if fired_wall_ms is not None else "?",
                exec_start_wall_ms,
                exec_end_wall_ms,
                lag_ms if lag_ms is not None else "?",
                exec_ms,
                result,
                detail if detail is not None else "-",
            )
        except Exception:  # noqa: BLE001 - diagnostics must not crash a cue
            pass

    def _append(self, event: StreamEvent) -> None:
        if self._event_log is not None:
            self._event_log.append(event)
        if self._on_debug_event is not None:
            try:
                self._on_debug_event(event)
            except Exception:  # noqa: BLE001 - debug sink must not affect browser execution
                logger.exception("browser_pipeline.debug_event_failed")

    async def _guard_after_navigation(self, segment_id: str | None) -> None:
        try:
            snapshot = await self._executor.snapshot()
        except Exception as e:  # noqa: BLE001 - guard must not crash the live stream
            self._append(
                StreamEvent(
                    type=EventType.ERROR,
                    segment_id=segment_id,
                    payload={
                        "source": "browser_pipeline",
                        "kind": "post_navigation_snapshot_failed",
                        "error": f"{type(e).__name__}: {e}",
                    },
                )
            )
            return

        assessment = self._director.assess(snapshot)
        if assessment.action == DirectorAction.SWITCH_SOURCE:
            if segment_id is not None:
                self._blocked_segments.add(segment_id)
            self._append(
                StreamEvent(
                    type=EventType.ERROR,
                    segment_id=segment_id,
                    payload={
                        "source": "browser_pipeline",
                        "kind": "page_blocked_after_navigation",
                        "url": snapshot.url,
                        "blockers": [blocker.value for blocker in assessment.blockers],
                        "reason": assessment.reason,
                    },
                )
            )
            logger.warning(
                "browser_pipeline.page_blocked_after_navigation",
                extra={
                    "segment_id": segment_id,
                    "url": snapshot.url,
                    "reason": assessment.reason,
                    "blockers": [blocker.value for blocker in assessment.blockers],
                },
            )
            return

        if not self._auto_dismiss_cookies or assessment.action != DirectorAction.DISMISS_COOKIE:
            if assessment.action == DirectorAction.DISMISS_OVERLAY:
                await self._handle_overlay_after_navigation(snapshot, segment_id)
            return

        target = choose_cookie_dismiss_target(snapshot)
        if target is not None:
            await self._execute_auto_cue(
                BrowserCue(op="click", target=target),
                segment_id=segment_id,
                kind="cookie_banner",
            )

    async def _handle_overlay_after_navigation(self, snapshot, segment_id: str | None) -> None:
        target = choose_overlay_dismiss_target(snapshot)
        if target is not None:
            await self._execute_auto_cue(
                BrowserCue(op="click", target=target),
                segment_id=segment_id,
                kind="ad_overlay",
            )
            return
        if segment_id is not None:
            self._blocked_segments.add(segment_id)
        self._append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id=segment_id,
                payload={
                    "source": "browser_pipeline",
                    "kind": "overlay_without_safe_close",
                    "url": snapshot.url,
                },
            )
        )

    async def _execute_auto_cue(self, cue: BrowserCue, *, segment_id: str | None, kind: str) -> None:
        try:
            result = await self._executor.execute(cue)
        except BrowserActionError as e:
            self._append(
                StreamEvent(
                    type=EventType.ERROR,
                    segment_id=segment_id,
                    payload={
                        "source": "browser_pipeline",
                        "kind": f"auto_{kind}_failed",
                        "cue": cue.to_payload(),
                        "error": str(e),
                    },
                )
            )
            logger.warning("browser_pipeline.auto_cue_failed", extra={"kind": kind, "error": str(e)})
            return

        self._append(
            StreamEvent(
                type=EventType.BROWSER_ACTION,
                segment_id=segment_id,
                payload={
                    "marker_type": "AUTO",
                    "kind": kind,
                    "cue": cue.to_payload(),
                    "ok": result.ok,
                    "detail": result.detail,
                },
            )
        )
