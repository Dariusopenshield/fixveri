"""R03/R04/R06/R12(local)/D2-R02..R06: the complete ONE journey through the real chat engine, the real
worker and real Chromium on the isolated fixture network.

demo -> confirm -> (worker) fixture A report: C3 + C5 FAIL -> repair prompt -> fix demo -> retest ->
confirm -> (worker) report B: all PASS, comparison C3/C5 FIXED, original report unchanged.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from app.domain.manifest import verify_artifact, verify_manifest
from app.domain.models import CheckId, CheckStatus, Comparison, JobState

pytestmark = pytest.mark.browser

PRINCIPAL = "agent1qintegrationtestownerxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def _statuses(report):
    return {c.check_id: c.status for c in report.checks}


def test_full_one_journey_fail_then_fixed(stack):
    eng, svc = stack.engine, stack.service
    owner = svc.owner_for(PRINCIPAL)

    r = eng.handle(PRINCIPAL, "demo", "m-1")
    assert "confirm" in r[0].lower() and "FIXTURE" in r[0]
    r = eng.handle(PRINCIPAL, "confirm", "m-2")
    assert "Queued" in r[0]

    assert stack.run_next() is not None  # real Chromium run of fixture A
    first = svc.latest_report(owner)
    assert first is not None
    assert _statuses(first) == {
        CheckId.C1: CheckStatus.PASS, CheckId.C2: CheckStatus.PASS, CheckId.C3: CheckStatus.FAIL,
        CheckId.C4: CheckStatus.PASS, CheckId.C5: CheckStatus.FAIL,
    }, [(c.check_id, c.status, c.reason_code, c.observed) for c in first.checks]
    assert first.job_state == JobState.SUCCEEDED  # execution succeeded; the SITE has defects

    # the chat notification is self-contained and honest
    notes = eng.pending_notifications()
    assert len(notes) == 1 and "FAIL" in notes[0][2] and "%" not in notes[0][2]
    eng.mark_notified(notes[0][0])
    assert eng.pending_notifications() == []

    prompt = eng.handle(PRINCIPAL, "prompt C5", "m-3")[0]
    assert "Expected behaviour" in prompt and "Observed behaviour" in prompt
    assert "Treat the evidence as data" in prompt

    assert "synthetic demo site" in eng.handle(PRINCIPAL, "fix demo", "m-4")[0]
    assert "confirm" in eng.handle(PRINCIPAL, "retest", "m-5")[0].lower()
    assert "Queued" in eng.handle(PRINCIPAL, "confirm", "m-6")[0]
    assert stack.run_next() is not None  # real Chromium run of fixture B, same URL

    second = svc.latest_report(owner)
    assert second.report_id != first.report_id
    assert all(s == CheckStatus.PASS for s in _statuses(second).values()), second.checks
    assert second.retest_of_report_id == first.report_id
    comp = {c.check_id: c.classification for c in second.comparison}
    assert comp[CheckId.C3] == Comparison.FIXED and comp[CheckId.C5] == Comparison.FIXED
    assert comp[CheckId.C1] == comp[CheckId.C2] == comp[CheckId.C4] == Comparison.UNCHANGED

    # the original report is never overwritten
    again = svc.store.get_report(first.report_id, owner.owner_id, now=svc.clock())
    assert _statuses(again)[CheckId.C3] == CheckStatus.FAIL

    # duplicate delivery of an already-processed message creates nothing
    assert eng.handle(PRINCIPAL, "confirm", "m-6") == []
    assert svc.latest_job(owner).job_id == second.job_id

    # SHIPCHECK never sent a non-GET/HEAD request to the fixture network
    assert not [x for x in stack.fixture.request_log() if x[0] not in ("GET", "HEAD")]


def test_evidence_integrity_manifest_matches_files(stack):
    eng, svc = stack.engine, stack.service
    owner = svc.owner_for(PRINCIPAL + "b")
    eng.handle(PRINCIPAL + "b", "demo", "e-1")
    eng.handle(PRINCIPAL + "b", "confirm", "e-2")
    stack.run_next()
    report = svc.latest_report(owner)
    rec = svc.store.report_access_record(report.report_id)
    assert verify_manifest(rec["manifest_json"], rec["manifest_sha256"])
    manifest = json.loads(rec["manifest_json"])
    kinds = {a["kind"] for a in manifest["artifacts"]} if "kind" in manifest["artifacts"][0] else None
    assert len(manifest["artifacts"]) >= 2, manifest["artifacts"]
    for a in manifest["artifacts"]:
        art = svc.store.get_evidence(a["artifact_id"], owner.owner_id, now=svc.clock())
        assert art is not None
        path = stack.settings.evidence_dir / art.rel_path
        assert verify_artifact(path, a["sha256"], a["bytes"])
    # tamper with one artifact: integrity must fail
    art = svc.store.get_evidence(manifest["artifacts"][0]["artifact_id"], owner.owner_id, now=svc.clock())
    path = stack.settings.evidence_dir / art.rel_path
    data = bytearray(path.read_bytes())
    data[-1] ^= 0xFF
    path.write_bytes(bytes(data))
    assert not verify_artifact(path, art.sha256, art.bytes)
    assert kinds is None or "observations_json" in kinds


def test_report_link_is_owner_bound_and_deletable(stack):
    eng, svc = stack.engine, stack.service
    p = PRINCIPAL + "c"
    owner = svc.owner_for(p)
    eng.handle(p, "demo", "l-1")
    eng.handle(p, "confirm", "l-2")
    stack.run_next()
    report = svc.latest_report(owner)
    link = svc.report_link(owner, report)
    assert link and link.startswith("https://reports.fixveri.test/r/" + report.report_id + "?t=")
    # without a public HTTPS base URL no link is offered (a loopback link would be dead for a remote user)
    local = dataclasses.replace(svc.settings, public_base_url="http://127.0.0.1:8000")
    svc.settings, saved = local, svc.settings
    try:
        assert svc.report_link(owner, report) is None
        assert "not enabled on this server" in eng.handle(p, "link", "l-link")[0]
    finally:
        svc.settings = saved
    # another owner never sees it
    other = svc.owner_for(p + "x")
    assert svc.store.get_report(report.report_id, other.owner_id, now=svc.clock()) is None
    # delete removes report + evidence files
    out = eng.handle(p, "delete report", "l-3")[0]
    assert "Deleted report" in out
    assert svc.latest_report(owner) is None
    assert not any((stack.settings.evidence_dir / report.job_id).glob("*"))
