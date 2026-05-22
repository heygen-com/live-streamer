# RUN — Phase 1

How to start the orchestrator and verify the avatar talks in OBS. Phase 1 only: one session, no rotation, no recovery. See [ARCHITECTURE.md](./ARCHITECTURE.md) for the design.

## Prereqs

- Python 3.11+
- `uv` installed (`pip install uv` or [astral-sh/uv](https://github.com/astral-sh/uv))
- HeyGen API key with access to `api-canary.heygen.com` and the Avatar Realtime feature flag enabled for your space (`ENABLE_AVATAR_STREAMING` PostHog flag — set on the controller side at `movio/api_service/app/service/avatar_realtime_v3.py:315`)
- OBS Studio 30+ with a scene that has a **Browser Source**

## 1. Install dependencies

```bash
cd stream_orchestrator
uv sync
```

This creates `.venv/` and installs httpx, fastapi, uvicorn, and dev deps (pytest, pytest-asyncio).

## 2. Verify pacing math still passes

```bash
uv run pytest tests/ -v
```

Expect **14 passed**. If any fail, the runway estimator has drifted from the emitter's heuristic and the orchestrator will mis-pace deltas — fix before running live.

## 3. Set your API key

Copy [`.env.example`](./.env.example) to `.env` and fill in `HEYGEN_API_KEY`. The daemon loads `.env` automatically at boot via `python-dotenv`. Real-shell env vars (e.g. `HEYGEN_API_KEY=... uv run python -m stream_orchestrator`) take precedence over `.env`, useful when you want to test a different key without editing the file.

`.env` is gitignored. Never commit it.

The env var name itself is controlled by `api_key_env_var` in [config.toml](./config.toml); rename both sides if you want a different name.

## 4. Start the orchestrator

```bash
uv run python -m stream_orchestrator
```

You should see (within a few seconds):

```
... INFO boot api_base_url=https://api-canary.heygen.com avatar_id=af894baa... ...
... INFO corpus.loaded paragraphs=37 sentences=117 ...
... INFO persistence.open path=.../state.db
... INFO api.create_session.request avatar_id=af894baa... voice_id=RJsC33RL...
... INFO api.create_session.ok stream_id=<UUID>
... INFO poller.bootstrap.start stream_id=<UUID> timeout_sec=60.0
... INFO session.status.transition stream_id=<UUID> from=pending to=streaming
... INFO session.streaming.first_observed stream_id=<UUID> warmup_sec=N.NN hls_url=https://stream.heygen.com/...
... INFO supervisor.session_ready stream_id=<UUID> hls_url=... hls_version=1 warmup_sec=N.NN
... INFO feeder.start stream_id=<UUID>
... INFO poller.steady.start stream_id=<UUID> interval_sec=5.0
... INFO session.append.ok stream_id=<UUID> delta_chars=... speech_sec_estimated=... runway_sec_after=... server_buffered_bytes=N ours_buffered_bytes=N byte_drift=0 ...
```

Things to verify in the log stream:

- `byte_drift=0` on every `session.append.ok`. Persistent non-zero drift means our cumulative bytes and the server's `INCRBY` counter disagree — investigate before trusting the runway.
- `runway_sec_after` is climbing into the 30–45 band within ~10 deltas, then oscillates inside that band.
- `supervisor.audit` lines every 60s with status=`streaming`, runway in band, append count increasing.

## 5. Add the Browser Source in OBS

1. In your OBS scene, add a new **Browser Source**.
2. URL: `http://127.0.0.1:8765/` (or whatever `wrapper_server_host:wrapper_server_port` is set to).
3. Width 1920, Height 1080 (or whatever your scene size is).
4. **Uncheck** "Shutdown source when not visible" and "Refresh browser when scene becomes active" — both will cause the source to re-load the page and lose audio continuity.
5. Open Properties → enable **Control audio via OBS**. The wrapper page's `<video>` element plays unmuted; OBS captures it via the desktop audio bridge.
6. Add an Audio Mixer entry for the Browser Source if one isn't there.

Within ~1s of the page loading, you should see the avatar appear and start speaking. The first thing it says is the seed text (a brief ellipsis pause — see `config.toml`), and within ~3–5s it transitions either into Module 2's producer queue (if M2 is running) or into the short `placeholder_corpus.txt` bridge content.

## 6. Optional — debug overlay on the wrapper page

Open `http://127.0.0.1:8765/?debug=1` in a regular browser tab (not OBS). A small overlay in the bottom-left shows `session=<short-id> v=<version>`. Useful for confirming the page sees the orchestrator's `/current_hls` response.

## 7. Health check

```bash
curl http://127.0.0.1:8765/healthz | jq .
```

Returns the supervisor + current-session snapshot — uptime, HLS version, runway, byte counters, etc.

## 8. Shutting down

`Ctrl-C` once. The orchestrator stops the supervisor, drains the feeder + poller, closes the API client and SQLite connection, then exits. Sessions are NOT explicitly finalized on shutdown in Phase 1 — they'll idle-timeout server-side within 30s (see [ARCHITECTURE.md](./ARCHITECTURE.md) §13 on Phase 1 scope).

## 9. Inspect the run after the fact

`logs/orchestrator.log` (rotated daily, 14d retention) holds the full structured log.

`state.db` (SQLite) has the audit table:

```bash
sqlite3 state.db "SELECT stream_id, started_at, ended_at, end_reason, total_bytes_pushed, total_speech_sec FROM sessions;"
```

## Common failures and what they mean

| Log line | Likely cause | Fix |
|---|---|---|
| `boot` then `HEYGEN_API_KEY is not set` | env var missing | `export HEYGEN_API_KEY=...` |
| `api.create_session` returns 404 / RESOURCE_NOT_FOUND | feature flag `ENABLE_AVATAR_STREAMING` off for your space | Enable the flag in PostHog for your username/space |
| `api.create_session` returns 400 INVALID_PARAMETER | avatar isn't a photo avatar | Pick a photo avatar; non-photo is rejected at service `:328` |
| `BootstrapTimeout` | session never flipped to `streaming` within 60s | Raise `bootstrap_timeout_sec` in `config.toml`; if persistent, the canary KVS warm-up is broken |
| `feeder.append.transient_giveup` | repeated network failures to canary | Check the host / your network / canary status |
| `session.status.transition from=streaming to=error` | workflow failed mid-session | Read the corresponding `error_message` in the next log line; surface to canary team |
| `byte_drift` grows on every append | server / orchestrator disagree on what was received | Stop and investigate — runway math is no longer trustworthy |

## What Phase 1 does NOT do

- No rotation. The session will hit `max_session_time_sec` (default 3600) and the workflow will close it on the server side; the orchestrator will observe the terminal status and exit. Phase 2 adds rotation.
- No recovery. If the session dies before max_session_time, the orchestrator exits cleanly rather than opening a replacement. Phase 3 adds recovery.

To shorten the manual test cycle, set `max_session_time_sec = 120` in `config.toml`. The session will end after 2 minutes and the orchestrator will exit — useful for verifying clean teardown.
