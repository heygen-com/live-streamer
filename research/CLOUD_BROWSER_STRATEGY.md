# Cloud Browser Strategy

Last updated: 2026-05-24

## Short Verdict

Do not replace the local headed Chrome runtime for v1.

Bright Data Browser API / Agent Web Access and Browser Use Cloud are useful, but the live stream needs an OBS-visible browser that executes cues against the HeyGen media clock. A remote managed browser is a great scout, unblocker, fallback, or future runtime adapter. It is not automatically a better viewer-facing browser until it proves:

- stable visual output that OBS can capture cleanly,
- deterministic cue timing from our media clock,
- action telemetry compatible with the debug UI,
- explicit cleanup so paid sessions do not leak,
- long enough session limits for the actual show.

## What The Cloud Providers Mean By "Cloud Browser"

The practical pattern is:

- A managed Chromium instance runs on provider infrastructure.
- The provider gives us either a natural-language agent API or a raw CDP endpoint.
- We connect with Playwright/Puppeteer/Selenium over CDP.
- The provider adds managed proxies, fingerprint/stealth tuning, CAPTCHA handling, live preview, recording, and persistent browser profiles.
- Profiles preserve cookies/localStorage/saved state across sessions when sessions are stopped cleanly.

That is valuable. The strategy to copy is the separation:

```text
planner/state -> browser adapter -> local Chrome or remote CDP browser
```

The showrunner should not care whether an action goes to local Playwright or a remote CDP browser, but the local adapter remains the default until the remote adapter passes media-sync and capture tests.

## Browser Use Cloud

Confirmed from Browser Use docs and local repo review:

- Cloud Quickstart describes managed AI browser automation with stealth browsers, CAPTCHA solving, residential proxies, and managed infrastructure.
- Browser Use has two modes:
  - Agent mode: submit a task and let their hosted agent work.
  - Browser mode: create/connect to a raw remote browser through CDP.
- Direct CDP works with Playwright using:
  - `wss://connect.browser-use.com?apiKey=...&proxyCountryCode=us`
  - or SDK-created `browser.cdp_url`.
- Query/runtime knobs include `profileId`, `proxyCountryCode`, screen width/height, and timeout.
- Sessions have a `live_url`/`liveUrl` for viewing the remote browser.
- Profiles persist cookies/localStorage/saved passwords, but profile state is saved only when the session is stopped cleanly.
- Browser Use docs say proxy country supports 195+ countries and defaults to a US residential proxy.
- Local Browser Use repo notes paid browser sessions can run up to 4 hours; free is shorter.

Good use for us:

- Future `RemoteBrowserExecutor` adapter via `connect_over_cdp`.
- Scout/unblocker for pages local Chrome cannot read.
- Offscreen research worker that returns page state, extracted text, and screenshots while the OBS browser stays local.
- Possible long-run backup if local Google/Search access gets noisy.

Bad use for v1:

- Letting their hosted agent author and execute the stream directly. It optimizes task completion, not our avatar speech/cue timeline.
- Relying on their live preview as the viewer surface before we measure latency, resolution, cursor rendering, and OBS capture behavior.

## Bright Data

Confirmed from Bright Data docs:

- Agent Web Access is positioned as infrastructure for AI agents with automated CAPTCHA solving, proxy management, browser automation, and real-time web access.
- Browser API runs scraping logic in fully managed cloud browsers.
- Browser API handles proxy rotation, browser fingerprint management, custom headers/session handling, CAPTCHA detection/solving, retries, and session recovery.
- It integrates with Playwright, Puppeteer, and Selenium.
- Bright Data MCP includes browser tools such as navigate, back, forward, ARIA snapshot, click by ref, type by ref, screenshot, network requests, get text/html, scroll, and scroll to ref.

Good use for us:

- A Bright Data MCP or Browser API scout for protected/public pages where local Chrome fails.
- Search/extract worker for public web facts or structured data.
- Backup page reader for pages that block normal automation.

Bad use for v1:

- Making the live show dependent on anti-bot/unblocking. The demo should feel like a real streamer browsing normal pages, not like a scraping product demo.
- Swapping the viewer-facing local headed Chrome before we prove its remote session can be captured, controlled, and timed.

## Compliance Boundary

Use these systems only for pages we are allowed to access, public content, owned/test accounts, or explicit demo flows. Do not make the stream about evading access controls. For this project, CAPTCHA/proxy/stealth are reliability tools for legitimate browsing, not the core demo value.

## Integration Plan

Phase 1, no runtime swap:

- Keep local `BrowserExecutor` as the OBS/browser runtime.
- Keep persistent local profile support for Google login.
- Add cloud strategy docs only.

Phase 2, adapter spike:

- Add `RemoteBrowserExecutor` behind the same action contract.
- Connect with Playwright `connect_over_cdp`.
- Required config:
  - provider: `browser_use` or `bright_data`,
  - API key env var,
  - profile id,
  - proxy country,
  - screen width/height,
  - timeout.
- Required telemetry:
  - create/connect latency,
  - action latency,
  - screenshot latency,
  - live preview URL,
  - cleanup status,
  - cost/session duration.

Phase 3, prove before using live:

- Run the same command-lab matrix against local Chrome and remote CDP.
- Compare screenshot quality, cursor visibility, click/scroll/highlight behavior, and action latency.
- Confirm OBS capture path.
- Confirm session cleanup every time.
- Only then consider remote browser as a viewer-facing runtime.

## Source Links

- Bright Data Agent Web Access: https://docs.brightdata.com/ai/agents.md
- Bright Data Browser API introduction: https://docs.brightdata.com/scraping-automation/scraping-browser/introduction.md
- Bright Data Browser API quickstart: https://docs.brightdata.com/scraping-automation/scraping-browser/quickstart.md
- Bright Data MCP tools: https://docs.brightdata.com/ai/mcp-server/tools.md
- Browser Use Cloud quickstart: https://docs.browser-use.com/cloud/quickstart.md
- Browser Use CDP docs: https://docs.browser-use.com/cloud/browser/playwright-puppeteer-selenium.md
- Browser Use profiles: https://docs.browser-use.com/cloud/guides/authentication.md
- Browser Use proxies: https://docs.browser-use.com/cloud/browser/proxies.md
- Local Browser Use clone: `/Users/ularkimsanov/Desktop/browser-agent-references/browser-use`
