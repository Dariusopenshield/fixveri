"""Directive 02 section 07: transparent, testable economics. Pure Decimal arithmetic, no floats.

Everything here is an ILLUSTRATIVE calculator over explicitly supplied assumptions. Nothing in this module is a
measured saving, a forecast, revenue, profit or a guarantee. Currencies are never mixed silently: every
amount carries an ISO 4217 code and mixing codes raises an error.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Final

from app.brand import PRODUCT

HYPOTHESIS_NOTE: Final = (
    f"Illustrative scenario from editable assumptions; not a measured {PRODUCT} saving, revenue, forecast or guarantee."
)


class EconomicsError(ValueError):
    pass


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            raise EconomicsError("amounts must be Decimal (no binary floats)")
        if len(self.currency) != 3 or not self.currency.isalpha() or not self.currency.isupper():
            raise EconomicsError(f"invalid currency code: {self.currency!r}")

    def _same(self, other: Money) -> None:
        if other.currency != self.currency:
            raise EconomicsError(f"refusing to combine {self.currency} with {other.currency}")

    def __add__(self, other: Money) -> Money:
        self._same(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._same(other)
        return Money(self.amount - other.amount, self.currency)

    def times(self, k: Decimal | int) -> Money:
        return Money(self.amount * Decimal(k), self.currency)

    def rounded(self) -> Money:
        return Money(self.amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), self.currency)

    def __str__(self) -> str:
        symbol = {"GBP": "£", "USD": "$", "EUR": "€"}.get(self.currency, self.currency + " ")
        return f"{symbol}{self.rounded().amount:,.2f}"


def _non_negative(name: str, value: Decimal) -> None:
    if value < 0:
        raise EconomicsError(f"{name} must not be negative")


@dataclass(frozen=True)
class RoiResult:
    hours_recovered: Decimal                 # H*s
    time_value: Money                        # H*s*r
    net_value: Money                         # H*s*r - C - A
    roi_percent: Decimal | None              # 100*(H*s*r - C - A)/(C+A); None => "N/A"
    break_even_hours: Decimal | None         # (C+A)/r; None when r == 0
    annualised_net_if_stable: Money          # 12*(H*s*r - C - A), only if the monthly scenario is stable
    note: str = HYPOTHESIS_NOTE


def customer_roi(*, baseline_hours: Decimal, value_per_hour: Money, saved_fraction: Decimal,
                 monthly_cost: Money, additional_cost: Money) -> RoiResult:
    """Directive 02 customer ROI model: H, r, s, C, A exactly as defined there."""
    H, s = baseline_hours, saved_fraction
    _non_negative("baseline_hours", H)
    if not (Decimal(0) <= s <= Decimal(1)):
        raise EconomicsError("saved_fraction must be between 0 and 1")
    for name, m in (("value_per_hour", value_per_hour), ("monthly_cost", monthly_cost),
                    ("additional_cost", additional_cost)):
        _non_negative(name, m.amount)
    cost = monthly_cost + additional_cost  # raises on mixed currency
    value_per_hour._same(cost)
    hours = H * s
    value = value_per_hour.times(hours)
    net = value - cost
    roi = (Decimal(100) * net.amount / cost.amount) if cost.amount > 0 else None
    break_even = (cost.amount / value_per_hour.amount) if value_per_hour.amount > 0 else None
    return RoiResult(hours, value, net, roi, break_even, net.times(12))


@dataclass(frozen=True)
class TierCount:
    tier: str
    paying_accounts: int
    monthly_net_price: Money


def monthly_recurring_revenue(rows: list[TierCount]) -> Money:
    """sum(active paying accounts x realised monthly net price). Free pilots and unpaid sign-ups are excluded by
    the caller passing only paying accounts; one-off revenue is never included."""
    if not rows:
        raise EconomicsError("no tiers supplied")
    total = Money(Decimal(0), rows[0].monthly_net_price.currency)
    for row in rows:
        if row.paying_accounts < 0:
            raise EconomicsError("paying_accounts must not be negative")
        _non_negative("monthly_net_price", row.monthly_net_price.amount)
        total = total + row.monthly_net_price.times(row.paying_accounts)
    return total


def annualised_run_rate(mrr: Money) -> Money:
    """12 x MRR as a run-rate: not an annual forecast."""
    return mrr.times(12)


def job_allowance(*, plan_price: Money, target_margin: Decimal, monthly_overhead: Money,
                  marginal_job_cost: Money | None) -> int | None:
    """floor(max(0, P*(1-m) - F) / c). Returns None ("allowance TBD") when the conservative marginal job cost is
    unknown or not positive. Never a profit guarantee."""
    if marginal_job_cost is None or marginal_job_cost.amount <= 0:
        return None
    if not (Decimal(0) <= target_margin < Decimal(1)):
        raise EconomicsError("target_margin must be in [0, 1)")
    _non_negative("plan_price", plan_price.amount)
    _non_negative("monthly_overhead", monthly_overhead.amount)
    budget = plan_price.times(Decimal(1) - target_margin) - monthly_overhead
    marginal_job_cost._same(budget)
    usable = max(Decimal(0), budget.amount)
    return int((usable / marginal_job_cost.amount).to_integral_value(rounding=ROUND_FLOOR))
