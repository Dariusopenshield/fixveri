"""Tests for app.domain.catalogue: tiers, availability labels, economics formulas and chat rendering."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.domain.catalogue import (
    AVAILABLE,
    FEATURE_STATUSES,
    INDICATIVE_PRICES_GBP,
    PAY_PER_CHECK_HYPOTHESIS_GBP,
    PILOT_AVAILABILITY,
    PLANNED,
    PRICE_LABEL,
    TIERS,
    TIERS_BY_KEY,
    Tier,
    arr_run_rate,
    format_gbp,
    mrr,
    render_catalogue_text,
    roi,
    tier_allowance,
    to_pence,
)

# ------------------------------------------------------------------------------------------- catalogue


def test_four_tiers_with_indicative_gbp_prices() -> None:
    assert [t.key for t in TIERS] == ["ONE", "DEV", "SUPER", "ENTERPRISE"]
    assert INDICATIVE_PRICES_GBP == {
        "ONE": Decimal("9"), "DEV": Decimal("29"), "SUPER": Decimal("79"), "ENTERPRISE": Decimal("499"),
    }
    assert all(isinstance(t.indicative_monthly_gbp, Decimal) for t in TIERS)
    assert all(t.price_status == "HYPOTHESIS" for t in TIERS)
    assert TIERS_BY_KEY["ENTERPRISE"].price_is_floor and not TIERS_BY_KEY["ONE"].price_is_floor
    assert TIERS_BY_KEY["ONE"].indicative_monthly_pence == 900
    assert PAY_PER_CHECK_HYPOTHESIS_GBP == Decimal("2.99")


def test_one_audience_and_only_pilot_slice_available() -> None:
    one = TIERS_BY_KEY["ONE"]
    for word in ("people", "founders", "vibe coders", "beginners"):
        assert word in one.audience
    assert one.availability == PILOT_AVAILABILITY == "AVAILABLE (pilot slice)"
    available = [f.lower() for f, s in one.features if s == AVAILABLE]
    assert len(available) == 5
    for needle in ("five bounded checks", "plain-english diagnosis", "private evidence", "repair prompt", "retest"):
        assert sum(needle in f for f in available) == 1, needle
    assert all(s == PLANNED for f, s in one.features if f.lower() not in available)
    assert any(s == PLANNED for _, s in one.features)


def test_other_tiers_planned_with_nothing_available() -> None:
    for key in ("DEV", "SUPER", "ENTERPRISE"):
        tier = TIERS_BY_KEY[key]
        assert tier.availability == PLANNED
        assert tier.features and all(s != AVAILABLE for _, s in tier.features)


def test_feature_statuses_restricted() -> None:
    assert FEATURE_STATUSES == {"AVAILABLE", "PLANNED", "HYPOTHETICAL"}
    assert all(s in FEATURE_STATUSES for t in TIERS for _, s in t.features)
    with pytest.raises(ValueError):
        Tier(key="X", name="X", audience="a", indicative_monthly_gbp=Decimal(1), availability=PLANNED,
             features=(("f", "SOON"),))


# ---------------------------------------------------------------------------------------------- roi


def test_roi_directive_02_example() -> None:
    out = roi(8, 40, 0.5, 29, 0)
    assert out["hours_recovered"] == Decimal("4")
    assert out["time_value"] == Decimal("160")
    assert out["net"] == Decimal("131")
    assert out["roi_pct"] is not None and out["roi_pct"].quantize(Decimal("0.01")) == Decimal("451.72")
    assert out["breakeven_hours"] == Decimal("0.725")
    assert out["annualised_net"] == Decimal("1572")
    assert all(v is None or isinstance(v, Decimal) for v in out.values())


def test_roi_none_when_no_spend_or_zero_rate() -> None:
    assert roi(8, 40, 0.5, 0, 0)["roi_pct"] is None
    out = roi(8, 0, 0.5, 29, 0)
    assert out["breakeven_hours"] is None and out["net"] == Decimal("-29")
    assert out["roi_pct"] == Decimal("-100")


def test_roi_includes_adoption_cost_and_accepts_decimals() -> None:
    out = roi(Decimal("10"), Decimal("25.50"), Decimal("1"), Decimal("29"), Decimal("21"))
    assert out["time_value"] == Decimal("255.00") and out["net"] == Decimal("205.00")
    assert out["roi_pct"] == Decimal("410") and out["breakeven_hours"] == Decimal("50") / Decimal("25.50")


@pytest.mark.parametrize("bad", [(-1, 40, 0.5, 29, 0), (8, -40, 0.5, 29, 0), (8, 40, 0.5, -29, 0),
                                 (8, 40, 0.5, 29, -1), (8, 40, -0.1, 29, 0), (8, 40, 1.01, 29, 0),
                                 (8, 40, 0.5, "nan", 0), (8, "inf", 0.5, 29, 0), ("abc", 40, 0.5, 29, 0)])
def test_roi_rejects_invalid_inputs(bad: tuple) -> None:
    with pytest.raises(ValueError):
        roi(*bad)


def test_roi_rejects_bool() -> None:
    with pytest.raises(TypeError):
        roi(True, 40, 0.5, 29, 0)


# ------------------------------------------------------------------------------------------ mrr / arr


def test_mrr_and_arr_directive_02_example() -> None:
    monthly = mrr({"ONE": 1000, "DEV": 300, "SUPER": 50, "ENTERPRISE": 5})
    assert monthly == Decimal("24145")
    assert arr_run_rate(monthly) == Decimal("289740")
    assert mrr({"ONE": 1000, "DEV": 300, "SUPER": 50, "ENTERPRISE": 5}, INDICATIVE_PRICES_GBP) == Decimal("24145")


def test_mrr_custom_prices_and_empty() -> None:
    assert mrr({"ONE": 3}, {"ONE": Decimal("2.99")}) == Decimal("8.97")
    assert mrr({}) == Decimal("0")


@pytest.mark.parametrize("counts", [{"ONE": -1}, {"ONE": 1.5}, {"ONE": True}, {"GOLD": 1}])
def test_mrr_rejects_invalid_counts_and_unknown_tiers(counts: dict) -> None:
    with pytest.raises(ValueError):
        mrr(counts)


def test_mrr_rejects_negative_price_and_arr_negative() -> None:
    with pytest.raises(ValueError):
        mrr({"ONE": 1}, {"ONE": Decimal("-9")})
    with pytest.raises(ValueError):
        arr_run_rate(Decimal("-1"))


# ------------------------------------------------------------------------------------- tier_allowance


@pytest.mark.parametrize(("args", "expected"), [
    ((Decimal("9"), Decimal("0.7"), Decimal("1"), Decimal("0.02")), 85),  # 9*0.3-1 = 1.7 / 0.02
    ((Decimal("9"), Decimal("0.7"), Decimal("1.7"), Decimal("0.02")), 50),  # 2.7-1.7 = 1.0 / 0.02
    ((Decimal("9"), Decimal("0.7"), Decimal("2.7"), Decimal("0.02")), 0),  # exactly zero budget
    ((Decimal("9"), Decimal("0.7"), Decimal("1.71"), Decimal("0.02")), 49),  # floor(49.5)
    ((Decimal("9"), Decimal("0.9"), Decimal("5"), Decimal("0.02")), 0),  # negative budget clamps to 0
    ((Decimal("10"), Decimal("0"), Decimal("0"), Decimal("3")), 3),  # floor(3.33)
    ((Decimal("9"), Decimal("1"), Decimal("0"), Decimal("0.01")), 0),  # 100% margin leaves nothing
    ((Decimal("0.03"), Decimal("0"), Decimal("0"), Decimal("0.01")), 3),  # exact division
    ((Decimal("29"), Decimal("0.5"), Decimal("2"), Decimal("0")), None),  # c == 0 -> None
])
def test_tier_allowance_edge_cases(args: tuple, expected: int | None) -> None:
    assert tier_allowance(*args) == expected


@pytest.mark.parametrize("bad", [(-9, 0.5, 1, 0.02), (9, -0.1, 1, 0.02), (9, 1.5, 1, 0.02),
                                 (9, 0.5, -1, 0.02), (9, 0.5, 1, -0.02)])
def test_tier_allowance_rejects_invalid_inputs(bad: tuple) -> None:
    with pytest.raises(ValueError):
        tier_allowance(*bad)


# ------------------------------------------------------------------------------------------- money


def test_pence_and_formatting() -> None:
    assert to_pence(Decimal("2.99")) == 299
    assert to_pence(Decimal("0.005")) == 1
    assert format_gbp(Decimal("9")) == "£9" and format_gbp(Decimal("2.99")) == "£2.99"


# ---------------------------------------------------------------------------------------- rendering


def test_render_catalogue_text_labels_and_statuses() -> None:
    text = render_catalogue_text()
    assert "PLANNED" in text and "AVAILABLE (pilot slice)" in text
    assert "guaranteed" not in text.lower() and "guarantee" not in text.lower()
    assert "no checkout" in text.lower()
    for line in text.splitlines():
        if "£" in line:
            assert PRICE_LABEL in line, line
    for tier in TIERS:
        assert f"{tier.key} |" in text
        for feature, status in tier.features:
            assert f"  - {feature} [{status}]" in text
    assert "£499+/month" in text and "£2.99 per check" in text
    assert "$" not in text and "USD" not in text  # one currency only


def test_render_is_deterministic() -> None:
    assert render_catalogue_text() == render_catalogue_text()
