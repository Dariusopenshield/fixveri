# ECONOMICS (Directive 02, section 07)

> Everything below is a **hypothesis or an illustrative calculation** unless marked MEASURED. There are no paying
> customers, no revenue and no checkout. Prices are not offers. Arithmetic is implemented in
> `app/domain/economics.py` and verified by `tests/unit/test_economics.py` (Decimal arithmetic; mixed currencies are
> refused; undefined results show N/A or TBD).

## Metering unit (internal definition, not a product allowance)

* **One bounded diagnostic** = one approved job running the five checks C1-C5 at the fixed viewports (desktop
  1280x800, mobile 390x844).
* **A retest** is a new linked job with its own metered execution.
* **Replays** (duplicate chat delivery or idempotent confirm) create no job and are never double-counted
  (idempotency key per chat message; tested in `tests/unit/test_store.py`).
* **Partial / failed / cancelled jobs**: the budget reservation is settled at measured runtime when known, or
  conservatively at the full reservation when not, and released in full for a cancellation before the job started.
  No customer-facing refund policy has been approved.

## Cost basis

| Component | Basis | Status |
|---|---|---|
| Browser runtime | `ceil(elapsed_s x SHIPCHECK_RUNTIME_RATE_MICRO_USD_PER_SEC)`, recorded per job in `provider_usage` as `list_price_estimate` | ESTIMATE (rate is an assumption until server cost is measured) |
| Server | DigitalOcean droplet, fixed monthly price | NOT YET MEASURED (no server provisioned yet) |
| Model tokens | none: no AI model is on the critical path of a check | NOT USED |
| Messaging | Agentverse mailbox / ASI:One | NOT METERED (no published per-message price found) |
| Payment fees | none: no billing | NOT USED |

Fixture (demo) jobs are excluded from adoption metrics; they still consume and reconcile budget, so the pilot's
global spend cap covers them too.

## Proposed tiers (hypotheses only)

| Tier | Proposed price | For | Status |
|---|---|---|---|
| ONE | £9 / month | people, founders, vibe coders | the competition slice (chat flow) is built; no billing |
| DEV | £29 / month | developers, freelancers, small teams | roadmap |
| SUPER | £79 / month | advanced developers, AI engineers, agencies | roadmap |
| ENTERPRISE | £499+ / month | software companies and organisations | roadmap |

Directive 01's alternative, **£2.99 per completed check**, is kept as a parallel pricing experiment, not abandoned.

## Formulas (implemented and tested)

* Customer ROI, with H = baseline debugging hours per month, r = value per hour, s = assumed fraction saved,
  C = monthly cost, A = additional cost:
  hours recovered `H*s`; time value `H*s*r`; net `H*s*r - C - A`; ROI% `100*(H*s*r - C - A)/(C+A)` (N/A when
  C+A = 0); break-even hours `(C+A)/r`; annualised net `12*(H*s*r - C - A)`, only if the scenario is stable.
* MRR = sum over tiers of paying accounts x realised monthly net price; annualised run-rate = 12 x MRR.
* Plan allowance = `floor(max(0, P*(1-m) - F) / c)`, shown as **TBD** while the conservative marginal job cost c is
  unknown.

## Illustrative scenarios (invented inputs, not customers or forecasts)

* **ROI example**: 8 h/month at £40/h, 50% *assumed* reduction, £29 plan, £0 extra gives 4 h recovered,
  £160 time value, £131 net and about 452% illustrative ROI. Not a measured SHIPCHECK saving, cash gain or
  guarantee; recovered time is only a benefit if it is redeployed productively.
* **Revenue scenario**: 1,000 ONE x £9 + 300 DEV x £29 + 50 SUPER x £79 + 5 ENTERPRISE x £499 gives £24,145 MRR
  and a £289,740 annualised run-rate, before costs, discounts, churn, taxes and fees.

## Actuals (MEASURED)

| Metric | Value |
|---|---|
| Paying customers | 0 |
| Revenue | £0 |
| Real (non-fixture) completed checks | 0 so far |
| Measured runtime per fixture job | not yet recorded |
