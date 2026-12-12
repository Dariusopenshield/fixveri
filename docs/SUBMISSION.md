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
| ASI:One direct URL | `https://asi1.ai/ai/fixveri` | PENDING: open it in a browser and confirm it starts a FIXVERI chat (Agentverse shows the handle `@fixveri`; asi1.ai rate-limited the automated check) |
| Agentverse profile URL | https://agentverse.ai/agents/details/agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0/profile | READY: page title "FIXVERI (@fixveri) \| Agentverse" |
| ASI:One shared-chat URL | asi1.ai: open the demo chat, search icon in the left sidebar, "Share chat" | PENDING: a real demo conversation in ASI:One |
| Live website | https://fixveri-rho.vercel.app (production deployment, checked in a real browser: HTTP 200, security headers, 0 console errors, 0 CSP violations); https://fixveri.com once its DNS verification completes | READY (vercel.app URL); PENDING: fixveri.com DNS |
| Repository URL | https://github.com/Dariusopenshield/fixveri (public, default branch `fixveri-v1`; README lists the agent name, address and badges) | READY: a fresh clone installs with `uv sync --frozen`, passes `ruff` and 1,330 tests (1 POSIX-only skip on Windows) and builds the site |
| Write-up | the repository README and the website | READY (README, https://fixveri-rho.vercel.app); PENDING: https://fixveri.com DNS |
| Demo video (3-5 min) | shows the agent's primary task inside ASI:One | PENDING: record after registration (script in `docs/DEMO_SCRIPT.md`) |

## Live evidence: acknowledgement and response time

12 Dec 2026, about 13:46 GMT: a separate test agent on the build machine chatted with the live FIXVERI agent through
the Agentverse mailbox (the same route ASI:One uses), playing the user. Times are from sending each message:

| Message | ChatAcknowledgement | Reply |
|---|---|---|
| StartSession + `demo` | 2.0 s | 2.2 s: the demo plan and a **confirm** prompt |
| `confirm` | 1.4 s | 1.6 s: job queued; 8.4 s: the full report (PASS 3, FAIL 2, starting with C3 Mobile fit) |

The challenge requires an immediate acknowledgement and a response under 20 s.

## Disclosure text (paste as-is)

Built during the event window (from 12 Dec 2026, 03:00 UTC) in an empty repository; the code was committed once, at
publication. Prior material: two planning directives written before the event (no code). AI tools: Claude Code
(Anthropic) wrote most of the code under the builder's direction; the core behaviour is covered by 1,331 automated
tests in the repository, while the real-site ownership-proof fetch and the release-server isolation self-test are not
exercised yet (real-site checks are off in the pilot). Third-party software: FastAPI, uvicorn, Jinja2, pydantic,
Playwright, httpx and Fetch.ai uAgents (all permissive licences; `uv run pip-licenses` lists them). The product was
renamed during the event from its working name, SHIPCHECK AI, to FIXVERI.

## Sponsor technology actually used

| Sponsor | Used for | Status |
|---|---|---|
| Fetch.ai uAgents + Agent Chat Protocol | the FIXVERI agent and its chat protocol | ACTIVE |
| Agentverse | mailbox registration and the agent profile | ACTIVE (registered, mailbox, handle `@fixveri`) |
| ASI:One | where users hire and talk to FIXVERI | PENDING: first real chat in ASI:One |
| Luxor, Nebius, OpenAI, Linq, Shelled AI, Lovable | not used in this build | NOT USED (shown as "planned" on the website) |

## London hub, Saturday 12 Dec (host guidance)

1. Check in on Luma at the door and enter the hub's rotating code in the event app.
2. 15:00 feedback round, the **2/2/1 gate** that unlocks Submit (needs a person in the app):
   * give 2 notes to other teams (at least 45 s each, through the app's tester link);
   * receive 2 notes on our working v1 (testers use the website, https://fixveri-rho.vercel.app or https://fixveri.com
     once its DNS verifies, and the ASI:One URL: `demo`, then `confirm`);
   * ship 1 change tied to that feedback (tell Claude the note; it ships the change and you record it in the app).
3. **Submit on site before 16:00 London time** in the event app. Judging starts at 16:00.
4. 17:00 finalist demos use live URLs only (no decks): open the ASI:One URL, say `demo`, then `confirm`,
   `prompt C5`, `fix demo` and `retest` (C3 and C5 show FIXED).

## Fetch.ai submission (by 19 Dec 21:00 UTC, before the global close on 20 Dec 07:59 UTC)

Register through the **ASI:One submission agent for London** with: project name, your name, your email, team size,
write-up link, demo video URL, repository URL, Agentverse profile URL and the ASI:One shared-chat URL. Then submit in
the event app as well.
