"""Worker loop (Directive E/G/H/R + Directive 02 AA/AB/AC).

claim (fenced) -> heartbeat thread (lease renewal, cancellation, loss detection) -> isolated browser
run -> deterministic C1-C5 evaluation -> evidence files + SHA-256 manifest -> optional retest
comparison -> fenced completion with measured cost reconciliation. A worker that lost its lease
discards its results; it can never overwrite a terminal job.
"""

from __future__ import annotations

import logging
import math
import os
import secrets
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from app.brand import PRODUCT
from app.config import Settings
from app.domain.checks import evaluate, job_outcome
from app.domain.compare import compare
from app.domain.manifest import build_manifest
from app.domain.models import (
    ALL_CHECKS,
    CheckComparison,
    CheckResult,
    Comparison,
    EvidenceArtifact,
    Job,
    JobState,
    ProviderUsage,
    Report,
    RunMode,
    sha256_hex,
    utcnow,
)
from app.storage.repo import Store, new_id
from app.version import APP_VERSION, EVALUATOR_VERSION, REPORT_SCHEMA_VERSION, RUNNER_VERSION
from app.worker.runner import BrowserRunner

log = logging.getLogger("shipcheck.worker")

GLOBAL_LIMITATIONS = (
    "Five narrow checks only: not full QA, security, accessibility, performance or legal-compliance testing.",
    f"Read-only: {PRODUCT} never submits forms, signs up, logs in, pays or changes your site.",
)


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    if os.name != "nt":
        os.chmod(path, 0o600)


class Worker:
    def __init__(
        self,
        store: Store,
        settings: Settings,
        runner: BrowserRunner,
        *,
        worker_id: str | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.store = store
        self.settings = settings
        self.runner = runner
        self.worker_id = worker_id or f"wkr_{secrets.token_hex(4)}"
        self.clock = clock
        self._lock = threading.Lock()  # one sqlite connection shared by the loop + heartbeat thread
        self._last_maintenance: datetime | None = None

    # ------------------------------------------------------------------------------------------

    def maintenance(self) -> dict[str, int]:
        now = self.clock()
        with self._lock:
            recovered = self.store.recover_stale(now=now)
            expired_scopes = self.store.expire_scopes(now=now)
            paths = self.store.expire_retention(now=now)
            orphans = self.store.orphaned_resources()
        removed = self._unlink_evidence(paths)
        killed = 0
        for res in orphans:
            if res["kind"] == "runner_process" and self._kill_if_runner(res["ref"]):
                killed += 1
            with self._lock:
                self.store.release_resource(res["resource_id"], now=now)
        self._last_maintenance = now
        return {"recovered": len(recovered), "expired_scopes": expired_scopes, "evidence_removed": removed,
                "orphans_released": len(orphans), "orphans_killed": killed}

    def _unlink_evidence(self, rel_paths: list[str]) -> int:
        n = 0
        root = self.settings.evidence_dir.resolve()
        for rel in rel_paths:
            p = (root / rel).resolve()
            if root not in p.parents:  # never delete outside the evidence store
                continue
            try:
                p.unlink(missing_ok=True)
                n += 1
            except OSError:
                log.warning("could not delete evidence file %s", rel)
        return n

    @staticmethod
    def _kill_if_runner(pid_text: str) -> bool:
        """Kill an orphaned runner only if the PID still belongs to a SHIPCHECK browser job
        (guards against PID reuse). Only verifiable on Linux (/proc)."""
        try:
            pid = int(pid_text)
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ")
        except (ValueError, OSError):
            return False
        if b"app.worker.browser_job" not in cmdline:
            return False
        try:
            import signal

            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return True
        except OSError:
            return False

    # ------------------------------------------------------------------------------------------

    def tick(self) -> str | None:
        now = self.clock()
        if self._last_maintenance is None or now - self._last_maintenance > timedelta(seconds=10):
            self.maintenance()
        with self._lock:
            job = self.store.claim_next_job(self.worker_id, now=self.clock(), lease_s=self.settings.lease_s,
                                            kill_switch=self.settings.kill_switch)
        if job is None:
            return None
        try:
            self.process(job)
        except Exception:  # noqa: BLE001 - the lease will expire and recovery retries/fails it
            log.exception("job %s crashed in the worker; leaving it to lease recovery", job.job_id)
        return job.job_id

    def run_forever(self, stop: threading.Event, poll_s: float = 1.0) -> None:
        log.info("worker %s started", self.worker_id)
        while not stop.is_set():
            processed = self.tick()
            if processed is None:
                stop.wait(poll_s)

    # ------------------------------------------------------------------------------------------

    def process(self, job: Job) -> bool:
        scope = self.store.get_scope(job.scope_id)
        if scope is None:
            with self._lock:
                return self.store.complete_job(job.job_id, job.fence, state=JobState.FAILED, now=self.clock(),
                                               error_code="SCOPE_MISSING", actual_cost_micro_usd=0)

        flags = {"cancel": False, "lost": False}
        hb_stop = threading.Event()
        interval = max(1.0, self.settings.lease_s / 3)

        def heartbeat_loop() -> None:
            while not hb_stop.wait(interval):
                with self._lock:
                    hb = self.store.heartbeat(job.job_id, job.fence, now=self.clock(), lease_s=self.settings.lease_s)
                if not hb.alive:
                    flags["lost"] = True
                    return
                if hb.cancel_requested:
                    flags["cancel"] = True

        resource_ids: list[str] = []

        def on_spawn(pid: int) -> None:
            with self._lock:
                resource_ids.append(self.store.register_resource(job.job_id, "runner_process", str(pid), now=self.clock()))

        hb = threading.Thread(target=heartbeat_loop, name=f"hb-{job.job_id}", daemon=True)
        hb.start()
        try:
            out = self.runner.run(job, scope, cancel_check=lambda: flags["cancel"] or flags["lost"], on_spawn=on_spawn)
        finally:
            hb_stop.set()
            hb.join(timeout=5)
            for rid in resource_ids:
                with self._lock:
                    self.store.release_resource(rid, now=self.clock())

        if flags["lost"]:
            log.warning("job %s: lease lost (fenced out); discarding results", job.job_id)
            return False

        now = self.clock()
        obs = out.observations
        expires = now + timedelta(days=self.settings.retention_days)
        job_dir_rel = job.job_id
        artifacts: list[EvidenceArtifact] = []
        artifact_ids: dict[str, str] = {}
        written: list[Path] = []

        def add_artifact(kind: str, data: bytes, ext: str) -> None:
            aid = new_id("art")
            rel = f"{job_dir_rel}/{aid}.{ext}"
            path = self.settings.evidence_dir / rel
            _write_private(path, data)
            written.append(path)
            artifacts.append(EvidenceArtifact(
                artifact_id=aid, job_id=job.job_id, owner_id=job.owner_id, kind=kind,  # type: ignore[arg-type]
                rel_path=rel, sha256=sha256_hex(data), bytes=len(data), created_at=now, expires_at=expires,
            ))
            artifact_ids[kind] = aid

        add_artifact("observations_json", obs.model_dump_json(indent=None).encode("utf-8"), "json")
        for kind in ("screenshot_desktop", "screenshot_mobile"):
            if kind in out.screenshots:
                add_artifact(kind, out.screenshots[kind], "png")

        checks: list[CheckResult] = evaluate(
            obs, scope.config, scope_fingerprint=job.scope_fingerprint, now=now, artifact_ids=artifact_ids
        )
        state = job_outcome(obs, checks)

        comparison: tuple[CheckComparison, ...] | None = None
        if job.retest_of_report_id:
            with self._lock:
                before = self.store.get_report(job.retest_of_report_id, job.owner_id, now=now)
            if before is not None:
                comparison = tuple(compare(before, checks, after_fingerprint=job.scope_fingerprint,
                                           after_evaluator_version=EVALUATOR_VERSION))
            else:
                comparison = tuple(
                    CheckComparison(check_id=c.check_id, before=None, after=c.status,
                                    classification=Comparison.NOT_COMPARABLE, reason="ORIGINAL_UNAVAILABLE")
                    for c in checks
                )

        limitations = list(GLOBAL_LIMITATIONS)
        if scope.mode == RunMode.FIXTURE:
            limitations.insert(0, f"FIXTURE run: synthetic {PRODUCT} test site, not a real customer website.")
        blocked = obs.desktop.blocked_request_count if obs.desktop else 0
        if blocked:
            limitations.append(
                f"{blocked} request(s) outside the approved scope were blocked; this can change how the page renders."
            )

        report = Report(
            report_id=new_id("rpt"),
            job_id=job.job_id,
            owner_id=job.owner_id,
            mode=scope.mode,
            job_state=state,
            created_at=now,
            target_url=scope.config.target_url,
            scope_fingerprint=job.scope_fingerprint,
            checks=tuple(checks),
            elapsed_ms=out.elapsed_ms,
            app_version=APP_VERSION,
            evaluator_version=EVALUATOR_VERSION,
            runner_version=RUNNER_VERSION,
            report_schema_version=REPORT_SCHEMA_VERSION,
            retest_of_report_id=job.retest_of_report_id,
            comparison=comparison,
            limitations=tuple(limitations),
            artifact_ids=tuple(a.artifact_id for a in artifacts),
        )
        manifest_json, manifest_sha = build_manifest(report, artifacts, scope_id=scope.scope_id, owner_id=job.owner_id)
        report = report.model_copy(update={"manifest_sha256": manifest_sha})

        # Measured runtime x configured rate. The rate is an ESTIMATE of compute cost (see ECONOMICS).
        cost = int(math.ceil(out.elapsed_ms / 1000 * self.settings.runtime_rate_micro_usd_per_sec))
        error_code = obs.error_code.value if obs.error_code else None
        with self._lock:
            ok = self.store.complete_job(
                job.job_id, job.fence, state=state, now=now, checks=checks, artifacts=artifacts, report=report,
                manifest_json=manifest_json, error_code=error_code, actual_cost_micro_usd=cost,
                elapsed_ms=out.elapsed_ms, retention_days=self.settings.retention_days,
            )
            if ok:
                self.store.record_usage(ProviderUsage(
                    usage_id=new_id("use"), job_id=job.job_id, provider="local-runner", operation="browser_job",
                    model=obs.browser_version, input_tokens=None, output_tokens=None, latency_ms=out.elapsed_ms,
                    cost_micro_usd=cost, cost_basis="list_price_estimate", created_at=now,
                ))
        if not ok:
            for p in written:  # late / fenced-out result: remove what we wrote
                p.unlink(missing_ok=True)
            log.warning("job %s: completion rejected (fenced out); evidence removed", job.job_id)
        return ok


__all__ = ["Worker", "GLOBAL_LIMITATIONS", "ALL_CHECKS"]
