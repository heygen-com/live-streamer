# Legacy Repo-Review Prototype

This package is no longer the target architecture for the streamer.

It proved useful pieces:

- Claude script generation can feed Module 1.
- Marker parsing and word-timestamp scheduling work.
- The queue-feeder path can keep HeyGen speaking.
- Repo-review prompts can generate usable broadcast segments.

But it should not be extended as the main 7-day streamer brain.

Reasons:

- It is anchored to GitHub repo review instead of universal browser hosting.
- It treats generated scripts as the primary queue, not as disposable drafts
  governed by a showrunner commit policy.
- It does not own durable multi-day memory.
- It does not model browser actions as first-class planned performance events.
- It cannot make reliable freshness decisions for chat or live events without
  a committed-queue and HeyGen-runway policy.

New work should go into `../showrunner/`.

Reusable code may be copied or adapted from here, especially:

- `word_tracker.py`
- `markers.py`
- `cues.py`
- `queue_feeder.py` only as a reference for Module 1 HTTP integration
- tests that pin word/cue timing contracts

Do not build new product logic here unless it is specifically a compatibility
adapter while migrating to the showrunner architecture.
