"""Directive 02 commercial catalogue (four layers) and economics formulas.

Contract (pure, deterministic, no I/O):

* Every price is a HYPOTHESIS: indicative, not yet on sale. No checkout exists; nothing here takes money.
* Only the ONE tier pilot slice is AVAILABLE, and only for: the five checks, plain-English diagnosis,
  private evidence, the repair prompt and retest. Everything else is PLANNED or HYPOTHETICAL.
* Prices are GBP only, held as ``Decimal`` (``*_pence`` gives integer pence). Formulas take and return
  ``Decimal``; ints, decimal strings and floats (converted via ``str``) are accepted as input. Negative,
  NaN or infinite inputs raise ``ValueError``; booleans raise ``TypeError``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation

from app.brand import PRODUCT

CURRENCY = "GBP"
PRICE_STATUS = "HYPOTHESIS"
PRICE_LABEL = "indicative, not yet on sale"
AVAILABLE, PLANNED, HYPOTHETICAL = "AVAILABLE", "PLANNED", "HYPOTHETICAL"
FEATURE_STATUSES = frozenset({AVAILABLE, PLANNED, HYPOTHETICAL})
PILOT_AVAILABILITY = "AVAILABLE (pilot slice)"
PAY_PER_CHECK_HYPOTHESIS_GBP = Decimal("2.99")  # Directive 01 alternative pricing experiment

Number = Decimal | int | float | str


@dataclass(frozen=True)
class Tier:
    """One catalogue layer. ``indicative_monthly_gbp`` is a hypothesis, never an offer."""

    key: str
    name: str
    audience: str
    indicative_monthly_gbp: Decimal
    availability: str
    features: tuple[tuple[str, str], ...]
    price_is_floor: bool = False  # True renders as "from" price, e.g. 499+
    price_status: str = PRICE_STATUS

    def __post_init__(self) -> None:
        if any(status not in FEATURE_STATUSES for _, status in self.features):
            raise ValueError(f"unknown feature status in tier {self.key}")

    @property
    def indicative_monthly_pence(self) -> int:
        return to_pence(self.indicative_monthly_gbp)


TIERS: tuple[Tier, ...] = (
    Tier(
        key="ONE",
        name=f"{PRODUCT} ONE",
        audience="people, founders, vibe coders and beginners",
        indicative_monthly_gbp=Decimal("9"),
        availability=PILOT_AVAILABILITY,
        features=(
            ("Five bounded checks (reachability, primary content, mobile fit, call-to-action presence and "
             "destination) on one approved page", AVAILABLE),
            ("Plain-English diagnosis", AVAILABLE),
            ("Private evidence", AVAILABLE),
            ("Copy-ready repair prompt", AVAILABLE),
            ("Retest and before/after comparison", AVAILABLE),
            ("Scheduled re-checks", PLANNED),
            ("More than one approved page", PLANNED),
            ("Alerts when a check changes", PLANNED),
        ),
    ),
    Tier(
        key="DEV",
        name=f"{PRODUCT} DEV",
        audience="developers and small product teams",
        indicative_monthly_gbp=Decimal("29"),
        availability=PLANNED,
        features=(
            ("Several approved pages per site", PLANNED),
            ("Checks triggered from a deployment", PLANNED),
            ("Exportable evidence bundle", PLANNED),
            ("Hand-off to an authorised coding agent", HYPOTHETICAL),
        ),
    ),
    Tier(
        key="SUPER",
        name=f"{PRODUCT} SUPER",
        audience="agencies and teams running several sites",
        indicative_monthly_gbp=Decimal("79"),
        availability=PLANNED,
        features=(
            ("Several sites under one account", PLANNED),
            ("Shared reports for a team", PLANNED),
            ("Priority check queue", HYPOTHETICAL),
        ),
    ),
    Tier(
        key="ENTERPRISE",
        name=f"{PRODUCT} ENTERPRISE",
        audience="organisations with governance and audit needs",
        indicative_monthly_gbp=Decimal("499"),
        availability=PLANNED,
        price_is_floor=True,
        features=(
            ("Single sign-on and audit export", PLANNED),
            ("Dedicated isolated check runners", PLANNED),
            ("Custom evidence retention", PLANNED),
            ("Runner inside the customer's own network", HYPOTHETICAL),
        ),
    ),
)
TIERS_BY_KEY: dict[str, Tier] = {t.key: t for t in TIERS}
INDICATIVE_PRICES_GBP: dict[str, Decimal] = {t.key: t.indicative_monthly_gbp for t in TIERS}

# ------------------------------------------------------------------------------------------- numbers


def to_decimal(value: Number, name: str = "value") -> Decimal:
    """Convert to a finite, non-negative Decimal (floats via ``str`` to avoid binary noise)."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number, not bool")
    try:
        out = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} is not a number") from exc
    if not out.is_finite():
        raise ValueError(f"{name} must be finite")
    if out < 0:
        raise ValueError(f"{name} must not be negative")
    return out


def _fraction(value: Number, name: str) -> Decimal:
    out = to_decimal(value, name)
    if out > 1:
        raise ValueError(f"{name} must be between 0 and 1")
    return out


def to_pence(amount_gbp: Number) -> int:
    """GBP amount -> integer pence, rounded half-up to the nearest penny."""
    return int(to_decimal(amount_gbp, "amount").quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)


def format_gbp(amount_gbp: Decimal) -> str:
    """'9' -> '£9', '2.99' -> '£2.99' (whole pounds without decimals)."""
    amount = to_decimal(amount_gbp, "amount")
    text = f"{amount:.0f}" if amount == amount.to_integral_value() else f"{amount:.2f}"
    return "£" + text


# ---------------------------------------------------------------------------------------- economics


def roi(H: Number, r: Number, s: Number, C: Number, A: Number) -> dict[str, Decimal | None]:
    """Owner return on SHIPCHECK for one month.

    H = hours per month spent on manual release checks, r = value of one hour, s = share of those hours
    recovered (0..1), C = monthly subscription cost, A = other monthly adoption cost. Returns
    hours_recovered=H*s, time_value=H*s*r, net=time_value-C-A, roi_pct=100*net/(C+A) (None if C+A == 0),
    breakeven_hours=(C+A)/r (None if r == 0), annualised_net=12*net.
    """
    h, rate, share = to_decimal(H, "H"), to_decimal(r, "r"), _fraction(s, "s")
    cost, adoption = to_decimal(C, "C"), to_decimal(A, "A")
    hours = h * share
    time_value = hours * rate
    net = time_value - cost - adoption
    spend = cost + adoption
    return {
        "hours_recovered": hours,
        "time_value": time_value,
        "net": net,
        "roi_pct": (Decimal(100) * net / spend) if spend > 0 else None,
        "breakeven_hours": (spend / rate) if rate > 0 else None,
        "annualised_net": Decimal(12) * net,
    }


def mrr(counts: Mapping[str, int], prices: Mapping[str, Decimal] | None = None) -> Decimal:
    """Monthly recurring revenue = sum(count[tier] * price[tier]) in GBP (default: indicative prices).

    Counts must be non-negative ints; a counted tier without a price raises ValueError.
    """
    price_map = INDICATIVE_PRICES_GBP if prices is None else prices
    total = Decimal(0)
    for key, count in counts.items():
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"count for {key} must be a non-negative int")
        if key not in price_map:
            raise ValueError(f"no price for tier {key}")
        total += Decimal(count) * to_decimal(price_map[key], f"price[{key}]")
    return total


def arr_run_rate(monthly: Number) -> Decimal:
    """Annual run rate = 12 * MRR."""
    return Decimal(12) * to_decimal(monthly, "mrr")


def tier_allowance(P: Number, m: Number, F: Number, c: Number) -> int | None:
    """Checks a tier can include: floor(max(0, P*(1-m) - F) / c); None when c == 0.

    P = monthly price, m = target gross margin (0..1), F = fixed monthly cost per customer,
    c = variable cost of one check.
    """
    price, margin = to_decimal(P, "P"), _fraction(m, "m")
    fixed, per_check = to_decimal(F, "F"), to_decimal(c, "c")
    if per_check == 0:
        return None
    budget = max(Decimal(0), price * (Decimal(1) - margin) - fixed)
    return int((budget / per_check).to_integral_value(rounding=ROUND_FLOOR))


# ----------------------------------------------------------------------------------------- rendering


def _price_text(tier: Tier) -> str:
    plus = "+" if tier.price_is_floor else ""
    return f"{format_gbp(tier.indicative_monthly_gbp)}{plus}/month ({PRICE_LABEL})"


def render_catalogue_text() -> str:
    """Compact plain-text catalogue for chat: every price labelled, every feature with its status."""
    lines = [f"{PRODUCT} plans - all prices are {PRICE_STATUS} ({PRICE_LABEL}). No checkout exists."]
    for tier in TIERS:
        lines.append(f"{tier.key} | {tier.audience} | {_price_text(tier)} | {tier.availability}")
        lines.extend(f"  - {feature} [{status}]" for feature, status in tier.features)
    lines.append(
        f"Pay-per-check experiment: {format_gbp(PAY_PER_CHECK_HYPOTHESIS_GBP)} per check ({PRICE_LABEL}) "
        f"[{HYPOTHETICAL}]"
    )
    lines.append(
        "Only the ONE pilot slice is available today. Nothing can be bought yet: there is no checkout and "
        "no payment is taken."
    )
    return "\n".join(lines)
