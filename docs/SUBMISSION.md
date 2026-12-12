# Submission pack: FIXVERI (Merry Shipmas 2026, Fetch.ai "Get your agent hired")

Status words: READY (verified), PENDING (waiting on the named step). Nothing here has been submitted. Only the
event app's confirmation and the emailed receipt prove a submission.

## Fields

| Field | Value | Status |
|---|---|---|
| Project name | FIXVERI | READY |
| One-line pitch | FIXVERI finds what is broken on your website, gives you a repair prompt for your coding tool, and verifies the fix with an independent retest. | READY |
| Category | Intelligent Debugging Engine | READY |
| Team size | 1 | READY (change if a teammate joins) |
| Example prompt (1 line) | `demo` | READY |
| Agent name | FIXVERI | READY |
| Agent address | `agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0` | READY: Agentverse Almanac API reports status `active`, type `mailbox` (registered 12 Dec 2026) |
| ASI:One direct URL | `https://asi1.ai/ai/agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0` | READY: in a real browser (12 Dec, about 14:33 GMT) the page shows the FIXVERI agent with the handle `@fixveri` and its description. ASI:One's `/ai/` route looks the value up as an address: `https://asi1.ai/ai/fixveri` answers "Agent with address fixveri not found" |
| Agentverse profile URL | https://agentverse.ai/agents/details/agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0/profile | READY: page title "FIXVERI (@fixveri) \| Agentverse" |
| ASI:One shared-chat URL | asi1.ai: open the demo chat, search icon in the left sidebar, "Share chat" | PENDING: a real demo conversation in ASI:One |
| Live website | https://fixveri.com (Vercel; domain verified 12 Dec 14:32 GMT; checked in a real browser: HTTP 200, valid TLS, 0 console errors, 0 CSP violations, no horizontal overflow; https://www.fixveri.com answers 308 to it; also served at https://fixveri-rho.vercel.app) | READY |
| Repository URL | https://github.com/Dariusopenshield/fixveri (public, default branch `fixveri-v1`; README lists the agent name, address and badges) | READY: a fresh clone installs with `uv sync --frozen`, passes `ruff check app tests fixtures` and 1,368 tests (1 POSIX-only skip on Windows) and builds the site |
| Write-up | the repository README and https://fixveri.com | READY |
| Demo video (3-5 min) | shows the agent's primary task inside ASI:One | PENDING: record after registration (script in `docs/DEMO_SCRIPT.md`) |

## Live evidence: acknowledgement and response time

12 Dec 2026, about 13:40 GMT: a separate test agent on the build machine chatted with the live FIXVERI agent, playing
the user. Its messages reached FIXVERI through the Agentverse mailbox, as ASI:One's do; FIXVERI's replies went straight
to the test agent's own endpoint, whereas replies to an ASI:One user go through ASI:One's endpoint, which can refuse
them (see ASI:One below). Times are from sending each message:

| Message | ChatAcknowledgement | Reply |
|---|---|---|
| StartSession + `demo` | 2.0 s | 2.2 s: the demo plan and a **confirm** prompt |
| `confirm` | 1.4 s | 1.6 s: job queued; 8.4 s: the full report (PASS 3, FAIL 2, starting with C3 Mobile fit) |

A second run at about 14:27 GMT, with the build machine on a VPN, measured: `demo` acknowledged in 1.9 s and answered
in 3.2 s; `confirm` acknowledged in 2.0 s, queued in 3.2 s, full report in 7.1 s (PASS 3, FAIL 2). A third run at
23:18 GMT, after the final reply-retry change was deployed, measured: `demo` acknowledged in 1.6 s and answered in
2.0 s; `confirm` acknowledged in 1.5 s, queued in 1.9 s, full report in 8.6 s (PASS 3, FAIL 2).

The challenge requires an immediate acknowledgement and a response under 20 s. The runs above meet both; they do not
cover an ASI:One user whose messages ASI:One is refusing (see ASI:One below).

## Disclosure text (paste as-is)

Built during the event window (from 12 Dec 2026, 03:00 UTC) in an empty repository; the code was first committed at
publication, and later commits are documentation, website and test-fixture fixes plus two agent fixes found in live
ASI:One use (accepting a message that carries an @mention, and retrying replies ASI:One refuses). Prior material: two planning directives written before the event (no code). AI tools: Claude Code
(Anthropic) wrote most of the code under the builder's direction; the core behaviour is covered by 1,369 automated
tests in the repository, while the real-site ownership-proof fetch and the release-server isolation self-test are not
exercised yet (real-site checks are off in the pilot). Third-party software: FastAPI, uvicorn, Jinja2, pydantic,
Playwright, httpx and Fetch.ai uAgents (all permissive licences; `uv run pip-licenses` lists them). The product was
renamed during the event from its working name, SHIPCHECK AI, to FIXVERI.

## Sponsor technology actually used

| Sponsor | Used for | Status |
|---|---|---|
| Fetch.ai uAgents + Agent Chat Protocol | the FIXVERI agent and its chat protocol | ACTIVE |
| Agentverse | mailbox registration and the agent profile | ACTIVE (registered, mailbox, handle `@fixveri`) |
| ASI:One | where users hire and talk to FIXVERI | ACTIVE: a real ASI:One chat reached FIXVERI on 12 Dec 2026 at 14:39 and it replied there; ASI:One puts the @mention into the message text, which the agent strips before parsing since 14:46. From 14:46 ASI:One's receiving endpoint refused 15 of FIXVERI's messages to one ASI:One user with `429 Rate limit exceeded` (none before), and each was lost. From 15:02 a refused message was retried in order with waits of 2, 5, 12 and 30 s (about 50 s in all): retries got four refused messages accepted (at 16:02, 16:34 and 16:35, for three ASI:One users; three of them on the fifth attempt, about 50 s after the first refusal), but at 16:35 and 16:41 two messages were refused on every attempt and lost. Those refusals fit about one accepted message per user a minute. Since 22:48 the agent retries about 5 s, 20 s, 62 s and 2 minutes after the first refusal (each wait plus up to 15% random jitter), skips acknowledgements to a user whose replies are waiting for a retry, and keeps a reply and a report sent at the same moment in order. That has not yet been tested against a live ASI:One throttle |
| Luxor, Nebius, OpenAI, Linq, Shelled AI, Lovable | not used in this build | NOT USED (shown as "planned" on the website) |

## London hub, Saturday 12 Dec (host guidance)

1. Check in on Luma at the door and enter the hub's rotating code in the event app.
2. 15:00 feedback round, the **2/2/1 gate** that unlocks Submit (needs a person in the app):
   * give 2 notes to other teams (at least 45 s each, through the app's tester link);
   * receive 2 notes on our working v1 (testers use https://fixveri.com and the ASI:One link: `demo`, then `confirm`);
   * ship 1 change tied to that feedback (tell Claude the note; it ships the change and you record it in the app).
3. **Submit on site before 16:00 London time** in the event app. Judging starts at 16:00.
4. 17:00 finalist demos use live URLs only (no decks): open the ASI:One URL, say `demo`, then `confirm`,
   `prompt C5`, `fix demo`, `retest` and `confirm` (C3 and C5 show FIXED).

## Fetch.ai submission (by 19 Dec 21:00 UTC, before the global close on 20 Dec 07:59 UTC)

Register through the **ASI:One submission agent for London** with: project name, your name, your email, team size,
write-up link, demo video URL, repository URL, Agentverse profile URL and the ASI:One shared-chat URL. Then submit in
the event app as well.
