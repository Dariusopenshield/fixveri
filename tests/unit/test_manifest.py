"""Evidence integrity manifest (Directive 02 AA): determinism, tamper detection, fail-closed inputs."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.domain import manifest as manifest_module
from app.domain.manifest import build_manifest, hash_file, verify_artifact, verify_evidence, verify_manifest
from app.domain.models import (
    CheckId,
    CheckResult,
    CheckStatus,
    EvidenceArtifact,
    JobState,
    Report,
    RunMode,
    canonical_json,
    sha256_hex,
)

NOW = datetime(2026, 12, 12, 11, 22, 33, 123456, tzinfo=UTC)
FINGERPRINT = "ab" * 32
STATUSES = {
    CheckId.C1: CheckStatus.PASS,
    CheckId.C2: CheckStatus.PASS,
    CheckId.C3: CheckStatus.INCONCLUSIVE,
    CheckId.C4: CheckStatus.PASS,
    CheckId.C5: CheckStatus.FAIL,
}
MANIFEST_KEYS = {
    "report_id",
    "job_id",
    "owner_id",
    "scope_id",
    "scope_fingerprint",
    "mode",
    "app_version",
    "evaluator_version",
    "runner_version",
    "report_schema_version",
    "created_at",
    "checks",
    "artifacts",
    "retest_of_report_id",
}


def make_check(check_id: CheckId, status: CheckStatus, **overrides: object) -> CheckResult:
    data: dict[str, object] = {
        "check_id": check_id,
        "status": status,
        "expected": f"expected for {check_id.value}",
        "observed": f"observed for {check_id.value}",
        "reason_code": f"{check_id.value}_{status.value}",
        "evidence_ids": (f"art-{check_id.value.lower()}",),
        "evaluated_at": NOW,
        "evaluator_version": "eval-1",
        "scope_fingerprint": FINGERPRINT,
    }
    data.update(overrides)
    return CheckResult(**data)  # type: ignore[arg-type]


def make_report(**overrides: object) -> Report:
    data: dict[str, object] = {
        "report_id": "rep-1",
        "job_id": "job-1",
        "owner_id": "owner-1",
        "mode": RunMode.FIXTURE,
        "job_state": JobState.PARTIAL,
        "created_at": NOW,
        "target_url": "http://127.0.0.1:8765/landing",
        "scope_fingerprint": FINGERPRINT,
        "checks": tuple(make_check(c, s) for c, s in STATUSES.items()),
        "elapsed_ms": 8400,
        "app_version": "0.1.0",
        "evaluator_version": "eval-1",
        "runner_version": "runner-1",
        "report_schema_version": "report-1",
        "artifact_ids": ("art-b", "art-a"),
    }
    data.update(overrides)
    return Report(**data)  # type: ignore[arg-type]


def make_artifact(artifact_id: str, content: bytes, **overrides: object) -> EvidenceArtifact:
    data: dict[str, object] = {
        "artifact_id": artifact_id,
        "job_id": "job-1",
        "owner_id": "owner-1",
        "kind": "screenshot_desktop",
        "rel_path": f"job-1/{artifact_id}.png",
        "sha256": sha256_hex(content),
        "bytes": len(content),
        "created_at": NOW,
        "expires_at": None,
    }
    data.update(overrides)
    return EvidenceArtifact(**data)  # type: ignore[arg-type]


@pytest.fixture
def stored(tmp_path: Path) -> tuple[list[EvidenceArtifact], dict[str, Path]]:
    """Two artifacts written to disk, as the worker would store them."""
    contents = {"art-a": b"\x89PNG desktop screenshot bytes", "art-b": b'{"observations": true}'}
    kinds = {"art-a": "screenshot_desktop", "art-b": "observations_json"}
    artifacts: list[EvidenceArtifact] = []
    paths: dict[str, Path] = {}
    for artifact_id, content in contents.items():
        path = tmp_path / f"{artifact_id}.bin"
        path.write_bytes(content)
        artifacts.append(make_artifact(artifact_id, content, kind=kinds[artifact_id]))
        paths[artifact_id] = path
    return artifacts, paths


def build(report: Report, artifacts: list[EvidenceArtifact], scope_id: str = "scope-1") -> tuple[str, str]:
    return build_manifest(report, artifacts, scope_id=scope_id, owner_id=report.owner_id)


# ----------------------------------------------------------------------------------------------
# build_manifest
# ----------------------------------------------------------------------------------------------


def test_returns_canonical_json_and_its_sha256(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    artifacts, _ = stored
    text, digest = build(make_report(), artifacts)
    assert digest == sha256_hex(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert canonical_json(json.loads(text)) == text


def test_contains_the_required_fields(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    artifacts, _ = stored
    report = make_report(retest_of_report_id="rep-0")
    manifest = json.loads(build(report, artifacts)[0])
    assert set(manifest) == MANIFEST_KEYS
    assert manifest["report_id"] == "rep-1"
    assert manifest["job_id"] == "job-1"
    assert manifest["owner_id"] == "owner-1"
    assert manifest["scope_id"] == "scope-1"
    assert manifest["scope_fingerprint"] == FINGERPRINT
    assert manifest["mode"] == "FIXTURE"
    assert manifest["app_version"] == "0.1.0"
    assert manifest["evaluator_version"] == "eval-1"
    assert manifest["runner_version"] == "runner-1"
    assert manifest["report_schema_version"] == "report-1"
    assert manifest["created_at"] == "2026-12-12T11:22:33.123456+00:00"
    assert manifest["retest_of_report_id"] == "rep-0"
    assert [c["check_id"] for c in manifest["checks"]] == ["C1", "C2", "C3", "C4", "C5"]
    assert manifest["checks"][4] == {
        "check_id": "C5",
        "status": "FAIL",
        "reason_code": "C5_FAIL",
        "expected": "expected for C5",
        "observed": "observed for C5",
        "evidence_ids": ["art-c5"],
    }
    assert manifest["artifacts"][0] == {
        "artifact_id": "art-a",
        "kind": "screenshot_desktop",
        "sha256": artifacts[0].sha256,
        "bytes": artifacts[0].bytes,
    }
    assert "rel_path" not in json.dumps(manifest)  # storage layout is not part of the manifest


def test_same_inputs_give_the_same_text_and_hash(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    artifacts, _ = stored
    first = build(make_report(), artifacts)
    second = build(make_report(), [EvidenceArtifact(**a.model_dump()) for a in artifacts])
    assert first == second


def test_independent_of_input_order_and_key_order(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    artifacts, _ = stored
    report = make_report()
    baseline = build(report, artifacts)

    reordered_checks = report.model_copy(update={"checks": tuple(reversed(report.checks))})
    assert build(reordered_checks, list(reversed(artifacts))) == baseline

    reversed_keys = dict(reversed(list(report.model_dump().items())))
    reversed_keys["checks"] = [dict(reversed(list(c.items()))) for c in reversed_keys["checks"]]
    assert build(Report.model_validate(reversed_keys), artifacts) == baseline

    same_instant_elsewhere = report.model_copy(
        update={"created_at": NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))}
    )
    assert build(same_instant_elsewhere, artifacts) == baseline


def test_keys_are_sorted_at_every_level(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    artifacts, _ = stored
    seen_orders: list[list[str]] = []

    def record(pairs: list[tuple[str, object]]) -> dict[str, object]:
        seen_orders.append([key for key, _ in pairs])
        return dict(pairs)

    json.loads(build(make_report(), artifacts)[0], object_pairs_hook=record)
    assert len(seen_orders) == 1 + 5 + 2  # manifest + five checks + two artifacts
    assert all(keys == sorted(keys) for keys in seen_orders)


def test_artifacts_are_sorted_by_artifact_id() -> None:
    artifacts = [make_artifact(name, name.encode()) for name in ("art-z", "art-a", "art-m")]
    manifest = json.loads(build(make_report(), artifacts)[0])
    assert [a["artifact_id"] for a in manifest["artifacts"]] == ["art-a", "art-m", "art-z"]


@pytest.mark.parametrize(
    "change",
    [
        "observed",
        "expected",
        "status",
        "reason_code",
        "evidence_ids",
        "artifact_sha256",
        "artifact_bytes",
        "scope_id",
        "mode",
        "evaluator_version",
        "retest_of_report_id",
        "created_at",
    ],
)
def test_any_recorded_change_changes_the_hash(
    stored: tuple[list[EvidenceArtifact], dict[str, Path]], change: str
) -> None:
    artifacts, _ = stored
    report = make_report()
    _, baseline = build(report, artifacts)
    scope_id = "scope-1"
    checks = list(report.checks)
    if change in ("observed", "expected", "reason_code"):
        checks[0] = checks[0].model_copy(update={change: "something else"})
    elif change == "status":
        checks[0] = checks[0].model_copy(update={"status": CheckStatus.FAIL})
    elif change == "evidence_ids":
        checks[0] = checks[0].model_copy(update={"evidence_ids": ("art-other",)})
    elif change == "artifact_sha256":
        artifacts = [artifacts[0].model_copy(update={"sha256": "0" * 64}), artifacts[1]]
    elif change == "artifact_bytes":
        artifacts = [artifacts[0].model_copy(update={"bytes": artifacts[0].bytes + 1}), artifacts[1]]
    elif change == "scope_id":
        scope_id = "scope-2"
    elif change == "mode":
        report = report.model_copy(update={"mode": RunMode.LIVE})
    elif change == "evaluator_version":
        report = report.model_copy(update={"evaluator_version": "eval-2"})
    elif change == "retest_of_report_id":
        report = report.model_copy(update={"retest_of_report_id": "rep-0"})
    elif change == "created_at":
        report = report.model_copy(update={"created_at": NOW + timedelta(microseconds=1)})
    report = report.model_copy(update={"checks": tuple(checks)})
    assert build(report, artifacts, scope_id=scope_id)[1] != baseline


def test_manifest_sha256_on_the_report_is_not_part_of_the_manifest(
    stored: tuple[list[EvidenceArtifact], dict[str, Path]],
) -> None:
    artifacts, _ = stored
    report = make_report()
    text, digest = build(report, artifacts)
    stamped = report.model_copy(update={"manifest_sha256": digest})
    assert build(stamped, artifacts) == (text, digest)


def test_report_without_artifacts_builds() -> None:
    text, digest = build(make_report(artifact_ids=()), [])
    assert json.loads(text)["artifacts"] == []
    assert verify_manifest(text, digest)


@pytest.mark.parametrize(
    "case",
    [
        "owner_mismatch",
        "empty_scope",
        "duplicate_artifact",
        "artifact_other_job",
        "artifact_other_owner",
        "uppercase_digest",
        "short_digest",
        "negative_size",
    ],
)
def test_fails_closed_on_inconsistent_input(case: str) -> None:
    report = make_report()
    good = make_artifact("art-a", b"content")
    artifacts = [good]
    owner_id, scope_id = "owner-1", "scope-1"
    if case == "owner_mismatch":
        owner_id = "owner-2"
    elif case == "empty_scope":
        scope_id = ""
    elif case == "duplicate_artifact":
        artifacts = [good, make_artifact("art-a", b"other")]
    elif case == "artifact_other_job":
        artifacts = [make_artifact("art-a", b"content", job_id="job-2")]
    elif case == "artifact_other_owner":
        artifacts = [make_artifact("art-a", b"content", owner_id="owner-2")]
    elif case == "uppercase_digest":
        artifacts = [good.model_copy(update={"sha256": good.sha256.upper()})]
    elif case == "short_digest":
        artifacts = [good.model_copy(update={"sha256": "abc123"})]
    elif case == "negative_size":
        artifacts = [good.model_copy(update={"bytes": -1})]
    with pytest.raises(ValueError):
        build_manifest(report, artifacts, scope_id=scope_id, owner_id=owner_id)


# ----------------------------------------------------------------------------------------------
# hash_file
# ----------------------------------------------------------------------------------------------


def test_hash_file_streams_large_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    content = bytes(range(256)) * 800  # 204800 bytes: more than three 64 KiB chunks
    path = tmp_path / "large.bin"
    path.write_bytes(content)
    assert hash_file(path) == (hashlib.sha256(content).hexdigest(), len(content))
    monkeypatch.setattr(manifest_module, "_CHUNK_BYTES", 7)  # force many tiny reads
    assert hash_file(str(path)) == (hashlib.sha256(content).hexdigest(), len(content))


def test_hash_file_empty_and_missing(tmp_path: Path) -> None:
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    assert hash_file(empty) == (hashlib.sha256(b"").hexdigest(), 0)
    with pytest.raises(FileNotFoundError):
        hash_file(tmp_path / "missing.bin")


# ----------------------------------------------------------------------------------------------
# verify_artifact
# ----------------------------------------------------------------------------------------------


def test_verify_artifact_accepts_intact_file(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    artifacts, paths = stored
    for artifact in artifacts:
        assert verify_artifact(paths[artifact.artifact_id], artifact.sha256, artifact.bytes)
        assert verify_artifact(paths[artifact.artifact_id], artifact.sha256.upper(), artifact.bytes)


def test_verify_artifact_detects_one_modified_byte(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    artifacts, paths = stored
    artifact, path = artifacts[0], paths["art-a"]
    data = bytearray(path.read_bytes())
    data[3] ^= 0x01  # same size, one bit flipped
    path.write_bytes(bytes(data))
    assert path.stat().st_size == artifact.bytes
    assert not verify_artifact(path, artifact.sha256, artifact.bytes)


@pytest.mark.parametrize("change", ["appended", "truncated", "deleted", "directory"])
def test_verify_artifact_detects_size_change_and_missing_file(
    stored: tuple[list[EvidenceArtifact], dict[str, Path]], tmp_path: Path, change: str
) -> None:
    artifacts, paths = stored
    artifact, path = artifacts[0], paths["art-a"]
    if change == "appended":
        path.write_bytes(path.read_bytes() + b"x")
    elif change == "truncated":
        path.write_bytes(path.read_bytes()[:-1])
    elif change == "deleted":
        path.unlink()  # the test's own artifact inside pytest's tmp_path
    elif change == "directory":
        path = tmp_path / "a-directory"
        path.mkdir()
    assert not verify_artifact(path, artifact.sha256, artifact.bytes)


@pytest.mark.parametrize(
    "case",
    ["wrong_digest", "malformed_digest", "none_digest", "empty_digest", "wrong_size", "negative_size", "bool_size"],
)
def test_verify_artifact_rejects_wrong_or_malformed_expectations(
    stored: tuple[list[EvidenceArtifact], dict[str, Path]], case: str
) -> None:
    artifacts, paths = stored
    digest: object = artifacts[0].sha256
    size: object = artifacts[0].bytes
    if case == "wrong_digest":
        digest = "0" * 64
    elif case == "malformed_digest":
        digest = "not-a-digest"
    elif case == "none_digest":
        digest = None
    elif case == "empty_digest":
        digest = ""
    elif case == "wrong_size":
        size = artifacts[0].bytes + 1
    elif case == "negative_size":
        size = -1
    elif case == "bool_size":
        size = True
    assert verify_artifact(paths["art-a"], artifacts[0].sha256, artifacts[0].bytes)  # control: intact
    assert not verify_artifact(paths["art-a"], digest, size)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------------
# verify_manifest
# ----------------------------------------------------------------------------------------------


def test_verify_manifest_accepts_the_original(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    text, digest = build(make_report(), stored[0])
    assert verify_manifest(text, digest)
    assert verify_manifest(text, digest.upper())


def test_verify_manifest_detects_modified_text(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    text, digest = build(make_report(), stored[0])
    assert '"status":"FAIL"' in text
    assert not verify_manifest(text.replace('"status":"FAIL"', '"status":"PASS"'), digest)
    assert not verify_manifest(text[:-1] + " ", digest)
    assert not verify_manifest(text + "\n", digest)


@pytest.mark.parametrize("expected", ["0" * 64, "short", "", "g" * 64])
def test_verify_manifest_rejects_wrong_or_malformed_digest(
    stored: tuple[list[EvidenceArtifact], dict[str, Path]], expected: str
) -> None:
    text, _ = build(make_report(), stored[0])
    assert not verify_manifest(text, expected)


def test_verify_manifest_requires_canonical_json_object(
    stored: tuple[list[EvidenceArtifact], dict[str, Path]],
) -> None:
    text, _ = build(make_report(), stored[0])
    pretty = json.dumps(json.loads(text), indent=2)
    assert not verify_manifest(pretty, sha256_hex(pretty))  # same content, not canonical
    assert not verify_manifest("[]", sha256_hex("[]"))
    assert not verify_manifest("{not json", sha256_hex("{not json"))


def test_verify_manifest_never_raises_on_bad_input() -> None:
    lone_surrogate = "{" + chr(0xD800) + "}"
    assert not verify_manifest(lone_surrogate, "0" * 64)
    assert not verify_manifest(None, "0" * 64)  # type: ignore[arg-type]
    assert not verify_manifest("{}", None)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------------
# verify_evidence (manifest + every file, checked against the manifest's own digests)
# ----------------------------------------------------------------------------------------------


def test_verify_evidence_accepts_intact_set(stored: tuple[list[EvidenceArtifact], dict[str, Path]]) -> None:
    artifacts, paths = stored
    text, digest = build(make_report(), artifacts)
    assert verify_evidence(text, digest, paths)
    assert verify_evidence(*build(make_report(artifact_ids=()), []), {})


def test_verify_evidence_rejects_tampering_and_mismatched_sets(
    stored: tuple[list[EvidenceArtifact], dict[str, Path]], tmp_path: Path
) -> None:
    artifacts, paths = stored
    text, digest = build(make_report(), artifacts)
    assert not verify_evidence(text.replace("observed for C1", "observed for CX"), digest, paths)
    assert not verify_evidence(text, digest, {"art-a": paths["art-a"]})  # one artifact missing
    extra = tmp_path / "extra.bin"
    extra.write_bytes(b"extra")
    assert not verify_evidence(text, digest, {**paths, "art-x": extra})  # unlisted artifact
    paths["art-b"].unlink()  # the test's own artifact inside pytest's tmp_path
    assert not verify_evidence(text, digest, paths)


def test_verify_evidence_catches_a_file_rewritten_together_with_its_row(
    stored: tuple[list[EvidenceArtifact], dict[str, Path]],
) -> None:
    artifacts, paths = stored
    text, digest = build(make_report(), artifacts)
    forged = b"replaced screenshot"
    paths["art-a"].write_bytes(forged)
    # An attacker who also rewrites the database row passes a row-level check...
    assert verify_artifact(paths["art-a"], sha256_hex(forged), len(forged))
    # ...but not the manifest check, which uses the digest recorded in the manifest.
    assert not verify_evidence(text, digest, paths)


def test_docstring_states_what_a_checksum_does_not_prove() -> None:
    doc = " ".join((manifest_module.__doc__ or "").lower().split())
    assert "detects later modification" in doc
    assert "does not prove authenticity of collection" in doc
    assert "not a blockchain" in doc
    assert "not a certification" in doc
