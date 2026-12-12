# Deployment (Directive 03)

FIXVERI has two parts that are deployed separately: the static website (fixveri.com, on Vercel) and the agent
runtime (one Python process that reaches Agentverse through a mailbox). This repository holds no account ids, tokens,
keys or seeds. Supply them through your own logins and environment and keep them out of git: `.env*`, `data/` and
`.vercel/` (the Vercel CLI's link folder, which holds account-specific ids) are git-ignored.

Commands are for a POSIX shell, run from the project root. In PowerShell, set a variable first with
`$env:NAME = '...'` instead of using the `NAME=... command` prefix.

## Website: fixveri.com on Vercel

| Item | Value |
|---|---|
| Type | static files: no framework, no build step on Vercel, no serverless functions |
| Source | `web/src`, built locally by `web/build.py` into `web/dist` (Python standard library only) |
| Headers | `web/vercel.json`, copied into `web/dist` by the build: strict Content-Security-Policy (self only, no inline code), HSTS, nosniff, X-Frame-Options DENY, Referrer-Policy, Permissions-Policy; one-year immutable cache for `/assets/*` |
| Domains | `fixveri.com` (the apex, production) and `www.fixveri.com` (308 redirect to the apex) |
| Protection | production is public (it is the public website); keep Vercel Deployment Protection on for preview deployments |

### Build

```bash
uv run python web/build.py                  # release build
uv run python web/build.py --allow-pending  # preview build, while the agent is not registered yet
```

The release build fails while `agent.address` or `agent.asi_one_url` in `brand.json` is unset, if any `{{...}}`
placeholder is left, if an HTML page breaks the production CSP, or if `index.html` disagrees with `brand.json` (full
list in `web/README.md`). The `--allow-pending` preview says "registration pending", links to the ASI:One home page
instead of FIXVERI, is marked `noindex` and shows a preview banner. A preview build may go to a Vercel preview
deployment (`vercel deploy` without `--prod`); never deploy it, or promote it, to production.

### Deploy

Sign in once with `vercel login`. In CI, provide the token as a `VERCEL_TOKEN` secret instead. Never put a token on a
command line or in the repository. Then deploy the built folder, and only that folder:

```bash
uv run python web/build.py
cd web/dist
vercel deploy --prod --project <project>
```

or, without changing directory, `vercel deploy --cwd web/dist --prod --project <project>`. `<project>` is the name of
the Vercel project that serves fixveri.com; add `--scope <team>` when the project belongs to a Vercel team.

* The build deletes and recreates `web/dist`, so a `vercel link` made inside it is lost at the next build. Name the
  project with `--project`, or set `VERCEL_ORG_ID` and `VERCEL_PROJECT_ID` in the shell (the Vercel dashboard shows
  both), rather than relinking.
* Do not run `vercel deploy --yes` in an unlinked folder without `--project`: it sets up a new project instead of
  deploying to the existing one.
* Never deploy the project root: it is not the website, and it holds the agent's private `data/` folder.

Check the result:

```bash
curl -sI https://fixveri.com/              # 200, with content-security-policy and strict-transport-security
curl -sI https://www.fixveri.com/          # 308, location: https://fixveri.com/
curl -sI https://fixveri.com/no-such-page  # 404, the site's own not-found page
```

### Rollback

Vercel deployments are immutable, so a rollback only points production back at an earlier deployment:

```bash
vercel list <project> --environment production   # find the deployment to return to
vercel rollback <deployment-url>                  # Hobby plans: only the previous production deployment
vercel rollback status <project>
vercel promote <deployment-url>                   # undo a rollback, or go forward to a fixed deployment
```

In a linked folder, `vercel rollback` with no argument returns to the previous production deployment. While a
rollback is in effect, new production deployments do not take the domains automatically; `vercel promote` on the
fixed deployment restores that. To take the site off fixveri.com entirely, remove the domains from the project
(Settings, Domains); DNS stays untouched.

### Domains and DNS

1. Add both names to the project: `vercel domains add fixveri.com <project>` and
   `vercel domains add www.fixveri.com <project>` (or Settings, Domains in the dashboard).
2. In the project's Domains settings, keep `fixveri.com` as the production domain and set `www.fixveri.com` to
   redirect to it with status 308 (permanent).
3. Take the DNS records from Vercel itself, for each name: the project's Domains page, or
   `vercel domains inspect fixveri.com` and `vercel domains inspect www.fixveri.com`. Create exactly the records shown
   there at the DNS provider (usually an A record for the apex, a CNAME for `www`, and a TXT record at `_vercel` when
   Vercel asks to verify ownership). Never copy record values from this repository, another project or an old note:
   Vercel issues them per project and can change them.
4. If the DNS provider can proxy traffic, set these records to DNS only, so that Vercel can verify the domains and
   issue the TLS certificate.
5. Wait until the Domains page shows both names as valid; Vercel then issues the certificate on its own. Re-run the
   checks under "Deploy".

Do not create `app.`, `api.`, `docs.` or `status.` subdomains: nothing serves them, and they are not provisioned.

## Agent runtime

| Item | Value |
|---|---|
| Start | `uv run python -m app.main`: one process with the fixture network, the job worker, the HTTP API on 127.0.0.1:8000 and the FIXVERI uAgent |
| Without the agent | `uv run python -m app.main --no-agent` (API, worker and fixtures only) |
| Connection | Agentverse mailbox: outbound connections only, no inbound port to open |
| Mode | demo (fixture) only: real-site checks need the Linux runner with proven egress isolation (`deploy/`, not provisioned yet) plus `SHIPCHECK_ALLOW_LIVE_TARGETS=1`, and switch on only if the runtime egress self-test passes |
| Configuration | environment variables (names in `.env.example`). The app does not read `.env` itself: use `uv run --env-file .env python -m app.main` |
| Also set | `SHIPCHECK_SECRET_KEY` (long and random; without it, report links stop working at every restart) and `SHIPCHECK_OPERATOR_TOKEN` (long and random; enables the operator endpoints) |

### Identity seed

* If `AGENT_SEED` (or its alternative name `SHIPCHECK_AGENT_SEED`) is set, that is the seed. It must be a long random
  secret of at least 32 characters.
* If neither is set, the agent generates a seed on first start and writes it to `data/agent_seed`
  (`$SHIPCHECK_DATA_DIR/agent_seed` when that variable is set), readable only by its owner on Linux and macOS. Later
  starts reuse it. It is never overwritten: an empty or truncated file stops the start ("restore it from backup")
  instead of silently creating a new identity.
* The seed IS the agent's identity: the same seed always gives the same `agent1q...` address. `data/` is git-ignored,
  so back the file up somewhere private (a password manager or an encrypted backup). If it is lost, the agent gets a
  new address and must be registered again. If it leaks, someone else can act as FIXVERI: start with a new seed,
  register the new address and update every place it is published.
* An explicit `AGENT_SEED` takes precedence over the file, so setting a different one changes the address.
* The address is printed at start-up (`agent address: ...`) and reported by `GET /readyz` as `agent_address`.
* On the Linux server (`deploy/`) the application folder is read-only for the service user: set
  `SHIPCHECK_DATA_DIR=/var/lib/shipcheck` in `/etc/shipcheck/shipcheck.env`, so the database and the seed file live in
  the service's private folder.

### Agentverse mailbox registration (once per address)

1. Start the agent with the Inspector endpoints on, which registration needs:
   `AGENT_INSPECTOR=1 uv run python -m app.main`.
2. In a second terminal, with `AGENTVERSE_API_KEY` in the environment (for example in the git-ignored `.env`), run
   `uv run --env-file .env python -m app.agent.register`. It prints the agent's address, type and protocols, posts the
   key to the agent's local `/connect` endpoint (the key is never printed or logged) and exits 0 when Agentverse
   accepts the registration. The agent then publishes its profile: name, handle, `docs/AGENT_README.md` and protocols.
   `--check` only prints the agent's info; `--port` overrides the agent port (default `AGENT_PORT`, else 8001).
3. Stop the agent and start it again without `AGENT_INSPECTOR`. The Inspector endpoints (`/connect`, `/disconnect`,
   `/messages`, `/agent_info`) exist only while `AGENT_INSPECTOR=1`, so `--check` also works only then.
4. Publish the address: set `agent.address` and `agent.asi_one_url` in `brand.json` (the direct ASI:One link,
   `https://asi1.ai/ai/<agent address>`: ASI:One's `/ai/` route looks the value up as an address, so the handle form
   answers "Agent with address <handle> not found"), fill in the Agent table in `README.md`, then make a release build
   of the website and deploy it. Open the link first and confirm that it shows FIXVERI.

Restarts with the same seed keep the address and the registration. A new seed means a new address: register again
and update `brand.json`, `README.md` and the website.

### Rollback

The agent runs from this repository's working tree. To roll back, stop the process (Ctrl+C, or
`systemctl stop shipcheck` on the server), check out the last known-good commit, run `uv sync --frozen` and start it
again. Leave `data/` in place: the seed keeps the same address, so nothing needs registering again. Before an upgrade,
copy `data/` while the process is stopped (it also holds the SQLite database and its WAL files), so that a rollback
can restore the database too.

### Health checks

| Check | Healthy result |
|---|---|
| `curl -s http://127.0.0.1:8000/healthz` | `{"status":"ok"}`: the process is up |
| `curl -s http://127.0.0.1:8000/readyz` | HTTP 200 with `"database": "ok"`, the app, evaluator and runner versions, `kill_switch`, live mode and its reason, the worker id and `agent_address`; HTTP 503 when the database is unusable |
| `curl -s -H "Authorization: Bearer $SHIPCHECK_OPERATOR_TOKEN" http://127.0.0.1:8000/v1/operator/status` | job counts by state, budget (limit, reserved, spent), open and orphaned browser resources, kill switch |
| Agentverse | the agent's profile (name, handle, README) is listed in the account that registered it |
| ASI:One | at the direct handle URL, `demo` then `confirm` returns the demo report in the chat |

Kill switch: `SHIPCHECK_KILL_SWITCH=1` in the environment (read at start-up) blocks new jobs and job claims.
`POST /v1/operator/kill-switch` with the operator token does the same at runtime, cancels queued jobs and asks running
jobs to stop; `DELETE /v1/operator/kill-switch` releases it.

## Supabase

NOT USED. The product needs no web login or shared database yet: identity is the ASI:One sender address, verified by
the Fetch.ai envelope signature, and state lives in a local SQLite file in WAL mode (`data/shipcheck.db`) next to the
agent. A hosted database becomes relevant only with web accounts or multiple workers (planned DEV and SUPER
packages).
