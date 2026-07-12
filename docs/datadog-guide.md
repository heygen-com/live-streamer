# Using Datadog to debug the Repo Roast stream

_For a fresh agent session or a teammate. This is how to use Datadog to debug the
avatar/video side of the show — the part our local logs can't see._

## 1. What Datadog is here (and what it is NOT)

- You have a **Datadog MCP server** in this session (tools prefixed `mcp__claude_ai_Datadog__…`). It's connected to **HeyGen's production Datadog org**.
- That means Datadog has **HeyGen's backend pipeline logs** — the avatar video generation, TTS, streaming, GPU rendering. Services you'll see: `api_service`, `audio2video`, `temporal-avatar-inference-worker`, `temporal-avatar-iv-inference-worker-unlimited-nebius`, `temporal-voice-cpu-worker`, `temporal-video-rendering-worker-sidecar-gpu`, `liveavatar-temporal-worker`, `workflow-service`, `heygen-server`.
- It does **NOT** contain *our* repo's logs. Our stuff is local:
  - `logs/live-run/showrunner.log` — the loop, cues, episodes (our Python).
  - `logs/live-run/media.jsonl` — the **player** health (`buffer_ahead_sec`, `current_time_sec`). This is the ground truth for on-screen freezes.
  - `state/show_conversation.jsonl` — spoken scenes (only on branches that have `show_conversation.py`).

**Mental model:** local logs = *what we sent and what the player saw*. Datadog = *what HeyGen did with it* (TTS → video gen → delivery). Use Datadog when the avatar freezes/lags and the local logs show we did our part (runway healthy, scenes pushed).

## 2. How to call it (always load the skill first)

The MCP server ships skills. Before querying, load the logs skill once:

```
mcp__claude_ai_Datadog__load_datadog_skill(skill_name="datadog/logs", telemetry={intent:"..."})
```

Then:
- **`search_datadog_logs`** — raw log lines or patterns. Use for "show me the logs for X."
  - `use_log_patterns=true` clusters similar lines (good for "what's happening with this id").
  - `pattern_group_by=["service"]` splits clusters per service.
- **`analyze_datadog_logs`** — DDSQL (counts/aggregations). Use for "how many / average / over time."

Query syntax: tags are `key:value` (`service:api_service`), attributes use `@` (`@http.status_code:500`). Quote literals (`"done in"`). Time: `from`/`to` accept ISO, Unix ms, or relative (`now-1h`). **All HeyGen log times are UTC.**

## 3. The join key: the HeyGen **realtime workflow id**

Everything HeyGen-side keys on the **realtime workflow/stream id** — the id in the `avatar-realtime/<id>` URL. Example from a real run: `12532d0324554dfd91ea6b5bf0246df1`.

**Gotcha:** our repo logs the **HLS `session_id`** (a different 32-hex value), which does **NOT** match the workflow id. So you can't grep our logs for the workflow id. Find it from Datadog instead:

1. Convert the run's local time to UTC (we run on PDT = UTC−7; e.g. 20:09 PDT → 03:09 UTC next day).
2. Search the avatar-realtime POSTs by our **API account username** (`ab230132746d42f1a52b30466a6fd51f`) in that window:
   ```
   search_datadog_logs(
     query='service:api_service "avatar-realtime" "/text" "ab230132746d42f1a52b30466a6fd51f"',
     from="<run start UTC>", to="<run end UTC>", sort="timestamp")
   ```
3. The first line is `POST /v3/avatar-realtime 201 CREATED … {'avatar_id':…}` (session create); the rest are `POST /v3/avatar-realtime/<WORKFLOW_ID>/text … {'delta': "...", 'final': False}`. Grab `<WORKFLOW_ID>` from the path.

   **Bonus:** those `/text` POST bodies are literally the narration we sent, with timestamps — so this same query *is* the text-cadence timeline.

## 4. The three queries that matter (keyed by `<WORKFLOW_ID>`)

The dead-air chain is: **our `/text` gap → TTS has nothing → no video frames → player buffer drains → avatar freezes.** Check it in order:

1. **Text cadence (leading signal — gaps here cause everything downstream):**
   ```
   service:api_service "/v3/avatar-realtime/<WORKFLOW_ID>/text"
   ```
   Sort ascending; look at the gaps between consecutive `delta` POSTs. Big gaps = we stopped feeding HeyGen (our problem — boundary/visit/stall). But note: a gap here can be runway-buffered speech, not silence — confirm against `media.jsonl` `buffer_ahead_sec`.

2. **TTS starvation (symptom that text didn't arrive):**
   ```
   "tts_stream/<WORKFLOW_ID>" status:warn
   ```
   Bursts of `S3 object not found (404): key=tts_stream/<id>/…` = the inference worker spin-polling for TTS audio that doesn't exist yet (it had no text to synthesize).

3. **Player waiting (the freeze itself, HeyGen-side):**
   ```
   "avatar_stream.client_fetch_time" "<WORKFLOW_ID>"
   ```
   High `fetch_time_sec` (seen up to 991s) = the player waited a long time for stream data.

Also useful: `service:temporal-video-rendering-worker-sidecar-gpu` shows `CudaGLDecodeInterop … falling back to CPU` — GPU→CPU render fallbacks that add video-gen latency.

## 5. How to read the result

- **`/text` gaps big AND `buffer_ahead_sec` (local media.jsonl) hits 0** → real dead-air. If the gap is at an episode boundary or visit_link, it's **our** scheduling. Fix on our side.
- **`/text` cadence fine BUT player still froze** → HeyGen video delivery (TTS 404 bursts / GPU fallbacks / `client_fetch_time` spikes). That's the **HeyGen pipeline team's** domain, not our push timing.
- **`runway_sec` (our showrunner.log) healthy 20–55s but `buffer_ahead_sec` ~0** → we fed plenty of text; HeyGen is streaming video at the live edge. Not our push timing.

## 6. Recommended improvement

We currently can't grep our own logs for the workflow id (we log the HLS session_id, which differs). **Log HeyGen's realtime workflow/stream id producer-side** so the Datadog ↔ local-log join is one paste instead of a username+time-window hunt.

## 7. Minimal end-to-end example

```
# 1. load skill
load_datadog_skill(skill_name="datadog/logs", ...)
# 2. find the workflow id for a run that started ~20:09 PDT (03:09 UTC)
search_datadog_logs(query='service:api_service "avatar-realtime" "/text" "ab230132746d42f1a52b30466a6fd51f"',
                    from="2026-05-30T03:00:00Z", to="2026-05-30T03:20:00Z", sort="timestamp")
#    → workflow id = 12532d03…, and the delta timestamps ARE the text cadence
# 3. check TTS starvation + player waits for that id
search_datadog_logs(query='"tts_stream/12532d03…" status:warn', from=..., to=...)
search_datadog_logs(query='"avatar_stream.client_fetch_time" "12532d03…"', from=..., to=...)
# 4. cross-check buffer_ahead_sec in logs/live-run/media.jsonl over the same window
```
