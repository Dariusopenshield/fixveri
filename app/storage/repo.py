"""Transactional repository: owners, scopes, jobs, results, evidence, reports, budget, recovery.

Invariants enforced here (Directive 01 E/F/R, Directive 02 AB/AC):
  * Idempotency: same owner + key + identical request -> the original job; different payload -> conflict.
  * Admission is atomic: kill switch, scope validity/ownership/version, live gate, per-owner
    concurrency, queue depth and the global budget reservation are checked in ONE write transaction.
  * Claims are transactional; every claim bumps a fencing token. Heartbeats and completions must
    present the current fence, so a late or stale worker can never overwrite a terminal job.
  * Stale leases are recovered with bounded retries; reservations of jobs whose spend is unknown
    are settled conservatively (full reservation), never assumed zero.
  * Reports and evidence are owner-bound; a report id alone never grants access.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.domain.models import (
    TERMINAL_JOB_STATES,
    CheckResult,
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
    sha256_hex,
)
from app.storage.db import connect, init_db, iso, parse_iso, tx
from app.version import EVALUATOR_VERSION


class AdmissionRejected(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class IdempotencyConflict(AdmissionRejected):
    def __init__(self, detail: str = "") -> None:
        super().__init__("IDEMPOTENCY_CONFLICT", detail)


@dataclass(frozen=True)
class Limits:
    per_owner_active_jobs: int = 1
    max_queue_depth: int = 20
    max_attempts: int = 2
    global_budget_micro_usd: int = 5_000_000
    job_reservation_micro_usd: int = 20_000
    retention_days: int = 7
    kill_switch: bool = False

    @staticmethod
    def from_settings(s: Any) -> Limits:
        return Limits(
            per_owner_active_jobs=s.per_owner_active_jobs,
            max_queue_depth=s.max_queue_depth,
            max_attempts=s.max_attempts,
            global_budget_micro_usd=s.global_budget_micro_usd,
            job_reservation_micro_usd=s.job_reservation_micro_usd,
            retention_days=s.retention_days,
            kill_switch=s.kill_switch,
        )


@dataclass(frozen=True)
class Admission:
    job: Job
    created: bool


@dataclass(frozen=True)
class Heartbeat:
    alive: bool  # False => fenced out or no longer RUNNING: stop work and discard results
    cancel_requested: bool


@dataclass(frozen=True)
class BudgetSummary:
    limit_micro_usd: int
    reserved_micro_usd: int
    spent_micro_usd: int

    @property
    def committed_micro_usd(self) -> int:
        return self.reserved_micro_usd + self.spent_micro_usd


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def owner_id_for(principal: str) -> str:
    return "own_" + sha256_hex(principal)[:20]


TOMBSTONE_OWNER = "own_deleted"


class Store:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @classmethod
    def open(cls, path: Path | str) -> Store:
        conn = connect(path)
        init_db(conn)
        return cls(conn)

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------------------------------
    # internal helpers
    # ------------------------------------------------------------------------------------------

    def _audit(self, kind: str, job_id: str | None, detail: dict[str, Any] | None, now: datetime) -> None:
        self.conn.execute(
            "INSERT INTO audit(at, kind, job_id, detail) VALUES(?,?,?,?)",
            (iso(now), kind, job_id, json.dumps(detail or {}, sort_keys=True, default=str)),
        )

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        return Job(
            job_id=row["job_id"],
            owner_id=row["owner_id"],
            scope_id=row["scope_id"],
            scope_version=row["scope_version"],
            scope_fingerprint=row["scope_fingerprint"],
            mode=RunMode(row["mode"]),
            state=JobState(row["state"]),
            idempotency_key=row["idempotency_key"],
            retest_of_report_id=row["retest_of_report_id"],
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
            fence=row["fence"],
            cancel_requested=bool(row["cancel_requested"]),
            error_code=row["error_code"],
            created_at=parse_iso(row["created_at"]),  # type: ignore[arg-type]
            started_at=parse_iso(row["started_at"]),
            finished_at=parse_iso(row["finished_at"]),
        )

    @staticmethod
    def _scope(row: sqlite3.Row) -> VerifiedScope:
        return VerifiedScope(
            scope_id=row["scope_id"],
            owner_id=row["owner_id"],
            version=row["version"],
            state=ScopeState(row["state"]),
            mode=RunMode(row["mode"]),
            config=ScopeConfig.model_validate_json(row["config_json"]),
            verification_method=VerificationMethod(row["verification_method"]),
            verified_at=parse_iso(row["verified_at"]),
            expires_at=parse_iso(row["expires_at"]),
            revoked_at=parse_iso(row["revoked_at"]),
            created_at=parse_iso(row["created_at"]),  # type: ignore[arg-type]
        )

    def _flag_on(self, name: str) -> bool:
        row = self.conn.execute("SELECT value FROM flags WHERE name=?", (name,)).fetchone()
        return bool(row) and row["value"] == "1"

    def _settle_budget(self, job_id: str, *, actual: int | None, basis: str, now: datetime,
                       lost_attempts: int = 0) -> None:
        """Settle the job's reservation. ``lost_attempts`` counts earlier attempts whose worker was lost (lease
        expired); their spend is unknown, so each is charged the full reservation (never assumed zero)."""
        row = self.conn.execute(
            "SELECT reservation_id, amount_micro_usd FROM budget WHERE job_id=? AND state='RESERVED'", (job_id,)
        ).fetchone()
        if row is None:
            return
        if basis == "released_unspent":
            self.conn.execute(
                "UPDATE budget SET state='RELEASED', actual_micro_usd=0, basis=?, settled_at=? WHERE reservation_id=?",
                (basis, iso(now), row["reservation_id"]),
            )
            return
        if actual is None or basis == "conservative_full":
            actual, basis = row["amount_micro_usd"], "conservative_full"
        if lost_attempts > 0:
            actual = int(actual) + lost_attempts * int(row["amount_micro_usd"])
            basis = f"{basis}+lost_attempts_conservative:{lost_attempts}"
        self.conn.execute(
            "UPDATE budget SET state='RECONCILED', actual_micro_usd=?, basis=?, settled_at=? WHERE reservation_id=?",
            (int(actual), basis, iso(now), row["reservation_id"]),
        )

    def _finish_without_run(self, job_id: str, state: JobState, error_code: str, now: datetime) -> None:
        """Terminal transition for a QUEUED job (QUEUED -> CANCELLED/FAILED); no-op for any other state.

        A job that never ran spent nothing, so its reservation is released. A job requeued after a
        lost attempt (attempts > 0) may still be spending through the fenced-out worker: its spend is
        unknown, so the reservation is settled conservatively (full reservation), never assumed zero."""
        row = self.conn.execute(
            "SELECT attempts FROM jobs WHERE job_id=? AND state='QUEUED'", (job_id,)
        ).fetchone()
        if row is None:
            return
        self.conn.execute(
            "UPDATE jobs SET state=?, error_code=?, finished_at=?, fence=fence+1, lease_owner=NULL, "
            "lease_expires_at=NULL WHERE job_id=? AND state='QUEUED'",
            (state.value, error_code, iso(now), job_id),
        )
        if row["attempts"] > 0:
            # Every earlier attempt was lost: charge each one in full.
            self._settle_budget(job_id, actual=None, basis="conservative_full", now=now,
                                lost_attempts=row["attempts"] - 1)
        else:
            self._settle_budget(job_id, actual=0, basis="released_unspent", now=now)
        self._audit("job_" + state.value.lower(), job_id, {"error_code": error_code}, now)

    def _cancel_queued_for_scope(self, scope_id: str, error_code: str, now: datetime) -> int:
        rows = self.conn.execute(
            "SELECT job_id FROM jobs WHERE scope_id=? AND state='QUEUED'", (scope_id,)
        ).fetchall()
        for r in rows:
            self._finish_without_run(r["job_id"], JobState.CANCELLED, error_code, now)
        self.conn.execute(
            "UPDATE jobs SET cancel_requested=1 WHERE scope_id=? AND state='RUNNING'", (scope_id,)
        )
        return len(rows)

    # ------------------------------------------------------------------------------------------
    # owners
    # ------------------------------------------------------------------------------------------

    def get_or_create_owner(self, principal: str, *, now: datetime) -> Owner:
        if not principal or len(principal) > 200:
            raise ValueError("invalid principal")
        oid = owner_id_for(principal)
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO owners(owner_id, principal, created_at) VALUES(?,?,?) "
                "ON CONFLICT(principal) DO NOTHING",
                (oid, principal, iso(now)),
            )
        row = self.conn.execute("SELECT * FROM owners WHERE owner_id=?", (oid,)).fetchone()
        return Owner(owner_id=row["owner_id"], principal=row["principal"], created_at=parse_iso(row["created_at"]))  # type: ignore[arg-type]

    def get_owner(self, owner_id: str) -> Owner | None:
        row = self.conn.execute("SELECT * FROM owners WHERE owner_id=?", (owner_id,)).fetchone()
        if row is None:
            return None
        return Owner(owner_id=row["owner_id"], principal=row["principal"], created_at=parse_iso(row["created_at"]))  # type: ignore[arg-type]

    # ------------------------------------------------------------------------------------------
    # scopes
    # ------------------------------------------------------------------------------------------

    def create_scope(
        self,
        owner_id: str,
        mode: RunMode,
        config: ScopeConfig,
        method: VerificationMethod,
        *,
        state: ScopeState,
        now: datetime,
        expires_at: datetime | None = None,
        verification_token_hash: str | None = None,
    ) -> VerifiedScope:
        sid = new_id("scp")
        verified_at = now if state == ScopeState.ACTIVE else None
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO scopes(scope_id, owner_id, version, state, mode, config_json, fingerprint, "
                "verification_method, verification_token_hash, verified_at, expires_at, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid, owner_id, 1, state.value, mode.value, config.model_dump_json(),
                    config.fingerprint(mode, EVALUATOR_VERSION), method.value, verification_token_hash,
                    iso(verified_at), iso(expires_at), iso(now), iso(now),
                ),
            )
            self._audit("scope_created", None, {"scope_id": sid, "mode": mode.value, "state": state.value}, now)
        scope = self.get_scope(sid)
        assert scope is not None
        return scope

    def get_scope(self, scope_id: str) -> VerifiedScope | None:
        row = self.conn.execute("SELECT * FROM scopes WHERE scope_id=?", (scope_id,)).fetchone()
        return self._scope(row) if row else None

    def get_scope_for_owner(self, scope_id: str, owner_id: str) -> VerifiedScope | None:
        scope = self.get_scope(scope_id)
        return scope if scope and scope.owner_id == owner_id else None

    def scope_token_hash(self, scope_id: str, owner_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT verification_token_hash FROM scopes WHERE scope_id=? AND owner_id=?", (scope_id, owner_id)
        ).fetchone()
        return row["verification_token_hash"] if row else None

    def list_scopes(self, owner_id: str) -> list[VerifiedScope]:
        rows = self.conn.execute(
            "SELECT * FROM scopes WHERE owner_id=? ORDER BY created_at DESC", (owner_id,)
        ).fetchall()
        return [self._scope(r) for r in rows]

    def activate_scope(
        self, scope_id: str, owner_id: str, *, now: datetime, expires_at: datetime | None,
        method: VerificationMethod | None = None,
    ) -> VerifiedScope:
        with tx(self.conn):
            cur = self.conn.execute(
                "UPDATE scopes SET state='ACTIVE', verified_at=?, expires_at=?, updated_at=?, "
                "verification_method=COALESCE(?, verification_method) "
                "WHERE scope_id=? AND owner_id=? AND state='PENDING_PROOF'",
                (iso(now), iso(expires_at), iso(now), method.value if method else None, scope_id, owner_id),
            )
            if cur.rowcount != 1:
                raise AdmissionRejected("SCOPE_NOT_PENDING")
            self._audit("scope_activated", None, {"scope_id": scope_id}, now)
        scope = self.get_scope(scope_id)
        assert scope is not None
        return scope

    def revoke_scope(self, scope_id: str, owner_id: str, *, now: datetime) -> int:
        with tx(self.conn):
            cur = self.conn.execute(
                "UPDATE scopes SET state='REVOKED', revoked_at=?, updated_at=? "
                "WHERE scope_id=? AND owner_id=? AND state IN ('ACTIVE','PENDING_PROOF')",
                (iso(now), iso(now), scope_id, owner_id),
            )
            if cur.rowcount != 1:
                return 0
            n = self._cancel_queued_for_scope(scope_id, "SCOPE_REVOKED", now)
            self._audit("scope_revoked", None, {"scope_id": scope_id, "cancelled": n}, now)
        return n

    def update_scope_config(self, scope_id: str, owner_id: str, config: ScopeConfig, *, now: datetime) -> VerifiedScope:
        with tx(self.conn):
            row = self.conn.execute(
                "SELECT * FROM scopes WHERE scope_id=? AND owner_id=?", (scope_id, owner_id)
            ).fetchone()
            if row is None or row["state"] not in ("ACTIVE", "PENDING_PROOF"):
                raise AdmissionRejected("SCOPE_NOT_FOUND")
            old = ScopeConfig.model_validate_json(row["config_json"])
            # Changing the target host or destination host requires a fresh ownership proof.
            if set(old.allowed_hosts) != set(config.allowed_hosts):
                raise AdmissionRejected("SCOPE_HOSTS_CHANGED", "new hosts need a new ownership proof")
            mode = RunMode(row["mode"])
            self.conn.execute(
                "UPDATE scopes SET version=version+1, config_json=?, fingerprint=?, updated_at=? WHERE scope_id=?",
                (config.model_dump_json(), config.fingerprint(mode, EVALUATOR_VERSION), iso(now), scope_id),
            )
            n = self._cancel_queued_for_scope(scope_id, "SCOPE_CHANGED", now)
            self._audit("scope_updated", None, {"scope_id": scope_id, "cancelled": n}, now)
        scope = self.get_scope(scope_id)
        assert scope is not None
        return scope

    def expire_scopes(self, *, now: datetime) -> int:
        with tx(self.conn):
            rows = self.conn.execute(
                "SELECT scope_id FROM scopes WHERE state='ACTIVE' AND expires_at IS NOT NULL AND expires_at <= ?",
                (iso(now),),
            ).fetchall()
            for r in rows:
                self.conn.execute(
                    "UPDATE scopes SET state='EXPIRED', updated_at=? WHERE scope_id=?", (iso(now), r["scope_id"])
                )
                self._cancel_queued_for_scope(r["scope_id"], "SCOPE_EXPIRED", now)
        return len(rows)

    # ------------------------------------------------------------------------------------------
    # job admission / execution lifecycle
    # ------------------------------------------------------------------------------------------

    def admit_job(self, req: JobRequest, *, now: datetime, limits: Limits, live_allowed: bool) -> Admission:
        rh = req.request_hash()
        with tx(self.conn):
            existing = self.conn.execute(
                "SELECT * FROM jobs WHERE owner_id=? AND idempotency_key=?", (req.owner_id, req.idempotency_key)
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != rh:
                    raise IdempotencyConflict("same idempotency key used with a different request")
                return Admission(self._job(existing), created=False)

            if limits.kill_switch or self._flag_on("kill_switch"):
                raise AdmissionRejected("KILL_SWITCH", "new checks are paused by the operator")

            srow = self.conn.execute("SELECT * FROM scopes WHERE scope_id=?", (req.scope_id,)).fetchone()
            if srow is None or srow["owner_id"] != req.owner_id:
                raise AdmissionRejected("SCOPE_NOT_FOUND")
            scope = self._scope(srow)
            if not scope.is_usable(now):
                raise AdmissionRejected("SCOPE_NOT_ACTIVE", scope.state.value)
            if scope.version != req.scope_version:
                raise AdmissionRejected("SCOPE_VERSION_MISMATCH")
            if scope.mode == RunMode.LIVE and not live_allowed:
                raise AdmissionRejected("LIVE_TARGETS_DISABLED", "real-site checks are not enabled on this server")

            if req.retest_of_report_id is not None:
                rrow = self.conn.execute(
                    "SELECT owner_id, deleted_at, expires_at FROM reports WHERE report_id=?",
                    (req.retest_of_report_id,),
                ).fetchone()
                # Same visibility rule as get_report: an expired (not yet swept) report is gone too.
                source_expiry = parse_iso(rrow["expires_at"]) if rrow is not None else None
                if (
                    rrow is None
                    or rrow["owner_id"] != req.owner_id
                    or rrow["deleted_at"] is not None
                    or (source_expiry is not None and source_expiry <= now)
                ):
                    raise AdmissionRejected("RETEST_SOURCE_INVALID")

            active = self.conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE owner_id=? AND state IN ('QUEUED','RUNNING')", (req.owner_id,)
            ).fetchone()["n"]
            if active >= limits.per_owner_active_jobs:
                raise AdmissionRejected("OWNER_BUSY", "you already have a check in progress")
            depth = self.conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE state='QUEUED'").fetchone()["n"]
            if depth >= limits.max_queue_depth:
                raise AdmissionRejected("QUEUE_FULL")

            committed = self._committed_spend()
            if committed + limits.job_reservation_micro_usd > limits.global_budget_micro_usd:
                raise AdmissionRejected("BUDGET_EXHAUSTED", "the pilot budget is fully committed")

            job_id = new_id("job")
            self.conn.execute(
                "INSERT INTO jobs(job_id, owner_id, scope_id, scope_version, scope_fingerprint, mode, state, "
                "idempotency_key, request_hash, retest_of_report_id, attempts, max_attempts, fence, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id, req.owner_id, req.scope_id, scope.version, srow["fingerprint"], scope.mode.value,
                    JobState.QUEUED.value, req.idempotency_key, rh, req.retest_of_report_id, 0,
                    limits.max_attempts, 0, iso(now),
                ),
            )
            self.conn.execute(
                "INSERT INTO budget(reservation_id, job_id, owner_id, amount_micro_usd, state, created_at) "
                "VALUES(?,?,?,?, 'RESERVED', ?)",
                (new_id("rsv"), job_id, req.owner_id, limits.job_reservation_micro_usd, iso(now)),
            )
            self._audit("job_admitted", job_id, {"mode": scope.mode.value, "retest": bool(req.retest_of_report_id)}, now)
        job = self.get_job(job_id)
        assert job is not None
        return Admission(job, created=True)

    def _committed_spend(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN state='RESERVED' THEN amount_micro_usd "
            "WHEN state='RECONCILED' THEN actual_micro_usd ELSE 0 END), 0) AS c FROM budget"
        ).fetchone()
        return int(row["c"])

    def budget_summary(self, limits: Limits) -> BudgetSummary:
        r = self.conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN state='RESERVED' THEN amount_micro_usd ELSE 0 END),0) AS res, "
            "COALESCE(SUM(CASE WHEN state='RECONCILED' THEN actual_micro_usd ELSE 0 END),0) AS spent FROM budget"
        ).fetchone()
        return BudgetSummary(limits.global_budget_micro_usd, int(r["res"]), int(r["spent"]))

    def claim_next_job(self, worker_id: str, *, now: datetime, lease_s: int, kill_switch: bool = False) -> Job | None:
        """``kill_switch`` is the operator's environment switch (SHIPCHECK_KILL_SWITCH); it blocks claims exactly
        like the database flag does, so already-queued jobs stop being started too."""
        with tx(self.conn):
            if kill_switch or self._flag_on("kill_switch"):
                return None
            while True:
                row = self.conn.execute(
                    "SELECT * FROM jobs WHERE state='QUEUED' ORDER BY created_at, job_id LIMIT 1"
                ).fetchone()
                if row is None:
                    return None
                srow = self.conn.execute("SELECT * FROM scopes WHERE scope_id=?", (row["scope_id"],)).fetchone()
                scope = self._scope(srow) if srow else None
                # Scope is re-validated at execution start (consent may have expired or been revoked).
                if scope is None or not scope.is_usable(now) or scope.version != row["scope_version"]:
                    self._finish_without_run(row["job_id"], JobState.CANCELLED, "SCOPE_INVALID_AT_START", now)
                    continue
                if row["cancel_requested"]:
                    self._finish_without_run(row["job_id"], JobState.CANCELLED, "CANCELLED_BY_OWNER", now)
                    continue
                self.conn.execute(
                    "UPDATE jobs SET state='RUNNING', attempts=attempts+1, fence=fence+1, lease_owner=?, "
                    "lease_expires_at=?, heartbeat_at=?, started_at=COALESCE(started_at, ?) "
                    "WHERE job_id=? AND state='QUEUED'",
                    (worker_id, iso(now + timedelta(seconds=lease_s)), iso(now), iso(now), row["job_id"]),
                )
                self._audit("job_claimed", row["job_id"], {"worker": worker_id, "attempt": row["attempts"] + 1}, now)
                # Read inside the claiming transaction: a read after COMMIT could observe a later
                # recovery + re-claim (this process stalled past the lease) and hand this worker
                # another claim's fence, so two workers would hold the same fencing token.
                claimed = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
                return self._job(claimed)

    def heartbeat(self, job_id: str, fence: int, *, now: datetime, lease_s: int) -> Heartbeat:
        with tx(self.conn):
            row = self.conn.execute(
                "SELECT state, fence, cancel_requested FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None or row["state"] != JobState.RUNNING.value or row["fence"] != fence:
                return Heartbeat(alive=False, cancel_requested=False)
            self.conn.execute(
                "UPDATE jobs SET lease_expires_at=?, heartbeat_at=? WHERE job_id=? AND fence=?",
                (iso(now + timedelta(seconds=lease_s)), iso(now), job_id, fence),
            )
            return Heartbeat(alive=True, cancel_requested=bool(row["cancel_requested"]))

    def complete_job(
        self,
        job_id: str,
        fence: int,
        *,
        state: JobState,
        now: datetime,
        checks: Sequence[CheckResult] = (),
        artifacts: Sequence[EvidenceArtifact] = (),
        report: Report | None = None,
        manifest_json: str | None = None,
        error_code: str | None = None,
        actual_cost_micro_usd: int | None = None,
        elapsed_ms: int | None = None,
        retention_days: int = 7,
    ) -> bool:
        if state not in TERMINAL_JOB_STATES:
            raise ValueError(f"not a terminal state: {state}")
        if actual_cost_micro_usd is not None and actual_cost_micro_usd < 0:
            raise ValueError("actual cost cannot be negative (it would hand budget headroom back)")
        with tx(self.conn):
            row = self.conn.execute(
                "SELECT state, fence, owner_id, attempts FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None or row["state"] != JobState.RUNNING.value or row["fence"] != fence:
                self._audit("late_result_discarded", job_id, {"fence": fence}, now)
                return False
            # Owner binding comes from the job row, never from the caller's payload (rolls back on error).
            for a in artifacts:
                if a.job_id != job_id or a.owner_id != row["owner_id"]:
                    raise ValueError("evidence artifact is not bound to this job and its owner")
            if report is not None and (report.job_id != job_id or report.owner_id != row["owner_id"]):
                raise ValueError("report is not bound to this job and its owner")
            for c in checks:
                self.conn.execute(
                    "INSERT INTO check_results(job_id, check_id, status, result_json) VALUES(?,?,?,?)",
                    (job_id, c.check_id.value, c.status.value, c.model_dump_json()),
                )
            for a in artifacts:
                self.conn.execute(
                    "INSERT INTO evidence(artifact_id, job_id, owner_id, kind, rel_path, sha256, bytes, created_at, "
                    "expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (a.artifact_id, a.job_id, a.owner_id, a.kind, a.rel_path, a.sha256, a.bytes,
                     iso(a.created_at), iso(a.expires_at)),
                )
            if report is not None:
                manifest_sha = sha256_hex(manifest_json) if manifest_json is not None else None
                self.conn.execute(
                    "INSERT INTO reports(report_id, job_id, owner_id, mode, created_at, report_json, manifest_json, "
                    "manifest_sha256, retest_of_report_id, link_nonce, expires_at, agg_counts_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        report.report_id, job_id, report.owner_id, report.mode.value, iso(report.created_at),
                        report.model_dump_json(), manifest_json, manifest_sha, report.retest_of_report_id,
                        secrets.token_hex(8), iso(now + timedelta(days=retention_days)),
                        json.dumps(report.counts(), sort_keys=True),
                    ),
                )
            self.conn.execute(
                "UPDATE jobs SET state=?, error_code=?, finished_at=?, elapsed_ms=?, lease_owner=NULL, "
                "lease_expires_at=NULL WHERE job_id=? AND fence=? AND state='RUNNING'",
                (state.value, error_code, iso(now), elapsed_ms, job_id, fence),
            )
            # A retry that completes also pays for the earlier, lost attempts (their spend is unknown).
            self._settle_budget(job_id, actual=actual_cost_micro_usd,
                                basis="measured" if actual_cost_micro_usd is not None else "conservative_full",
                                now=now, lost_attempts=max(0, int(row["attempts"]) - 1))
            self._audit("job_" + state.value.lower(), job_id, {"error_code": error_code}, now)
        return True

    def request_cancel(self, job_id: str, owner_id: str, *, now: datetime) -> JobState | None:
        with tx(self.conn):
            row = self.conn.execute("SELECT owner_id, state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None or row["owner_id"] != owner_id:
                return None
            state = JobState(row["state"])
            if state == JobState.QUEUED:
                self._finish_without_run(job_id, JobState.CANCELLED, "CANCELLED_BY_OWNER", now)
                return JobState.CANCELLED
            if state == JobState.RUNNING:
                self.conn.execute("UPDATE jobs SET cancel_requested=1 WHERE job_id=?", (job_id,))
                self._audit("cancel_requested", job_id, None, now)
            return state

    def recover_stale(self, *, now: datetime) -> list[tuple[str, str]]:
        actions: list[tuple[str, str]] = []
        with tx(self.conn):
            rows = self.conn.execute(
                "SELECT * FROM jobs WHERE state='RUNNING' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
                (iso(now),),
            ).fetchall()
            for row in rows:
                jid = row["job_id"]
                if row["cancel_requested"]:
                    new_state, code = JobState.CANCELLED, "CANCELLED_DURING_RECOVERY"
                elif row["attempts"] < row["max_attempts"]:
                    self.conn.execute(
                        "UPDATE jobs SET state='QUEUED', fence=fence+1, lease_owner=NULL, lease_expires_at=NULL "
                        "WHERE job_id=?",
                        (jid,),
                    )
                    self._audit("job_requeued_stale_lease", jid, {"attempts": row["attempts"]}, now)
                    self._orphan_resources(jid, now)
                    actions.append((jid, "REQUEUED"))
                    continue
                else:
                    new_state, code = JobState.FAILED, "LEASE_EXPIRED_RETRIES_EXHAUSTED"
                self.conn.execute(
                    "UPDATE jobs SET state=?, error_code=?, finished_at=?, fence=fence+1, lease_owner=NULL, "
                    "lease_expires_at=NULL WHERE job_id=?",
                    (new_state.value, code, iso(now), jid),
                )
                # Spend of a lost worker is unknown: settle conservatively (never assume zero), once per attempt.
                self._settle_budget(jid, actual=None, basis="conservative_full", now=now,
                                    lost_attempts=max(0, int(row["attempts"]) - 1))
                self._orphan_resources(jid, now)
                self._audit("job_" + new_state.value.lower(), jid, {"error_code": code}, now)
                actions.append((jid, new_state.value))
        return actions

    def get_job(self, job_id: str) -> Job | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._job(row) if row else None

    def get_job_for_owner(self, job_id: str, owner_id: str) -> Job | None:
        job = self.get_job(job_id)
        return job if job and job.owner_id == owner_id else None

    def latest_job_for_owner(self, owner_id: str) -> Job | None:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE owner_id=? ORDER BY created_at DESC, job_id DESC LIMIT 1", (owner_id,)
        ).fetchone()
        return self._job(row) if row else None

    def queue_position(self, job_id: str) -> int | None:
        row = self.conn.execute("SELECT state, created_at FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None or row["state"] != JobState.QUEUED.value:
            return None
        # Same order as claim_next_job (created_at, job_id), so timestamp ties do not share a position.
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE state='QUEUED' AND "
            "(created_at < ? OR (created_at = ? AND job_id <= ?))",
            (row["created_at"], row["created_at"], job_id),
        ).fetchone()["n"]
        return int(n)

    def job_elapsed_ms(self, job_id: str) -> int | None:
        row = self.conn.execute("SELECT elapsed_ms FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return row["elapsed_ms"] if row else None

    def check_results(self, job_id: str) -> list[CheckResult]:
        rows = self.conn.execute(
            "SELECT result_json FROM check_results WHERE job_id=? ORDER BY check_id", (job_id,)
        ).fetchall()
        return [CheckResult.model_validate_json(r["result_json"]) for r in rows]

    # ------------------------------------------------------------------------------------------
    # notifications (agent pushes results to the owner's conversation)
    # ------------------------------------------------------------------------------------------

    def pending_notifications(self, limit: int = 20) -> list[tuple[Job, str]]:
        rows = self.conn.execute(
            "SELECT j.*, o.principal AS principal FROM jobs j JOIN owners o ON o.owner_id=j.owner_id "
            "WHERE j.state IN ('SUCCEEDED','PARTIAL','FAILED','CANCELLED') AND j.notified_at IS NULL "
            "ORDER BY j.finished_at LIMIT ?",
            (limit,),
        ).fetchall()
        return [(self._job(r), r["principal"]) for r in rows]

    def mark_notified(self, job_id: str, *, now: datetime) -> None:
        """Record that the owner was sent this job's FINAL result. No-op until the job is terminal, so
        an early mark can never suppress the result notification."""
        with tx(self.conn):
            self.conn.execute(
                "UPDATE jobs SET notified_at=? WHERE job_id=? AND notified_at IS NULL "
                "AND state IN ('SUCCEEDED','PARTIAL','FAILED','CANCELLED')",
                (iso(now), job_id),
            )

    # ------------------------------------------------------------------------------------------
    # reports and evidence (owner-bound)
    # ------------------------------------------------------------------------------------------

    def _report_row(self, report_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM reports WHERE report_id=?", (report_id,)).fetchone()

    def get_report(self, report_id: str, owner_id: str, *, now: datetime) -> Report | None:
        row = self._report_row(report_id)
        if row is None or row["owner_id"] != owner_id or row["deleted_at"] is not None or row["report_json"] is None:
            return None
        if row["expires_at"] is not None and parse_iso(row["expires_at"]) <= now:  # type: ignore[operator]
            return None
        return Report.model_validate_json(row["report_json"])

    def report_access_record(self, report_id: str) -> dict[str, Any] | None:
        """Fields needed to validate a signed report link (owner binding, nonce, expiry, deletion)."""
        row = self._report_row(report_id)
        if row is None:
            return None
        return {
            "owner_id": row["owner_id"],
            "link_nonce": row["link_nonce"],
            "expires_at": parse_iso(row["expires_at"]),
            "deleted": row["deleted_at"] is not None,
            "manifest_json": row["manifest_json"],
            "manifest_sha256": row["manifest_sha256"],
        }

    def get_report_by_job(self, job_id: str, owner_id: str, *, now: datetime) -> Report | None:
        row = self.conn.execute("SELECT report_id FROM reports WHERE job_id=?", (job_id,)).fetchone()
        return self.get_report(row["report_id"], owner_id, now=now) if row else None

    def latest_report(self, owner_id: str, *, now: datetime) -> Report | None:
        row = self.conn.execute(
            "SELECT report_id FROM reports WHERE owner_id=? AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 1",
            (owner_id,),
        ).fetchone()
        return self.get_report(row["report_id"], owner_id, now=now) if row else None

    def get_evidence(self, artifact_id: str, owner_id: str, *, now: datetime) -> EvidenceArtifact | None:
        row = self.conn.execute("SELECT * FROM evidence WHERE artifact_id=?", (artifact_id,)).fetchone()
        if row is None or row["owner_id"] != owner_id or row["deleted_at"] is not None:
            return None
        exp = parse_iso(row["expires_at"])
        if exp is not None and exp <= now:
            return None
        return EvidenceArtifact(
            artifact_id=row["artifact_id"], job_id=row["job_id"], owner_id=row["owner_id"], kind=row["kind"],
            rel_path=row["rel_path"], sha256=row["sha256"], bytes=row["bytes"],
            created_at=parse_iso(row["created_at"]), expires_at=exp,  # type: ignore[arg-type]
        )

    def _delete_report_rows(self, row: sqlite3.Row, now: datetime) -> list[str]:
        ev = self.conn.execute(
            "SELECT rel_path FROM evidence WHERE job_id=? AND deleted_at IS NULL", (row["job_id"],)
        ).fetchall()
        self.conn.execute("UPDATE evidence SET deleted_at=? WHERE job_id=? AND deleted_at IS NULL", (iso(now), row["job_id"]))
        self.conn.execute("DELETE FROM check_results WHERE job_id=?", (row["job_id"],))
        self.conn.execute(
            "UPDATE reports SET report_json=NULL, manifest_json=NULL, deleted_at=?, link_nonce=? WHERE report_id=?",
            (iso(now), secrets.token_hex(8), row["report_id"]),
        )
        return [r["rel_path"] for r in ev]

    def delete_report(self, report_id: str, owner_id: str, *, now: datetime) -> list[str] | None:
        """Returns relative evidence paths the caller must unlink, or None if not found / not owned."""
        with tx(self.conn):
            row = self._report_row(report_id)
            if row is None or row["owner_id"] != owner_id or row["deleted_at"] is not None:
                return None
            paths = self._delete_report_rows(row, now)
            self._audit("report_deleted", row["job_id"], {"artifacts": len(paths)}, now)
        return paths

    def expire_retention(self, *, now: datetime) -> list[str]:
        with tx(self.conn):
            rows = self.conn.execute(
                "SELECT * FROM reports WHERE deleted_at IS NULL AND expires_at IS NOT NULL AND expires_at <= ?",
                (iso(now),),
            ).fetchall()
            paths: list[str] = []
            for row in rows:
                paths += self._delete_report_rows(row, now)
                self._audit("report_expired", row["job_id"], None, now)
            # Evidence past its own expiry that no report covers (e.g. a FAILED job's screenshot).
            ev = self.conn.execute(
                "SELECT rel_path FROM evidence WHERE deleted_at IS NULL AND expires_at IS NOT NULL AND expires_at <= ?",
                (iso(now),),
            ).fetchall()
            self.conn.execute(
                "UPDATE evidence SET deleted_at=? WHERE deleted_at IS NULL AND expires_at IS NOT NULL "
                "AND expires_at <= ?",
                (iso(now), iso(now)),
            )
            paths += [r["rel_path"] for r in ev]
        return paths

    def forget_owner(self, owner_id: str, *, now: datetime) -> list[str]:
        """'Delete my data': remove reports, evidence, check results, scopes, conversation and the owner
        record (principal); keep only anonymous job aggregates (state, timings, counts) re-assigned to
        a tombstone owner. Queued jobs are cancelled; running jobs are fenced out so their worker can
        never write this owner's data afterwards. Returns relative evidence paths to unlink."""
        with tx(self.conn):
            paths: list[str] = []
            for row in self.conn.execute(
                "SELECT * FROM reports WHERE owner_id=? AND deleted_at IS NULL", (owner_id,)
            ).fetchall():
                paths += self._delete_report_rows(row, now)
            principal = self.conn.execute("SELECT principal FROM owners WHERE owner_id=?", (owner_id,)).fetchone()
            for scope_row in self.conn.execute("SELECT scope_id FROM scopes WHERE owner_id=?", (owner_id,)).fetchall():
                self._cancel_queued_for_scope(scope_row["scope_id"], "OWNER_DATA_DELETED", now)
            # A running worker would otherwise write this owner's report, results and evidence after
            # deletion: fence it out. Its spend is unknown, so settle conservatively (never zero).
            for r in self.conn.execute(
                "SELECT job_id FROM jobs WHERE owner_id=? AND state='RUNNING'", (owner_id,)
            ).fetchall():
                self.conn.execute(
                    "UPDATE jobs SET state='CANCELLED', error_code='OWNER_DATA_DELETED', finished_at=?, "
                    "fence=fence+1, lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? AND state='RUNNING'",
                    (iso(now), r["job_id"]),
                )
                self._settle_budget(r["job_id"], actual=None, basis="conservative_full", now=now)
                self._orphan_resources(r["job_id"], now)
                self._audit("job_cancelled", r["job_id"], {"error_code": "OWNER_DATA_DELETED"}, now)
            # Evidence and check results that no report covers (e.g. a crashed job) are owner data too.
            ev = self.conn.execute(
                "SELECT rel_path FROM evidence WHERE deleted_at IS NULL AND "
                "(owner_id=? OR job_id IN (SELECT job_id FROM jobs WHERE owner_id=?))",
                (owner_id, owner_id),
            ).fetchall()
            self.conn.execute(
                "UPDATE evidence SET deleted_at=? WHERE deleted_at IS NULL AND "
                "(owner_id=? OR job_id IN (SELECT job_id FROM jobs WHERE owner_id=?))",
                (iso(now), owner_id, owner_id),
            )
            paths += [r["rel_path"] for r in ev]
            self.conn.execute(
                "DELETE FROM check_results WHERE job_id IN (SELECT job_id FROM jobs WHERE owner_id=?)", (owner_id,)
            )
            self.conn.execute("DELETE FROM scopes WHERE owner_id=?", (owner_id,))
            self.conn.execute("UPDATE reports SET owner_id=? WHERE owner_id=?", (TOMBSTONE_OWNER, owner_id))
            self.conn.execute("UPDATE evidence SET owner_id=? WHERE owner_id=?", (TOMBSTONE_OWNER, owner_id))
            self.conn.execute(
                "UPDATE jobs SET owner_id=?, scope_id='deleted', idempotency_key=job_id, request_hash='deleted' "
                "WHERE owner_id=? AND state NOT IN ('QUEUED','RUNNING')",
                (TOMBSTONE_OWNER, owner_id),
            )
            self.conn.execute("UPDATE budget SET owner_id=? WHERE owner_id=?", (TOMBSTONE_OWNER, owner_id))
            if principal is not None:
                self.conn.execute("DELETE FROM conversations WHERE principal=?", (principal["principal"],))
                # Keep message ids (redeliveries stay deduplicated) but drop who sent them.
                self.conn.execute(
                    "UPDATE chat_dedup SET sender=? WHERE sender=?", (TOMBSTONE_OWNER, principal["principal"])
                )
            # The owner record holds the principal itself: it is personal data, not an aggregate.
            self.conn.execute("DELETE FROM owners WHERE owner_id=?", (owner_id,))
            self._audit("owner_forgotten", None, {"artifacts": len(paths)}, now)
        return paths

    # ------------------------------------------------------------------------------------------
    # provider usage, resources, dedup, conversation state, flags
    # ------------------------------------------------------------------------------------------

    def record_usage(self, u: ProviderUsage) -> None:
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO provider_usage(usage_id, job_id, provider, operation, model, input_tokens, output_tokens, "
                "latency_ms, cost_micro_usd, cost_basis, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (u.usage_id, u.job_id, u.provider, u.operation, u.model, u.input_tokens, u.output_tokens,
                 u.latency_ms, u.cost_micro_usd, u.cost_basis, iso(u.created_at)),
            )

    def usage_for_job(self, job_id: str) -> list[ProviderUsage]:
        rows = self.conn.execute("SELECT * FROM provider_usage WHERE job_id=?", (job_id,)).fetchall()
        return [
            ProviderUsage(
                usage_id=r["usage_id"], job_id=r["job_id"], provider=r["provider"], operation=r["operation"],
                model=r["model"], input_tokens=r["input_tokens"], output_tokens=r["output_tokens"],
                latency_ms=r["latency_ms"], cost_micro_usd=r["cost_micro_usd"], cost_basis=r["cost_basis"],
                created_at=parse_iso(r["created_at"]),  # type: ignore[arg-type]
            )
            for r in rows
        ]

    def register_resource(self, job_id: str, kind: str, ref: str, *, now: datetime) -> str:
        rid = new_id("res")
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO resources(resource_id, job_id, kind, ref, state, created_at) VALUES(?,?,?,?, 'OPEN', ?)",
                (rid, job_id, kind, ref, iso(now)),
            )
        return rid

    def release_resource(self, resource_id: str, *, now: datetime) -> None:
        with tx(self.conn):
            self.conn.execute(
                "UPDATE resources SET state='RELEASED', released_at=? WHERE resource_id=? AND state!='RELEASED'",
                (iso(now), resource_id),
            )

    def _orphan_resources(self, job_id: str, now: datetime) -> None:
        self.conn.execute("UPDATE resources SET state='ORPHANED' WHERE job_id=? AND state='OPEN'", (job_id,))

    def orphaned_resources(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM resources WHERE state='ORPHANED'").fetchall()
        return [dict(r) for r in rows]

    def open_resources(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM resources WHERE state='OPEN'").fetchall()]

    def mark_message_seen(self, msg_id: str, sender: str, *, now: datetime) -> bool:
        """True if this message id is new; False if it was already processed (duplicate delivery)."""
        with tx(self.conn):
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO chat_dedup(msg_id, sender, received_at) VALUES(?,?,?)",
                (msg_id, sender, iso(now)),
            )
            return cur.rowcount == 1

    def get_conversation(self, principal: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT state_json FROM conversations WHERE principal=?", (principal,)).fetchone()
        return json.loads(row["state_json"]) if row else {}

    def put_conversation(self, principal: str, state: dict[str, Any], *, now: datetime) -> None:
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO conversations(principal, state_json, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(principal) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
                (principal, json.dumps(state, sort_keys=True, default=str), iso(now)),
            )

    def set_flag(self, name: str, value: bool, *, now: datetime) -> None:
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO flags(name, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (name, "1" if value else "0", iso(now)),
            )
            self._audit("flag_set", None, {"name": name, "value": value}, now)

    def flag(self, name: str) -> bool:
        return self._flag_on(name)

    def engage_kill_switch(self, *, now: datetime) -> int:
        """Stop admissions and claims, cancel queued jobs and ask running jobs to stop."""
        self.set_flag("kill_switch", True, now=now)
        with tx(self.conn):
            rows = self.conn.execute("SELECT job_id FROM jobs WHERE state='QUEUED'").fetchall()
            for r in rows:
                self._finish_without_run(r["job_id"], JobState.CANCELLED, "KILL_SWITCH", now)
            self.conn.execute("UPDATE jobs SET cancel_requested=1 WHERE state='RUNNING'")
        return len(rows)

    def audit_events(self, job_id: str | None = None) -> list[dict[str, Any]]:
        if job_id:
            rows = self.conn.execute("SELECT * FROM audit WHERE job_id=? ORDER BY seq", (job_id,)).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM audit ORDER BY seq").fetchall()
        return [dict(r) for r in rows]
