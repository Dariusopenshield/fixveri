"""Domain contracts (Directive 01 section 3 + Directive 02 section 05).

Every contract is immutable (frozen) and rejects unknown fields. These models are the single source
of truth shared by the store, the isolated browser runner, the evaluator, the report and the agent.
Deterministic code decides statuses; nothing in here is produced or altered by a language model.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


def canonical_json(data: object) -> str:
    """Deterministic JSON used for fingerprints and manifests (sorted keys, no whitespace)."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ----------------------------------------------------------------------------------------------
# Enumerations
# ----------------------------------------------------------------------------------------------


class RunMode(StrEnum):
    """FIXTURE = operator-owned synthetic test site on the isolated fixture network.
    LIVE = a real website whose owner proved control and approved the scope."""

    FIXTURE = "FIXTURE"
    LIVE = "LIVE"


class JobState(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    # Execution finished and all five checks were determined as PASS or FAIL.
    # SUCCEEDED does NOT mean the site passed: a job can succeed with FAIL checks.
    SUCCEEDED = "SUCCEEDED"
    # Execution finished but at least one check is INCONCLUSIVE or SKIPPED.
    PARTIAL = "PARTIAL"
    # The engine could not produce usable observations (runner error, timeout before the first
    # observation, scope invalid at start, retries exhausted). Never caused by site defects alone.
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_JOB_STATES: frozenset[JobState] = frozenset(
    {JobState.SUCCEEDED, JobState.PARTIAL, JobState.FAILED, JobState.CANCELLED}
)

ALLOWED_JOB_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    JobState.QUEUED: frozenset({JobState.RUNNING, JobState.CANCELLED, JobState.FAILED}),
    # RUNNING -> QUEUED only via stale-lease recovery with attempts remaining.
    JobState.RUNNING: frozenset(
        {JobState.SUCCEEDED, JobState.PARTIAL, JobState.FAILED, JobState.CANCELLED, JobState.QUEUED}
    ),
    JobState.SUCCEEDED: frozenset(),
    JobState.PARTIAL: frozenset(),
    JobState.FAILED: frozenset(),
    JobState.CANCELLED: frozenset(),
}


def can_transition(current: JobState, new: JobState) -> bool:
    return new in ALLOWED_JOB_TRANSITIONS[current]


class CheckStatus(StrEnum):
    PASS = "PASS"  # noqa: S105 - a check status, not a credential
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"
    SKIPPED = "SKIPPED"


class CheckId(StrEnum):
    C1 = "C1"  # REACHABILITY
    C2 = "C2"  # PRIMARY CONTENT
    C3 = "C3"  # MOBILE FIT
    C4 = "C4"  # CTA PRESENCE
    C5 = "C5"  # CTA DESTINATION


CHECK_TITLES: dict[CheckId, str] = {
    CheckId.C1: "Reachability",
    CheckId.C2: "Primary content",
    CheckId.C3: "Mobile fit",
    CheckId.C4: "Call-to-action present",
    CheckId.C5: "Call-to-action destination",
}

ALL_CHECKS: tuple[CheckId, ...] = (CheckId.C1, CheckId.C2, CheckId.C3, CheckId.C4, CheckId.C5)


class ScopeState(StrEnum):
    PENDING_PROOF = "PENDING_PROOF"
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


class VerificationMethod(StrEnum):
    FIXTURE_OPERATOR = "FIXTURE_OPERATOR"  # operator-owned synthetic fixture
    OPERATOR_APPROVAL = "OPERATOR_APPROVAL"  # manual pilot approval with recorded evidence
    META_TAG = "META_TAG"  # <meta name="fixveri-verification" content="TOKEN"> (name from brand.json)
    WELL_KNOWN_FILE = "WELL_KNOWN_FILE"  # https://host/.well-known/fixveri-verification.txt (path from brand.json)


class Comparison(StrEnum):
    FIXED = "FIXED"  # verified FAIL -> PASS under compatible scope + evaluator
    REGRESSED = "REGRESSED"  # PASS -> FAIL
    UNCHANGED = "UNCHANGED"
    CHANGED = "CHANGED"  # differs, but not a verified FAIL<->PASS transition
    NOT_COMPARABLE = "NOT_COMPARABLE"


class GuidanceOrigin(StrEnum):
    DETERMINISTIC = "DETERMINISTIC"
    VALIDATED_MODEL = "VALIDATED_MODEL"


class Impact(StrEnum):
    BLOCKS_REQUESTED_NAVIGATION = "BLOCKS_REQUESTED_NAVIGATION"
    VISUAL_INCONVENIENCE = "VISUAL_INCONVENIENCE"
    UNCERTAIN = "UNCERTAIN"
    NONE_OBSERVED = "NONE_OBSERVED"


# ----------------------------------------------------------------------------------------------
# Owner, scope, job request
# ----------------------------------------------------------------------------------------------


class Owner(Contract):
    owner_id: str
    # Cryptographically verified uAgents sender address (envelope signature checked by the SDK).
    principal: str
    created_at: datetime


class ScopeConfig(Contract):
    """The exact, owner-approved test contract. Changing any field creates a new scope version."""

    target_url: str  # exact page; HTTPS for LIVE
    allowed_hosts: tuple[str, ...]  # target host + approved CTA destination host(s)
    allowed_subresource_hosts: tuple[str, ...] = ()  # third-party hosts the owner approved
    expected_heading: str = Field(min_length=1, max_length=200)
    cta_name: str = Field(min_length=1, max_length=120)
    cta_destination: str  # absolute URL, host must be in allowed_hosts
    desktop_viewport: tuple[int, int] = (1280, 800)
    mobile_viewport: tuple[int, int] = (390, 844)
    mobile_overflow_tolerance_px: int = 4
    screenshots_consented: bool = False

    def fingerprint(self, mode: RunMode, evaluator_version: str) -> str:
        payload = self.model_dump(mode="json")
        payload["expected_heading"] = normalize_text(self.expected_heading)
        payload["cta_name"] = normalize_text(self.cta_name)
        payload["allowed_hosts"] = sorted(self.allowed_hosts)
        payload["allowed_subresource_hosts"] = sorted(self.allowed_subresource_hosts)
        payload.pop("screenshots_consented")  # evidence preference, not part of the check contract
        payload["mode"] = mode.value
        payload["evaluator_version"] = evaluator_version
        return sha256_hex(canonical_json(payload))


class VerifiedScope(Contract):
    scope_id: str
    owner_id: str
    version: int
    state: ScopeState
    mode: RunMode
    config: ScopeConfig
    verification_method: VerificationMethod
    verified_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None = None
    created_at: datetime

    def is_usable(self, now: datetime | None = None) -> bool:
        now = now or utcnow()
        if self.state != ScopeState.ACTIVE or self.revoked_at is not None:
            return False
        return not (self.expires_at is not None and now >= self.expires_at)


class JobRequest(Contract):
    owner_id: str
    scope_id: str
    scope_version: int
    idempotency_key: str = Field(min_length=8, max_length=128)
    retest_of_report_id: str | None = None

    def request_hash(self) -> str:
        return sha256_hex(canonical_json(self.model_dump(mode="json")))


class Job(Contract):
    job_id: str
    owner_id: str
    scope_id: str
    scope_version: int
    scope_fingerprint: str
    mode: RunMode
    state: JobState
    idempotency_key: str
    retest_of_report_id: str | None
    attempts: int
    max_attempts: int
    fence: int
    cancel_requested: bool
    error_code: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


# ----------------------------------------------------------------------------------------------
# Runner -> evaluator contract (typed observations; never free-form instructions)
# ----------------------------------------------------------------------------------------------


class RunnerErrorCode(StrEnum):
    TIMEOUT = "TIMEOUT"
    BLOCKED_TARGET = "BLOCKED_TARGET"
    CANCELLED = "CANCELLED"
    RUNNER_CRASH = "RUNNER_CRASH"
    MISSING_ARTIFACT = "MISSING_ARTIFACT"
    EGRESS_UNAVAILABLE = "EGRESS_UNAVAILABLE"
    REQUEST_CAP = "REQUEST_CAP"


class EgressDecision(Contract):
    host: str
    port: int
    allowed: bool
    reason: str  # e.g. ALLOWED, HOST_NOT_APPROVED, PRIVATE_ADDRESS, BAD_PORT, SCHEME, METHOD
    kind: Literal["connect", "http", "dns"] = "connect"


class CtaCandidate(Contract):
    role: str  # "link" or "button" (accessible role)
    name: str  # accessible name as computed by the browser
    href: str | None  # absolute URL for links; None for buttons
    visible: bool


class PageObservation(Contract):
    viewport: Literal["desktop", "mobile"]
    width: int
    height: int
    requested_url: str
    final_url: str | None
    status: int | None
    redirect_chain: tuple[str, ...] = ()
    navigation_error: str | None = None  # NAV_TIMEOUT, CONNECTION_FAILED, BLOCKED_BY_POLICY, ...
    visible_headings: tuple[str, ...] = ()
    expected_text_visible: bool | None = None  # expected heading text visible anywhere on the page
    document_scroll_width: int | None = None
    viewport_client_width: int | None = None
    cta_candidates: tuple[CtaCandidate, ...] = ()
    blocked_request_count: int = 0
    duration_ms: int = 0
    screenshot_artifact_id: str | None = None


class DestinationObservation(Contract):
    requested_url: str
    final_url: str | None
    status: int | None
    redirect_chain: tuple[str, ...] = ()
    navigation_error: str | None = None
    duration_ms: int = 0


class RunObservations(Contract):
    job_id: str
    mode: RunMode
    runner_version: str
    browser_version: str | None
    started_at: datetime
    finished_at: datetime
    desktop: PageObservation | None
    mobile: PageObservation | None
    destination: DestinationObservation | None
    egress: tuple[EgressDecision, ...] = ()
    error_code: RunnerErrorCode | None = None
    error_detail: str | None = None


# ----------------------------------------------------------------------------------------------
# Results, evidence, reports
# ----------------------------------------------------------------------------------------------


class CheckResult(Contract):
    check_id: CheckId
    status: CheckStatus
    expected: str
    observed: str
    reason_code: str
    evidence_ids: tuple[str, ...] = ()
    duration_ms: int = 0
    evaluated_at: datetime
    evaluator_version: str
    scope_fingerprint: str
    limitations: tuple[str, ...] = ()


class EvidenceArtifact(Contract):
    artifact_id: str
    job_id: str
    owner_id: str
    kind: Literal["screenshot_desktop", "screenshot_mobile", "observations_json"]
    rel_path: str
    sha256: str
    bytes: int
    created_at: datetime
    expires_at: datetime | None


class CheckComparison(Contract):
    check_id: CheckId
    before: CheckStatus | None
    after: CheckStatus
    classification: Comparison
    reason: str


class Report(Contract):
    report_id: str
    job_id: str
    owner_id: str
    mode: RunMode
    job_state: JobState
    created_at: datetime
    target_url: str
    scope_fingerprint: str
    checks: tuple[CheckResult, ...]
    elapsed_ms: int
    app_version: str
    evaluator_version: str
    runner_version: str
    report_schema_version: str
    retest_of_report_id: str | None = None
    comparison: tuple[CheckComparison, ...] | None = None
    limitations: tuple[str, ...] = ()
    artifact_ids: tuple[str, ...] = ()
    manifest_sha256: str | None = None

    def counts(self) -> dict[str, int]:
        out = {s.value: 0 for s in CheckStatus}
        for c in self.checks:
            out[c.status.value] += 1
        return out


class ProviderUsage(Contract):
    usage_id: str
    job_id: str | None
    provider: str
    operation: str
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int | None
    cost_micro_usd: int | None  # None = unknown; never assume zero
    cost_basis: Literal["measured", "list_price_estimate", "unknown"]
    created_at: datetime


class RetestLink(Contract):
    original_report_id: str
    retest_job_id: str
    created_at: datetime


class Guidance(Contract):
    """Directive 02 evidence-to-guidance record. A VIEW derived from a CheckResult: it never changes
    the status, scope, permissions, costs or evidence of the underlying result."""

    guidance_id: str
    report_id: str
    check_id: CheckId
    original_status: CheckStatus
    expected: str
    observed: str
    safe_evidence_refs: tuple[str, ...]
    plain_language_summary: str
    impact: Impact
    uncertainty: str
    investigation_steps: tuple[str, ...]
    repair_prompt: str | None
    retest_condition: str
    origin: GuidanceOrigin
    version: str


# ----------------------------------------------------------------------------------------------
# Small shared helpers
# ----------------------------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """Case-fold and collapse whitespace; used for heading / accessible-name comparison."""
    return " ".join(text.casefold().split())
