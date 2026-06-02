# Avatar realtime stalls — a2v ↔ tts_stream render race (2026-06-02)

**For:** HeyGen avatar-realtime pipeline team.
**Summary:** On the Repo Roast 24/7 stream, the avatar intermittently freezes (~8 stalls
per ~6-min run, longest ~10s) **even though the client never starves it of text.** Datadog
traces the freeze to the inference worker **out-reading the TTS audio stream on S3**
(`tts_stream/<workflow>/*` 404s) inside the ~2–6s decode window — a render-side race
internal to the realtime pipeline, not a client text-supply problem.

## Join key
- **workflow_id / datadog_join_key:** `908795093b494130ac765e6fb3b50452`
- workflow_run_id: `019e8a45-b500-7905-9dd2-6ceda8bead2f`
- workflow_type: `AvatarRealtimeWorkflow`, pipeline `v4_3_turbo_edge_intensity_slider_720p`, env=prod, 720p/25fps
- service: `temporal-avatar-realtime-inference-worker-gmi-az2`
- run window (UTC): ~21:38:16 → 21:44:08, 2026-06-02

## Evidence (Datadog, claude.ai Datadog MCP = HeyGen prod)
1. **Client was NOT text-starved.** M1 `session.append.ok` showed a 40–57s runway and
   ~2 KB `server_buffered_bytes` continuously; text `POST /v3/avatar-realtime/<id>/text`
   landed steadily (202 ACCEPTED, 22 appends over the run). So the worker always had text
   queued to render.
2. **TTS-output 404 storm:** `S3 object not found (404): bucket=heygen-product,
   key=tts_stream/908795…/*` — **1,465 warns** over the run; **122 within the single 9.7s
   stall window** (21:41:09–21:41:24).
3. **Frames kept flowing during the stall:** in that same window the worker logged **222×
   `postReadCallback ... Wrote N bytes to Kinesis Video`** at **fps=25** — so video was
   produced and uploaded, but with no fresh TTS audio to drive it.
4. **Decode window is tiny:** KVS `Current view duration` 18–1577 ms, `Overall view
   duration` 1978–5978 ms (~2–6 s) — independent of the 40–57s of text queued upstream.

## Interpretation
The audio→video (a2v) stage polls `tts_stream/<workflow>/*` on S3 for the next audio chunk
and **404s when TTS hasn't written it yet**, so the avatar holds (currentTime frozen) until
the chunk appears. Because HeyGen only decodes ~2–6s ahead, a brief TTS-write hiccup inside
that window stalls playback. This is a **TTS-write-rate vs a2v-read-rate race on the S3
handoff**, internal to the realtime worker — the client cannot influence it (it isn't
text-starved, and a deeper client buffer gives no extra *rendered* cushion).

## Repro queries (Datadog, scope to the run window + join key)
```
# TTS-output starvation (the symptom)
"tts_stream/908795093b494130ac765e6fb3b50452" status:warn
# frames still being produced during the stall
"908795093b494130ac765e6fb3b50452" "Wrote" "Kinesis Video"
# client text supply (shows it was NOT starved)
service:api_service "/v3/avatar-realtime/908795093b494130ac765e6fb3b50452/text"
# decode buffer depth
"908795093b494130ac765e6fb3b50452" "view duration"
```

## Asks
- Confirm whether the a2v stage can **block/retry on `tts_stream` 404 within-window**
  instead of emitting a hold, or whether TTS can **write the next chunk earlier** (deeper
  pre-render lead than the ~2–6s decode window) on this prod pipeline.
- Is the 404 polling expected steady-state (~5/s background) or does it spike on genuine
  TTS lag? In this run it clearly **clustered in the stall windows** (122 in 9.7s), which
  reads as real lag, not just background polling.

## Client-side note (no action needed there)
Showrunner push cadence is healthy and is NOT the cause; the buffer band (currently 30/55)
only tunes chat-reply latency, not these stalls. The client already logs the join key
producer-side (`supervisor.heygen_realtime_workflow_id … datadog_join_key=<id>`).
