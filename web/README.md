# FIXVERI website

The public landing page for FIXVERI (fixveri.com). A static site: hand-written HTML, CSS and JavaScript, no
framework, no package manager, no runtime requests to any other host. `brand.json` in the project root is the
single source of truth for names, slogans, prices, sponsor statuses and agent links.

## Layout

| Path | Purpose |
|---|---|
| `src/index.html` | the landing page (all sections; readable without JavaScript) |
| `src/404.html` | not-found page |
| `src/assets/tokens.css` | design tokens (colours, type, spacing, radii, glass, focus); loaded before `site.css` |
| `src/assets/site.css` | page styles (mobile first, reduced-motion aware) |
| `src/assets/site.js` | progressive enhancement: demo stepper, Simple/Technical toggle, ROI calculator, copy button |
| `src/assets/logo-mark*.svg`, `src/favicon.svg`, `src/apple-touch-icon.png`, `src/assets/og.png` | brand assets |
| `build.py` | builds `src` into `dist` (Python standard library only) |
| `vercel.json` | Vercel config: clean URLs and the security headers, copied into `dist` |
| `tools/serve.py` | local server for `dist` with the same headers as `vercel.json` |
| `dist/` | build output (recreated on every build; do not edit) |

## Build

From the project root:

```bash
uv run python web/build.py                  # release build: fails while the agent is not registered
uv run python web/build.py --allow-pending  # PREVIEW ONLY: https://asi1.ai/ and "registration pending"
```

Never deploy an `--allow-pending` build publicly. It points every "Run your first diagnostic" link at the
generic ASI:One home page, so the build marks every page `<meta name="robots" content="noindex, nofollow">`,
adds a visible "Preview: agent registration pending" banner, and replaces the "free to try in ASI:One today"
sentence with a pending one. A release build fails if any preview mark remains.

`src` HTML uses four placeholders: `{{ASI_ONE_URL}}`, `{{AGENT_ADDRESS}}` and `{{AGENT_HANDLE}}` come from the
`agent` block of `brand.json`; `{{DEMO_AVAILABILITY}}` is set by the build (today vs pending). When the agent is
registered, set `agent.asi_one_url` and `agent.address` in `brand.json` and run the release build.

The build fails (non-zero exit) if:

* `agent.asi_one_url` or `agent.address` is null and `--allow-pending` was not passed;
* any `{{...}}` token is left in the output;
* any HTML page breaks the production CSP: an inline `<script>` or `<style>`, a `style=""` or `on*=""`
  attribute, a `javascript:` URL, or a script, stylesheet, image or icon loaded from another host;
* `index.html` disagrees with `brand.json`: product name, slogans, category, proposition, tier names, prices,
  taglines and status badges (planned tiers must label their scope "Planned scope"), the pricing disclaimer,
  the ownership-proof path, or any sponsor's status (`data-sponsor` / `data-status` attributes must match
  `brand.json` exactly), or it says the agent works "today";
* a preview build lacks its banner or `noindex`, or a release build still carries the banner;
* `index.html` uses a banned claim ("guaranteed", "proven", "trusted by", "100%", "AI-powered verdicts").

Every `/assets/...` reference in HTML gets a content-hash query (`?v=...`) because `/assets/*` is served
with a one-year immutable cache.

## Preview locally with the production headers

```bash
uv run python web/build.py --allow-pending
uv run python web/tools/serve.py --port 8765
# open http://127.0.0.1:8765/
```

`serve.py` reads `web/vercel.json` and sends the same headers (including the Content-Security-Policy), so CSP
violations show up locally exactly as they would in production. It also mirrors `cleanUrls`,
`trailingSlash: false` and the 404 page.

## Deploy (Vercel)

Deploy the **`web/dist`** folder as a static site (it contains its own `vercel.json`). No build command is
needed on Vercel; run `build.py` first.

## Rules this site keeps

* **Honesty.** No customers, users, testimonials, logos, ratings or measured savings are shown, because there
  are none yet. Prices are hypotheses and always sit next to the `brand.json` pricing disclaimer; there is no
  checkout and no buy button. The ONE pilot slice is marked built; DEV, SUPER and ENTERPRISE are marked
  planned. Demo values are labelled simulated. The ROI calculator is labelled illustrative.
* **CSP.** `default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; font-src 'self';
  connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'none'`. No inline code or styles,
  no third-party requests, no analytics, no cookies. Fonts are self-hosted: Geist and Geist Mono variable
  woff2 (SIL OFL 1.1, licence at `src/assets/fonts/OFL-Geist.txt`), exposed as "FX Sans" and "FX Mono".
  After a font change, re-run `uv run python web/og/render.py` so `og.png` matches the site.
* **Accessibility.** One `h1`, ordered headings, landmarks, skip link, visible focus, keyboard-operable demo
  (real `<button>`s, `aria-pressed` toggle, polite live regions), 44 px touch targets, WCAG AA contrast,
  no motion under `prefers-reduced-motion: reduce`, and no horizontal overflow from 320 px up (FIXVERI's own
  C3 check passes on its own site).

## The ROI calculator

Inputs: H (hours per month, default 8), r (GBP per hour, default 40), s (assumed share saved, default 50%),
plan (default DEV, so C = 29), A (other monthly cost, default 0).

* hours recovered = H x s; time value = H x s x r; net = H x s x r - C - A
* ROI % = 100 x (H x s x r - C - A) / (C + A), N/A when C + A = 0
* break-even hours = (C + A) / r, N/A when r = 0

Defaults give 4 hours, £160, £131, 452% and 0.73 hours, the same figures `tests/unit/test_economics.py`
verifies for `app/domain/economics.py`. Without JavaScript the page shows this worked example.

## Disclosure

AI-assisted: Claude Code (Anthropic) wrote this site under the builder's direction.
