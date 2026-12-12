"""Retest comparison (Directive R): the original report against a retest's fresh check results.

Contract
--------
A FIXED claim must be verified: both sides need the same scope fingerprint and the same evaluator
version, and the same check must move FAIL -> PASS. Anything weaker is reported honestly as CHANGED
or NOT_COMPARABLE; an INCONCLUSIVE or SKIPPED original never becomes FIXED. Classification looks at
statuses only (reason codes do not matter). Pure functions, no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from app.domain.models import (
    ALL_CHECKS,
    CheckComparison,
    CheckId,
    CheckResult,
    CheckStatus,
    Comparison,
    Report,
)

# CheckComparison.reason values.
REASON_SCOPE_OR_EVALUATOR_CHANGED = "SCOPE_OR_EVALUATOR_CHANGED"
REASON_MISSING_ORIGINAL = "MISSING_ORIGINAL"
REASON_NOT_VERIFIED_TRANSITION = "NOT_A_VERIFIED_PASS_FAIL_TRANSITION"
REASON_SAME_STATUS = "SAME_STATUS"
REASON_FIXED = "FAIL_TO_PASS"
REASON_REGRESSED = "PASS_TO_FAIL"


def compare(
    before: Report,
    after_checks: Sequence[CheckResult],
    *,
    after_fingerprint: str,
    after_evaluator_version: str,
) -> list[CheckComparison]:
    """Compare a retest with its original report; always returns five items ordered C1..C5.

    * Different scope fingerprint or evaluator version: every item is NOT_COMPARABLE
      (``SCOPE_OR_EVALUATOR_CHANGED``).
    * Original result missing for a check: NOT_COMPARABLE (``MISSING_ORIGINAL``), ``before=None``.
    * Same status: UNCHANGED (``SAME_STATUS``); FAIL -> PASS: FIXED (``FAIL_TO_PASS``);
      PASS -> FAIL: REGRESSED (``PASS_TO_FAIL``); anything else: CHANGED
      (``NOT_A_VERIFIED_PASS_FAIL_TRANSITION``).

    ``after_checks`` must hold exactly one result per check (as ``evaluate`` returns them) and the
    original report must not hold duplicates; otherwise ``ValueError`` is raised, because a
    comparison of ambiguous or incomplete data could not be trusted.
    """
    originals = _index(before.checks, side="the original report")
    retest = _index(after_checks, side="the retest results")
    missing = [check_id.value for check_id in ALL_CHECKS if check_id not in retest]
    if missing:
        raise ValueError(f"the retest results have no result for {', '.join(missing)}")
    compatible = (
        before.scope_fingerprint == after_fingerprint and before.evaluator_version == after_evaluator_version
    )
    comparisons: list[CheckComparison] = []
    for check_id in ALL_CHECKS:
        original = originals.get(check_id)
        before_status = original.status if original is not None else None
        after_status = retest[check_id].status
        if not compatible:
            classification, reason = Comparison.NOT_COMPARABLE, REASON_SCOPE_OR_EVALUATOR_CHANGED
        elif before_status is None:
            classification, reason = Comparison.NOT_COMPARABLE, REASON_MISSING_ORIGINAL
        else:
            classification, reason = _classify(before_status, after_status)
        comparisons.append(
            CheckComparison(
                check_id=check_id,
                before=before_status,
                after=after_status,
                classification=classification,
                reason=reason,
            )
        )
    return comparisons


def summarize(comparisons: Iterable[CheckComparison]) -> dict[str, int]:
    """Count comparisons per ``Comparison`` value; every value is present as a key (zero if unused)."""
    counts = {value.value: 0 for value in Comparison}
    for item in comparisons:
        counts[item.classification.value] += 1
    return counts


def _classify(before: CheckStatus, after: CheckStatus) -> tuple[Comparison, str]:
    """Status-only classification of one comparable check."""
    if before == after:
        return Comparison.UNCHANGED, REASON_SAME_STATUS
    if before == CheckStatus.FAIL and after == CheckStatus.PASS:
        return Comparison.FIXED, REASON_FIXED
    if before == CheckStatus.PASS and after == CheckStatus.FAIL:
        return Comparison.REGRESSED, REASON_REGRESSED
    return Comparison.CHANGED, REASON_NOT_VERIFIED_TRANSITION


def _index(checks: Iterable[CheckResult], *, side: str) -> dict[CheckId, CheckResult]:
    """Index results by check id, rejecting duplicates."""
    index: dict[CheckId, CheckResult] = {}
    for result in checks:
        if result.check_id in index:
            raise ValueError(f"duplicate results for {result.check_id.value} in {side}")
        index[result.check_id] = result
    return index
