"""D2-R10: economics arithmetic, currency safety and unknown-cost handling, using the directive's own examples."""

from decimal import Decimal as D

import pytest

from app.domain.economics import (
    EconomicsError,
    Money,
    TierCount,
    annualised_run_rate,
    customer_roi,
    job_allowance,
    monthly_recurring_revenue,
)


def gbp(x: str) -> Money:
    return Money(D(x), "GBP")


def test_directive_roi_example():
    r = customer_roi(baseline_hours=D(8), value_per_hour=gbp("40"), saved_fraction=D("0.5"),
                     monthly_cost=gbp("29"), additional_cost=gbp("0"))
    assert r.hours_recovered == D(4)
    assert r.time_value == gbp("160")
    assert r.net_value == gbp("131")
    assert r.roi_percent.quantize(D("1")) == D(452)          # "approximately 452%"
    assert r.break_even_hours == D("0.725")
    assert r.annualised_net_if_stable == gbp("1572")
    assert "not a measured" in r.note


def test_roi_is_na_when_cost_is_zero_and_break_even_none_when_rate_zero():
    r = customer_roi(baseline_hours=D(8), value_per_hour=gbp("0"), saved_fraction=D("0.5"),
                     monthly_cost=gbp("0"), additional_cost=gbp("0"))
    assert r.roi_percent is None and r.break_even_hours is None


def test_directive_mrr_example():
    rows = [TierCount("ONE", 1000, gbp("9")), TierCount("DEV", 300, gbp("29")),
            TierCount("SUPER", 50, gbp("79")), TierCount("ENTERPRISE", 5, gbp("499"))]
    mrr = monthly_recurring_revenue(rows)
    assert mrr == gbp("24145")
    assert annualised_run_rate(mrr) == gbp("289740")
    assert str(mrr) == "£24,145.00"


def test_zero_paying_accounts_is_a_legitimate_answer():
    assert monthly_recurring_revenue([TierCount("ONE", 0, gbp("9"))]) == gbp("0")


def test_mixed_currencies_are_refused():
    with pytest.raises(EconomicsError):
        monthly_recurring_revenue([TierCount("ONE", 1, gbp("9")), TierCount("DEV", 1, Money(D("29"), "USD"))])
    with pytest.raises(EconomicsError):
        customer_roi(baseline_hours=D(1), value_per_hour=Money(D(40), "USD"), saved_fraction=D("0.5"),
                     monthly_cost=gbp("9"), additional_cost=gbp("0"))


def test_floats_and_bad_inputs_are_refused():
    with pytest.raises(EconomicsError):
        Money(9.0, "GBP")  # type: ignore[arg-type]
    with pytest.raises(EconomicsError):
        customer_roi(baseline_hours=D(8), value_per_hour=gbp("40"), saved_fraction=D("1.5"),
                     monthly_cost=gbp("29"), additional_cost=gbp("0"))
    with pytest.raises(EconomicsError):
        monthly_recurring_revenue([TierCount("ONE", -1, gbp("9"))])


def test_allowance_formula_and_unknown_cost():
    # floor(max(0, 29*(1-0.6) - 2) / 0.05) = floor(9.6/0.05) = 192
    assert job_allowance(plan_price=gbp("29"), target_margin=D("0.6"), monthly_overhead=gbp("2"),
                         marginal_job_cost=gbp("0.05")) == 192
    # overhead above the budget clamps to zero rather than going negative
    assert job_allowance(plan_price=gbp("9"), target_margin=D("0.6"), monthly_overhead=gbp("10"),
                         marginal_job_cost=gbp("0.05")) == 0
    # unknown or non-positive marginal cost => "allowance TBD"
    assert job_allowance(plan_price=gbp("9"), target_margin=D("0.6"), monthly_overhead=gbp("1"),
                         marginal_job_cost=None) is None
    assert job_allowance(plan_price=gbp("9"), target_margin=D("0.6"), monthly_overhead=gbp("1"),
                         marginal_job_cost=gbp("0")) is None
