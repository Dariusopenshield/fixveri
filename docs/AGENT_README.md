![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)
![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)

# FIXVERI: Find it. Fix it. Verify it.

**Intelligent Debugging Engine.** Tell FIXVERI what is broken on a website you own. It opens the page in an
isolated browser, runs five read-only checks, explains any failure in plain English, gives you a copy-ready repair
prompt for your coding tool (Claude Code, Codex, Cursor, Lovable, anything that takes a prompt), and re-tests after
your fix with a before/after comparison.

Website: https://fixveri.com (also https://fixveri-rho.vercel.app)
Source: https://github.com/Dariusopenshield/fixveri

## Try it

> **demo**, then **confirm**

That runs the complete journey on a safe synthetic shop with two planted problems. The report usually arrives in the
chat within seconds (PASS 3, FAIL 2: C3 Mobile fit and C5 Destination); if ASI:One refuses a reply, FIXVERI retries
it for up to about 2 minutes. Then say **prompt C5** for the repair prompt,
then **fix demo**, **retest** and **confirm**: C3 and C5 come back FIXED.

This pilot agent runs the demo only: real-site checks stay switched off until the network-isolation self-test passes
on a release server.

## The five checks

| Check | What it verifies |
|---|---|
| C1 Reachability | the approved page answers successfully |
| C2 Primary content | the main heading you named is visibly there |
| C3 Mobile fit | no sideways scrolling on a 390 px phone screen |
| C4 Call to action | a visible link with the text you named goes to the destination you approved |
| C5 Destination | that link leads to a working page (read-only, never clicked through forms) |

Results are PASS, FAIL, INCONCLUSIVE or SKIPPED. A check that could not be measured is never reported as a pass.

## Commands

`demo`, `check https://your-site.com`, `verify`, `confirm`, `status`, `report`, `details`, `prompt C5`,
`fix demo`, `retest`, `cancel`, `plans`, `delete report`, `delete my data`, `revoke`

## Safety model

* Only sites whose owner proved control (a meta tag named `fixveri-verification` or a
  `/.well-known/fixveri-verification.txt` file). A public address is not permission.
* Every run uses a fresh browser behind a per-job allowlist proxy: only GET and HEAD requests to the approved host,
  with no forms, logins, purchases, downloads, pop-ups or service workers.
* Evidence (structured observations, plus screenshots only with consent) is private to the owner, hash-verified,
  and deleted after 7 days or on request.
* The checks and verdicts are deterministic code. No AI model decides PASS or FAIL.

## Example prompts

* "demo"
* "Check https://my-startup.com: the heading is 'Ship faster' and the 'Sign up' link should go to /signup" (once
  real-site checks are switched on)
* "prompt C3"
* "retest"
