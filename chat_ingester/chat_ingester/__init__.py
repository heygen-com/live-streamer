"""Twitch chat ingester for the live-streamer Repo Roast Court show.

Reads Twitch IRC, filters to GitHub repo URLs, pre-bakes a host-voice
acknowledgment via Anthropic Haiku, and writes the request to a SQLite
queue. The showrunner reads that queue between scenes and turns each
pending request into a real ack micro-segment + browser navigation.

Single-writer (this module), single-reader (showrunner) over SQLite
WAL — no cross-process locking needed.
"""
