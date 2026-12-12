# FIXVERI: Find it. Fix it. Verify it.

![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)
![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)

**Intelligent Debugging Engine.** Build anything. Debug effortlessly. Ship confidently.

FIXVERI is a Fetch.ai agent that you hire inside an ASI:One conversation. Tell it what is broken on a website you own:
it opens the page in an isolated browser, runs five read-only checks, explains what a first visitor would hit in plain
English, gives you a copy-ready repair prompt for your own coding tool, and re-tests after your fix with a
before/after comparison.

Website: [fixveri.com](https://fixveri.com). Built for **Merry Shipmas 2026** (NERDCONF x Fetch.ai), Fetch.ai
challenge **"Get your agent hired"**.

## Agent

| Field | Value |
|---|---|
| Name | FIXVERI |
| Address | `agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0` |
| Handle | `@fixveri` |
| ASI:One | https://asi1.ai/ai/fixveri (or @mention the address in ASI:One with the Agents toggle on) |
| Agentverse profile | https://agentverse.ai/agents/details/agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0/profile |
| Protocol | Agent Chat Protocol (`AgentChatProtocol` 0.3.0) over an Agentverse mailbox |
| Example prompt | `demo` |

## What happens in one conversation

1. **demo** (or **check https://your-site.com** for your own site, after an ownership proof)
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
| C2 Primary content | the expected heading is a visible heading on the page |
| C3 Mobile fit | at 390x844 the page has no horizontal overflow (4 px tolerance) |
| C4 Call to action | exactly one visible link or button has the exact name you gave |
| C5 Destination | that call to action leads to a same-host page that returns 2xx (GET only) |

A check that cannot be measured is **INCONCLUSIVE** or **SKIPPED**, never PASS. Job execution state (SUCCEEDED,
PARTIAL, FAILED, CANCELLED) is reported separately from the site's results.

## Safety model

* **Ownership proof before any real site**: a `fixveri-verification` meta tag or
  `/.well-known/fixveri-verification.txt`, fetched through the egress proxy. A public URL is not permission.
* **Per-job egress proxy**: only the approved host; public IPs only (no private, loopback or metadata addresses); DNS
  pinned; GET and HEAD only for plain HTTP; request cap.
* **Browser confinement**: no forms, downloads, pop-ups, service workers or non-GET requests. On the server the browser
  runs as a separate OS user whose packets are rejected unless they go to the proxy. Real-site checks switch on only
  if a runtime self-test proves that direct connections fail; otherwise only the demo runs.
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
uv run pytest -q                  # unit tests
uv run pytest -q -m browser       # real-Chromium tests against the isolated fixture network
uv run python -m app.main --no-agent   # API + worker + fixture network on http://127.0.0.1:8000
```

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
  FIXVERI during the event.
* AI assistance: Claude Code (Anthropic) wrote most of the code under the builder's direction. All behaviour is
  verified by the tests in `tests/`.
* Third-party software: see `pyproject.toml` / `uv.lock` (FastAPI, uvicorn, Jinja2, pydantic, Playwright, httpx,
  uAgents).
* Licence: not yet chosen; all rights reserved until one is added. The self-hosted fonts in `web/src/assets/fonts`
  ship with their own licence (SIL Open Font License 1.1, `OFL-Geist.txt`).
