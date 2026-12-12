"""Adversarial tests for the SQLite store: Directive 01 E (jobs, evidence, persistence), Directive 02
AB (resource governor) and AC (recovery protocol).

The store is attacked through its public API on a real WAL database file, with a second independent
connection standing in for another process. Raw SQL is used only to READ state the API does not
expose (reservation rows, leases, whole-database scans for leftover personal data).
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Protocol

import pytest

import app.storage.repo as repo_module
from app.domain.models import (
    ALL_CHECKS,
    TERMINAL_JOB_STATES,
    CheckId,
    CheckResult,
    CheckStatus,
    EvidenceArtifact,
    Job,
    JobRequest,
    JobState,
    Owner,
    ProviderUsage,
    Report,
    RunMode,
    ScopeConfig,
    ScopeState,
    VerificationMethod,
    VerifiedScope,
    can_transition,
    canonical_json,
    sha256_hex,
)
from app.storage.db import iso
from app.storage.repo import (
    TOMBSTONE_OWNER,
    Admission,
    AdmissionRejected,
    Heartbeat,
    IdempotencyConflict,
    Limits,
    Store,
)
from app.version import APP_VERSION, EVALUATOR_VERSION, REPORT_SCHEMA_VERSION, RUNNER_VERSION

LEASE_S = 30
_keys = itertools.count(1)

# Fixture A plants two defects: horizontal overflow on mobile (C3) and a CTA to a missing route (C5).
FIXTURE_A_STATUSES: dict[CheckId, CheckStatus] = {
    CheckId.C1: CheckStatus.PASS,
    CheckId.C2: CheckStatus.PASS,
    CheckId.C3: CheckStatus.FAIL,
    CheckId.C4: CheckStatus.PASS,
    CheckId.C5: CheckStatus.FAIL,
}


class ClockLike(Protocol):
    """The conftest ``Clock``: a fixed UTC instant that moves only when a test advances it."""

    now: datetime

    def advance(self, **delta: float) -> datetime: ...


# ----------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------


def request_for(
    owner: Owner,
    scope: VerifiedScope,
    *,
    key: str | None = None,
    version: int | None = None,
    retest_of: str | None = None,
) -> JobRequest:
    """A job request of ``owner`` for ``scope`` (its current version unless ``version`` is given)."""
    return JobRequest(
        owner_id=owner.owner_id,
        scope_id=scope.scope_id,
        scope_version=scope.version if version is None else version,
        idempotency_key=key or f"idem-{next(_keys):08d}",
        retest_of_report_id=retest_of,
    )


def admit(store: Store, owner: Owner, scope: VerifiedScope, clock: ClockLike, limits: Limits, **kw: Any) -> Job:
    """Admit a NEW job (asserts it was created, not replayed) and return it."""
    admission = store.admit_job(request_for(owner, scope, **kw), now=clock.now, limits=limits, live_allowed=False)
    assert admission.created
    return admission.job


def rejection(attempt: Callable[[], object]) -> str:
    """Run ``attempt``, which must raise AdmissionRejected, and return the rejection code."""
    with pytest.raises(AdmissionRejected) as exc:
        attempt()
    return exc.value.code


def claim(store: Store, clock: ClockLike, worker: str = "worker-1") -> Job:
    """Claim the next queued job; there must be one."""
    job = store.claim_next_job(worker, now=clock.now, lease_s=LEASE_S)
    assert job is not None, "expected a claimable job"
    return job


def rows(store: Store, sql: str, params: Sequence[object] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in store.conn.execute(sql, tuple(params)).fetchall()]


def job_row(store: Store, job_id: str) -> dict[str, Any]:
    found = rows(store, "SELECT * FROM jobs WHERE job_id=?", (job_id,))
    assert len(found) == 1
    return found[0]


def reservation(store: Store, job_id: str) -> dict[str, Any]:
    found = rows(store, "SELECT * FROM budget WHERE job_id=?", (job_id,))
    assert len(found) == 1, f"expected exactly one reservation for {job_id}"
    return found[0]


def count_rows(store: Store, table: str) -> int:
    return int(store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def table_names(store: Store) -> list[str]:
    found = rows(store, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite%' ORDER BY name")
    return [r["name"] for r in found]


def snapshot(store: Store, *, include_audit: bool = False) -> dict[str, list[str]]:
    """Canonical dump of every table; the append-only audit log is left out unless asked for."""
    out: dict[str, list[str]] = {}
    for table in table_names(store):
        if table == "audit" and not include_audit:
            continue
        dumped = store.conn.execute(f"SELECT * FROM {table}").fetchall()
        out[table] = sorted(json.dumps(list(r), default=str) for r in dumped)
    return out


def find_values(store: Store, needles: Sequence[str]) -> list[tuple[str, str, str]]:
    """Every (table, column, needle) where a stored value anywhere in the database contains a needle."""
    hits: list[tuple[str, str, str]] = []
    for table in table_names(store):
        for row in store.conn.execute(f"SELECT * FROM {table}").fetchall():
            for column in row.keys():
                if row[column] is None:
                    continue
                text = str(row[column])
                hits.extend((table, column, needle) for needle in needles if needle in text)
    return hits


def with_changes(config: ScopeConfig, **changes: Any) -> ScopeConfig:
    """A validated copy of ``config`` with ``changes`` applied."""
    return ScopeConfig(**{**config.model_dump(), **changes})


def make_checks(job: Job, config: ScopeConfig, now: datetime) -> tuple[CheckResult, ...]:
    expected = {
        CheckId.C1: f"HTTP 2xx from {config.target_url}",
        CheckId.C2: f"visible heading '{config.expected_heading}'",
        CheckId.C3: "no horizontal overflow at 390 px",
        CheckId.C4: f"visible link or button named '{config.cta_name}'",
        CheckId.C5: f"{config.cta_destination} answers 2xx",
    }
    return tuple(
        CheckResult(
            check_id=cid,
            status=FIXTURE_A_STATUSES[cid],
            expected=expected[cid],
            observed="as observed by the test runner",
            reason_code=f"{cid.value}_{FIXTURE_A_STATUSES[cid].value}",
            evaluated_at=now,
            evaluator_version=EVALUATOR_VERSION,
            scope_fingerprint=job.scope_fingerprint,
        )
        for cid in ALL_CHECKS
    )


def make_artifacts(job: Job, now: datetime, *, ttl: timedelta = timedelta(days=7)) -> tuple[EvidenceArtifact, ...]:
    return (
        EvidenceArtifact(
            artifact_id=f"art_{job.job_id}_desktop",
            job_id=job.job_id,
            owner_id=job.owner_id,
            kind="screenshot_desktop",
            rel_path=f"{job.job_id}/desktop.png",
            sha256=sha256_hex(f"{job.job_id}-desktop"),
            bytes=2048,
            created_at=now,
            expires_at=now + ttl,
        ),
        EvidenceArtifact(
            artifact_id=f"art_{job.job_id}_mobile",
            job_id=job.job_id,
            owner_id=job.owner_id,
            kind="screenshot_mobile",
            rel_path=f"{job.job_id}/mobile.png",
            sha256=sha256_hex(f"{job.job_id}-mobile"),
            bytes=1024,
            created_at=now,
            expires_at=now + ttl,
        ),
    )


def make_report(
    job: Job,
    config: ScopeConfig,
    checks: Sequence[CheckResult],
    artifacts: Sequence[EvidenceArtifact],
    now: datetime,
    *,
    state: JobState = JobState.SUCCEEDED,
) -> Report:
    return Report(
        report_id=f"rpt_{job.job_id}",
        job_id=job.job_id,
        owner_id=job.owner_id,
        mode=job.mode,
        job_state=state,
        created_at=now,
        target_url=config.target_url,
        scope_fingerprint=job.scope_fingerprint,
        checks=tuple(checks),
        elapsed_ms=2_000,
        app_version=APP_VERSION,
        evaluator_version=EVALUATOR_VERSION,
        runner_version=RUNNER_VERSION,
        report_schema_version=REPORT_SCHEMA_VERSION,
        retest_of_report_id=job.retest_of_report_id,
        artifact_ids=tuple(a.artifact_id for a in artifacts),
    )


def manifest_for(report: Report) -> str:
    return canonical_json(report.model_dump(mode="json"))


def finish(
    store: Store,
    claimed: Job,
    clock: ClockLike,
    *,
    state: JobState = JobState.SUCCEEDED,
    cost: int | None = 1_000,
    with_report: bool = True,
) -> tuple[Report | None, tuple[EvidenceArtifact, ...]]:
    """Complete a claimed job as its current worker would: checks, two screenshots, report, cost."""
    clock.advance(seconds=2)
    scope = store.get_scope(claimed.scope_id)
    assert scope is not None
    checks = make_checks(claimed, scope.config, clock.now)
    artifacts = make_artifacts(claimed, clock.now)
    report = make_report(claimed, scope.config, checks, artifacts, clock.now, state=state) if with_report else None
    assert store.complete_job(
        claimed.job_id,
        claimed.fence,
        state=state,
        now=clock.now,
        checks=checks,
        artifacts=artifacts,
        report=report,
        manifest_json=manifest_for(report) if report is not None else None,
        actual_cost_micro_usd=cost,
        elapsed_ms=2_000,
    )
    return report, artifacts


def run_to_completion(
    store: Store, job: Job, clock: ClockLike, **kw: Any
) -> tuple[Job, Report, tuple[EvidenceArtifact, ...]]:
    """Claim ``job`` (it must be next in line) and complete it with a report."""
    claimed = claim(store, clock)
    assert claimed.job_id == job.job_id
    report, artifacts = finish(store, claimed, clock, **kw)
    assert report is not None
    return claimed, report, artifacts


_UNSET = object()


def race(fn: Callable[[Store], object], stores: Sequence[Store]) -> list[object]:
    """Run ``fn(store)`` for every store at the same instant, one thread per independent connection.

    Returns each racer's result (or its AdmissionRejected). A racer that hangs, dies or hits a raw
    SQLite error fails the test: "database is locked" must never be mistaken for losing the race."""
    barrier = threading.Barrier(len(stores))
    results: list[object] = [_UNSET] * len(stores)

    def run(index: int, racer: Store) -> None:
        barrier.wait(timeout=10)
        try:
            results[index] = fn(racer)
        except (AdmissionRejected, sqlite3.Error) as exc:
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i, s), daemon=True) for i, s in enumerate(stores)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "a racer deadlocked"
    assert all(r is not _UNSET for r in results), "a racer died with an unexpected exception"
    assert not any(isinstance(r, sqlite3.Error) for r in results), results
    return results


# ----------------------------------------------------------------------------------------------
# Idempotency (E): replay returns the original job; conflicting reuse is rejected
# ----------------------------------------------------------------------------------------------


def test_replay_returns_the_original_job_with_created_false(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    req = request_for(owner, scope)
    first = store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)
    clock.advance(seconds=5)
    replay = store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)

    assert first.created is True
    assert replay.created is False
    assert replay.job == first.job

    # A replay answers with the ORIGINAL job in its current state; it never makes a fresh one.
    claimed = claim(store, clock)
    later = store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)
    assert later.created is False
    assert later.job.job_id == first.job.job_id
    assert later.job.state == JobState.RUNNING
    assert later.job.fence == claimed.fence
    assert count_rows(store, "jobs") == 1


@pytest.mark.parametrize("field", ["scope_version", "scope_id", "retest_of_report_id"])
def test_same_key_with_a_different_payload_is_an_idempotency_conflict(
    field: str, store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    req = request_for(owner, scope, key="idem-conflict-0001")
    original = store.admit_job(req, now=clock.now, limits=limits, live_allowed=False).job
    second_scope = store.create_scope(
        owner.owner_id, RunMode.FIXTURE, scope.config, VerificationMethod.FIXTURE_OPERATOR,
        state=ScopeState.ACTIVE, now=clock.now,
    )
    changed = {
        "scope_version": scope.version + 1,
        "scope_id": second_scope.scope_id,
        "retest_of_report_id": "rpt_some_other_report",
    }[field]
    altered = JobRequest(**{**req.model_dump(), field: changed})

    with pytest.raises(IdempotencyConflict) as exc:
        store.admit_job(altered, now=clock.now, limits=limits, live_allowed=False)

    assert exc.value.code == "IDEMPOTENCY_CONFLICT"
    assert count_rows(store, "jobs") == 1
    assert count_rows(store, "budget") == 1
    assert store.get_job(original.job_id) == original


def test_replay_never_creates_a_second_reservation(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    req = request_for(owner, scope)
    job = store.admit_job(req, now=clock.now, limits=limits, live_allowed=False).job
    for _ in range(3):
        assert store.admit_job(req, now=clock.now, limits=limits, live_allowed=False).created is False
    assert count_rows(store, "budget") == 1
    assert store.budget_summary(limits).reserved_micro_usd == limits.job_reservation_micro_usd

    # After the reservation was released, a replay neither re-reserves nor re-queues the job...
    assert store.request_cancel(job.job_id, owner.owner_id, now=clock.now) == JobState.CANCELLED
    replay = store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)
    assert replay.created is False
    assert replay.job.state == JobState.CANCELLED
    assert reservation(store, job.job_id)["state"] == "RELEASED"
    assert store.budget_summary(limits).committed_micro_usd == 0

    # ...and under the kill switch a replay still answers with the original job, admitting nothing.
    store.engage_kill_switch(now=clock.now)
    assert store.admit_job(req, now=clock.now, limits=limits, live_allowed=False).job.job_id == job.job_id
    assert count_rows(store, "jobs") == 1
    assert count_rows(store, "budget") == 1


def test_replay_through_an_independent_connection_returns_the_original_job(
    store: Store, store2: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    req = request_for(owner, scope)
    first = store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)
    replay = store2.admit_job(req, now=clock.now, limits=limits, live_allowed=False)

    assert replay.created is False
    assert replay.job == first.job
    assert count_rows(store, "budget") == 1


def test_idempotency_keys_are_scoped_per_owner(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    mine = store.admit_job(request_for(owner, scope, key="idem-shared-key"), now=clock.now, limits=limits,
                           live_allowed=False)
    theirs = store.admit_job(request_for(other_owner, other_scope, key="idem-shared-key"), now=clock.now,
                             limits=limits, live_allowed=False)

    assert mine.created and theirs.created
    assert theirs.job.job_id != mine.job.job_id
    assert theirs.job.owner_id == other_owner.owner_id
    assert count_rows(store, "budget") == 2


def test_concurrent_duplicate_requests_admit_exactly_one_job(
    store: Store, store2: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    req = request_for(owner, scope)

    results = race(lambda s: s.admit_job(req, now=clock.now, limits=limits, live_allowed=False), [store, store2])

    admissions = [r for r in results if isinstance(r, Admission)]
    assert len(admissions) == 2
    assert sorted(a.created for a in admissions) == [False, True]
    assert len({a.job.job_id for a in admissions}) == 1
    assert count_rows(store, "jobs") == 1
    assert count_rows(store, "budget") == 1


# ----------------------------------------------------------------------------------------------
# Scope gates: version, revocation, expiry, pending proof, re-validation at claim, live gate
# ----------------------------------------------------------------------------------------------


def test_scope_version_mismatch_is_rejected(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    req = request_for(owner, scope, version=scope.version + 1)

    assert rejection(lambda: store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)) == (
        "SCOPE_VERSION_MISMATCH"
    )
    assert count_rows(store, "jobs") == 0
    assert count_rows(store, "budget") == 0


def test_scope_update_bumps_the_version_and_cancels_queued_jobs(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    queued = admit(store, owner, scope, clock, limits)

    updated = store.update_scope_config(
        scope.scope_id, owner.owner_id, with_changes(scope.config, cta_name="Sign up"), now=clock.now
    )

    assert updated.version == scope.version + 1
    cancelled = store.get_job(queued.job_id)
    assert cancelled is not None
    assert cancelled.state == JobState.CANCELLED
    assert cancelled.error_code == "SCOPE_CHANGED"
    assert reservation(store, queued.job_id)["state"] == "RELEASED"
    stale_req = request_for(owner, scope)  # still carries version 1
    assert rejection(lambda: store.admit_job(stale_req, now=clock.now, limits=limits, live_allowed=False)) == (
        "SCOPE_VERSION_MISMATCH"
    )
    assert admit(store, owner, updated, clock, limits).scope_version == updated.version
    # New hosts need a fresh ownership proof: an update cannot smuggle them in.
    moved = with_changes(scope.config, allowed_hosts=("elsewhere.fixture.test",))
    assert rejection(lambda: store.update_scope_config(scope.scope_id, owner.owner_id, moved, now=clock.now)) == (
        "SCOPE_HOSTS_CHANGED"
    )


def test_revoked_scope_rejects_admission_and_cancels_queued_jobs(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    lim = replace(limits, per_owner_active_jobs=2)
    admit(store, owner, scope, clock, lim)
    running = claim(store, clock)
    clock.advance(seconds=1)
    queued = admit(store, owner, scope, clock, lim)
    clock.advance(seconds=1)

    assert store.revoke_scope(scope.scope_id, owner.owner_id, now=clock.now) == 1

    revoked = store.get_scope(scope.scope_id)
    assert revoked is not None
    assert revoked.state == ScopeState.REVOKED
    assert revoked.revoked_at == clock.now
    cancelled = store.get_job(queued.job_id)
    assert cancelled is not None
    assert cancelled.state == JobState.CANCELLED
    assert cancelled.error_code == "SCOPE_REVOKED"
    assert reservation(store, queued.job_id)["state"] == "RELEASED"
    # The running job is asked to stop at its next heartbeat.
    beat = store.heartbeat(running.job_id, running.fence, now=clock.now, lease_s=LEASE_S)
    assert beat == Heartbeat(alive=True, cancel_requested=True)
    new_req = request_for(owner, scope)
    assert rejection(lambda: store.admit_job(new_req, now=clock.now, limits=lim, live_allowed=False)) == (
        "SCOPE_NOT_ACTIVE"
    )
    assert store.revoke_scope(scope.scope_id, owner.owner_id, now=clock.now) == 0


def test_expire_scopes_cancels_queued_jobs_and_blocks_admission(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope, scope_config: ScopeConfig
) -> None:
    short = store.create_scope(
        owner.owner_id, RunMode.FIXTURE, scope_config, VerificationMethod.FIXTURE_OPERATOR,
        state=ScopeState.ACTIVE, now=clock.now, expires_at=clock.now + timedelta(hours=1),
    )
    queued = admit(store, owner, short, clock, limits)
    assert store.expire_scopes(now=clock.now) == 0

    clock.advance(hours=1)  # expires_at <= now: expired at the exact expiry instant
    assert store.expire_scopes(now=clock.now) == 1

    expired = store.get_scope(short.scope_id)
    assert expired is not None
    assert expired.state == ScopeState.EXPIRED
    still_active = store.get_scope(scope.scope_id)
    assert still_active is not None
    assert still_active.state == ScopeState.ACTIVE
    cancelled = store.get_job(queued.job_id)
    assert cancelled is not None
    assert cancelled.state == JobState.CANCELLED
    assert cancelled.error_code == "SCOPE_EXPIRED"
    assert reservation(store, queued.job_id)["state"] == "RELEASED"
    new_req = request_for(owner, short)
    assert rejection(lambda: store.admit_job(new_req, now=clock.now, limits=limits, live_allowed=False)) == (
        "SCOPE_NOT_ACTIVE"
    )
    assert store.expire_scopes(now=clock.now) == 0


def test_pending_scope_is_unusable_until_its_owner_activates_it(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, other_owner: Owner, scope_config: ScopeConfig
) -> None:
    token_hash = sha256_hex("verification-token")
    pending = store.create_scope(
        owner.owner_id, RunMode.FIXTURE, scope_config, VerificationMethod.META_TAG,
        state=ScopeState.PENDING_PROOF, now=clock.now, verification_token_hash=token_hash,
    )
    assert pending.verified_at is None
    req = request_for(owner, pending)
    assert rejection(lambda: store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)) == (
        "SCOPE_NOT_ACTIVE"
    )
    # Another owner can neither read the proof token hash nor activate the scope.
    assert store.scope_token_hash(pending.scope_id, other_owner.owner_id) is None
    assert rejection(
        lambda: store.activate_scope(pending.scope_id, other_owner.owner_id, now=clock.now, expires_at=None)
    ) == "SCOPE_NOT_PENDING"
    assert store.scope_token_hash(pending.scope_id, owner.owner_id) == token_hash

    active = store.activate_scope(
        pending.scope_id, owner.owner_id, now=clock.now, expires_at=clock.now + timedelta(days=1)
    )

    assert active.state == ScopeState.ACTIVE
    assert active.verified_at == clock.now
    assert store.admit_job(req, now=clock.now, limits=limits, live_allowed=False).created
    assert rejection(
        lambda: store.activate_scope(pending.scope_id, owner.owner_id, now=clock.now, expires_at=None)
    ) == "SCOPE_NOT_PENDING"


def test_scope_invalid_at_claim_time_cancels_the_job_and_releases_the_reservation(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope, scope_config: ScopeConfig
) -> None:
    lim = replace(limits, per_owner_active_jobs=5)
    short = store.create_scope(
        owner.owner_id, RunMode.FIXTURE, scope_config, VerificationMethod.FIXTURE_OPERATOR,
        state=ScopeState.ACTIVE, now=clock.now, expires_at=clock.now + timedelta(minutes=10),
    )
    doomed = admit(store, owner, short, clock, lim)
    clock.advance(seconds=1)
    healthy = admit(store, owner, scope, clock, lim)
    clock.advance(minutes=10)  # consent lapsed while queued; expire_scopes has NOT run

    claimed = store.claim_next_job("worker-1", now=clock.now, lease_s=LEASE_S)

    assert claimed is not None
    assert claimed.job_id == healthy.job_id
    cancelled = store.get_job(doomed.job_id)
    assert cancelled is not None
    assert cancelled.state == JobState.CANCELLED
    assert cancelled.error_code == "SCOPE_INVALID_AT_START"
    assert cancelled.attempts == 0
    rsv = reservation(store, doomed.job_id)
    assert (rsv["state"], rsv["actual_micro_usd"], rsv["basis"]) == ("RELEASED", 0, "released_unspent")
    assert store.claim_next_job("worker-2", now=clock.now, lease_s=LEASE_S) is None


def test_live_scope_is_rejected_unless_live_targets_are_allowed(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner
) -> None:
    live_config = ScopeConfig(
        target_url="https://www.owner-site.test/",
        allowed_hosts=("www.owner-site.test",),
        expected_heading="Welcome to Owner Site",
        cta_name="Start trial",
        cta_destination="https://www.owner-site.test/trial",
    )
    live = store.create_scope(
        owner.owner_id, RunMode.LIVE, live_config, VerificationMethod.META_TAG,
        state=ScopeState.ACTIVE, now=clock.now, expires_at=clock.now + timedelta(days=1),
    )
    req = request_for(owner, live)

    assert rejection(lambda: store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)) == (
        "LIVE_TARGETS_DISABLED"
    )
    assert count_rows(store, "jobs") == 0
    assert count_rows(store, "budget") == 0
    admitted = store.admit_job(req, now=clock.now, limits=limits, live_allowed=True)
    assert admitted.created
    assert admitted.job.mode == RunMode.LIVE


# ----------------------------------------------------------------------------------------------
# Cross-owner isolation: a report id or job id alone never grants access
# ----------------------------------------------------------------------------------------------


def test_other_owner_cannot_use_the_scope(
    store: Store, clock: ClockLike, limits: Limits, scope: VerifiedScope, other_owner: Owner
) -> None:
    stolen = JobRequest(owner_id=other_owner.owner_id, scope_id=scope.scope_id, scope_version=scope.version,
                        idempotency_key="idem-stolen-0001")
    missing = JobRequest(owner_id=other_owner.owner_id, scope_id="scp_does_not_exist", scope_version=1,
                         idempotency_key="idem-missing-001")

    assert rejection(lambda: store.admit_job(stolen, now=clock.now, limits=limits, live_allowed=False)) == (
        "SCOPE_NOT_FOUND"
    )
    # A foreign scope and a missing scope get the same answer: no existence oracle.
    assert rejection(lambda: store.admit_job(missing, now=clock.now, limits=limits, live_allowed=False)) == (
        "SCOPE_NOT_FOUND"
    )
    assert store.get_scope_for_owner(scope.scope_id, other_owner.owner_id) is None
    assert store.list_scopes(other_owner.owner_id) == []
    assert count_rows(store, "jobs") == 0
    assert count_rows(store, "budget") == 0


def test_other_owner_cannot_read_job_report_or_evidence(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope, other_owner: Owner
) -> None:
    job = admit(store, owner, scope, clock, limits)
    _, report, artifacts = run_to_completion(store, job, clock)
    now = clock.now

    assert store.get_job_for_owner(job.job_id, owner.owner_id) is not None
    assert store.get_job_for_owner(job.job_id, other_owner.owner_id) is None
    assert store.latest_job_for_owner(other_owner.owner_id) is None
    assert store.get_report(report.report_id, owner.owner_id, now=now) == report
    assert store.get_report(report.report_id, other_owner.owner_id, now=now) is None
    assert store.get_report_by_job(job.job_id, other_owner.owner_id, now=now) is None
    assert store.latest_report(other_owner.owner_id, now=now) is None
    for artifact in artifacts:
        assert store.get_evidence(artifact.artifact_id, owner.owner_id, now=now) == artifact
        assert store.get_evidence(artifact.artifact_id, other_owner.owner_id, now=now) is None
    # The link-validation record carries the owner binding the caller must check.
    access = store.report_access_record(report.report_id)
    assert access is not None
    assert access["owner_id"] == owner.owner_id


def test_other_owner_cannot_cancel_delete_or_change_anything(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    scope_config: ScopeConfig,
) -> None:
    lim = replace(limits, per_owner_active_jobs=2)
    done = admit(store, owner, scope, clock, lim)
    _, report, _ = run_to_completion(store, done, clock)
    queued = admit(store, owner, scope, clock, lim)
    before = snapshot(store, include_audit=True)

    assert store.request_cancel(queued.job_id, other_owner.owner_id, now=clock.now) is None
    assert store.delete_report(report.report_id, other_owner.owner_id, now=clock.now) is None
    assert store.revoke_scope(scope.scope_id, other_owner.owner_id, now=clock.now) == 0
    assert rejection(
        lambda: store.update_scope_config(scope.scope_id, other_owner.owner_id, scope_config, now=clock.now)
    ) == "SCOPE_NOT_FOUND"

    assert snapshot(store, include_audit=True) == before


# ----------------------------------------------------------------------------------------------
# Quotas and budget (AB): per-owner concurrency, queue depth, reservations and reconciliation
# ----------------------------------------------------------------------------------------------


def test_owner_busy_while_a_job_is_queued_or_running(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    admit(store, owner, scope, clock, limits)

    def second() -> object:
        return store.admit_job(request_for(owner, scope), now=clock.now, limits=limits, live_allowed=False)

    assert rejection(second) == "OWNER_BUSY"
    claimed = claim(store, clock)
    assert rejection(second) == "OWNER_BUSY"
    finish(store, claimed, clock)
    assert store.admit_job(request_for(owner, scope), now=clock.now, limits=limits, live_allowed=False).created
    assert count_rows(store, "budget") == 2


def test_queue_full_is_a_global_depth_limit(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    lim = replace(limits, max_queue_depth=2, per_owner_active_jobs=10)
    admit(store, owner, scope, clock, lim)
    admit(store, owner, scope, clock, lim)

    def theirs() -> object:
        return store.admit_job(request_for(other_owner, other_scope), now=clock.now, limits=lim, live_allowed=False)

    assert rejection(theirs) == "QUEUE_FULL"
    claim(store, clock)  # one job leaves the queue
    assert isinstance(theirs(), Admission)
    assert rejection(theirs) == "QUEUE_FULL"


def test_budget_stops_admissions_exactly_at_the_limit_and_resumes_after_settlement(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    lim = replace(limits, per_owner_active_jobs=50, global_budget_micro_usd=100, job_reservation_micro_usd=25)

    def one_more() -> object:
        return store.admit_job(request_for(owner, scope), now=clock.now, limits=lim, live_allowed=False)

    jobs = []
    for _ in range(4):  # 4 x 25 == 100: the fourth admission lands exactly on the limit
        jobs.append(admit(store, owner, scope, clock, lim))
        clock.advance(seconds=1)
    assert store.budget_summary(lim).committed_micro_usd == 100
    assert rejection(one_more) == "BUDGET_EXHAUSTED"
    assert count_rows(store, "jobs") == 4
    assert count_rows(store, "budget") == 4

    # Measured cost 1: committed 75 + 1 = 76, and 76 + 25 = 101 still exceeds the limit.
    finish(store, claim(store, clock), clock, cost=1)
    assert store.budget_summary(lim).committed_micro_usd == 76
    assert rejection(one_more) == "BUDGET_EXHAUSTED"

    # Measured cost 0: committed 51, and 51 + 25 = 76 fits again.
    finish(store, claim(store, clock), clock, cost=0)
    assert isinstance(one_more(), Admission)
    assert store.budget_summary(lim).committed_micro_usd == 76
    assert rejection(one_more) == "BUDGET_EXHAUSTED"

    # Releasing an unspent reservation (cancel before it ran) frees headroom too.
    assert store.request_cancel(jobs[2].job_id, owner.owner_id, now=clock.now) == JobState.CANCELLED
    assert isinstance(one_more(), Admission)
    summary = store.budget_summary(lim)
    assert (summary.reserved_micro_usd, summary.spent_micro_usd, summary.limit_micro_usd) == (75, 1, 100)


@pytest.mark.parametrize("cost", [0, 1_234, 20_000, 50_000])
def test_measured_reconciliation_records_the_actual_cost(
    cost: int, store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)
    clock.advance(seconds=4)

    assert store.complete_job(job.job_id, claimed.fence, state=JobState.SUCCEEDED, now=clock.now,
                              actual_cost_micro_usd=cost, elapsed_ms=900)

    rsv = reservation(store, job.job_id)
    assert rsv["state"] == "RECONCILED"
    assert rsv["actual_micro_usd"] == cost  # recorded as measured, even above the reservation
    assert rsv["basis"] == "measured"
    assert rsv["amount_micro_usd"] == limits.job_reservation_micro_usd
    assert rsv["settled_at"] == iso(clock.now)
    summary = store.budget_summary(limits)
    assert (summary.reserved_micro_usd, summary.spent_micro_usd) == (0, cost)
    assert store.job_elapsed_ms(job.job_id) == 900


def test_unknown_cost_is_settled_at_the_full_reservation(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)

    assert store.complete_job(job.job_id, claimed.fence, state=JobState.PARTIAL, now=clock.now,
                              actual_cost_micro_usd=None)

    rsv = reservation(store, job.job_id)
    assert (rsv["state"], rsv["basis"]) == ("RECONCILED", "conservative_full")
    assert rsv["actual_micro_usd"] == limits.job_reservation_micro_usd  # never assumed zero
    assert store.budget_summary(limits).spent_micro_usd == limits.job_reservation_micro_usd


def test_concurrent_admissions_cannot_overcommit_the_budget(
    store: Store,
    store2: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    lim = replace(limits, global_budget_micro_usd=30_000, job_reservation_micro_usd=20_000)
    requests = {id(store): request_for(owner, scope), id(store2): request_for(other_owner, other_scope)}

    results = race(lambda s: s.admit_job(requests[id(s)], now=clock.now, limits=lim, live_allowed=False),
                   [store, store2])

    admitted = [r for r in results if isinstance(r, Admission)]
    rejected = [r for r in results if isinstance(r, AdmissionRejected)]
    assert len(admitted) == 1
    assert len(rejected) == 1
    assert rejected[0].code == "BUDGET_EXHAUSTED"
    assert store.budget_summary(lim).reserved_micro_usd == 20_000
    assert count_rows(store, "jobs") == 1


def test_kill_switch_setting_blocks_admission(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    stopped = replace(limits, kill_switch=True)
    req = request_for(owner, scope)

    assert rejection(lambda: store.admit_job(req, now=clock.now, limits=stopped, live_allowed=False)) == "KILL_SWITCH"
    assert count_rows(store, "jobs") == 0
    assert count_rows(store, "budget") == 0


# ----------------------------------------------------------------------------------------------
# Claims, fencing and heartbeats (AC)
# ----------------------------------------------------------------------------------------------


def test_claim_sets_running_and_increments_attempts_and_fence(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    assert (job.state, job.attempts, job.fence, job.started_at) == (JobState.QUEUED, 0, 0, None)
    clock.advance(seconds=3)

    claimed = store.claim_next_job("worker-7", now=clock.now, lease_s=LEASE_S)

    assert claimed is not None
    assert claimed.job_id == job.job_id
    assert claimed.state == JobState.RUNNING
    assert claimed.attempts == 1
    assert claimed.fence == 1
    assert claimed.started_at == clock.now
    raw = job_row(store, job.job_id)
    assert raw["lease_owner"] == "worker-7"
    assert raw["lease_expires_at"] == iso(clock.now + timedelta(seconds=LEASE_S))
    assert store.get_job(job.job_id) == claimed
    assert store.claim_next_job("worker-8", now=clock.now, lease_s=LEASE_S) is None


def test_two_connections_racing_for_one_queued_job_exactly_one_wins(
    store: Store, store2: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    lim = replace(limits, per_owner_active_jobs=10)
    racers = [store, store2]
    workers = ["worker-A", "worker-B"]
    for _ in range(5):
        job = admit(store, owner, scope, clock, lim)

        results = race(lambda s: s.claim_next_job(workers[racers.index(s)], now=clock.now, lease_s=LEASE_S),
                       racers)

        winners = [i for i, r in enumerate(results) if isinstance(r, Job)]
        assert len(winners) == 1
        assert results[1 - winners[0]] is None
        won = results[winners[0]]
        assert isinstance(won, Job)
        assert (won.job_id, won.attempts, won.fence) == (job.job_id, 1, 1)
        assert job_row(store, job.job_id)["lease_owner"] == workers[winners[0]]
        clock.advance(seconds=1)


def test_two_connections_draining_the_queue_never_claim_a_job_twice(
    store: Store, store2: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    lim = replace(limits, per_owner_active_jobs=50, max_queue_depth=50)
    queued = {admit(store, owner, scope, clock, lim).job_id for _ in range(20)}

    def drain(racer: Store) -> list[str]:
        got: list[str] = []
        while (job := racer.claim_next_job("worker", now=clock.now, lease_s=LEASE_S)) is not None:
            got.append(job.job_id)
        return got

    results = race(drain, [store, store2])

    claimed = [job_id for result in results if isinstance(result, list) for job_id in result]
    assert sorted(claimed) == sorted(queued)  # every job exactly once
    assert all(job_row(store, job_id)["attempts"] == 1 for job_id in queued)


def test_claim_returns_the_fence_written_by_its_own_transaction(
    store: Store,
    store2: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claimer that stalls between COMMIT and reading its result must still get ITS own fence.

    The stall is simulated right after the claim commits: another process sees the lease expire,
    recovers the job and re-claims it. A claimer that re-read the row after COMMIT would adopt the
    second claim's fence, and two workers would then hold the same fencing token."""
    job = admit(store, owner, scope, clock, limits)
    later = clock.now + timedelta(seconds=LEASE_S + 1)
    real_tx = repo_module.tx
    second_claim: list[Job | None] = []

    @contextmanager
    def tx_then_stall(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        with real_tx(conn):
            yield conn
        if conn is store.conn and not second_claim:
            store2.recover_stale(now=later)
            second_claim.append(store2.claim_next_job("worker-B", now=later, lease_s=LEASE_S))

    monkeypatch.setattr(repo_module, "tx", tx_then_stall)
    mine = store.claim_next_job("worker-A", now=clock.now, lease_s=LEASE_S)
    monkeypatch.undo()

    theirs = second_claim[0]
    assert mine is not None
    assert theirs is not None
    assert mine.job_id == theirs.job_id == job.job_id
    assert (mine.attempts, mine.fence) == (1, 1)
    assert (theirs.attempts, theirs.fence) == (2, 3)
    assert not store.heartbeat(job.job_id, mine.fence, now=later, lease_s=LEASE_S).alive
    assert store.heartbeat(job.job_id, theirs.fence, now=later, lease_s=LEASE_S).alive


def test_heartbeat_with_a_stale_fence_is_not_alive_and_extends_nothing(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)
    lease_before = job_row(store, claimed.job_id)["lease_expires_at"]
    clock.advance(seconds=10)

    for stale in (claimed.fence - 1, claimed.fence + 1):
        beat = store.heartbeat(claimed.job_id, stale, now=clock.now, lease_s=LEASE_S)
        assert beat == Heartbeat(alive=False, cancel_requested=False)
    assert job_row(store, claimed.job_id)["lease_expires_at"] == lease_before
    assert not store.heartbeat("job_does_not_exist", 1, now=clock.now, lease_s=LEASE_S).alive

    beat = store.heartbeat(claimed.job_id, claimed.fence, now=clock.now, lease_s=LEASE_S)
    assert beat == Heartbeat(alive=True, cancel_requested=False)
    assert job_row(store, claimed.job_id)["lease_expires_at"] == iso(clock.now + timedelta(seconds=LEASE_S))

    finish(store, claimed, clock)
    assert not store.heartbeat(claimed.job_id, claimed.fence, now=clock.now, lease_s=LEASE_S).alive


def test_complete_with_a_stale_fence_returns_false_and_changes_nothing(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    old = claim(store, clock, "worker-old")
    clock.advance(seconds=LEASE_S + 1)
    assert store.recover_stale(now=clock.now) == [(job.job_id, "REQUEUED")]
    new = claim(store, clock, "worker-new")
    checks = make_checks(old, scope.config, clock.now)
    artifacts = make_artifacts(old, clock.now)
    report = make_report(old, scope.config, checks, artifacts, clock.now)
    before = snapshot(store)
    audit_before = len(store.audit_events(job.job_id))

    accepted = store.complete_job(
        job.job_id, old.fence, state=JobState.SUCCEEDED, now=clock.now, checks=checks, artifacts=artifacts,
        report=report, manifest_json=manifest_for(report), actual_cost_micro_usd=5,
    )

    assert accepted is False
    assert snapshot(store) == before
    events = store.audit_events(job.job_id)
    assert len(events) == audit_before + 1
    assert events[-1]["kind"] == "late_result_discarded"
    assert store.check_results(job.job_id) == []
    current = store.get_job(job.job_id)
    assert current is not None
    assert (current.state, current.fence) == (JobState.RUNNING, new.fence)
    # The current lease holder still completes normally.
    assert store.complete_job(job.job_id, new.fence, state=JobState.SUCCEEDED, now=clock.now,
                              actual_cost_micro_usd=7)


def test_late_worker_cannot_overwrite_a_terminal_job(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claimed, _, _ = run_to_completion(store, job, clock, cost=1_000)
    before = snapshot(store)

    for state in (JobState.FAILED, JobState.SUCCEEDED, JobState.CANCELLED):
        assert store.complete_job(
            job.job_id, claimed.fence, state=state, now=clock.now, checks=make_checks(claimed, scope.config, clock.now),
            error_code="LATE_WRITE", actual_cost_micro_usd=99_999,
        ) is False

    assert snapshot(store) == before
    final = store.get_job(job.job_id)
    assert final is not None
    assert (final.state, final.error_code) == (JobState.SUCCEEDED, None)
    assert reservation(store, job.job_id)["actual_micro_usd"] == 1_000


@pytest.mark.parametrize("state", [JobState.QUEUED, JobState.RUNNING])
def test_complete_job_rejects_non_terminal_states(
    state: JobState, store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)
    before = snapshot(store, include_audit=True)

    with pytest.raises(ValueError, match="not a terminal state"):
        store.complete_job(claimed.job_id, claimed.fence, state=state, now=clock.now)

    assert snapshot(store, include_audit=True) == before


@pytest.mark.parametrize("tamper", ["report_owner", "report_job", "artifact_owner", "artifact_job"])
def test_complete_job_binds_results_to_the_jobs_own_owner(
    tamper: str,
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)
    checks = make_checks(claimed, scope.config, clock.now)
    artifacts = make_artifacts(claimed, clock.now)
    report = make_report(claimed, scope.config, checks, artifacts, clock.now)
    bad_report, bad_artifacts = report, artifacts
    if tamper == "report_owner":
        bad_report = report.model_copy(update={"owner_id": other_owner.owner_id})
    elif tamper == "report_job":
        bad_report = report.model_copy(update={"job_id": "job_someone_else"})
    elif tamper == "artifact_owner":
        bad_artifacts = (artifacts[0].model_copy(update={"owner_id": other_owner.owner_id}), artifacts[1])
    else:
        bad_artifacts = (artifacts[0], artifacts[1].model_copy(update={"job_id": "job_someone_else"}))
    before = snapshot(store, include_audit=True)

    with pytest.raises(ValueError, match="not bound to this job"):
        store.complete_job(job.job_id, claimed.fence, state=JobState.SUCCEEDED, now=clock.now, checks=checks,
                           artifacts=bad_artifacts, report=bad_report, manifest_json=manifest_for(bad_report),
                           actual_cost_micro_usd=10)

    assert snapshot(store, include_audit=True) == before
    assert store.get_report(report.report_id, other_owner.owner_id, now=clock.now) is None
    # The honest payload is still accepted afterwards.
    assert store.complete_job(job.job_id, claimed.fence, state=JobState.SUCCEEDED, now=clock.now, checks=checks,
                              artifacts=artifacts, report=report, manifest_json=manifest_for(report),
                              actual_cost_micro_usd=10)
    assert store.get_report(report.report_id, owner.owner_id, now=clock.now) == report


def test_complete_job_rejects_a_negative_measured_cost(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)
    before = snapshot(store, include_audit=True)

    # A negative "measured" cost would silently hand budget headroom back.
    with pytest.raises(ValueError, match="negative"):
        store.complete_job(claimed.job_id, claimed.fence, state=JobState.SUCCEEDED, now=clock.now,
                           actual_cost_micro_usd=-limits.job_reservation_micro_usd)

    assert snapshot(store, include_audit=True) == before


@pytest.mark.parametrize("target", list(JobState))
@pytest.mark.parametrize("terminal", sorted(TERMINAL_JOB_STATES))
def test_terminal_states_cannot_transition(terminal: JobState, target: JobState) -> None:
    assert can_transition(terminal, target) is False


def test_transition_table_allows_only_the_documented_lifecycle() -> None:
    assert can_transition(JobState.QUEUED, JobState.RUNNING)
    assert can_transition(JobState.QUEUED, JobState.CANCELLED)
    assert can_transition(JobState.RUNNING, JobState.QUEUED)  # stale-lease recovery only
    for terminal in TERMINAL_JOB_STATES:
        assert can_transition(JobState.RUNNING, terminal)
    # A job cannot finish with results it never ran to produce.
    assert not can_transition(JobState.QUEUED, JobState.SUCCEEDED)
    assert not can_transition(JobState.QUEUED, JobState.PARTIAL)
    assert not can_transition(JobState.QUEUED, JobState.QUEUED)
    assert not can_transition(JobState.RUNNING, JobState.RUNNING)


def test_store_transitions_follow_the_transition_table(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, replace(limits, max_attempts=3))
    seen = [job.state]

    def observe() -> None:
        current = store.get_job(job.job_id)
        assert current is not None
        seen.append(current.state)

    claim(store, clock)
    observe()
    clock.advance(seconds=LEASE_S + 1)
    store.recover_stale(now=clock.now)
    observe()
    retry = claim(store, clock)
    observe()
    finish(store, retry, clock, state=JobState.PARTIAL)
    observe()

    assert seen == [JobState.QUEUED, JobState.RUNNING, JobState.QUEUED, JobState.RUNNING, JobState.PARTIAL]
    assert all(can_transition(a, b) for a, b in itertools.pairwise(seen))


# ----------------------------------------------------------------------------------------------
# Cancellation
# ----------------------------------------------------------------------------------------------


def test_cancel_of_a_queued_job_is_immediate_and_releases_the_reservation(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    clock.advance(seconds=2)

    assert store.request_cancel(job.job_id, owner.owner_id, now=clock.now) == JobState.CANCELLED

    cancelled = store.get_job(job.job_id)
    assert cancelled is not None
    assert cancelled.state == JobState.CANCELLED
    assert cancelled.error_code == "CANCELLED_BY_OWNER"
    assert cancelled.finished_at == clock.now
    rsv = reservation(store, job.job_id)
    assert (rsv["state"], rsv["actual_micro_usd"], rsv["basis"]) == ("RELEASED", 0, "released_unspent")
    assert store.claim_next_job("worker-1", now=clock.now, lease_s=LEASE_S) is None
    assert store.budget_summary(limits).committed_micro_usd == 0


def test_cancel_of_a_running_job_is_visible_in_the_heartbeat(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)

    assert store.request_cancel(job.job_id, owner.owner_id, now=clock.now) == JobState.RUNNING

    beat = store.heartbeat(job.job_id, claimed.fence, now=clock.now, lease_s=LEASE_S)
    assert beat == Heartbeat(alive=True, cancel_requested=True)
    running = store.get_job(job.job_id)
    assert running is not None
    assert (running.state, running.cancel_requested) == (JobState.RUNNING, True)
    assert reservation(store, job.job_id)["state"] == "RESERVED"  # the worker may still be spending
    # The worker stops and reports what it actually spent.
    assert store.complete_job(job.job_id, claimed.fence, state=JobState.CANCELLED, now=clock.now,
                              error_code="CANCELLED_BY_OWNER", actual_cost_micro_usd=300)
    rsv = reservation(store, job.job_id)
    assert (rsv["state"], rsv["actual_micro_usd"], rsv["basis"]) == ("RECONCILED", 300, "measured")


def test_cancel_of_a_finished_job_changes_nothing(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    run_to_completion(store, job, clock)
    before = snapshot(store, include_audit=True)

    assert store.request_cancel(job.job_id, owner.owner_id, now=clock.now) == JobState.SUCCEEDED
    assert store.request_cancel("job_does_not_exist", owner.owner_id, now=clock.now) is None

    assert snapshot(store, include_audit=True) == before


# ----------------------------------------------------------------------------------------------
# Stale-lease recovery (AC)
# ----------------------------------------------------------------------------------------------


def test_recover_stale_requeues_with_attempts_left_and_fences_out_the_old_worker(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    old = claim(store, clock, "worker-old")
    clock.advance(seconds=LEASE_S)
    assert store.recover_stale(now=clock.now) == []  # a lease ending exactly now is not stale yet
    clock.advance(seconds=1)

    assert store.recover_stale(now=clock.now) == [(job.job_id, "REQUEUED")]

    requeued = store.get_job(job.job_id)
    assert requeued is not None
    assert (requeued.state, requeued.attempts, requeued.fence) == (JobState.QUEUED, 1, old.fence + 1)
    raw = job_row(store, job.job_id)
    assert (raw["lease_owner"], raw["lease_expires_at"]) == (None, None)
    assert reservation(store, job.job_id)["state"] == "RESERVED"  # the old worker may still spend
    assert not store.heartbeat(job.job_id, old.fence, now=clock.now, lease_s=LEASE_S).alive
    assert store.complete_job(job.job_id, old.fence, state=JobState.SUCCEEDED, now=clock.now,
                              actual_cost_micro_usd=1) is False
    retry = claim(store, clock, "worker-new")
    assert (retry.attempts, retry.fence) == (2, old.fence + 2)
    assert retry.started_at == old.started_at  # the first start time is kept


def test_recover_stale_fails_when_retries_are_exhausted_and_settles_conservatively(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)  # max_attempts == 2
    claim(store, clock, "worker-1")
    clock.advance(seconds=LEASE_S + 1)
    assert store.recover_stale(now=clock.now) == [(job.job_id, "REQUEUED")]
    second = claim(store, clock, "worker-2")
    resource = store.register_resource(job.job_id, "runner_process", "pid:4242", now=clock.now)
    clock.advance(seconds=LEASE_S + 1)

    assert store.recover_stale(now=clock.now) == [(job.job_id, "FAILED")]

    failed = store.get_job(job.job_id)
    assert failed is not None
    assert failed.state == JobState.FAILED
    assert failed.error_code == "LEASE_EXPIRED_RETRIES_EXHAUSTED"
    assert (failed.fence, failed.finished_at) == (second.fence + 1, clock.now)
    rsv = reservation(store, job.job_id)
    # Both attempts were lost: each is charged the full reservation (unknown spend is never assumed zero).
    assert (rsv["state"], rsv["basis"]) == ("RECONCILED", "conservative_full+lost_attempts_conservative:1")
    assert rsv["actual_micro_usd"] == 2 * limits.job_reservation_micro_usd
    assert [r["resource_id"] for r in store.orphaned_resources()] == [resource]
    # The lost worker resurfaces claiming a tiny measured cost: rejected, the conservative charge stands.
    assert store.complete_job(job.job_id, second.fence, state=JobState.SUCCEEDED, now=clock.now,
                              actual_cost_micro_usd=1) is False
    assert reservation(store, job.job_id) == rsv
    assert store.recover_stale(now=clock.now) == []


def test_retry_that_completes_also_pays_for_the_lost_first_attempt(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claim(store, clock, "worker-1")
    clock.advance(seconds=LEASE_S + 1)
    assert store.recover_stale(now=clock.now) == [(job.job_id, "REQUEUED")]
    retry = claim(store, clock, "worker-2")
    assert store.complete_job(job.job_id, retry.fence, state=JobState.SUCCEEDED, now=clock.now,
                              actual_cost_micro_usd=5) is True
    rsv = reservation(store, job.job_id)
    assert (rsv["state"], rsv["basis"]) == ("RECONCILED", "measured+lost_attempts_conservative:1")
    assert rsv["actual_micro_usd"] == 5 + limits.job_reservation_micro_usd


def test_environment_kill_switch_blocks_claims_of_already_queued_jobs(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    assert store.claim_next_job("worker-1", now=clock.now, lease_s=LEASE_S, kill_switch=True) is None
    queued = store.get_job(job.job_id)
    assert queued is not None and queued.state == JobState.QUEUED
    assert store.claim_next_job("worker-1", now=clock.now, lease_s=LEASE_S) is not None


def test_recover_stale_cancels_a_job_whose_cancel_was_requested(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claim(store, clock)
    assert store.request_cancel(job.job_id, owner.owner_id, now=clock.now) == JobState.RUNNING
    clock.advance(seconds=LEASE_S + 1)

    assert store.recover_stale(now=clock.now) == [(job.job_id, "CANCELLED")]

    cancelled = store.get_job(job.job_id)
    assert cancelled is not None
    assert (cancelled.state, cancelled.error_code) == (JobState.CANCELLED, "CANCELLED_DURING_RECOVERY")
    rsv = reservation(store, job.job_id)
    assert (rsv["state"], rsv["basis"], rsv["actual_micro_usd"]) == (
        "RECONCILED", "conservative_full", limits.job_reservation_micro_usd,
    )


def test_recover_stale_leaves_heartbeating_workers_alone(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)

    for _ in range(4):  # well past the first lease in total, but renewed every 25 s
        clock.advance(seconds=LEASE_S - 5)
        assert store.heartbeat(claimed.job_id, claimed.fence, now=clock.now, lease_s=LEASE_S).alive
        assert store.recover_stale(now=clock.now) == []

    current = store.get_job(claimed.job_id)
    assert current is not None
    assert (current.state, current.fence) == (JobState.RUNNING, claimed.fence)


def test_recovery_marks_open_resources_orphaned(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claim(store, clock, "worker-1")
    open_rid = store.register_resource(job.job_id, "runner_process", "pid:4101", now=clock.now)
    released_rid = store.register_resource(job.job_id, "tmpdir", "tmp/shipcheck-4101", now=clock.now)
    store.release_resource(released_rid, now=clock.now)
    clock.advance(seconds=20)
    live_job = admit(store, other_owner, other_scope, clock, limits)
    claim(store, clock, "worker-2")
    live_rid = store.register_resource(live_job.job_id, "runner_process", "pid:4102", now=clock.now)
    clock.advance(seconds=11)  # only the first lease (claimed 31 s ago) has expired

    assert store.recover_stale(now=clock.now) == [(job.job_id, "REQUEUED")]

    assert [r["resource_id"] for r in store.orphaned_resources()] == [open_rid]
    assert [r["resource_id"] for r in store.open_resources()] == [live_rid]
    states = {r["resource_id"]: r["state"] for r in rows(store, "SELECT resource_id, state FROM resources")}
    assert states == {open_rid: "ORPHANED", released_rid: "RELEASED", live_rid: "OPEN"}


def _cancel_by_owner(store: Store, clock: ClockLike, owner: Owner, scope: VerifiedScope, job: Job) -> None:
    assert store.request_cancel(job.job_id, owner.owner_id, now=clock.now) == JobState.CANCELLED


def _revoke_scope(store: Store, clock: ClockLike, owner: Owner, scope: VerifiedScope, job: Job) -> None:
    assert store.revoke_scope(scope.scope_id, owner.owner_id, now=clock.now) == 1


def _kill_switch(store: Store, clock: ClockLike, owner: Owner, scope: VerifiedScope, job: Job) -> None:
    assert store.engage_kill_switch(now=clock.now) == 1


def _expire_scope(store: Store, clock: ClockLike, owner: Owner, scope: VerifiedScope, job: Job) -> None:
    clock.advance(hours=1)
    assert store.expire_scopes(now=clock.now) == 1


def _invalid_at_claim(store: Store, clock: ClockLike, owner: Owner, scope: VerifiedScope, job: Job) -> None:
    clock.advance(hours=1)
    assert store.claim_next_job("worker-new", now=clock.now, lease_s=LEASE_S) is None


def _forget_owner(store: Store, clock: ClockLike, owner: Owner, scope: VerifiedScope, job: Job) -> None:
    store.forget_owner(owner.owner_id, now=clock.now)


REQUEUED_TERMINATORS: dict[str, Callable[[Store, ClockLike, Owner, VerifiedScope, Job], None]] = {
    "owner_cancel": _cancel_by_owner,
    "scope_revoked": _revoke_scope,
    "kill_switch": _kill_switch,
    "scope_expired": _expire_scope,
    "scope_invalid_at_claim": _invalid_at_claim,
    "owner_forgotten": _forget_owner,
}


@pytest.mark.parametrize("terminate", list(REQUEUED_TERMINATORS.values()), ids=list(REQUEUED_TERMINATORS))
def test_requeued_job_ended_before_its_retry_is_settled_conservatively(
    terminate: Callable[[Store, ClockLike, Owner, VerifiedScope, Job], None],
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope_config: ScopeConfig,
) -> None:
    """A requeued job already ran once and its lost worker may still be spending: ending it while
    QUEUED must not hand the reservation back as unspent (Directive 02 section 08)."""
    short = store.create_scope(
        owner.owner_id, RunMode.FIXTURE, scope_config, VerificationMethod.FIXTURE_OPERATOR,
        state=ScopeState.ACTIVE, now=clock.now, expires_at=clock.now + timedelta(minutes=30),
    )
    job = admit(store, owner, short, clock, limits)
    lost = claim(store, clock, "worker-lost")
    clock.advance(seconds=LEASE_S + 1)
    assert store.recover_stale(now=clock.now) == [(job.job_id, "REQUEUED")]

    terminate(store, clock, owner, short, job)

    final = store.get_job(job.job_id)
    assert final is not None
    assert final.state == JobState.CANCELLED
    rsv = reservation(store, job.job_id)
    assert (rsv["state"], rsv["basis"]) == ("RECONCILED", "conservative_full")
    assert rsv["actual_micro_usd"] == limits.job_reservation_micro_usd
    assert store.budget_summary(limits).spent_micro_usd == limits.job_reservation_micro_usd
    assert not store.heartbeat(job.job_id, lost.fence, now=clock.now, lease_s=LEASE_S).alive


# ----------------------------------------------------------------------------------------------
# Kill switch
# ----------------------------------------------------------------------------------------------


def test_kill_switch_blocks_admissions_and_cancels_queued_jobs(
    store: Store,
    store2: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    lim = replace(limits, per_owner_active_jobs=5)
    admit(store, owner, scope, clock, lim)
    running = claim(store, clock)
    clock.advance(seconds=1)
    queued = admit(store, owner, scope, clock, lim)

    assert store.engage_kill_switch(now=clock.now) == 1

    assert store2.flag("kill_switch") is True  # visible to every process
    cancelled = store.get_job(queued.job_id)
    assert cancelled is not None
    assert (cancelled.state, cancelled.error_code) == (JobState.CANCELLED, "KILL_SWITCH")
    assert reservation(store, queued.job_id)["state"] == "RELEASED"
    beat = store.heartbeat(running.job_id, running.fence, now=clock.now, lease_s=LEASE_S)
    assert beat == Heartbeat(alive=True, cancel_requested=True)
    req = request_for(other_owner, other_scope)
    assert rejection(lambda: store2.admit_job(req, now=clock.now, limits=lim, live_allowed=False)) == "KILL_SWITCH"
    assert store2.claim_next_job("worker-2", now=clock.now, lease_s=LEASE_S) is None
    # A worker that dies during the stop is not retried.
    clock.advance(seconds=LEASE_S + 1)
    assert store.recover_stale(now=clock.now) == [(running.job_id, "CANCELLED")]


def test_kill_switch_flag_blocks_claims_until_cleared(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    queued = admit(store, owner, scope, clock, limits)

    store.set_flag("kill_switch", True, now=clock.now)
    assert store.claim_next_job("worker-1", now=clock.now, lease_s=LEASE_S) is None
    still = store.get_job(queued.job_id)
    assert still is not None
    assert still.state == JobState.QUEUED

    store.set_flag("kill_switch", False, now=clock.now)
    assert claim(store, clock).job_id == queued.job_id


# ----------------------------------------------------------------------------------------------
# Reports, retention and deletion
# ----------------------------------------------------------------------------------------------


def test_delete_report_removes_content_rotates_the_link_nonce_and_returns_evidence_paths(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    _, report, artifacts = run_to_completion(store, job, clock)
    old_access = store.report_access_record(report.report_id)
    assert old_access is not None
    assert old_access["manifest_sha256"] == sha256_hex(manifest_for(report))
    assert len(store.check_results(job.job_id)) == len(ALL_CHECKS)

    paths = store.delete_report(report.report_id, owner.owner_id, now=clock.now)

    assert paths is not None
    assert sorted(paths) == sorted(a.rel_path for a in artifacts)
    assert store.check_results(job.job_id) == []
    assert store.get_report(report.report_id, owner.owner_id, now=clock.now) is None
    assert store.get_report_by_job(job.job_id, owner.owner_id, now=clock.now) is None
    assert store.latest_report(owner.owner_id, now=clock.now) is None
    for artifact in artifacts:
        assert store.get_evidence(artifact.artifact_id, owner.owner_id, now=clock.now) is None
    access = store.report_access_record(report.report_id)
    assert access is not None
    assert access["deleted"] is True
    assert access["link_nonce"] != old_access["link_nonce"]  # old signed links stop working
    assert access["manifest_json"] is None
    raw = rows(store, "SELECT report_json, agg_counts_json FROM reports WHERE report_id=?", (report.report_id,))[0]
    assert raw["report_json"] is None
    assert json.loads(raw["agg_counts_json"]) == report.counts()  # anonymous aggregate only
    assert store.delete_report(report.report_id, owner.owner_id, now=clock.now) is None


def test_expire_retention_deletes_only_expired_reports(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    old_job = admit(store, owner, scope, clock, limits)
    _, old_report, old_artifacts = run_to_completion(store, old_job, clock)
    clock.advance(days=3)
    new_job = admit(store, other_owner, other_scope, clock, limits)
    _, new_report, _ = run_to_completion(store, new_job, clock)
    clock.advance(days=4)  # the old report (7-day retention) is now past its expiry

    paths = store.expire_retention(now=clock.now)

    assert sorted(paths) == sorted(a.rel_path for a in old_artifacts)
    assert store.check_results(old_job.job_id) == []
    old_access = store.report_access_record(old_report.report_id)
    assert old_access is not None
    assert old_access["deleted"] is True
    assert store.get_report(new_report.report_id, other_owner.owner_id, now=clock.now) == new_report
    assert len(store.check_results(new_job.job_id)) == len(ALL_CHECKS)
    assert store.expire_retention(now=clock.now) == []


def test_expire_retention_sweeps_expired_evidence_that_has_no_report(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)
    artifacts = make_artifacts(claimed, clock.now, ttl=timedelta(days=limits.retention_days))
    assert store.complete_job(job.job_id, claimed.fence, state=JobState.FAILED, now=clock.now,
                              artifacts=artifacts, error_code="RUNNER_CRASH", actual_cost_micro_usd=50)
    clock.advance(days=limits.retention_days, seconds=1)

    paths = store.expire_retention(now=clock.now)

    assert sorted(paths) == sorted(a.rel_path for a in artifacts)
    for artifact in artifacts:
        assert store.get_evidence(artifact.artifact_id, owner.owner_id, now=clock.now) is None
    assert count_rows(store, "evidence") == 2
    assert rows(store, "SELECT COUNT(*) AS n FROM evidence WHERE deleted_at IS NULL")[0]["n"] == 0
    assert store.expire_retention(now=clock.now) == []


def test_retest_source_must_be_an_existing_report_of_the_same_owner(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    first = admit(store, owner, scope, clock, limits)
    _, report, _ = run_to_completion(store, first, clock)
    foreign = request_for(other_owner, other_scope, retest_of=report.report_id)
    missing = request_for(owner, scope, retest_of="rpt_does_not_exist")

    assert rejection(lambda: store.admit_job(foreign, now=clock.now, limits=limits, live_allowed=False)) == (
        "RETEST_SOURCE_INVALID"
    )
    assert rejection(lambda: store.admit_job(missing, now=clock.now, limits=limits, live_allowed=False)) == (
        "RETEST_SOURCE_INVALID"
    )
    retest = store.admit_job(request_for(owner, scope, retest_of=report.report_id), now=clock.now, limits=limits,
                             live_allowed=False)
    assert retest.created
    assert retest.job.retest_of_report_id == report.report_id

    assert store.request_cancel(retest.job.job_id, owner.owner_id, now=clock.now) == JobState.CANCELLED
    assert store.delete_report(report.report_id, owner.owner_id, now=clock.now) is not None
    after_delete = request_for(owner, scope, retest_of=report.report_id)
    assert rejection(lambda: store.admit_job(after_delete, now=clock.now, limits=limits, live_allowed=False)) == (
        "RETEST_SOURCE_INVALID"
    )


def test_retest_of_an_expired_report_is_rejected(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    first = admit(store, owner, scope, clock, limits)
    _, report, _ = run_to_completion(store, first, clock)
    clock.advance(days=limits.retention_days, seconds=1)  # expired, not yet swept
    assert store.get_report(report.report_id, owner.owner_id, now=clock.now) is None
    req = request_for(owner, scope, retest_of=report.report_id)

    assert rejection(lambda: store.admit_job(req, now=clock.now, limits=limits, live_allowed=False)) == (
        "RETEST_SOURCE_INVALID"
    )
    assert count_rows(store, "jobs") == 1


# ----------------------------------------------------------------------------------------------
# "Delete my data"
# ----------------------------------------------------------------------------------------------


def test_forget_owner_leaves_only_anonymous_aggregates(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    lim = replace(limits, per_owner_active_jobs=5)
    # Another owner's finished job, which must survive untouched.
    theirs = admit(store, other_owner, other_scope, clock, lim)
    _, their_report, _ = run_to_completion(store, theirs, clock)
    # A finished job with a report and two screenshots.
    done = admit(store, owner, scope, clock, lim)
    _, report, report_artifacts = run_to_completion(store, done, clock, cost=1_500)
    # A crashed job: partial results and one screenshot, but no report.
    crashed_job = admit(store, owner, scope, clock, lim)
    crashed = claim(store, clock)
    partial = make_checks(crashed, scope.config, clock.now)[:2]
    crash_artifacts = make_artifacts(crashed, clock.now)[:1]
    assert store.complete_job(crashed_job.job_id, crashed.fence, state=JobState.FAILED, now=clock.now,
                              checks=partial, artifacts=crash_artifacts, error_code="RUNNER_CRASH",
                              actual_cost_micro_usd=700)
    # A queued job.
    queued = admit(store, owner, scope, clock, lim)
    # Conversation state, a deduplicated chat message and provider usage of this owner.
    store.put_conversation(owner.principal, {"step": "awaiting_retest", "target": scope.config.target_url},
                           now=clock.now)
    assert store.mark_message_seen("msg-forget-0001", owner.principal, now=clock.now)
    store.record_usage(ProviderUsage(
        usage_id="use_0001", job_id=done.job_id, provider="nebius", operation="explain", model="model-x",
        input_tokens=10, output_tokens=20, latency_ms=30, cost_micro_usd=40, cost_basis="measured",
        created_at=clock.now,
    ))

    paths = store.forget_owner(owner.owner_id, now=clock.now)

    assert sorted(paths) == sorted(a.rel_path for a in (*report_artifacts, *crash_artifacts))
    needles = (owner.principal, owner.owner_id, "shop-broken.fixture.test", scope.config.expected_heading)
    assert find_values(store, needles) == []
    assert store.get_owner(owner.owner_id) is None
    assert store.list_scopes(owner.owner_id) == []
    assert store.get_conversation(owner.principal) == {}
    assert store.check_results(done.job_id) == []
    assert store.check_results(crashed_job.job_id) == []
    assert rows(store, "SELECT COUNT(*) AS n FROM evidence WHERE deleted_at IS NULL AND owner_id=?",
                (TOMBSTONE_OWNER,))[0]["n"] == 0
    # What remains: anonymous aggregates attributed to the tombstone owner.
    kept = {r["job_id"]: r["state"] for r in rows(store, "SELECT job_id, state FROM jobs WHERE owner_id=?",
                                                  (TOMBSTONE_OWNER,))}
    assert kept == {done.job_id: "SUCCEEDED", crashed_job.job_id: "FAILED", queued.job_id: "CANCELLED"}
    kept_report = rows(store, "SELECT * FROM reports WHERE report_id=?", (report.report_id,))[0]
    assert (kept_report["owner_id"], kept_report["report_json"]) == (TOMBSTONE_OWNER, None)
    assert json.loads(kept_report["agg_counts_json"]) == report.counts()
    budget = {r["job_id"]: (r["owner_id"], r["state"], r["actual_micro_usd"])
              for r in rows(store, "SELECT * FROM budget WHERE job_id IN (?,?,?)",
                            (done.job_id, crashed_job.job_id, queued.job_id))}
    assert budget == {
        done.job_id: (TOMBSTONE_OWNER, "RECONCILED", 1_500),
        crashed_job.job_id: (TOMBSTONE_OWNER, "RECONCILED", 700),
        queued.job_id: (TOMBSTONE_OWNER, "RELEASED", 0),
    }
    assert [u.cost_micro_usd for u in store.usage_for_job(done.job_id)] == [40]
    # The message id stays deduplicated (a redelivery is still ignored), just no longer attributable.
    assert store.mark_message_seen("msg-forget-0001", owner.principal, now=clock.now) is False
    # The other owner is untouched.
    assert store.get_owner(other_owner.owner_id) == other_owner
    assert store.get_scope_for_owner(other_scope.scope_id, other_owner.owner_id) is not None
    assert store.get_report(their_report.report_id, other_owner.owner_id, now=clock.now) == their_report
    # Forgetting twice is harmless.
    assert store.forget_owner(owner.owner_id, now=clock.now) == []


def test_forget_owner_fences_out_a_running_job(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    running = claim(store, clock)
    resource = store.register_resource(job.job_id, "runner_process", "pid:5151", now=clock.now)
    clock.advance(seconds=5)

    assert store.forget_owner(owner.owner_id, now=clock.now) == []

    ended = store.get_job(job.job_id)
    assert ended is not None
    assert (ended.state, ended.error_code, ended.owner_id) == (JobState.CANCELLED, "OWNER_DATA_DELETED",
                                                               TOMBSTONE_OWNER)
    assert ended.fence == running.fence + 1
    assert not store.heartbeat(job.job_id, running.fence, now=clock.now, lease_s=LEASE_S).alive
    rsv = reservation(store, job.job_id)  # the fenced-out worker may still be spending
    assert (rsv["state"], rsv["basis"], rsv["actual_micro_usd"]) == (
        "RECONCILED", "conservative_full", limits.job_reservation_micro_usd,
    )
    assert [r["resource_id"] for r in store.orphaned_resources()] == [resource]
    # The worker finishes anyway: nothing of the forgotten owner may be written.
    checks = make_checks(running, scope.config, clock.now)
    artifacts = make_artifacts(running, clock.now)
    report = make_report(running, scope.config, checks, artifacts, clock.now)
    assert store.complete_job(job.job_id, running.fence, state=JobState.SUCCEEDED, now=clock.now, checks=checks,
                              artifacts=artifacts, report=report, manifest_json=manifest_for(report),
                              actual_cost_micro_usd=10) is False
    assert (count_rows(store, "reports"), count_rows(store, "check_results"), count_rows(store, "evidence")) == (
        0, 0, 0,
    )
    assert find_values(store, (owner.principal, owner.owner_id, scope.config.expected_heading)) == []
    # The same principal coming back starts from nothing.
    returning = store.get_or_create_owner(owner.principal, now=clock.now)
    assert returning.owner_id == owner.owner_id  # owner ids are derived from the principal
    assert store.latest_job_for_owner(returning.owner_id) is None
    assert store.get_report(report.report_id, returning.owner_id, now=clock.now) is None
    assert store.pending_notifications() == []


# ----------------------------------------------------------------------------------------------
# Chat dedup, notifications and queue position
# ----------------------------------------------------------------------------------------------


def test_mark_message_seen_deduplicates_across_connections(store: Store, store2: Store, clock: ClockLike) -> None:
    assert store.mark_message_seen("msg-0001", "agent1qsender", now=clock.now) is True
    assert store.mark_message_seen("msg-0001", "agent1qsender", now=clock.now) is False
    assert store2.mark_message_seen("msg-0001", "agent1qsender", now=clock.now) is False
    assert store2.mark_message_seen("msg-0002", "agent1qsender", now=clock.now) is True


def test_concurrent_duplicate_deliveries_are_processed_once(store: Store, store2: Store, clock: ClockLike) -> None:
    results = race(lambda s: s.mark_message_seen("msg-dup-0001", "agent1qsender", now=clock.now), [store, store2])

    assert sorted(r is True for r in results) == [False, True]


def test_pending_notifications_list_finished_jobs_until_marked(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    done = admit(store, owner, scope, clock, limits)
    run_to_completion(store, done, clock)
    clock.advance(seconds=1)
    cancelled = admit(store, owner, scope, clock, limits)
    assert store.request_cancel(cancelled.job_id, owner.owner_id, now=clock.now) == JobState.CANCELLED
    admit(store, other_owner, other_scope, clock, limits)
    claim(store, clock)  # running: nothing to announce yet

    pending = [(job.job_id, principal) for job, principal in store.pending_notifications()]
    assert pending == [(done.job_id, owner.principal), (cancelled.job_id, owner.principal)]

    clock.advance(seconds=1)
    store.mark_notified(done.job_id, now=clock.now)
    first_mark = job_row(store, done.job_id)["notified_at"]
    clock.advance(seconds=1)
    store.mark_notified(done.job_id, now=clock.now)  # idempotent: the first mark stands

    assert job_row(store, done.job_id)["notified_at"] == first_mark
    assert [job.job_id for job, _ in store.pending_notifications()] == [cancelled.job_id]


def test_premature_mark_notified_cannot_swallow_the_final_result(
    store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    job = admit(store, owner, scope, clock, limits)
    claimed = claim(store, clock)
    store.mark_notified(job.job_id, now=clock.now)  # e.g. an "accepted, running" message
    assert job_row(store, job.job_id)["notified_at"] is None

    finish(store, claimed, clock)

    assert [j.job_id for j, _ in store.pending_notifications()] == [job.job_id]


def test_queue_position_agrees_with_claim_order(
    store: Store,
    clock: ClockLike,
    limits: Limits,
    owner: Owner,
    scope: VerifiedScope,
    other_owner: Owner,
    other_scope: VerifiedScope,
) -> None:
    first_in = admit(store, owner, scope, clock, limits)
    second_in = admit(store, other_owner, other_scope, clock, limits)  # same instant: a timestamp tie

    positions = {j.job_id: store.queue_position(j.job_id) for j in (first_in, second_in)}

    assert sorted(p for p in positions.values() if p is not None) == [1, 2]
    head = claim(store, clock)
    assert positions[head.job_id] == 1
    rest = second_in if head.job_id == first_in.job_id else first_in
    assert store.queue_position(rest.job_id) == 1
    assert store.queue_position(head.job_id) is None
    assert store.queue_position("job_does_not_exist") is None


# ----------------------------------------------------------------------------------------------
# Durability and owners
# ----------------------------------------------------------------------------------------------


def test_store_is_durable_across_reopen_and_uses_wal(
    db_path: Any, store: Store, clock: ClockLike, limits: Limits, owner: Owner, scope: VerifiedScope
) -> None:
    req = request_for(owner, scope)
    job = store.admit_job(req, now=clock.now, limits=limits, live_allowed=False).job
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    store.close()

    reopened = Store.open(db_path)
    try:
        assert reopened.get_job(job.job_id) == job
        replay = reopened.admit_job(req, now=clock.now, limits=limits, live_allowed=False)
        assert replay.created is False  # idempotency survives a restart
        assert replay.job == job
        assert count_rows(reopened, "budget") == 1
    finally:
        reopened.close()


def test_owner_identity_is_stable_and_validated(store: Store, clock: ClockLike) -> None:
    first = store.get_or_create_owner("agent1qstableprincipal", now=clock.now)
    clock.advance(seconds=10)
    again = store.get_or_create_owner("agent1qstableprincipal", now=clock.now)

    assert again == first  # same id, original created_at
    assert store.get_owner(first.owner_id) == first
    assert store.get_owner("own_does_not_exist") is None
    for bad in ("", "x" * 201):
        with pytest.raises(ValueError, match="invalid principal"):
            store.get_or_create_owner(bad, now=clock.now)
