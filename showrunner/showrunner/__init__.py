"""AI browser streamer showrunner core.

This package is the new control-plane spine. It should stay independent of
HeyGen, Playwright, OBS, and any single content format. Adapters can talk to
those systems; this core owns policy, durable events, and memory.
"""

