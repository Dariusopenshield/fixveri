# FIXVERI: Find it. Fix it. Verify it.

![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)
![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)

**Intelligent Debugging Engine.** Build anything. Debug effortlessly. Ship confidently.

FIXVERI is a Fetch.ai agent that you hire inside an ASI:One conversation. Tell it what is broken on a website you own:
it opens the page in an isolated browser, runs five read-only checks, explains what a first visitor would hit in plain
English, gives you a copy-ready repair prompt for your own coding tool, and re-tests after your fix with a
before/after comparison.

Website: https://fixveri.com (also served at https://fixveri-rho.vercel.app). Built for **Merry Shipmas 2026**
(NERDCONF x Fetch.ai), Fetch.ai challenge **"Get your agent hired"**.

## Try it in 30 seconds

1. Open FIXVERI in ASI:One:
   https://asi1.ai/ai/agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0 (or @mention that address in
   any ASI:One chat with the Agents toggle on).
2. Say `demo`. FIXVERI acknowledges and replies with the demo plan.
3. Say `confirm`. The report arrives in the chat within seconds (8.4 s measured with a test agent; if ASI:One refuses
   a reply, FIXVERI retries it for up to about 2 minutes):
   PASS 3, FAIL 2 (C3 Mobile fit, C5 Destination), each with expected vs observed values.
4. Say `prompt C5` for a copy-ready repair prompt, then `fix demo`, `retest` and `confirm`: C3 and C5 come back FIXED.

The live agent runs the demo only. Real-site checks (`check https://...`) stay switched off until the network-isolation
self-test passes on a release server; until then the agent says so and offers the demo.

## Agent

| Field | Value |
|---|---|
| Name | FIXVERI |
| Address | `agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0` |
| Handle | `@fixveri` |
| ASI:One | https://asi1.ai/ai/agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0 (ASI:One's direct link takes the agent address; `asi1.ai/ai/fixveri` answers "Agent with address fixveri not found") |
| Agentverse profile | https://agentverse.ai/agents/details/agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0/profile |
| Protocol | Agent Chat Protocol (`AgentChatProtocol` 0.3.0) over an Agentverse mailbox |
| Example prompt | `demo` |

## Fetch.ai integration

| Feature | How FIXVERI uses it | Where |
|---|---|---|
| uAgents + Agent Chat Protocol 0.3.0 | every conversation; the protocol manifest is published | `app/agent/main.py` |
| ChatAcknowledgement | sent for each message before any work starts; skipped while that user's replies wait for a retry after ASI:One refused one | `app/agent/main.py` |
| Agentverse mailbox + Almanac | registered as a mailbox agent; Almanac status `active` | `app/agent/register.py` |
| ASI:One | where users find and talk to FIXVERI (handle `@fixveri`) | the URL above |
| Payment Protocol, multi-agent collaboration, interactive cards | not used in this build | - |

## What happens in one conversation

1. **demo** (or **check https://your-site.com** for your own site, after an ownership proof, once real-site checks are
   switched on; see the safety model)
2. **confirm**: a job enters a durable queue; a worker runs it in a fresh, network-confined browser
3. The agent posts the report into the chat: PASS, FAIL, INCONCLUSIVE or SKIPPED per check, each with expected vs
   observed values
4. **prompt C5**: a copy-ready repair prompt for Claude Code, Codex, Cursor, Lovable or any coding tool
5. **fix demo** (demo only; FIXVERI never edits real sites), then **retest**: the same checks as a new linked job,
   with FIXED, REGRESSED and UNCHANGED shown per check

## The five checks (deterministic code, not AI judgement)

| Check | PASS when |
|---|---|
| C1 Reachability | the approved page returns 2xx without leaving the approved host |
| C2 Primary content | a visible heading matches the expected heading, or contains it as a whole-word phrase (case and extra spaces ignored) |
| C3 Mobile fit | at 390x844 the page has no horizontal overflow (4 px tolerance) |
| C4 Call to action | a visible link with the name you gave (case and extra spaces ignored) points to the approved destination; repeats of that link are fine; if only a button carries that name, C4 fails; same-name links to different places are INCONCLUSIVE |
| C5 Destination | that call to action leads to a same-host page that returns 2xx (GET only) |

A check that cannot be measured is **INCONCLUSIVE** or **SKIPPED**, never PASS. Job execution state (SUCCEEDED,
PARTIAL, FAILED, CANCELLED) is reported separately from the site's results.

## Safety model

* **Ownership proof before any real site**: a `fixveri-verification` meta tag or
  `/.well-known/fixveri-verification.txt`, fetched through the egress proxy. A public URL is not permission.
* **Per-job egress proxy**: only the approved host; public IPs only (no private, loopback or metadata addresses); DNS
  pinned; GET and HEAD only for plain HTTP; request cap.
* **Browser confinement**: no forms, downloads, pop-ups, service workers or non-GET requests. On a Linux release
  server (scripts in `deploy/`, not provisioned yet) the browser runs as a separate OS user whose packets are rejected
  unless they go to the proxy. Real-site checks switch on only if a runtime self-test proves that direct connections
  fail; otherwise only the demo runs. The live pilot agent runs the demo only.
* **Private evidence**: structured observations, plus screenshots only with consent. Evidence is SHA-256-hashed into
  a manifest, checked again before display, served only through signed owner-bound links, and deleted after 7 days
  or on request (**delete report**, **delete my data**).

## Packages (commercial hypotheses, not offers)

| Package | Indicative price | Status |
|---|---|---|
| FIXVERI ONE | GBP 9/month | pilot slice built: chat diagnostic, five checks, repair prompt, verified retest |
| FIXVERI DEV | GBP 29/month | planned |
| FIXVERI SUPER | GBP 79/month | planned |
| FIXVERI ENTERPRISE | from GBP 499/month | planned |

A free first diagnostic is proposed. There is no checkout and no paid subscription. Prices live in `brand.json` and
`app/domain/catalogue.py`; the ROI formulas are in `app/domain/economics.py` and `docs/ECONOMICS.md`.

## Run it locally (fixture mode)

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run python -m playwright install chromium
uv run pytest                     # all 1,369 offline tests, real-Chromium ones included (1 POSIX-only test skips on Windows)
uv run pytest -m browser          # only the 13 real-Chromium tests against the isolated fixture network
uv run python -m app.main --no-agent   # API + worker on http://127.0.0.1:8000, fixture network on 127.0.0.1:8701
```

Ports already in use? `--api-port 8110` moves the API and `SHIPCHECK_FIXTURE_PORT=8711` moves the fixture network.

Run the agent:

```bash
uv run python -m app.main
```

On first start the agent generates its identity seed and keeps it in `data/agent_seed` (git-ignored). That file IS the
agent: the same seed always gives the same `agent1q...` address, so back it up privately. To use your own seed
instead, set `AGENT_SEED` to a long random secret of at least 32 characters (see `.env.example`).

Register its mailbox on Agentverse once (the agent must be running, with `AGENT_INSPECTOR=1`):

```bash
AGENTVERSE_API_KEY=... uv run python -m app.agent.register
```

Then restart the agent without `AGENT_INSPECTOR`.

The public website lives in `web/` (static, no framework): `uv run python web/build.py` writes `web/dist`, which is
deployed to Vercel with the security headers in `web/vercel.json`. Deployment, domains, registration, rollback and
health checks: `docs/DEPLOYMENT.md`.

## Repository map

| Path | Purpose |
|---|---|
| `brand.json` | single source of customer-facing brand text, colours, packages and sponsor statuses |
| `app/agent/` | uAgents wiring (`main.py`), deterministic conversation engine (`chat.py`), registration |
| `app/domain/` | contracts, C1-C5 evaluator, retest comparison, guidance and repair prompts, evidence manifest |
| `app/worker/` | durable job loop, isolated browser subprocess, runner and egress self-test |
| `app/security/` | URL policy, per-job egress proxy, signed report links, redaction |
| `app/storage/` | SQLite (WAL) store: idempotent admission, leases, fencing, budget reservations |
| `fixtures/` | synthetic shops used by the demo and the tests (never public) |
| `web/` | the fixveri.com website (static) |
| `deploy/` | server provisioning, firewall-level browser confinement, systemd and Caddy |
| `docs/` | rules matrix, security, economics, deployment |

Internal identifiers keep the project's working name (the `SHIPCHECK_*` environment variables and the `app` package)
so that renaming the product cannot break configuration or data.

## Disclosure

* Built during the event window (from 12 Dec 2026, 03:00 UTC) in an empty repository. Prior material: two planning
  directives written before the event (no code). The product was renamed from its working name, SHIPCHECK AI, to
  FIXVERI during the event. The code was first committed at publication, so the git history has no intermediate
  build commits; later commits are post-publication documentation, website and test-fixture fixes, plus two agent
  fixes found in live ASI:One use (accepting a message that carries an @mention, and retrying replies ASI:One
  refuses).
* AI assistance: Claude Code (Anthropic) wrote most of the code under the builder's direction. The core behaviour
  (the five checks, the demo flow, retest, the egress proxy, the store and the chat protocol) is covered by the 1,369
  tests in `tests/`. The real-site ownership-proof fetch and the release-server isolation self-test have not been
  exercised yet, which is why real-site checks are off.
* Third-party software: see `pyproject.toml` / `uv.lock` (FastAPI, uvicorn, Jinja2, pydantic, Playwright, httpx,
  uAgents).
* Licence: not yet chosen; all rights reserved until one is added. The self-hosted fonts in `web/src/assets/fonts`
  ship with their own licence (SIL Open Font License 1.1, `OFL-Geist.txt`).
