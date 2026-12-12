"""HTML pages for the owner's private report link (Directive M, D02-05/06).

Contract:

- One Jinja2 Environment: FileSystemLoader on app/api/templates, autoescape=True and StrictUndefined,
  so a missing template value is an error and never a silent empty string.
- Pages contain NO JavaScript and load nothing external (no fonts, scripts, stylesheets or CDNs).
  The CSS is inline in base.html. security_headers() lists the headers every page must be served
  with, and its CSP blocks scripts even if markup were ever injected.
- Text from reports, guidance and comparisons is cleaned (control, bidi and surrogate characters),
  length-bounded and then autoescaped. Nothing derived from a report is ever marked safe.
- Statuses appear as text plus colour, never colour alone. Counts are listed separately and never
  combined into one score or percentage.
- Evidence images come only from caller-provided URLs (a same-origin path or an http(s) URL), only
  for artifacts this report references, and never when integrity verification failed.
- render_error_html() shows only the caller's title, message and status. Serving the same
  UNAVAILABLE_* page for expired, deleted, unknown and unauthorised reports reveals nothing about
  whether a report exists.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app.brand import PRODUCT
from app.domain.models import (
    ALL_CHECKS,
    CHECK_TITLES,
    CheckComparison,
    CheckId,
    CheckStatus,
    Guidance,
    GuidanceOrigin,
    Impact,
    Report,
    RunMode,
)
from app.domain.render_text import (
    FIXED_RULE,
    MODE_LABELS,
    RUN_NOTICES,
    check_label,
    clean_text,
    display_classification,
    format_elapsed,
    format_utc,
    guidance_by_check,
    guidance_for,
    iso_utc,
    limitation_items,
    most_actionable,
    no_action_message,
    ordered_checks,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

UNAVAILABLE_TITLE = "Report not available"
UNAVAILABLE_MESSAGE = (
    "This report link cannot be opened. It may have expired or been deleted, or it may belong to "
    f"someone else. Ask the {PRODUCT} agent in ASI:One for a new link."
)
UNAVAILABLE_STATUS = 404

_FIELD_CHARS = 4000
_NOTE_CHARS = 600
_ID_CHARS = 120
_PROMPT_CHARS = 20_000
_CATALOGUE_CHARS = 8000
_URL_CHARS = 2048

_MODE_NOTES: dict[RunMode, str] = {
    RunMode.FIXTURE: f"This run checked a synthetic test site run by {PRODUCT}, not a real website.",
    RunMode.LIVE: "This run checked your verified website, within the scope you approved.",
}

_IMPACT_LABELS: dict[Impact, str] = {
    Impact.BLOCKS_REQUESTED_NAVIGATION: "Blocks the requested navigation",
    Impact.VISUAL_INCONVENIENCE: "Visual inconvenience",
    Impact.UNCERTAIN: "Uncertain",
    Impact.NONE_OBSERVED: "None observed",
}

_ORIGIN_LABELS: dict[GuidanceOrigin, str] = {
    GuidanceOrigin.DETERMINISTIC: "Deterministic template",
    GuidanceOrigin.VALIDATED_MODEL: "Model suggestion, validated by deterministic rules",
}

_CHECK_ORDER: dict[CheckId, int] = {check_id: index for index, check_id in enumerate(ALL_CHECKS)}

_SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store, private",
    "X-Frame-Options": "DENY",
}


@lru_cache(maxsize=1)
def get_environment() -> Environment:
    """The shared Jinja2 environment: FileSystemLoader on TEMPLATES_DIR, autoescape on, StrictUndefined."""
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals["product"] = PRODUCT  # brand.json is the single source of the product name
    return env


def security_headers() -> dict[str, str]:
    """Response headers for every page rendered here (a fresh dict on each call)."""
    return dict(_SECURITY_HEADERS)


def _safe_image_url(url: object) -> str | None:
    """Accept a same-origin absolute path ('/...' but not '//...') or an http(s) URL with a host.
    Reject everything else: javascript: or data: URLs, protocol-relative URLs, backslashes, whitespace
    and control characters."""
    if not isinstance(url, str) or not url or len(url) > _URL_CHARS or "\\" in url:
        return None
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        return None
    if url.startswith("/"):
        return None if url.startswith("//") else url
    parts = urlsplit(url)
    return url if parts.scheme in ("http", "https") and parts.netloc else None


def _referenced_artifact_ids(report: Report) -> list[str]:
    """Artifacts this report references: report.artifact_ids, then check evidence ids, de-duplicated."""
    ids: list[str] = []
    for artifact_id in report.artifact_ids:
        if artifact_id not in ids:
            ids.append(artifact_id)
    for check in ordered_checks(report):
        for evidence_id in check.evidence_ids:
            if evidence_id not in ids:
                ids.append(evidence_id)
    return ids


def _evidence_images(
    report: Report, evidence_urls: Mapping[str, str], integrity_ok: bool
) -> list[dict[str, str]]:
    if not integrity_ok:
        return []
    used_by: dict[str, list[str]] = {}
    for check in ordered_checks(report):
        for evidence_id in check.evidence_ids:
            labels = used_by.setdefault(evidence_id, [])
            if check_label(check.check_id) not in labels:
                labels.append(check_label(check.check_id))
    images: list[dict[str, str]] = []
    for artifact_id in _referenced_artifact_ids(report):
        url = _safe_image_url(evidence_urls.get(artifact_id))
        if url is None:
            continue
        shown_id = clean_text(artifact_id, _ID_CHARS)
        checks = ", ".join(used_by.get(artifact_id, []))
        images.append(
            {
                "artifact_id": artifact_id,
                "anchor": f"evidence-{len(images) + 1}",
                "url": url,
                "alt": f"Screenshot recorded as evidence {shown_id}" + (f", used by {checks}" if checks else ""),
                "caption": f"Evidence {shown_id}" + (f" for {checks}" if checks else ""),
            }
        )
    return images


def _cards(
    report: Report, by_check: Mapping[CheckId, Guidance], anchors: Mapping[str, str]
) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    seen: dict[CheckId, int] = {}
    for check in ordered_checks(report):
        seen[check.check_id] = seen.get(check.check_id, 0) + 1
        anchor = f"check-{check.check_id.value}"
        if seen[check.check_id] > 1:
            anchor += f"-{seen[check.check_id]}"
        record = guidance_for(check, by_check)
        status = check.status
        actionable = status in (CheckStatus.FAIL, CheckStatus.INCONCLUSIVE)
        summary = clean_text(record.plain_language_summary, _FIELD_CHARS) if record else ""
        prompt = ""
        if record is not None and status == CheckStatus.FAIL and record.repair_prompt:
            prompt = clean_text(record.repair_prompt, _PROMPT_CHARS, multiline=True)
        steps = [clean_text(step, _NOTE_CHARS) for step in record.investigation_steps] if record and actionable else []
        cards.append(
            {
                "anchor": anchor,
                "check_id": check.check_id.value,
                "title": CHECK_TITLES[check.check_id],
                "status": status.value,
                "css": status.value.lower(),
                "summary": summary
                or "No plain-language summary is available for this check. Expected and observed values are below.",
                "expected": clean_text(check.expected, _FIELD_CHARS) or "Not recorded",
                "observed": clean_text(check.observed, _FIELD_CHARS) or "Not recorded",
                "impact": _IMPACT_LABELS[record.impact] if record else "",
                "uncertainty": clean_text(record.uncertainty, _NOTE_CHARS) if record else "",
                "steps": [step for step in steps if step],
                "repair_prompt": prompt,
                "retest_condition": clean_text(record.retest_condition, _NOTE_CHARS) if record else "",
                "reason_code": clean_text(check.reason_code, _ID_CHARS),
                "evidence": [
                    {"id": clean_text(evidence_id, _ID_CHARS), "anchor": anchors.get(evidence_id, "")}
                    for evidence_id in check.evidence_ids
                ],
                "evaluated_utc": format_utc(check.evaluated_at),
                "evaluated_iso": iso_utc(check.evaluated_at),
                "duration": format_elapsed(check.duration_ms),
                "evaluator_version": clean_text(check.evaluator_version, _ID_CHARS),
                "scope_fingerprint": clean_text(check.scope_fingerprint, _ID_CHARS),
                "guidance": (
                    f"{_ORIGIN_LABELS[record.origin]}, version {clean_text(record.version, _ID_CHARS)}"
                    if record
                    else "No guidance record"
                ),
                "limitations": [text for text in (clean_text(x, _NOTE_CHARS) for x in check.limitations) if text],
            }
        )
    return cards


def _comparison_rows(rows: Sequence[CheckComparison]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for record in sorted(rows, key=lambda c: _CHECK_ORDER[c.check_id]):
        shown = display_classification(record)
        out.append(
            {
                "label": check_label(record.check_id),
                "before": record.before.value if record.before is not None else "No earlier result",
                "after": record.after.value,
                "result": shown.value,
                "note": (
                    f"recorded as {record.classification.value}, which its statuses do not support"
                    if shown != record.classification
                    else ""
                ),
                "reason": clean_text(record.reason, _NOTE_CHARS),
            }
        )
    return out


def render_report_html(
    report: Report,
    guidance: Sequence[Guidance],
    comparison: Sequence[CheckComparison] | None,
    *,
    evidence_urls: Mapping[str, str],
    integrity_ok: bool,
    catalogue_text: str | None = None,
) -> str:
    """Render the private report page as one self-contained, script-free HTML document.

    The page shows: an explicit FIXTURE or LIVE banner; an integrity line, either "Evidence integrity
    verified (SHA-256)" or, when ``integrity_ok`` is False, a warning, in which case NO evidence
    images are shown; the four counts listed separately with the most actionable check (first FAIL,
    else first INCONCLUSIVE); one card per check in C1..C5 order (title, status as text plus colour,
    plain summary, expected and observed, impact, investigation steps, the repair prompt in a
    readonly textarea for a FAIL only, retest condition and a collapsible technical section); a
    before and after table when comparison rows exist (``comparison``, or ``report.comparison``
    when ``comparison`` is None) with the fixed-only-for-verified-FAIL->PASS rule; the evidence
    images; limitations; the optional ``catalogue_text``; next steps; and UTC timestamps with versions.

    ``evidence_urls`` maps artifact_id to an image URL that the caller has authorised. Only artifacts
    referenced by the report (artifact_ids or a check's evidence_ids) with a safe URL are shown.
    Guidance is used for a check only if it matches the report id and the check's status.
    """
    by_check = guidance_by_check(report, guidance)
    images = _evidence_images(report, evidence_urls, integrity_ok)
    cards = _cards(report, by_check, {image["artifact_id"]: image["anchor"] for image in images})
    rows = comparison if comparison is not None else (report.comparison or ())

    start_here: dict[str, str] | None = None
    target = most_actionable(report)
    if target is not None:
        record = guidance_for(target, by_check)
        summary = clean_text(record.plain_language_summary, _NOTE_CHARS) if record else ""
        anchor = next(card["anchor"] for card in cards if card["check_id"] == target.check_id.value)
        start_here = {
            "anchor": anchor,
            "label": check_label(target.check_id),
            "status": target.status.value,
            "summary": summary,
        }

    counts = report.counts()
    context: dict[str, Any] = {
        "page_title": "Release check report",
        "mode_label": MODE_LABELS[report.mode],
        "mode_note": _MODE_NOTES[report.mode],
        "mode_css": report.mode.value.lower(),
        "target_url": clean_text(report.target_url, _NOTE_CHARS),
        "created_utc": format_utc(report.created_at),
        "created_iso": iso_utc(report.created_at),
        "elapsed": format_elapsed(report.elapsed_ms),
        "integrity_ok": bool(integrity_ok),
        "manifest_prefix": clean_text(report.manifest_sha256 or "")[:12],
        "counts": [
            {"label": status.value, "value": counts[status.value], "css": status.value.lower()}
            for status in CheckStatus
        ],
        "run_notice": RUN_NOTICES.get(report.job_state, ""),
        "start_here": start_here,
        "start_message": no_action_message(report),
        "cards": cards,
        "comparison_rows": _comparison_rows(rows),
        "fixed_rule": FIXED_RULE,
        "has_fail": any(check.status == CheckStatus.FAIL for check in report.checks),
        "images": images,
        "limitations": limitation_items(report, include_check_limitations=False),
        "catalogue_text": clean_text(catalogue_text, _CATALOGUE_CHARS, multiline=True) if catalogue_text else "",
        "report_id": clean_text(report.report_id, _ID_CHARS),
        "job_id": clean_text(report.job_id, _ID_CHARS),
        "job_state": report.job_state.value,
        "retest_of": clean_text(report.retest_of_report_id or "", _ID_CHARS),
        "versions": {
            "app": clean_text(report.app_version, _ID_CHARS),
            "evaluator": clean_text(report.evaluator_version, _ID_CHARS),
            "runner": clean_text(report.runner_version, _ID_CHARS),
            "schema": clean_text(report.report_schema_version, _ID_CHARS),
        },
        "scope_fingerprint": clean_text(report.scope_fingerprint, _ID_CHARS),
    }
    return get_environment().get_template("report.html").render(context)


def render_error_html(title: str, message: str, status: int) -> str:
    """Render a minimal error page for expired, deleted or unauthorised report links.

    Only ``title``, ``message`` and ``status`` appear on the page: no report data, ids or request
    details. Use UNAVAILABLE_TITLE, UNAVAILABLE_MESSAGE and UNAVAILABLE_STATUS (or
    render_unavailable_html) for every one of those cases, so the page never reveals whether a report
    exists. Raises ValueError unless 400 <= status <= 599.
    """
    if isinstance(status, bool) or not isinstance(status, int) or not 400 <= status <= 599:
        raise ValueError("status must be an HTTP error status between 400 and 599")
    shown_title = clean_text(title, 120) or "Error"
    return (
        get_environment()
        .get_template("base.html")
        .render(
            page_title=shown_title,
            error_title=shown_title,
            error_message=clean_text(message, _NOTE_CHARS),
            status=status,
        )
    )


def render_unavailable_html() -> str:
    """The one generic page for expired, deleted, unknown and unauthorised reports (HTTP 404)."""
    return render_error_html(UNAVAILABLE_TITLE, UNAVAILABLE_MESSAGE, UNAVAILABLE_STATUS)
