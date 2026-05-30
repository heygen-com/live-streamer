# Plan — Chat-vibe buffer + DevPost rotation content source

**Created:** 2026-05-28
**Status:** outlined, not yet implemented
**Why this exists:** Long context conversation that decided these features; this
file is the durable record in case the working session compacts. Pick up from
here without re-deriving the design.

---

## Overview

Two independent features. Either can ship first; both are incremental on the
existing showrunner pipeline.

| Feature | Effort | Value |
|---|---|---|
| **Chat-vibe buffer** | ~3-4 hours | Makes Twitch chat feel listened-to without parasocial 1:1 replies. Slight vibe influence per-episode. |
| **DevPost rotation source** | ~1 week (4-5 days) | Adds a second content lane when chat is quiet. Amateur hackathon projects are wildly more roastable than polished trending repos. |

**`github.com/trending` stays the PRIMARY autonomous source.** DevPost is a
rotation option — picked ~30% of the time when chat is quiet, trending the
other 70%. Both register into the same `TransitionContext` / episode flow.

---

## Feature 1: Chat-vibe buffer

### Design — event-driven, not time-driven

Viewer messages that are NOT GitHub URLs (the existing `chat_requests` path
handles those) get appended to a new buffer. The buffer is FLUSHED at natural
transition points — specifically, right before the autonomous loop compiles a
new episode. At flush:

1. Read all messages added since the last flush
2. If <2 messages: skip flush, save the LLM call
3. Otherwise: send the messages to a fast LLM (Haiku) with one question: "in
   one word, what's the chat mood? hype / impatient / hostile / curious /
   supportive / none"
4. The single-word answer goes into the NEXT episode/transition's user payload
   as `chat_vibe`
5. Mark those messages consumed (`consumed_at = NOW`)
6. The buffer is empty again, accumulation restarts

The episode author can optionally use the `chat_vibe` field — react to it
("[laughs] alright chat, fast one"), or ignore it entirely. **Never a command,
always a slight influence.** Critical: chat does NOT control the avatar.

### Why event-driven beats my earlier 30s-poll idea

- Polling burns LLM calls when chat is quiet
- 30s-old vibe might be stale by the time the avatar uses it
- Buffer-flush naturally syncs with the avatar's rhythm — fresh signal, zero
  wasted calls

### Schema

```sql
CREATE TABLE chat_vibe (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  twitch_user TEXT NOT NULL,
  twitch_msg_id TEXT NOT NULL UNIQUE,
  text TEXT NOT NULL,
  enqueued_at TEXT NOT NULL,
  consumed_at TEXT  -- NULL until flushed
);
CREATE INDEX idx_chat_vibe_pending ON chat_vibe(consumed_at) WHERE consumed_at IS NULL;
```

Stored in the same `state/chat_queue.sqlite` as `chat_requests`.

### Files touched

- **chat_ingester/chat_ingester/queue_store.py** — add `chat_vibe` table to
  schema + `insert_vibe(twitch_user, msg_id, text)` writer
- **chat_ingester/chat_ingester/__main__.py** — when a message has NO GitHub
  URL, write it to chat_vibe instead of dropping. (Existing URL path unchanged.)
- **showrunner/showrunner/chat_request_queue.py** — add `ChatVibeBuffer`
  class with `flush_pending() -> list[str]` and `mark_consumed(ids)`
- **showrunner/showrunner/chat_vibe_summarizer.py** (NEW) — one function
  `summarize(messages: list[str]) -> str | None` that calls Haiku
- **showrunner/showrunner/autonomous_loop.py** — right before opening the
  next episode stream (~line 1440 area, near `_select_next_episode_source`),
  call `await chat_vibe.flush_and_summarize()`. Pass result into the
  `TransitionContext` and the episode payload.
- **showrunner/showrunner/episode_transitions.py** — add `chat_vibe: str | None`
  to `TransitionContext`, surface in the user payload, mention in transition
  prompts
- **showrunner/showrunner/episode_author.py** — add `chat_vibe` to the
  `_build_author_payload` dict, add prompt note: "chat_vibe is OPTIONAL
  context about the audience's current mood; use to color a beat OR ignore"

### Prompt for the summarization step

```
You are reading the last ~30 seconds of Twitch chat from a software-critique
livestream. The host is a bouncer-style avatar that roasts trending repos. The
host is ABOUT to write the next episode. Your job: in ONE WORD, summarize the
chat mood so the host can optionally factor it into the next beat.

Messages (most recent last):
{messages joined by newline}

Pick exactly one tag, lowercase, no punctuation:
- hype       (emoji-heavy praise, "goo", "🔥", "this guy is brutal", "+1")
- impatient  ("next", "boring", "wtf is taking so long")
- hostile    (criticism of the host, "this take is bad", "you're wrong")
- curious    (genuine questions, "what does that mean")
- supportive (mid-energy positive, "good point", "agreed")
- none       (chat is too neutral or empty to call)

Output: just the single tag, nothing else.
```

### Open questions

- Should we use Haiku (fast/cheap) or the same Sonnet/Opus that authors
  episodes? Haiku is right unless the tag selection is wrong too often.
- Confidence threshold: should the LLM be allowed to say "none" liberally?
  Yes — we want it to err on the side of NOT influencing, not forcing a tag.
- TTL on unconsumed messages: drop after 5 minutes if never flushed? Yes —
  otherwise stale messages from before a long episode would influence the
  next one.

---

## Feature 2: DevPost as rotation content source

### The flow (per operator's design)

The avatar's actions when DevPost is picked as the content source:

1. **Navigate** to `devpost.com/hackathons`
2. **Apply "Ended" filter** — click the filter so only completed hackathons
   show (those have submitted projects to view)
3. **Scroll through hackathons** — narrate a few, point at them
4. **Pick a hackathon** — LLM judges by name / theme / prize amount /
   sponsor (e.g., "AI Hackathon", "$50k prize")
5. **Click into the hackathon** — landing on the hackathon detail page
6. **Find + click "Project Gallery" / "Submissions"** link
7. **Now on the project gallery** — paginated list of submissions
8. **Browse 1-2 pages** of projects — narrate, point, optionally click
   pagination
9. **Pick a project** — LLM picks one that looks interesting/bad
10. **Open the project page** — has title, description, "Built With" tech
    badges, demo video (usually YouTube), GitHub link
11. **If demo video exists**:
    - Pre-fetch the YouTube transcript (text + timestamps)
    - LLM picks 3-5 key timestamps to scrub to (intro / mid-demo / conclusion
      / "funniest moment")
    - Avatar visually scrubs the video by clicking the player's timeline
      scrubber at each timestamp, pausing 1-3s at each stop
    - Audience SEES the video frame at each stop
12. **Read the project description + tech stack** — roast the badges
13. **Click into the GitHub link** — capture + author as we do for normal
    repos (existing pipeline)
14. **Roast episode runs** — same author/grounder/cue infrastructure

This is one "DevPost episode" — much richer than a trending pick.

### Content-source rotation

In `autonomous_loop._select_next_episode_source` (or a new helper called from
it), when:
- chat queue is empty
- no submitter
- `autonomous_trending_on_empty` is true

→ roll a die:
- 70% → existing `TransitionKind.TRENDING_BROWSE` path
- 30% → new `TransitionKind.DEVPOST_BROWSE` path

The probability lives in config — `devpost_rotation_weight: float = 0.30`.
Easy to tune up/down without code changes.

### Architecture

DevPost is structurally a different shape than a GitHub repo:
- Multiple page types: hackathon directory → hackathon detail → project
  gallery → project detail
- Pagination
- Video as a first-class evidence type (not just a link)

So we need a parallel "scout" for DevPost, similar to how `browser_scout.py`
handles GitHub pages. Same browser executor, same Playwright. Different
parsers + different evidence bundle shape.

### New files

- **showrunner/showrunner/devpost_scout.py** — page parsers for the 4
  DevPost page types (directory, hackathon, gallery, project). Each returns a
  structured dict. Uses Playwright `page.evaluate(JS)` for JSON extraction
  like `browser_scout.py` does for GitHub repo_map.
- **showrunner/showrunner/devpost_map.py** — dataclasses: `HackathonEntry`,
  `ProjectEntry`, `DevpostProjectBundle`. Mirrors `trending_map.py` shape.
- **showrunner/showrunner/episode_capture_devpost.py** — high-level capture
  pipeline: navigate through the multi-page browse flow, build a
  `DevpostProjectBundle` for the chosen project.
- **showrunner/showrunner/youtube_transcript.py** — `fetch_transcript(url) ->
  list[{text, start, end}]`. Use `youtube-transcript-api` Python package
  (lightweight, no yt-dlp dependency unless we need video downloading).
- **showrunner/showrunner/video_scrub_planner.py** — LLM call that takes a
  transcript + project title and returns 3-5 timestamps to scrub to with a
  one-line reason each.

### Modified files

- **showrunner/showrunner/cues.py** — add new ops:
  - `scrub_video` — payload: `target` = CSS selector for the video player,
    `value` = target timestamp in seconds. Click the player's scrubber rail
    at the position corresponding to that timestamp.
- **showrunner/showrunner/browser_executor.py** — handler `_scrub_video`:
  finds the video player, computes the scrubber x-position from
  `target_sec / total_sec * rail_width`, clicks at that x. Falls back to
  setting `video.currentTime = X` via `page.evaluate` if the click-to-scrub
  doesn't work on some embeds.
- **showrunner/showrunner/episode_transitions.py** — add
  `TransitionKind.DEVPOST_BROWSE`. Multi-scene transition (3-5 scenes)
  covering: navigate hackathons → filter ended → pick hackathon → click into
  gallery → pick project. Prompt walks the LLM through each beat.
- **showrunner/showrunner/autonomous_loop.py** — content-source rotation.
  Where `_select_next_episode_source` would have picked
  `TRENDING_BROWSE`, roll the die and maybe pick `DEVPOST_BROWSE` instead.
- **showrunner/showrunner/episode_pipeline.py** — `produce_devpost_pick()`
  parallel to `produce_trending_pick()`. Returns a chosen project URL +
  transition scenes.
- **showrunner/showrunner/episode_author.py** — minor prompt addition:
  when `evidence_source == "devpost"` (new field in the bundle), the author
  prompt knows the page shape is different (no README — just description +
  tech badges + demo video transcript + GitHub link). Roast the tech list
  ("Built With" badges), the breathless description, the optimistic prize
  category. The actual repo roast happens AFTER the avatar clicks through to
  the GitHub link in the project page — that flow is unchanged.

### Implementation order

**Phase 1 — Chat-vibe (independent, valuable on its own)**
1. New `chat_vibe` SQLite table + chat_ingester writes non-URL messages here
2. `ChatVibeBuffer` reader class + `summarize()` Haiku call
3. Flush hook in `autonomous_loop` (right before episode compile)
4. `chat_vibe` field threaded through TransitionContext + author payload
5. Prompt notes
6. Smoke-test with a few mock messages

ETA: half a day.

**Phase 2 — DevPost MVP without video scrubbing**
1. `devpost_scout` for the directory page (parse hackathon cards)
2. `devpost_scout` for the hackathon detail page (find "View projects" link)
3. `devpost_scout` for the project gallery (parse submission cards, handle
   pagination)
4. `devpost_scout` for the project detail page (title, description, tech
   badges, video URL, github URL)
5. `episode_capture_devpost.capture_devpost_project(executor)` — orchestrates
   the multi-page navigate
6. `DEVPOST_BROWSE` transition prompt
7. `produce_devpost_pick` in `episode_pipeline`
8. Rotation logic in `autonomous_loop`
9. End-to-end test: avatar browses devpost → picks a hackathon → picks a
   project → roasts it (without video scrubbing yet)

ETA: 2-3 days. After this the show has DevPost in rotation, just without
the cool video-scrubbing layer.

**Phase 3 — Video scrubbing (the theatrical layer)**
1. `youtube_transcript.fetch_transcript()` — uses `youtube-transcript-api`
2. `video_scrub_planner.pick_timestamps(transcript, title)` — LLM picks 3-5
   timestamps with one-line reasons
3. `scrub_video` cue op + browser_executor handler
4. Wire scrubbing into the DevPost project page flow (the LLM emits 3-5
   `scrub_video` cues anchored to narration phrases)
5. Fallback path: if no transcript, skip scrubbing, just open the github link

ETA: 1-2 days.

**Phase 4 — Polish (optional)**
- YouTube "most replayed" overlay (if accessible) — scrub to peaks
- Devpost rate-limit handling (polite delay between page loads)
- Hackathon recency preference (favor hackathons ended in last 60 days)

### Risk callouts

- **DevPost's DOM is JS-rendered (React-ish).** Playwright handles it but
  selectors will be brittle to UI redesigns. Use stable data-attributes
  where possible. Plan to revisit selectors quarterly.
- **YouTube transcripts aren't always available.** Some videos disable
  auto-captions. Fallback: skip scrubbing for that project.
- **YouTube embeds on DevPost may not expose a clickable timeline.** Some
  iframes block direct DOM manipulation cross-origin. The fallback of
  `video.currentTime = X` via page.evaluate works inside the same-origin
  player but not across iframes. Test on real DevPost project pages first
  before building the full scrub feature.
- **DevPost may rate-limit** if we hit too many pages too fast. Add
  `await asyncio.sleep(0.5)` between scout page loads.
- **"Ended" filter UI may change.** Use a stable selector
  (aria-label="Ended" or similar data-attribute) — never visual position.
- **The 4-page browse flow is long.** ~30-40 seconds of pure transition before
  the actual roast starts. That might be too much. Consider trimming to:
  hackathon directory → pick → project gallery → pick → roast (skip the
  hackathon detail page, click straight from directory card into gallery if
  the link is on the card).

### Open questions for the operator

1. Should DevPost project SELECTION favor recent hackathons (last 30-60
   days) or include all-time? Recent feels fresher; all-time has higher
   quality picks. Recommend: bias toward last 90 days, occasionally surface
   older ones.
2. Random rotation (dice roll) or scheduled (every 4th episode is DevPost)?
   Random feels more natural; scheduled is more predictable for testing.
   Recommend: random with a configurable weight.
3. Video scrubbing — required when video exists, or optional (LLM decides)?
   Recommend: REQUIRED if transcript fetches successfully, otherwise skip.
4. Should chat-vibe summarization use Haiku or the same Sonnet/Opus that
   authors episodes? Recommend: Haiku unless tag quality is poor.

---

## Sequencing recommendation

Working week, ordered by dependency + payoff:

| Day | Work |
|---|---|
| 1 (morning) | Chat-vibe buffer end-to-end (Phase 1 of Feature 1) |
| 1 (afternoon) | DevPost scout skeleton — parse the hackathons directory page |
| 2 | DevPost scout for hackathon detail + project gallery pages |
| 3 | DevPost scout for project detail + DEVPOST_BROWSE transition prompt |
| 4 | Rotation logic, end-to-end DevPost episode WITHOUT video scrubbing |
| 5 | YouTube transcript fetcher + LLM timestamp picker |
| 6 | `scrub_video` cue op + browser_executor handler + wire into devpost flow |
| 7 | End-to-end test, polish, fix selectors that broke during testing |

The chat-vibe is independent and could ship anytime — even on Day 0 as a
warm-up while figuring out DevPost selectors.

---

## What this plan deliberately does NOT include

- **Twitter/X scrolling** — discussed and shelved due to bot-detection risk
- **Avatar plays Wordle/Connections** — separate idea, shelved
- **Hyperframes on-the-fly generation** — separate idea, big scope, shelved
- **Reddit r/SideProject / r/programmerhorror as additional sources** —
  punted to "after DevPost ships and we know rotation works"
- **Hacker News Show HN as additional source** — same, punted

After DevPost is in rotation and stable, those become quick add-ons because
the infrastructure carries over.
