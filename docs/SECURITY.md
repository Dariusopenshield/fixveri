# SECURITY

FIXVERI drives a real browser against websites on a user's behalf, so the main risks are unauthorised scanning,
server-side request forgery (SSRF), browser compromise, data leakage and runaway spend. Each threat below maps to
a control and to the test or file that backs it; gaps are named in the row.

## Threats and controls

| Threat | Control | Evidence |
|---|---|---|
| Checking a site the requester does not own | LIVE scopes start PENDING_PROOF; activation needs a `fixveri-verification` meta tag or `/.well-known/fixveri-verification.txt` matching a 24-byte random token (only its SHA-256 is stored), fetched through the egress proxy, compared in constant time; proof TTL 48 h, scope TTL 14 days, revocable | `tests/unit/test_store.py`, `tests/unit/test_brand.py` (scope states and token handling); the live proof fetch is not exercised yet because real-site mode is off |
| SSRF to private, loopback or metadata addresses | URL policy refuses IP literals, special-use names and non-HTTPS live targets; the per-job proxy resolves DNS itself, refuses any non-public IP, pins the resolved IP, allows only approved hosts and caps requests and bytes | `tests/unit/test_urlpolicy.py`, `tests/unit/test_egress_proxy.py`, `tests/integration/test_browser_boundary.py` |
| Browser bypassing the proxy | Chromium gets `--proxy-server` with `<-loopback>` bypass (even loopback goes through the proxy), QUIC and non-proxied WebRTC UDP disabled; on the server the browser runs as `shipcheck-runner`, whose packets are rejected by iptables (IPv4 and IPv6) except TCP to 127.0.0.2:3129; real-site mode stays off unless a probe running as that user fails to reach 1.1.1.1, 8.8.8.8, 9.9.9.9 and 2606:4700:4700::1111 | `app/worker/runner.py::egress_self_test`, `deploy/egress-firewall.sh`; the server self-test has not been run yet (no release host), so real-site mode is off |
| Side effects on the target site | Route interception aborts every non-GET/HEAD request and off-scope main-frame navigation; no form filling, clicking through, downloads, pop-ups or service workers; the proxy forwards only GET/HEAD for plain HTTP | `tests/integration/test_browser_boundary.py` (fixture request log shows no POST) |
| Secrets reaching the browser | The runner gets an allow-listed environment (no API keys, agent seed, secret key or database path) | `test_runner_environment_holds_no_secrets` |
| Prompt injection from page content | Page text is data only: PASS/FAIL comes from deterministic code; rendered output escapes page text; repair prompts tell the coding tool to treat evidence as data and not follow instructions in it | `tests/unit/test_guidance.py`, `tests/unit/test_render*.py` |
| Report or evidence leakage | Reports are owner-bound; links are HMAC-signed with owner, nonce and expiry; an unknown, expired or deleted report returns the same 404 (no existence oracle); the manifest and artifact hashes are checked again before display; no access logs (uvicorn and Caddy); 7-day retention plus user deletion | `tests/unit/test_tokens.py`, `tests/unit/test_manifest.py`, `tests/integration/test_end_to_end_fixture.py` |
| Agent identity hijack | The agent seed is a secret held only in the server's environment file or in the agent's git-ignored data folder (`agent_seed`, generated once when no seed is set); both are mode 0600. The uAgents Inspector endpoints (`/connect`, `/disconnect`, `/messages`) are disabled except during the one-time registration, and the agent port is never exposed (ufw allows only 22, 80, 443) | `app/agent/main.py`, `deploy/provision.sh` |
| Abuse and runaway spend | 1 active job per owner, queue cap 20, global budget reserved atomically per job and reconciled, kill switch (operator API and env), bounded timeouts, request cap | `tests/unit/test_store.py` |
| Crashed or stuck jobs | Leases with heartbeat and fencing tokens, bounded retries, stale-lease recovery, late results discarded, orphaned browser processes killed (`pkill -u shipcheck-runner` on the server) | `tests/unit/test_store.py`, `tests/integration/test_browser_boundary.py::test_cancellation_kills_the_runner_process_tree` |

## Supply chain (Directive AE)

* Dependencies are locked (`uv.lock`) and installed with `uv sync --frozen`.
* `pip-audit` on 2026-12-12 found 4 advisories in 2 packages:
  * **pynacl 1.6.0**, PYSEC-2026-1448 and PYSEC-2026-3002 (libsodium point validation). Fixed: upgraded to 1.6.2
    through a uv override, because cosmpy 0.12.2 (via uagents) pins `pynacl==1.6.0`; cosmpy only uses `SecretBox`.
  * **ecdsa 0.19.2**, PYSEC-2026-1325 (Minerva timing side channel when signing). **Accepted risk**: upstream
    has no fix and considers side channels out of scope. ecdsa is required by uagents and uagents-core for envelope
    signing. Exploiting it needs precise timing of many signatures by the agent's key; our signatures are spread
    out by mailbox polling and network jitter. If the agent key were ever suspected exposed, we would rotate the
    seed (new address).
* Licences: the installed packages use permissive licences (MIT, Apache-2.0, BSD, PSF, MPL-2.0) and none is GPL;
  `uv run pip-licenses` lists them.

## Known limitations

* Local Windows development is **fixture-only**. There is no OS-level egress enforcement, so real-site checks
  are never enabled there.
* The iptables rules filter IP traffic only. Unix-domain sockets are not filtered; the runner user has no
  credentials or privileged sockets to use.
* Agentverse and ASI:One relay messages; message content transits Fetch.ai infrastructure.
