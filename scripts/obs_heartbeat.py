"""OBS heartbeat — Plan 12 piece.

Watches OBS Studio over its built-in WebSocket (obs-websocket v5, ships in
OBS 28+). Three jobs:

1. **Liveness:** if the OBS process isn't running, launch it.
2. **Streaming:** if streaming should be active but isn't, call
   `StartStream`. If the bytes-sent counter has been frozen for too long,
   assume a dropped connection and restart streaming.
3. **Black-frame check:** macOS Screen Recording permission can silently
   revoke without OBS noticing — the stream keeps "running" but every
   frame is black. Periodically grab a screenshot of the current scene
   and check its mean luminance. Black-frame alarm if luminance stays
   ~0 for N samples.

Designed to run as its own launchd service (see `obs_heartbeat.plist` in
this same directory). Crashes are logged + restart-on-failure via
launchd. Does NOT manage Module 1 or the showrunner — those have their
own plists.

Requires:
    pip install obsws-python

Environment:
    OBS_HEARTBEAT_HOST          default "127.0.0.1"
    OBS_HEARTBEAT_PORT          default 4455 (obs-websocket v5 default)
    OBS_HEARTBEAT_PASSWORD      WebSocket password set in OBS settings
    OBS_HEARTBEAT_INTERVAL_SEC  default 10
    OBS_HEARTBEAT_TWITCH_STREAM_KEY  unused; for future use if we set the
                                     RTMP target programmatically
    OBS_HEARTBEAT_ALERT_WEBHOOK include if you want Slack/Discord pings;
                                otherwise alarms log only
    OBS_HEARTBEAT_LOG_PATH      default ~/.heygen-stream/obs_heartbeat.log

Operation:
    Run continuously. Each tick:
      - probe OBS process via `pgrep -x OBS`
      - if absent: `open -a OBS` and skip the rest of this tick
      - probe `GetStreamStatus` via obs-websocket
      - if streaming should be on but `output_active=False`: call StartStream
      - track bytes-sent delta — if zero for 30s while output_active: warn
      - sample frame luminance every 60s — if ~0 for 3 consecutive samples: warn

This is a SAFETY DAEMON, not a control plane. It does not tell the show
what to do; it just watches the egress and acts as a last-resort
restart. Authoritative state lives elsewhere (M1 supervisor, showrunner
autonomous_loop).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("obs_heartbeat")


# ─── Configuration ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 4455
    password: str = ""
    interval_sec: float = 10.0
    bytes_frozen_threshold_sec: float = 30.0
    black_frame_threshold_samples: int = 3
    black_frame_sample_interval_sec: float = 60.0
    alert_webhook: str | None = None
    log_path: Path | None = None
    # When True, the heartbeat will call StartStream if it sees output_active
    # is False. When False, it just warns. Default True (the whole point of
    # the daemon is to keep the stream alive).
    auto_start_stream: bool = True
    # When True, attempts to launch OBS via `open -a OBS` if the process is
    # absent. False is safer if a human is managing OBS.
    auto_launch_obs: bool = True

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ.get
        return cls(
            host=env("OBS_HEARTBEAT_HOST", "127.0.0.1"),
            port=int(env("OBS_HEARTBEAT_PORT", "4455")),
            password=env("OBS_HEARTBEAT_PASSWORD", ""),
            interval_sec=float(env("OBS_HEARTBEAT_INTERVAL_SEC", "10")),
            bytes_frozen_threshold_sec=float(
                env("OBS_HEARTBEAT_BYTES_FROZEN_SEC", "30")
            ),
            black_frame_threshold_samples=int(
                env("OBS_HEARTBEAT_BLACK_FRAME_SAMPLES", "3")
            ),
            black_frame_sample_interval_sec=float(
                env("OBS_HEARTBEAT_BLACK_FRAME_INTERVAL_SEC", "60")
            ),
            alert_webhook=env("OBS_HEARTBEAT_ALERT_WEBHOOK") or None,
            log_path=(
                Path(env("OBS_HEARTBEAT_LOG_PATH"))
                if env("OBS_HEARTBEAT_LOG_PATH")
                else Path.home() / ".heygen-stream" / "obs_heartbeat.log"
            ),
            auto_start_stream=env("OBS_HEARTBEAT_AUTO_START_STREAM", "1") not in ("0", "false", "no"),
            auto_launch_obs=env("OBS_HEARTBEAT_AUTO_LAUNCH_OBS", "1") not in ("0", "false", "no"),
        )


# ─── Alert plumbing ───────────────────────────────────────────────────


def _alert(cfg: Config, kind: str, payload: dict[str, Any]) -> None:
    """Best-effort alert: always logs; also pings webhook if configured.
    Never raises; alerts must not crash the heartbeat itself."""
    body = {"kind": kind, "payload": payload, "wall_ms": int(time.time() * 1000)}
    logger.warning("alert.%s payload=%s", kind, json.dumps(payload)[:300])
    if not cfg.alert_webhook:
        return
    try:
        import urllib.request
        req = urllib.request.Request(
            cfg.alert_webhook,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # Short timeout — we never block the heartbeat on a slow webhook.
        urllib.request.urlopen(req, timeout=2.0).read()
    except Exception as e:  # noqa: BLE001 - alerts must never crash
        logger.debug("alert.webhook_failed err=%s", str(e)[:120])


# ─── OBS process check ────────────────────────────────────────────────


def _obs_process_running() -> bool:
    """True if `pgrep -x OBS` finds a running OBS process (macOS).
    Conservative: returns False on any pgrep error so the launch path
    is preferred over silently assuming OBS is up."""
    try:
        result = subprocess.run(
            ["pgrep", "-x", "OBS"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
        return result.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _launch_obs() -> None:
    """Best-effort `open -a OBS` on macOS. Won't error if OBS is missing —
    the next pgrep tick will catch that and re-attempt."""
    try:
        subprocess.Popen(
            ["open", "-a", "OBS"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("obs.launch_failed err=%s", str(e)[:120])


# ─── obs-websocket client ─────────────────────────────────────────────


class _OBSClient:
    """Thin wrapper over obsws-python that reconnects on every call.

    Why reconnect every call: the heartbeat runs every 10s and the OBS
    process can restart between ticks. A persistent connection breaks
    silently when OBS restarts. Reconnecting is cheap (~10ms) and makes
    the daemon trivially robust to OBS lifecycle events.
    """

    def __init__(self, cfg: Config):
        self._cfg = cfg

    def _connect(self):
        try:
            from obsws_python import ReqClient  # type: ignore[import]
        except ImportError as e:
            raise RuntimeError(
                "obsws-python not installed. Run: pip install obsws-python"
            ) from e
        return ReqClient(
            host=self._cfg.host,
            port=self._cfg.port,
            password=self._cfg.password,
            timeout=3,
        )

    def stream_status(self) -> dict[str, Any] | None:
        """Returns {output_active, output_bytes, output_skipped_frames, ...}
        or None if obs-websocket is unreachable."""
        try:
            client = self._connect()
            resp = client.get_stream_status()
            # obsws-python returns an object with attribute access
            return {
                "output_active": bool(getattr(resp, "output_active", False)),
                "output_bytes": int(getattr(resp, "output_bytes", 0)),
                "output_skipped_frames": int(getattr(resp, "output_skipped_frames", 0)),
                "output_total_frames": int(getattr(resp, "output_total_frames", 0)),
                "output_duration": int(getattr(resp, "output_duration", 0)),
            }
        except Exception as e:  # noqa: BLE001
            logger.debug("obs.stream_status_failed err=%s", str(e)[:120])
            return None

    def start_stream(self) -> bool:
        try:
            client = self._connect()
            client.start_stream()
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning("obs.start_stream_failed err=%s", str(e)[:120])
            return False

    def get_source_screenshot(self, source_name: str, width: int = 320) -> bytes | None:
        """Grab a screenshot of the named scene/source as PNG bytes.
        Used for the black-frame luminance check. Width=320 keeps the
        payload small (~30KB).

        Returns None on any error — the luminance check skips that
        tick gracefully."""
        try:
            client = self._connect()
            resp = client.get_source_screenshot(
                name=source_name,
                img_format="png",
                width=width,
                height=180,  # 16:9 aspect of width=320
                quality=-1,
            )
            data_uri = getattr(resp, "image_data", None)
            if not data_uri or not isinstance(data_uri, str):
                return None
            # data:image/png;base64,<...>
            if "," not in data_uri:
                return None
            import base64
            return base64.b64decode(data_uri.split(",", 1)[1])
        except Exception as e:  # noqa: BLE001
            logger.debug("obs.screenshot_failed err=%s", str(e)[:120])
            return None


# ─── Black-frame detection ────────────────────────────────────────────


def _png_mean_luminance(png_bytes: bytes) -> float | None:
    """Mean luminance of a PNG (0.0 = black, 255.0 = white). Returns None
    if the PNG can't be decoded. Uses Pillow if available, else falls
    back to a no-op (returns None) — the luminance check is a
    nice-to-have, not load-bearing."""
    try:
        from PIL import Image  # type: ignore[import]
        from io import BytesIO
        img = Image.open(BytesIO(png_bytes)).convert("L")  # grayscale
        # Compute mean via Pillow's getextrema + histogram for simplicity.
        # For a 320x180 image this is ~57k pixels, ms-fast.
        pixels = list(img.getdata())
        if not pixels:
            return None
        return sum(pixels) / len(pixels)
    except ImportError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.debug("luminance.decode_failed err=%s", str(e)[:120])
        return None


# ─── Main loop ────────────────────────────────────────────────────────


async def heartbeat_loop(cfg: Config, *, scene_name: str = "Scene") -> None:
    """Run forever. Each tick: check process, stream, then (sparingly)
    sample luminance. Designed to be killed via SIGTERM by launchd."""
    obs = _OBSClient(cfg)
    last_bytes: int | None = None
    last_bytes_changed_at: float = time.monotonic()
    last_luminance_check_at: float = 0.0
    consecutive_black_samples = 0
    consecutive_offline_ticks = 0

    logger.info(
        "heartbeat.start host=%s port=%s interval_sec=%.1f auto_start=%s auto_launch=%s",
        cfg.host, cfg.port, cfg.interval_sec, cfg.auto_start_stream, cfg.auto_launch_obs,
    )

    while True:
        now = time.monotonic()

        # 1. Process liveness.
        if not _obs_process_running():
            consecutive_offline_ticks += 1
            _alert(cfg, "obs.process_missing", {
                "consecutive_offline_ticks": consecutive_offline_ticks,
            })
            if cfg.auto_launch_obs:
                _launch_obs()
                logger.info("heartbeat.obs_launched")
            # Skip rest of tick — give OBS 10s to start up.
            await asyncio.sleep(cfg.interval_sec)
            continue
        consecutive_offline_ticks = 0

        # 2. Streaming status.
        status = obs.stream_status()
        if status is None:
            # OBS process up but obs-websocket unreachable. Could be
            # mid-startup, or websocket port not exposed.
            await asyncio.sleep(cfg.interval_sec)
            continue

        if not status["output_active"]:
            # Stream is off. Either by design (operator paused) or we lost it.
            if cfg.auto_start_stream:
                logger.warning("heartbeat.start_stream_attempt")
                if obs.start_stream():
                    _alert(cfg, "obs.stream_restarted", {})
                else:
                    _alert(cfg, "obs.stream_restart_failed", {})
            else:
                _alert(cfg, "obs.stream_inactive", {})
        else:
            # Stream is on. Check the bytes-sent freeze.
            current_bytes = status["output_bytes"]
            if last_bytes is None or current_bytes != last_bytes:
                last_bytes = current_bytes
                last_bytes_changed_at = now
            else:
                frozen_sec = now - last_bytes_changed_at
                if frozen_sec > cfg.bytes_frozen_threshold_sec:
                    _alert(cfg, "obs.bytes_frozen", {
                        "frozen_sec": round(frozen_sec, 1),
                        "output_bytes": current_bytes,
                        "skipped_frames": status["output_skipped_frames"],
                    })

        # 3. Black-frame luminance check (sparingly — 1/min).
        if (now - last_luminance_check_at) >= cfg.black_frame_sample_interval_sec:
            last_luminance_check_at = now
            png = obs.get_source_screenshot(scene_name)
            luminance = _png_mean_luminance(png) if png else None
            if luminance is not None:
                if luminance < 5.0:  # nearly-black frame
                    consecutive_black_samples += 1
                    if consecutive_black_samples >= cfg.black_frame_threshold_samples:
                        _alert(cfg, "obs.black_frame_detected", {
                            "luminance": round(luminance, 2),
                            "samples": consecutive_black_samples,
                            "scene": scene_name,
                        })
                else:
                    consecutive_black_samples = 0

        await asyncio.sleep(cfg.interval_sec)


def _setup_logging(log_path: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        from logging.handlers import TimedRotatingFileHandler
        handlers.append(TimedRotatingFileHandler(
            str(log_path), when="midnight", backupCount=14,
        ))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
    )


def main() -> int:
    cfg = Config.from_env()
    _setup_logging(cfg.log_path)
    scene_name = os.environ.get("OBS_HEARTBEAT_SCENE_NAME", "Scene")
    try:
        asyncio.run(heartbeat_loop(cfg, scene_name=scene_name))
        return 0
    except KeyboardInterrupt:
        logger.info("heartbeat.interrupted")
        return 0
    except Exception as e:  # noqa: BLE001 - log + exit nonzero so launchd restarts
        logger.exception("heartbeat.crashed err=%s", str(e)[:200])
        return 1


if __name__ == "__main__":
    sys.exit(main())
