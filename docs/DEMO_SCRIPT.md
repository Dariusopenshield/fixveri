# Demo video script (3 to 5 minutes, recorded in ASI:One)

Rules for the recording: show the real agent in ASI:One; show results as they arrive (no edited-in results); say
"synthetic demo shop" whenever the demo site is on screen; do not claim users, revenue or savings.

| Time | Screen | Voice-over (plain English) |
|---|---|---|
| 0:00-0:20 | website hero (https://fixveri.com, or https://fixveri-rho.vercel.app until its DNS verifies) | "You can build an app in an afternoon. FIXVERI tells you what a first visitor would hit, gives you the fix as a prompt for your coding tool, and proves the fix worked. Find it. Fix it. Verify it." |
| 0:20-0:35 | ASI:One, the FIXVERI direct URL | "FIXVERI is a Fetch.ai agent. You hire it inside ASI:One. I'll say: demo." |
| 0:35-1:15 | agent reply, then **confirm**, then the report | "The demo runs on a synthetic shop with two planted problems, so nothing real is touched. FIXVERI opens it in an isolated browser and runs five read-only checks. Here is the report: reachability, heading and call to action pass. Mobile fit fails: the page is wider than a phone screen. The Register link leads to an error page." |
| 1:15-1:55 | **prompt C5** | "For each failure I get a copy-ready repair prompt with the evidence: what was expected, what was observed, and what not to touch. I paste this into Claude Code, Codex, Cursor or Lovable." |
| 1:55-2:35 | **fix demo**, then **retest** | "In the demo I simulate the fix. Retest runs the same five checks as a new linked job and compares them: mobile fit FIXED, destination FIXED, the rest unchanged. That's the verified part: no fix counts until a retest proves it." |
| 2:35-3:15 | **check https://example-you-own.com** (the pilot agent replies that real-site checks are switched off) | "For a real site, FIXVERI first asks for proof that you control it: a meta tag or a small file. A public address is not permission. Real-site checks run only on infrastructure whose network isolation passes a self-test, and this pilot server has not passed it yet, so the agent says so and points back to the demo. The demo always works." |
| 3:15-3:45 | Agentverse profile, then the GitHub README | "Under the hood: uAgents with the Agent Chat Protocol over an Agentverse mailbox. Verdicts come from deterministic code, not from an AI model. Evidence is private, hash-verified and deleted after seven days or on request." |
| 3:45-4:15 | website packages section | "FIXVERI ONE is the slice that is built today. DEV, SUPER and ENTERPRISE are planned, and the prices are hypotheses we are testing, not offers." |
| 4:15-4:30 | slogan | "FIXVERI. Build anything. Debug effortlessly. Ship confidently." |

Before recording: the agent must be running (`python -m app.main`), registered, and reachable from ASI:One; run the
demo once off-camera to warm the browser.
