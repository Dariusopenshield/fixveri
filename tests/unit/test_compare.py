"""Unit tests for retest comparison (app/domain/compare.py, Directive R)."""

from __future__ import annotations

import itertools
from collections.abc import Sequence

import pytest

from app.domain.checks import evaluate
from app.domain.compare import (
    REASON_FIXED,
    REASON_MISSING_ORIGINAL,
    REASON_NOT_VERIFIED_TRANSITION,
    REASON_REGRESSED,
    REASON_SAME_STATUS,
    REASON_SCOPE_OR_EVALUATOR_CHANGED,
    compare,
    summarize,
)
from app.domain.models import (
    ALL_CHECKS,
    CheckComparison,
    CheckId,
    CheckResult,
    CheckStatus,
    Comparison,
    JobState,
    Report,
    RunMode,
    RunObservations,
)
from app.version import APP_VERSION, EVALUATOR_VERSION, REPORT_SCHEMA_VERSION, RUNNER_VERSION
from tests.unit.test_checks import FINGERPRINT, NOW, TARGET, fixture_a, fixture_b, make_scope

C1, C2, C3, C4, C5 = ALL_CHECKS
PASS, FAIL = CheckStatus.PASS, CheckStatus.FAIL
INCONCLUSIVE, SKIPPED = CheckStatus.INCONCLUSIVE, CheckStatus.SKIPPED
FIXED, REGRESSED, UNCHANGED = Comparison.FIXED, Comparison.REGRESSED, Comparison.UNCHANGED
CHANGED, NOT_COMPARABLE = Comparison.CHANGED, Comparison.NOT_COMPARABLE
OTHER_FINGERPRINT = "0" * 64


def evaluated(obs: RunObservations) -> list[CheckResult]:
    return evaluate(obs, make_scope(), scope_fingerprint=FINGERPRINT, now=NOW)


def synthetic(statuses: dict[CheckId, CheckStatus], *, reason: str = "TEST_REASON") -> list[CheckResult]:
    return [
        CheckResult(
            check_id=check_id,
            status=status,
            expected="expected",
            observed="observed",
            reason_code=reason,
            evaluated_at=NOW,
            evaluator_version=EVALUATOR_VERSION,
            scope_fingerprint=FINGERPRINT,
        )
        for check_id, status in statuses.items()
    ]


def make_report(
    checks: Sequence[CheckResult], *, fingerprint: str = FINGERPRINT, evaluator_version: str = EVALUATOR_VERSION
) -> Report:
    return Report(
        report_id="report-before",
        job_id="job-before",
        owner_id="owner-1",
        mode=RunMode.FIXTURE,
        job_state=JobState.SUCCEEDED,
        created_at=NOW,
        target_url=TARGET,
        scope_fingerprint=fingerprint,
        checks=tuple(checks),
        elapsed_ms=1200,
        app_version=APP_VERSION,
        evaluator_version=evaluator_version,
        runner_version=RUNNER_VERSION,
        report_schema_version=REPORT_SCHEMA_VERSION,
    )


def compare_with(
    before_checks: Sequence[CheckResult],
    after_checks: Sequence[CheckResult],
    *,
    before_fingerprint: str = FINGERPRINT,
    before_evaluator: str = EVALUATOR_VERSION,
    after_fingerprint: str = FINGERPRINT,
    after_evaluator: str = EVALUATOR_VERSION,
) -> list[CheckComparison]:
    before = make_report(before_checks, fingerprint=before_fingerprint, evaluator_version=before_evaluator)
    return compare(before, after_checks, after_fingerprint=after_fingerprint, after_evaluator_version=after_evaluator)


def classifications(comparisons: Sequence[CheckComparison]) -> dict[CheckId, tuple[Comparison, str]]:
    return {c.check_id: (c.classification, c.reason) for c in comparisons}


# ---------------------------------------------------------------------------------------------
# Fixture A -> fixture B (the owner's fix) and back
# ---------------------------------------------------------------------------------------------


def test_fixture_a_to_fixture_b_marks_mobile_fit_and_destination_fixed() -> None:
    comparisons = compare_with(evaluated(fixture_a()), evaluated(fixture_b()))
    assert [c.check_id for c in comparisons] == list(ALL_CHECKS)
    assert classifications(comparisons) == {
        C1: (UNCHANGED, REASON_SAME_STATUS),
        C2: (UNCHANGED, REASON_SAME_STATUS),
        C3: (FIXED, REASON_FIXED),
        C4: (UNCHANGED, REASON_SAME_STATUS),
        C5: (FIXED, REASON_FIXED),
    }
    assert [(c.before, c.after) for c in comparisons] == [
        (PASS, PASS),
        (PASS, PASS),
        (FAIL, PASS),
        (PASS, PASS),
        (FAIL, PASS),
    ]
    assert summarize(comparisons) == {"FIXED": 2, "REGRESSED": 0, "UNCHANGED": 3, "CHANGED": 0, "NOT_COMPARABLE": 0}


def test_fixture_b_to_fixture_a_marks_regressions() -> None:
    comparisons = compare_with(evaluated(fixture_b()), evaluated(fixture_a()))
    assert classifications(comparisons) == {
        C1: (UNCHANGED, REASON_SAME_STATUS),
        C2: (UNCHANGED, REASON_SAME_STATUS),
        C3: (REGRESSED, REASON_REGRESSED),
        C4: (UNCHANGED, REASON_SAME_STATUS),
        C5: (REGRESSED, REASON_REGRESSED),
    }


# ---------------------------------------------------------------------------------------------
# Comparability
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before_fingerprint", "before_evaluator", "after_fingerprint", "after_evaluator"),
    [
        (FINGERPRINT, EVALUATOR_VERSION, OTHER_FINGERPRINT, EVALUATOR_VERSION),
        (OTHER_FINGERPRINT, EVALUATOR_VERSION, FINGERPRINT, EVALUATOR_VERSION),
        (FINGERPRINT, "eval-0", FINGERPRINT, EVALUATOR_VERSION),
        (FINGERPRINT, EVALUATOR_VERSION, FINGERPRINT, "eval-2"),
    ],
)
def test_changed_scope_or_evaluator_makes_every_check_not_comparable(
    before_fingerprint: str, before_evaluator: str, after_fingerprint: str, after_evaluator: str
) -> None:
    comparisons = compare_with(
        evaluated(fixture_a()),
        evaluated(fixture_b()),
        before_fingerprint=before_fingerprint,
        before_evaluator=before_evaluator,
        after_fingerprint=after_fingerprint,
        after_evaluator=after_evaluator,
    )
    assert [c.check_id for c in comparisons] == list(ALL_CHECKS)
    assert all((c.classification, c.reason) == (NOT_COMPARABLE, REASON_SCOPE_OR_EVALUATOR_CHANGED) for c in comparisons)
    # The FAIL -> PASS moves of C3 and C5 are recorded but deliberately not claimed as FIXED.
    assert [(c.before, c.after) for c in comparisons] == [
        (PASS, PASS),
        (PASS, PASS),
        (FAIL, PASS),
        (PASS, PASS),
        (FAIL, PASS),
    ]
    assert summarize(comparisons)["NOT_COMPARABLE"] == 5
    assert summarize(comparisons)["FIXED"] == 0


def test_missing_original_result_is_not_comparable() -> None:
    before = [r for r in evaluated(fixture_a()) if r.check_id != C5]
    by_id = {c.check_id: c for c in compare_with(before, evaluated(fixture_b()))}
    c5 = by_id[C5]
    assert (c5.classification, c5.reason, c5.before, c5.after) == (NOT_COMPARABLE, REASON_MISSING_ORIGINAL, None, PASS)
    assert by_id[C3].classification is FIXED


def test_report_without_results_is_not_comparable_for_every_check() -> None:
    comparisons = compare_with([], evaluated(fixture_b()))
    assert all((c.classification, c.reason, c.before) == (NOT_COMPARABLE, REASON_MISSING_ORIGINAL, None) for c in comparisons)
    assert summarize(comparisons) == {"FIXED": 0, "REGRESSED": 0, "UNCHANGED": 0, "CHANGED": 0, "NOT_COMPARABLE": 5}


def test_scope_change_takes_precedence_over_missing_original() -> None:
    comparisons = compare_with([], evaluated(fixture_b()), after_fingerprint=OTHER_FINGERPRINT)
    assert all(c.reason == REASON_SCOPE_OR_EVALUATOR_CHANGED for c in comparisons)


# ---------------------------------------------------------------------------------------------
# Status transitions
# ---------------------------------------------------------------------------------------------

TRANSITIONS = [
    (PASS, PASS, UNCHANGED),
    (FAIL, FAIL, UNCHANGED),
    (INCONCLUSIVE, INCONCLUSIVE, UNCHANGED),
    (SKIPPED, SKIPPED, UNCHANGED),
    (FAIL, PASS, FIXED),
    (PASS, FAIL, REGRESSED),
    (INCONCLUSIVE, PASS, CHANGED),
    (SKIPPED, PASS, CHANGED),
    (INCONCLUSIVE, FAIL, CHANGED),
    (SKIPPED, FAIL, CHANGED),
    (PASS, INCONCLUSIVE, CHANGED),
    (PASS, SKIPPED, CHANGED),
    (FAIL, INCONCLUSIVE, CHANGED),
    (FAIL, SKIPPED, CHANGED),
    (INCONCLUSIVE, SKIPPED, CHANGED),
    (SKIPPED, INCONCLUSIVE, CHANGED),
]
REASON_FOR = {
    UNCHANGED: REASON_SAME_STATUS,
    FIXED: REASON_FIXED,
    REGRESSED: REASON_REGRESSED,
    CHANGED: REASON_NOT_VERIFIED_TRANSITION,
}


def test_transition_table_covers_every_status_pair() -> None:
    assert {(before, after) for before, after, _ in TRANSITIONS} == set(itertools.product(CheckStatus, CheckStatus))


@pytest.mark.parametrize(("before", "after", "expected"), TRANSITIONS)
def test_status_transition_classification(before: CheckStatus, after: CheckStatus, expected: Comparison) -> None:
    comparisons = compare_with(
        synthetic(dict.fromkeys(ALL_CHECKS, before)), synthetic(dict.fromkeys(ALL_CHECKS, after))
    )
    for c in comparisons:
        assert (c.before, c.after, c.classification, c.reason) == (before, after, expected, REASON_FOR[expected])


@pytest.mark.parametrize("before", [INCONCLUSIVE, SKIPPED])
def test_inconclusive_or_skipped_original_is_never_reported_fixed(before: CheckStatus) -> None:
    original = synthetic({C1: PASS, C2: PASS, C3: before, C4: PASS, C5: before})
    comparisons = compare_with(original, evaluated(fixture_b()))
    by_id = classifications(comparisons)
    assert by_id[C3] == (CHANGED, REASON_NOT_VERIFIED_TRANSITION)
    assert by_id[C5] == (CHANGED, REASON_NOT_VERIFIED_TRANSITION)
    assert summarize(comparisons)["FIXED"] == 0


def test_classification_uses_status_not_reason_code() -> None:
    before = synthetic(dict.fromkeys(ALL_CHECKS, FAIL), reason="CTA_NOT_FOUND")
    after = synthetic(dict.fromkeys(ALL_CHECKS, FAIL), reason="CTA_HREF_NOT_APPROVED")
    assert all(c.classification is UNCHANGED for c in compare_with(before, after))


def test_output_is_ordered_c1_to_c5_whatever_the_input_order() -> None:
    comparisons = compare_with(list(reversed(evaluated(fixture_a()))), list(reversed(evaluated(fixture_b()))))
    assert [c.check_id for c in comparisons] == list(ALL_CHECKS)
    assert classifications(comparisons)[C3] == (FIXED, REASON_FIXED)


# ---------------------------------------------------------------------------------------------
# Malformed input is rejected, never silently compared
# ---------------------------------------------------------------------------------------------


def test_retest_results_must_cover_every_check() -> None:
    after = [r for r in evaluated(fixture_b()) if r.check_id != C3]
    with pytest.raises(ValueError, match="C3"):
        compare_with(evaluated(fixture_a()), after)


def test_duplicate_retest_results_are_rejected() -> None:
    after = evaluated(fixture_b())
    with pytest.raises(ValueError, match="C1"):
        compare_with(evaluated(fixture_a()), [*after, after[0]])


def test_duplicate_original_results_are_rejected() -> None:
    before = evaluated(fixture_a())
    with pytest.raises(ValueError, match="C2"):
        compare_with([*before, before[1]], evaluated(fixture_b()))


# ---------------------------------------------------------------------------------------------
# summarize
# ---------------------------------------------------------------------------------------------


def test_summarize_reports_every_classification_key() -> None:
    assert summarize([]) == {"FIXED": 0, "REGRESSED": 0, "UNCHANGED": 0, "CHANGED": 0, "NOT_COMPARABLE": 0}
    assert set(summarize([])) == {value.value for value in Comparison}


def test_summarize_counts_each_classification() -> None:
    mixed = compare_with(
        synthetic({C1: FAIL, C2: PASS, C3: PASS, C4: INCONCLUSIVE}),
        synthetic({C1: PASS, C2: FAIL, C3: PASS, C4: PASS, C5: PASS}),
    )
    assert summarize(mixed) == {"FIXED": 1, "REGRESSED": 1, "UNCHANGED": 1, "CHANGED": 1, "NOT_COMPARABLE": 1}
