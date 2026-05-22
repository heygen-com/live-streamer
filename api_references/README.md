# api_references/

Read-only snapshot of the HeyGen Avatar Realtime v3 source files pulled from the canary monorepo (`experiment-framework/`) on 2026-05-22. These are the canonical implementations of every endpoint, workflow, activity, and DTO the live-streamer talks to.

**Nothing in this directory runs.** It is documentation-grade source — kept here so a teammate debugging a runtime mismatch (e.g. "what does the server actually do when I POST `final=true`?") can read the real code without checking out the monorepo.

Paths under `api_references/` mirror the monorepo layout exactly, so cross-references inside these files (e.g. `from heygen.temporal.activity.avatar_realtime_emitter import …`) point to the file at the same relative path here.

## Map

### External HTTP surface — `movio/api_service/app/`
- [controller/avatar_realtime_v3.py](movio/api_service/app/controller/avatar_realtime_v3.py) — FastAPI routes for `POST /v3/avatar-realtime/{id}/text`, `GET …/words`, abort, status. Entry point for everything M1 sends.
- [service/avatar_realtime_v3.py](movio/api_service/app/service/avatar_realtime_v3.py) — session lifecycle: create / start / pause / resume / abort. Talks to Temporal.
- [service/avatar_realtime_text_stream.py](movio/api_service/app/service/avatar_realtime_text_stream.py) — accepts text from the client, enqueues to the emitter activity's Redis stream.
- [service/avatar_realtime_words.py](movio/api_service/app/service/avatar_realtime_words.py) — SSE publisher for per-word timestamps. **Critical for cue sync** — read this when debugging word-event ordering.
- [api_types/avatar_realtime_v3_dto.py](movio/api_service/app/api_types/avatar_realtime_v3_dto.py) — request/response Pydantic models; authoritative schema for `final`, `voice_id`, `avatar_id`, etc.

### Temporal — `heygen/temporal/`
- [workflow/product/avatar_realtime_workflow.py](heygen/temporal/workflow/product/avatar_realtime_workflow.py) — the long-running workflow that owns a single session.
- [model/avatar_realtime.py](heygen/temporal/model/avatar_realtime.py) — shared data classes (session state, params).
- [activity/avatar_realtime_emitter.py](heygen/temporal/activity/avatar_realtime_emitter.py) — **the big one.** Reads the Redis text stream, runs TTS, calls inference, publishes video frames to KVS, publishes word timestamps. Source of the ~9-12s pipeline latency.
- [activity/avatar_realtime_abort.py](heygen/temporal/activity/avatar_realtime_abort.py) — clean teardown.
- [activity/avatar_realtime_hold_quota.py](heygen/temporal/activity/avatar_realtime_hold_quota.py) — credit hold at session start.
- [activity/avatar_realtime_release_quota_hold.py](heygen/temporal/activity/avatar_realtime_release_quota_hold.py) — credit release on session end.
- [activity/avatar_realtime_quota.py](heygen/temporal/activity/avatar_realtime_quota.py) — per-minute credit deduction during the session.

### Workers (deployment) — `heygen/temporal/worker/config/` + `deploy/services/`
- [worker/config/avatar_realtime_workflow.py](heygen/temporal/worker/config/avatar_realtime_workflow.py) — workflow worker registration.
- [worker/config/avatar_realtime_cpu.py](heygen/temporal/worker/config/avatar_realtime_cpu.py) — CPU activity worker.
- [worker/config/avatar_realtime_async_cpu.py](heygen/temporal/worker/config/avatar_realtime_async_cpu.py) — async CPU worker (the emitter runs here).
- [deploy/services/temporal-avatar-realtime-workflow-worker/config.yml](deploy/services/temporal-avatar-realtime-workflow-worker/config.yml)
- [deploy/services/temporal-avatar-realtime-cpu-worker/config.yml](deploy/services/temporal-avatar-realtime-cpu-worker/config.yml)
- [deploy/services/temporal-avatar-realtime-async-cpu-worker/config.yml](deploy/services/temporal-avatar-realtime-async-cpu-worker/config.yml)

### Streaming infra — `lib/streaming/`
- [client.py](lib/streaming/client.py) — KVS client wrapper (`PlaybackMode=LIVE_REPLAY`, HLS URL generation).
- [kvs_streamer.py](lib/streaming/kvs_streamer.py) — frame publisher; what the emitter uses to push video into KVS.

### Tests (behavior contracts) — `tests_v2/`
These tests are the closest thing to a spec for how the server is supposed to behave. Read them when in doubt.
- [test_avatar_realtime_v3.py](tests_v2/movio/api_service/app/service/test_avatar_realtime_v3.py)
- [test_avatar_realtime_text_stream.py](tests_v2/movio/api_service/app/service/test_avatar_realtime_text_stream.py)
- [test_avatar_realtime_words.py](tests_v2/movio/api_service/app/service/test_avatar_realtime_words.py)
- [test_avatar_realtime_v3_dto.py](tests_v2/movio/api_service/app/api_types/test_avatar_realtime_v3_dto.py)
- [test_avatar_realtime_emitter.py](tests_v2/heygen/temporal/activity/test_avatar_realtime_emitter.py)
- [test_avatar_realtime_word_publisher.py](tests_v2/heygen/temporal/activity/test_avatar_realtime_word_publisher.py)
- [test_avatar_realtime_hold_quota.py](tests_v2/heygen/temporal/activity/test_avatar_realtime_hold_quota.py)
- [test_avatar_realtime_quota.py](tests_v2/heygen/temporal/activity/test_avatar_realtime_quota.py)
- [test_canary_routing.py](tests_v2/heygen/temporal/workflow/test_canary_routing.py) — verifies which avatar IDs go to which worker pool.

## Suggested reading order when debugging

1. **"Why is text I sent showing up X seconds late?"** → `avatar_realtime_emitter.py` (Redis read → TTS → inference → KVS push), then `kvs_streamer.py`.
2. **"Why is the word event for word N firing at the wrong time?"** → `avatar_realtime_words.py` (SSE publisher) + `test_avatar_realtime_word_publisher.py`.
3. **"Why did the session 401 / 429 / get aborted?"** → `controller/avatar_realtime_v3.py` (request validation), then `avatar_realtime_hold_quota.py` / `avatar_realtime_quota.py`.
4. **"Why does final=true / pause / resume behave like X?"** → `service/avatar_realtime_v3.py` + `avatar_realtime_workflow.py`.

## Refreshing this snapshot

These files were copied verbatim. If the server behavior changes and a teammate needs to re-sync:

```bash
# from experiment-framework/ root
FILES=(
  movio/api_service/app/controller/avatar_realtime_v3.py
  movio/api_service/app/service/avatar_realtime_v3.py
  movio/api_service/app/service/avatar_realtime_text_stream.py
  movio/api_service/app/service/avatar_realtime_words.py
  movio/api_service/app/api_types/avatar_realtime_v3_dto.py
  heygen/temporal/workflow/product/avatar_realtime_workflow.py
  heygen/temporal/model/avatar_realtime.py
  heygen/temporal/activity/avatar_realtime_*.py
  heygen/temporal/worker/config/avatar_realtime_*.py
  lib/streaming/client.py
  lib/streaming/kvs_streamer.py
  tests_v2/heygen/temporal/activity/test_avatar_realtime_*.py
  tests_v2/heygen/temporal/workflow/test_canary_routing.py
  tests_v2/movio/api_service/app/service/test_avatar_realtime_*.py
  tests_v2/movio/api_service/app/api_types/test_avatar_realtime_v3_dto.py
  deploy/services/temporal-avatar-realtime-*/config.yml
)
DEST=/path/to/live-streamer/api_references
for f in "${FILES[@]}"; do mkdir -p "$DEST/$(dirname "$f")" && cp "$f" "$DEST/$f"; done
```
