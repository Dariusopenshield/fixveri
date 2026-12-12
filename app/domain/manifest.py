"""Evidence integrity manifest (Directive 02 AA).

A manifest is one canonical JSON document (``models.canonical_json``: sorted keys, no whitespace)
that binds a report's identifiers, versions and per-check results to the SHA-256 digest and size of
every stored evidence artifact. Its own SHA-256 (``models.sha256_hex`` of the exact text) is stored
next to it.

What a checksum does and does not prove:

- It DETECTS LATER MODIFICATION. If an artifact file or the manifest text changes after it was
  recorded, verification fails.
- It does NOT prove authenticity of collection. It cannot show that the evidence was captured
  honestly, from the claimed website, at the claimed time or by SHIPCHECK. Anyone who can rewrite
  the files and the stored digests together can produce a consistent forgery.
- It is not a blockchain, not a digital signature, not a trusted timestamp and not a certification.

All functions here are deterministic. ``hash_file`` and the ``verify_*`` helpers read files, and
nothing in this module writes to disk.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from app.domain.models import (
    ALL_CHECKS,
    CheckResult,
    EvidenceArtifact,
    Report,
    canonical_json,
    sha256_hex,
)

StrPath = str | os.PathLike[str]

_CHUNK_BYTES = 64 * 1024
_HEX_DIGITS = frozenset("0123456789abcdef")


def _is_sha256_hex(value: object) -> bool:
    """True for a 64-character lowercase hexadecimal string (the format ``sha256_hex`` produces)."""
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX_DIGITS


def _iso_utc(value: datetime) -> str:
    """ISO 8601 in UTC with full precision. A naive datetime is taken to already be UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _check_entry(check: CheckResult) -> dict[str, Any]:
    return {
        "check_id": check.check_id.value,
        "status": check.status.value,
        "reason_code": check.reason_code,
        "expected": check.expected,
        "observed": check.observed,
        "evidence_ids": list(check.evidence_ids),
    }


def _check_sort_key(entry: dict[str, Any]) -> tuple[int, str]:
    # Canonical check order C1..C5; the full entry text breaks ties so input order never matters.
    order = [c.value for c in ALL_CHECKS].index(entry["check_id"])
    return order, canonical_json(entry)


def build_manifest(
    report: Report,
    artifacts: Sequence[EvidenceArtifact],
    *,
    scope_id: str,
    owner_id: str,
) -> tuple[str, str]:
    """Build the integrity manifest for ``report`` and return ``(canonical_json_text, sha256_hex)``.

    The manifest contains: report_id, job_id, owner_id, scope_id, scope_fingerprint, mode,
    app_version, evaluator_version, runner_version, report_schema_version, created_at (ISO 8601 UTC),
    checks (``check_id, status, reason_code, expected, observed, evidence_ids`` in C1..C5 order),
    artifacts (``artifact_id, kind, sha256, bytes`` sorted by artifact_id) and retest_of_report_id.

    ``report.manifest_sha256`` is deliberately excluded so the digest can be stored on the report
    afterwards without changing the manifest. The same inputs always give the same text and digest,
    whatever order the checks or artifacts are passed in.

    Raises ValueError (fail closed) if ``owner_id`` is not the report owner, ``scope_id`` is empty,
    an artifact id repeats, an artifact belongs to another job or owner, or an artifact digest is not
    a lowercase SHA-256 hex string or its size is negative.
    """
    if owner_id != report.owner_id:
        raise ValueError("owner_id does not match the report owner")
    if not scope_id:
        raise ValueError("scope_id is required")
    seen: set[str] = set()
    for artifact in artifacts:
        if artifact.artifact_id in seen:
            raise ValueError(f"duplicate artifact_id {artifact.artifact_id!r}")
        seen.add(artifact.artifact_id)
        if artifact.job_id != report.job_id or artifact.owner_id != owner_id:
            raise ValueError(f"artifact {artifact.artifact_id!r} does not belong to this report's job and owner")
        if not _is_sha256_hex(artifact.sha256):
            raise ValueError(f"artifact {artifact.artifact_id!r} has no valid lowercase SHA-256 digest")
        if artifact.bytes < 0:
            raise ValueError(f"artifact {artifact.artifact_id!r} has a negative size")

    manifest: dict[str, Any] = {
        "report_id": report.report_id,
        "job_id": report.job_id,
        "owner_id": owner_id,
        "scope_id": scope_id,
        "scope_fingerprint": report.scope_fingerprint,
        "mode": report.mode.value,
        "app_version": report.app_version,
        "evaluator_version": report.evaluator_version,
        "runner_version": report.runner_version,
        "report_schema_version": report.report_schema_version,
        "created_at": _iso_utc(report.created_at),
        "checks": sorted((_check_entry(c) for c in report.checks), key=_check_sort_key),
        "artifacts": [
            {"artifact_id": a.artifact_id, "kind": a.kind, "sha256": a.sha256, "bytes": a.bytes}
            for a in sorted(artifacts, key=lambda a: a.artifact_id)
        ],
        "retest_of_report_id": report.retest_of_report_id,
    }
    text = canonical_json(manifest)
    return text, sha256_hex(text)


def hash_file(path: StrPath) -> tuple[str, int]:
    """Stream ``path`` through SHA-256 in 64 KiB chunks; return ``(lowercase hex digest, size in bytes)``.

    The size is the number of bytes actually read. Raises OSError (for example FileNotFoundError)
    if the file cannot be opened or read.
    """
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def verify_artifact(path: StrPath, expected_sha256: str, expected_bytes: int) -> bool:
    """True only if ``path`` is a readable regular file whose size AND SHA-256 both match.

    Returns False, never raises, when the file is missing, unreadable or not a regular file, when
    the size or digest differs, or when the expected values are malformed. Hex case is ignored.
    """
    if not isinstance(expected_sha256, str) or not _is_sha256_hex(expected_sha256.lower()):
        return False
    if isinstance(expected_bytes, bool) or not isinstance(expected_bytes, int) or expected_bytes < 0:
        return False
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_size != expected_bytes:
        return False
    try:
        actual_sha256, actual_bytes = hash_file(path)
    except (OSError, ValueError):
        return False
    return actual_bytes == expected_bytes and hmac.compare_digest(actual_sha256, expected_sha256.lower())


def verify_manifest(manifest_json: str, expected_sha256: str) -> bool:
    """True only if ``manifest_json`` is unmodified: its SHA-256 equals ``expected_sha256`` and the text
    is a canonical JSON object exactly as ``build_manifest`` writes it. Never raises."""
    if not isinstance(manifest_json, str) or not isinstance(expected_sha256, str):
        return False
    expected = expected_sha256.lower()
    if not _is_sha256_hex(expected):
        return False
    try:
        actual = sha256_hex(manifest_json)
    except UnicodeError:
        return False
    if not hmac.compare_digest(actual, expected):
        return False
    try:
        parsed = json.loads(manifest_json)
    except ValueError:
        return False
    return isinstance(parsed, dict) and canonical_json(parsed) == manifest_json


def verify_evidence(
    manifest_json: str,
    expected_sha256: str,
    paths_by_artifact_id: Mapping[str, StrPath],
) -> bool:
    """Verify a report's whole evidence set against its manifest; never raises.

    True only if the manifest verifies (``verify_manifest``), ``paths_by_artifact_id`` names exactly
    the artifacts the manifest lists (none missing, none extra), and every file matches the digest
    and size recorded IN THE MANIFEST. Checking files against the manifest, rather than against
    mutable database rows, means a file and its row cannot be changed together unnoticed. A report
    without artifacts verifies when its manifest does and no paths are given.
    """
    if not verify_manifest(manifest_json, expected_sha256):
        return False
    entries = json.loads(manifest_json).get("artifacts")
    if not isinstance(entries, list):
        return False
    recorded: dict[str, tuple[str, int]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        artifact_id, digest, size = entry.get("artifact_id"), entry.get("sha256"), entry.get("bytes")
        if not isinstance(artifact_id, str) or not isinstance(digest, str) or not isinstance(size, int):
            return False
        if artifact_id in recorded:
            return False
        recorded[artifact_id] = (digest, size)
    if set(recorded) != set(paths_by_artifact_id):
        return False
    return all(
        verify_artifact(paths_by_artifact_id[artifact_id], digest, size)
        for artifact_id, (digest, size) in recorded.items()
    )
