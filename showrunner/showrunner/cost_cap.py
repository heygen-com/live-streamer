"""Anthropic token spend tracker with daily cap.

Use case: prevent a runaway loop (or a fast-cycling planner bug) from
billing the operator's Anthropic account into oblivion overnight.

Lifecycle:
    cap = CostCap.from_env()              # at process startup

    # Around every LLM call:
    if cap.should_block():
        # use fallback path / skip the call / sleep
        ...
    else:
        response = await client.complete(...)
        cap.record_usage(
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )

State is persisted to a JSON file (default
`~/.heygen-stream/cost_cap.json`) so the counter survives process
restarts within the same UTC day. UTC midnight resets the counter.

Alerts (via the `Notifier` injected at construction or `Notifier.from_env()`):
- **cost_cap_warning** at 80% — one-shot per day.
- **cost_cap_hit** when the cap is crossed — one-shot per day.

Design discipline:
- **Best-effort + fail-safe.** Disk errors and corrupted state files
  log and reset to zero. Never raises.
- **Opt-in.** Default `daily_token_cap=0` means "no cap" — explicit
  configuration is required to enable.
- **Stdlib-only.** No external dependencies beyond the local
  `showrunner.notify`.
- **Human-inspectable state.** The JSON state file is readable and
  manually editable if the operator wants to reset/inspect.

Env vars:
- `SHOWRUNNER_COST_DAILY_TOKEN_CAP`  daily token budget; 0 = disabled
- `SHOWRUNNER_COST_STATE_PATH`       default ~/.heygen-stream/cost_cap.json

Future extensions (not implemented):
- HeyGen credit guardrail (parallel concept — would need its API)
- Per-model pricing → dollar amounts instead of raw token count
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .notify import Notifier, Severity

logger = logging.getLogger(__name__)


# ─── Time helper (mockable for tests) ────────────────────────────────


def _today_utc() -> str:
    """Today's UTC date in ISO-8601 (YYYY-MM-DD). Patched in tests to
    simulate the day rolling over without time-travel hackery."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ─── Atomic JSON writer ──────────────────────────────────────────────


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON atomically — write to a temp file, fsync, rename.

    Avoids the half-written-file failure mode if the process dies
    mid-save. Raises on any error; the caller swallows.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=path.parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        # Best-effort cleanup of the temp file.
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


# ─── CostCap ─────────────────────────────────────────────────────────


class CostCap:
    """Daily token spend tracker with persisted state.

    Construct once at process startup; call `record_usage(...)` after
    every billable LLM call; check `should_block()` before LLM calls
    you can skip (or fall back from).
    """

    def __init__(
        self,
        *,
        state_path: Path | str,
        daily_token_cap: int = 0,
        notifier: Any = None,  # Notifier-compatible (alert kwargs accepted)
    ):
        self.state_path = Path(state_path)
        self.daily_token_cap = int(max(0, daily_token_cap))
        self._notifier = notifier

        # Persisted fields.
        self._date: str = _today_utc()
        self.tokens_today: int = 0
        self._warned_at_80: bool = False
        self._blocked_at_cap: bool = False

        self._load_state()

    @classmethod
    def from_env(cls, *, notifier: Any = None) -> "CostCap":
        """Read configuration from environment variables.

        If `notifier` isn't supplied, this constructs a default
        Notifier.from_env() — so the cost-cap alerts go to whatever
        webhooks/macOS notification toggle the operator configured."""
        default_state_path = (
            Path.home() / ".heygen-stream" / "cost_cap.json"
        )
        state_path = Path(
            os.environ.get("SHOWRUNNER_COST_STATE_PATH", str(default_state_path))
        )
        try:
            cap = int(os.environ.get("SHOWRUNNER_COST_DAILY_TOKEN_CAP", "0"))
        except ValueError:
            cap = 0
        if notifier is None:
            notifier = Notifier.from_env()
        return cls(
            state_path=state_path,
            daily_token_cap=cap,
            notifier=notifier,
        )

    # ─── State management ──────────────────────────────────────────

    def _load_state(self) -> None:
        """Read the persisted state file. Reset to zero on any failure
        (file missing, corrupt, wrong shape — all treated equally).
        Never raises."""
        if not self.state_path.exists():
            return
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(
                "cost_cap.load_failed path=%s error=%s — starting fresh",
                self.state_path, str(e)[:120],
            )
            return

        if not isinstance(data, dict):
            return

        date = data.get("date")
        if not isinstance(date, str) or date != _today_utc():
            # Stale state from a previous UTC day — reset.
            return

        try:
            self.tokens_today = int(data.get("tokens_today", 0))
            self._warned_at_80 = bool(data.get("warned_at_80", False))
            self._blocked_at_cap = bool(data.get("blocked_at_cap", False))
            self._date = date
        except (TypeError, ValueError):
            return

    def _save_state(self) -> None:
        """Persist current state atomically. Logs + swallows on failure."""
        data = {
            "date": self._date,
            "tokens_today": self.tokens_today,
            "warned_at_80": self._warned_at_80,
            "blocked_at_cap": self._blocked_at_cap,
            "daily_token_cap": self.daily_token_cap,
        }
        try:
            _atomic_write_json(self.state_path, data)
        except Exception as e:  # noqa: BLE001 - persistence must not crash
            logger.warning(
                "cost_cap.save_failed path=%s error=%s",
                self.state_path, str(e)[:120],
            )

    def _maybe_roll_day(self) -> None:
        """If the UTC date has changed since last record, reset the
        counter + alert flags. The state file is rewritten on the next
        record."""
        today = _today_utc()
        if today != self._date:
            self._date = today
            self.tokens_today = 0
            self._warned_at_80 = False
            self._blocked_at_cap = False

    # ─── Public API ────────────────────────────────────────────────

    def record_usage(
        self,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        """Accumulate tokens from one LLM call. Triggers alerts when
        thresholds are crossed. Best-effort persistence (disk errors
        don't crash). Never raises."""
        self._maybe_roll_day()

        delta = max(0, int(input_tokens)) + max(0, int(output_tokens))
        self.tokens_today += delta

        # No cap configured → no alerts, just count.
        if self.daily_token_cap > 0:
            ratio = self.tokens_today / self.daily_token_cap
            if ratio >= 1.0 and not self._blocked_at_cap:
                self._blocked_at_cap = True
                self._emit_alert(
                    kind="cost_cap_hit",
                    title="Anthropic daily token cap reached",
                    body=(
                        f"{self.tokens_today:,} / {self.daily_token_cap:,} tokens. "
                        "Showrunner should switch to safe fallback for the rest of the day."
                    ),
                    severity=Severity.ERROR,
                    fields={
                        "tokens_today": self.tokens_today,
                        "daily_token_cap": self.daily_token_cap,
                    },
                )
            elif ratio >= 0.80 and not self._warned_at_80:
                self._warned_at_80 = True
                self._emit_alert(
                    kind="cost_cap_warning",
                    title="Anthropic token spend at 80% of daily cap",
                    body=(
                        f"{self.tokens_today:,} / {self.daily_token_cap:,} tokens used today. "
                        "Show will auto-block on hitting the cap."
                    ),
                    severity=Severity.WARNING,
                    fields={
                        "tokens_today": self.tokens_today,
                        "daily_token_cap": self.daily_token_cap,
                        "ratio": round(ratio, 3),
                    },
                )

        # Persist state on every record so a crash doesn't lose the
        # day's counter. Cost is one atomic write per LLM call (~ms).
        self._save_state()

    def should_block(self) -> bool:
        """True if the show should SKIP the next LLM call (cap hit).
        Always False when the cap is disabled (`daily_token_cap=0`)."""
        if self.daily_token_cap <= 0:
            return False
        self._maybe_roll_day()
        return self.tokens_today >= self.daily_token_cap

    def _emit_alert(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        severity: Severity,
        fields: dict,
    ) -> None:
        """Best-effort alert dispatch. Logs warning if the notifier
        misbehaves but never propagates."""
        if self._notifier is None:
            logger.warning("cost_cap.%s %s — %s", kind, title, body)
            return
        try:
            self._notifier.alert(
                kind=kind,
                title=title,
                body=body,
                severity=severity,
                fields=fields,
            )
        except Exception as e:  # noqa: BLE001 - alerts must never crash
            logger.warning(
                "cost_cap.notifier_failed kind=%s err=%s", kind, str(e)[:120],
            )
