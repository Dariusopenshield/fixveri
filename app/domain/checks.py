"""The five deterministic SHIPCHECK checks (Directive H).

Contract
--------
``evaluate`` turns typed browser observations into exactly five ``CheckResult`` records, ordered
C1..C5. It is a pure function: no I/O, no clock reads (``now`` is injected), no randomness and no
model calls. Models suggest. Deterministic code decides. Evidence proves.

Safety invariants (each one is exercised by ``tests/unit/test_checks.py``):

* A status is derived only from its reason code (``REASON_STATUS``). Exactly five reason codes mean
  PASS, and each of them needs a complete observation.
* A missing observation, missing measurement, unmet prerequisite or blank scope text never yields
  PASS. C2, C3 and C4 require C1 PASS; C5 requires C4 PASS.
* Page content is data, never instructions. Headings and accessible names are only ever compared
  (through ``normalize_text``), so no page text can alter a status. Result strings never echo free
  text from the page (headings, accessible names, unrecognised error strings): they hold our own
  wording, numbers, known error codes and sanitised http(s) URLs without credentials or query
  strings. The raw observations stay available through the evidence artifacts.
* Reason codes are part of the evaluator contract: changing a predicate, a tolerance or a code
  requires bumping ``app.version.EVALUATOR_VERSION``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from urllib.parse import urlsplit, urlunsplit

from app.domain.models import (
    ALL_CHECKS,
    CheckId,
    CheckResult,
    CheckStatus,
    DestinationObservation,
    JobState,
    PageObservation,
    RunnerErrorCode,
    RunObservations,
    ScopeConfig,
    normalize_text,
)
from app.version import EVALUATOR_VERSION

CHECK_LIMITATIONS: dict[CheckId, str] = {
    CheckId.C1: "One request from our test location at one moment; not an uptime or performance measurement.",
    CheckId.C2: "Matches the heading text you provided; does not judge content quality or design.",
    CheckId.C3: "Narrow heuristic: horizontal overflow at one 390x844 mobile viewport. Not a full responsive-design or accessibility audit.",
    CheckId.C4: "Looks for a visible link with your exact accessible name on the 1280x800 desktop layout.",
    CheckId.C5: "Loads the approved destination with a read-only GET. Does not submit forms, sign up, log in or complete checkout.",
}


class ReasonCode(StrEnum):
    """Every reason code the evaluator can emit. Stored on ``CheckResult.reason_code`` as a plain str."""

    # Shared by several checks.
    NO_OBSERVATION = "NO_OBSERVATION"
    INVALID_SCOPE = "INVALID_SCOPE"  # scope text is blank after normalize_text: nothing to match
    PREREQUISITE_C1 = "PREREQUISITE_C1"
    PREREQUISITE_C4 = "PREREQUISITE_C4"
    BLOCKED_BY_POLICY = "BLOCKED_BY_POLICY"
    NAVIGATION_TIMEOUT = "NAVIGATION_TIMEOUT"
    UNREACHABLE = "UNREACHABLE"
    TOO_MANY_REDIRECTS = "TOO_MANY_REDIRECTS"
    NAVIGATION_ERROR = "NAVIGATION_ERROR"
    REDIRECT_OUT_OF_SCOPE = "REDIRECT_OUT_OF_SCOPE"
    NO_STATUS = "NO_STATUS"
    # C1 reachability.
    OK = "OK"
    HTTP_ERROR_STATUS = "HTTP_ERROR_STATUS"
    # C2 primary content.
    HEADING_VISIBLE = "HEADING_VISIBLE"
    TEXT_VISIBLE_NOT_HEADING = "TEXT_VISIBLE_NOT_HEADING"
    HEADING_NOT_VISIBLE = "HEADING_NOT_VISIBLE"
    # C3 mobile fit.
    MOBILE_NAVIGATION_FAILED = "MOBILE_NAVIGATION_FAILED"
    MOBILE_PAGE_NOT_LOADED = "MOBILE_PAGE_NOT_LOADED"
    NO_MEASUREMENT = "NO_MEASUREMENT"
    WITHIN_TOLERANCE = "WITHIN_TOLERANCE"
    HORIZONTAL_OVERFLOW = "HORIZONTAL_OVERFLOW"
    # C4 call-to-action presence.
    CTA_NOT_FOUND = "CTA_NOT_FOUND"
    CTA_NOT_VISIBLE = "CTA_NOT_VISIBLE"
    CTA_NOT_A_LINK = "CTA_NOT_A_LINK"
    CTA_AMBIGUOUS = "CTA_AMBIGUOUS"
    CTA_FOUND = "CTA_FOUND"
    CTA_HREF_NOT_APPROVED = "CTA_HREF_NOT_APPROVED"
    # C5 call-to-action destination.
    DESTINATION_OK = "DESTINATION_OK"
    DESTINATION_HTTP_ERROR = "DESTINATION_HTTP_ERROR"


_R = ReasonCode
_PASS, _FAIL = CheckStatus.PASS, CheckStatus.FAIL
_INCONCLUSIVE, _SKIPPED = CheckStatus.INCONCLUSIVE, CheckStatus.SKIPPED

# The single source of truth for statuses: a branch picks a reason, the reason fixes the status.
REASON_STATUS: dict[ReasonCode, CheckStatus] = {
    _R.OK: _PASS,
    _R.HEADING_VISIBLE: _PASS,
    _R.WITHIN_TOLERANCE: _PASS,
    _R.CTA_FOUND: _PASS,
    _R.DESTINATION_OK: _PASS,
    _R.UNREACHABLE: _FAIL,
    _R.TOO_MANY_REDIRECTS: _FAIL,
    _R.HTTP_ERROR_STATUS: _FAIL,
    _R.HEADING_NOT_VISIBLE: _FAIL,
    _R.HORIZONTAL_OVERFLOW: _FAIL,
    _R.CTA_NOT_FOUND: _FAIL,
    _R.CTA_NOT_VISIBLE: _FAIL,
    _R.CTA_NOT_A_LINK: _FAIL,
    _R.CTA_HREF_NOT_APPROVED: _FAIL,
    _R.DESTINATION_HTTP_ERROR: _FAIL,
    _R.NO_OBSERVATION: _INCONCLUSIVE,
    _R.INVALID_SCOPE: _INCONCLUSIVE,
    _R.BLOCKED_BY_POLICY: _INCONCLUSIVE,
    _R.NAVIGATION_TIMEOUT: _INCONCLUSIVE,
    _R.NAVIGATION_ERROR: _INCONCLUSIVE,
    _R.REDIRECT_OUT_OF_SCOPE: _INCONCLUSIVE,
    _R.NO_STATUS: _INCONCLUSIVE,
    _R.TEXT_VISIBLE_NOT_HEADING: _INCONCLUSIVE,
    _R.MOBILE_NAVIGATION_FAILED: _INCONCLUSIVE,
    _R.NO_MEASUREMENT: _INCONCLUSIVE,
    _R.CTA_AMBIGUOUS: _INCONCLUSIVE,
    _R.PREREQUISITE_C1: _SKIPPED,
    _R.PREREQUISITE_C4: _SKIPPED,
    _R.MOBILE_PAGE_NOT_LOADED: _SKIPPED,
}

_LOAD_REASONS: frozenset[ReasonCode] = frozenset(
    {
        _R.NO_OBSERVATION,
        _R.BLOCKED_BY_POLICY,
        _R.NAVIGATION_TIMEOUT,
        _R.UNREACHABLE,
        _R.TOO_MANY_REDIRECTS,
        _R.NAVIGATION_ERROR,
        _R.REDIRECT_OUT_OF_SCOPE,
        _R.NO_STATUS,
    }
)

# Which reason codes each check may emit (guidance templates must cover every pair).
CHECK_REASON_CODES: dict[CheckId, frozenset[ReasonCode]] = {
    CheckId.C1: _LOAD_REASONS | {_R.OK, _R.HTTP_ERROR_STATUS},
    CheckId.C2: frozenset(
        {
            _R.PREREQUISITE_C1,
            _R.INVALID_SCOPE,
            _R.HEADING_VISIBLE,
            _R.TEXT_VISIBLE_NOT_HEADING,
            _R.HEADING_NOT_VISIBLE,
            _R.NO_OBSERVATION,
        }
    ),
    CheckId.C3: frozenset(
        {
            _R.PREREQUISITE_C1,
            _R.NO_OBSERVATION,
            _R.MOBILE_NAVIGATION_FAILED,
            _R.MOBILE_PAGE_NOT_LOADED,
            _R.NO_MEASUREMENT,
            _R.WITHIN_TOLERANCE,
            _R.HORIZONTAL_OVERFLOW,
        }
    ),
    CheckId.C4: frozenset(
        {
            _R.PREREQUISITE_C1,
            _R.INVALID_SCOPE,
            _R.CTA_NOT_FOUND,
            _R.CTA_NOT_VISIBLE,
            _R.CTA_NOT_A_LINK,
            _R.CTA_AMBIGUOUS,
            _R.CTA_FOUND,
            _R.CTA_HREF_NOT_APPROVED,
        }
    ),
    CheckId.C5: _LOAD_REASONS | {_R.PREREQUISITE_C4, _R.DESTINATION_OK, _R.DESTINATION_HTTP_ERROR},
}

# Evidence kinds cited by each check, in citation order (absent kinds are skipped).
_EVIDENCE_KINDS: dict[CheckId, tuple[str, ...]] = {
    CheckId.C1: ("observations_json", "screenshot_desktop"),
    CheckId.C2: ("observations_json", "screenshot_desktop"),
    CheckId.C3: ("observations_json", "screenshot_mobile"),
    CheckId.C4: ("observations_json", "screenshot_desktop"),
    CheckId.C5: ("observations_json",),
}

_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
_UNREACHABLE_ERRORS: frozenset[str] = frozenset({"CONNECTION_FAILED", "DNS_FAILED", "TLS_ERROR"})
_KNOWN_NAVIGATION_ERRORS: frozenset[str] = _UNREACHABLE_ERRORS | {
    "BLOCKED_BY_POLICY",
    "NAV_TIMEOUT",
    "TOO_MANY_REDIRECTS",
}
_DETERMINED: frozenset[CheckStatus] = frozenset({CheckStatus.PASS, CheckStatus.FAIL})
_MAX_SHOWN_CHARS = 120
_MAX_SCOPE_TEXT_CHARS = 200
_NOT_CHECKED_C1 = "not checked because the reachability check (C1) did not pass"
_NOT_CHECKED_C4 = "not checked because the call-to-action check (C4) did not pass"


@dataclass(frozen=True, slots=True)
class _Verdict:
    """A reason code plus the short observed string. The status always comes from REASON_STATUS."""

    reason: ReasonCode
    observed: str


# ----------------------------------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------------------------------


def evaluate(
    obs: RunObservations,
    scope: ScopeConfig,
    *,
    scope_fingerprint: str,
    now: datetime,
    artifact_ids: Mapping[str, str] | None = None,
) -> list[CheckResult]:
    """Evaluate C1..C5 for one run; always returns exactly five results ordered C1..C5.

    Every result carries ``evaluator_version=EVALUATOR_VERSION``, the given ``scope_fingerprint``,
    ``evaluated_at=now``, short human-readable ``expected``/``observed`` strings and its entry of
    ``CHECK_LIMITATIONS``. ``artifact_ids`` maps an evidence kind (``observations_json``,
    ``screenshot_desktop``, ``screenshot_mobile``) to an artifact id: C1, C2 and C4 cite the
    observations and the desktop screenshot, C3 the observations and the mobile screenshot, C5 the
    observations only. Kinds that are absent (or empty) are skipped.
    """
    allowed = _allowed_hosts(scope)
    c1 = _check_reachability(obs.desktop, allowed)
    c1_passed = _passed(c1)
    c4 = _check_cta_presence(obs.desktop, scope, c1_passed=c1_passed)
    verdicts: dict[CheckId, _Verdict] = {
        CheckId.C1: c1,
        CheckId.C2: _check_primary_content(obs.desktop, scope, c1_passed=c1_passed),
        CheckId.C3: _check_mobile_fit(obs.mobile, scope, c1_passed=c1_passed),
        CheckId.C4: c4,
        CheckId.C5: _check_cta_destination(obs.destination, allowed, c4_passed=_passed(c4)),
    }
    expected = _expected_texts(scope)
    evidence = artifact_ids or {}
    return [
        CheckResult(
            check_id=check_id,
            status=REASON_STATUS[verdicts[check_id].reason],
            expected=expected[check_id],
            observed=verdicts[check_id].observed,
            reason_code=verdicts[check_id].reason.value,
            evidence_ids=tuple(evidence[kind] for kind in _EVIDENCE_KINDS[check_id] if evidence.get(kind)),
            evaluated_at=now,
            evaluator_version=EVALUATOR_VERSION,
            scope_fingerprint=scope_fingerprint,
            limitations=(CHECK_LIMITATIONS[check_id],),
        )
        for check_id in ALL_CHECKS
    ]


def job_outcome(obs: RunObservations, checks: Sequence[CheckResult]) -> JobState:
    """Terminal job state of a finished run.

    CANCELLED if the runner reports ``CANCELLED``; FAILED if the engine produced no desktop
    observation and reported an error; otherwise SUCCEEDED only when the list holds each of C1..C5
    exactly once and every status is PASS or FAIL, else PARTIAL. SUCCEEDED means "fully determined",
    not "the site passed". An incomplete or duplicated check list is never SUCCEEDED.
    """
    if obs.error_code == RunnerErrorCode.CANCELLED:
        return JobState.CANCELLED
    if obs.desktop is None and obs.error_code is not None:
        return JobState.FAILED
    complete = len(checks) == len(ALL_CHECKS) and {c.check_id for c in checks} == set(ALL_CHECKS)
    if complete and all(c.status in _DETERMINED for c in checks):
        return JobState.SUCCEEDED
    return JobState.PARTIAL


def normalize_url(url: str) -> str:
    """Canonical form used to compare URLs (CTA href vs approved destination, CTA ambiguity).

    Lower-cases scheme and host, drops the default port (80 for http, 443 for https) and the
    fragment, turns an empty path into ``/``, strips ONE trailing slash unless the path is ``/``,
    and keeps the query string and any userinfo verbatim (a credentialed link never equals a clean
    one). Never raises: an unparseable URL is returned without surrounding whitespace, otherwise
    unchanged.
    """
    raw = url.strip()
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return raw
    scheme = parts.scheme.lower()
    netloc = ""
    if parts.netloc:
        userinfo, at, _ = parts.netloc.rpartition("@")
        netloc = f"{userinfo}{at}{_bracketed(parts.hostname or '')}"
        if port is not None and port != _DEFAULT_PORTS.get(scheme):
            netloc = f"{netloc}:{port}"
    path = parts.path
    if parts.netloc and not path:
        path = "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urlunsplit((scheme, netloc, path, parts.query, ""))


# ----------------------------------------------------------------------------------------------
# The five checks
# ----------------------------------------------------------------------------------------------


def _check_reachability(desktop: PageObservation | None, allowed: frozenset[str]) -> _Verdict:
    """C1: the desktop page loads with HTTP 2xx on an approved host."""
    if desktop is None:
        return _Verdict(_R.NO_OBSERVATION, "no desktop page observation was recorded")
    return _load_verdict(
        subject="page",
        navigation_error=desktop.navigation_error,
        final_url=desktop.final_url,
        status=desktop.status,
        allowed=allowed,
        ok=_R.OK,
        http_error=_R.HTTP_ERROR_STATUS,
    )


def _check_primary_content(desktop: PageObservation | None, scope: ScopeConfig, *, c1_passed: bool) -> _Verdict:
    """C2: a visible heading equals, or contains as a whole-word phrase, the approved heading."""
    if not c1_passed or desktop is None:  # C1 PASS implies a desktop observation
        return _Verdict(_R.PREREQUISITE_C1, _NOT_CHECKED_C1)
    expected = normalize_text(scope.expected_heading)
    if not expected:
        return _Verdict(_R.INVALID_SCOPE, "the approved heading text is blank, so there is nothing to match")
    # Lookarounds instead of \b so phrases that start or end with punctuation still match whole-word.
    phrase = re.compile(rf"(?<!\w){re.escape(expected)}(?!\w)")
    for heading in desktop.visible_headings:
        text = normalize_text(heading)
        if text == expected or phrase.search(text):
            return _Verdict(_R.HEADING_VISIBLE, "a visible heading contains the approved text")
    headings = _count(len(desktop.visible_headings), "visible heading")
    if desktop.expected_text_visible is True:
        return _Verdict(
            _R.TEXT_VISIBLE_NOT_HEADING,
            f"the approved text is visible on the page but not in a heading ({headings} checked)",
        )
    if desktop.expected_text_visible is False:
        return _Verdict(
            _R.HEADING_NOT_VISIBLE, f"the approved text is not visible on the page ({headings} checked)"
        )
    return _Verdict(
        _R.NO_OBSERVATION,
        f"no visible heading matched ({headings} checked) and the rest of the page text was not measured",
    )


def _check_mobile_fit(mobile: PageObservation | None, scope: ScopeConfig, *, c1_passed: bool) -> _Verdict:
    """C3: horizontal overflow at the mobile viewport stays within the scope tolerance."""
    if not c1_passed:
        return _Verdict(_R.PREREQUISITE_C1, _NOT_CHECKED_C1)
    if mobile is None:
        return _Verdict(_R.NO_OBSERVATION, "no mobile page observation was recorded")
    if mobile.navigation_error is not None:
        return _Verdict(
            _R.MOBILE_NAVIGATION_FAILED,
            f"the mobile page failed to load ({_known_error_code(mobile.navigation_error)})",
        )
    if mobile.status is None:
        return _Verdict(_R.MOBILE_PAGE_NOT_LOADED, "the mobile page returned no HTTP status")
    if not _is_2xx(mobile.status):
        return _Verdict(_R.MOBILE_PAGE_NOT_LOADED, f"the mobile page returned HTTP {mobile.status}")
    scroll, client = mobile.document_scroll_width, mobile.viewport_client_width
    # A zero or negative width is not a real layout measurement, so it is treated as missing.
    if scroll is None or client is None or scroll <= 0 or client <= 0:
        return _Verdict(_R.NO_MEASUREMENT, "the page width on the mobile screen was not measured")
    tolerance = scope.mobile_overflow_tolerance_px
    overflow = scroll - client
    wider = f"page is {overflow} px wider than the {client} px screen (tolerance {tolerance} px)"
    if overflow <= tolerance:
        fits = f"page fits the {client} px screen (tolerance {tolerance} px)"
        return _Verdict(_R.WITHIN_TOLERANCE, wider if overflow > 0 else fits)
    return _Verdict(_R.HORIZONTAL_OVERFLOW, wider)


def _check_cta_presence(desktop: PageObservation | None, scope: ScopeConfig, *, c1_passed: bool) -> _Verdict:
    """C4: exactly one visible destination is linked under the approved accessible name, and it is approved."""
    if not c1_passed or desktop is None:  # C1 PASS implies a desktop observation
        return _Verdict(_R.PREREQUISITE_C1, _NOT_CHECKED_C1)
    wanted = normalize_text(scope.cta_name)
    if not wanted:
        return _Verdict(_R.INVALID_SCOPE, "the approved call-to-action name is blank, so there is nothing to match")
    matches = [c for c in desktop.cta_candidates if normalize_text(c.name) == wanted]
    visible = [c for c in matches if c.visible]
    if not visible:
        if matches:
            return _Verdict(
                _R.CTA_NOT_VISIBLE,
                "an element with the approved name exists but is not visible on the desktop layout",
            )
        return _Verdict(_R.CTA_NOT_FOUND, "no link or button with the approved name was found on the desktop layout")
    hrefs = [c.href for c in visible if c.role == "link" and c.href is not None]
    if not hrefs:
        kind = "a button" if any(c.role == "button" for c in visible) else "another kind of element"
        return _Verdict(
            _R.CTA_NOT_A_LINK,
            f"an element with the approved name is visible but it is {kind}, not a link with a destination",
        )
    distinct = {normalize_url(href) for href in hrefs}
    if len(distinct) > 1:
        return _Verdict(
            _R.CTA_AMBIGUOUS,
            f"{len(hrefs)} visible links with the approved name point to {len(distinct)} different destinations",
        )
    shown = _display_url(hrefs[0])
    if distinct == {normalize_url(scope.cta_destination)}:
        return _Verdict(_R.CTA_FOUND, f"a visible link with the approved name points to {shown}")
    return _Verdict(
        _R.CTA_HREF_NOT_APPROVED,
        f"the visible link with the approved name points to {shown}, not the approved destination",
    )


def _check_cta_destination(
    destination: DestinationObservation | None, allowed: frozenset[str], *, c4_passed: bool
) -> _Verdict:
    """C5: the approved destination loads with HTTP 2xx on an approved host."""
    if not c4_passed:
        return _Verdict(_R.PREREQUISITE_C4, _NOT_CHECKED_C4)
    if destination is None:
        return _Verdict(_R.NO_OBSERVATION, "no destination page observation was recorded")
    return _load_verdict(
        subject="destination page",
        navigation_error=destination.navigation_error,
        final_url=destination.final_url,
        status=destination.status,
        allowed=allowed,
        ok=_R.DESTINATION_OK,
        http_error=_R.DESTINATION_HTTP_ERROR,
    )


# ----------------------------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------------------------


def _load_verdict(
    *,
    subject: str,
    navigation_error: str | None,
    final_url: str | None,
    status: int | None,
    allowed: frozenset[str],
    ok: ReasonCode,
    http_error: ReasonCode,
) -> _Verdict:
    """Shared C1/C5 decision for one navigation: error, final URL, host scope, then HTTP status."""
    if navigation_error is not None:  # any recorded error (even an empty string) beats a status
        return _navigation_error_verdict(subject, navigation_error)
    if final_url is None:
        return _Verdict(_R.NO_OBSERVATION, f"the {subject} has no recorded final URL")
    host = _host_of(final_url)
    if host is None or host not in allowed:
        return _Verdict(
            _R.REDIRECT_OUT_OF_SCOPE,
            f"the {subject} ended on a host outside the approved hosts, which we do not follow",
        )
    if status is None:
        return _Verdict(_R.NO_STATUS, f"the {subject} returned no HTTP status")
    return _Verdict(ok if _is_2xx(status) else http_error, f"HTTP {status}")


def _navigation_error_verdict(subject: str, code: str) -> _Verdict:
    """Map a runner navigation_error code to its reason; identical for C1 and C5."""
    if code == "BLOCKED_BY_POLICY":
        return _Verdict(_R.BLOCKED_BY_POLICY, f"the {subject} was blocked by the safety policy and not loaded")
    if code == "NAV_TIMEOUT":
        return _Verdict(_R.NAVIGATION_TIMEOUT, f"the {subject} did not finish loading within the time limit")
    if code in _UNREACHABLE_ERRORS:
        return _Verdict(_R.UNREACHABLE, f"the {subject} could not be reached ({code})")
    if code == "TOO_MANY_REDIRECTS":
        return _Verdict(_R.TOO_MANY_REDIRECTS, f"the {subject} redirected too many times")
    return _Verdict(_R.NAVIGATION_ERROR, f"the {subject} failed to load (unrecognised navigation error)")


def _passed(verdict: _Verdict) -> bool:
    return REASON_STATUS[verdict.reason] is CheckStatus.PASS


def _is_2xx(status: int) -> bool:
    return 200 <= status <= 299


def _allowed_hosts(scope: ScopeConfig) -> frozenset[str]:
    """Approved hostnames, lower-cased (bare hostnames; ports are not part of the comparison)."""
    return frozenset(host.strip().lower() for host in scope.allowed_hosts if host.strip())


def _host_of(url: str) -> str | None:
    """Lower-cased hostname of ``url``, or None when it has none or cannot be parsed."""
    try:
        return urlsplit(url.strip()).hostname
    except ValueError:
        return None


def _bracketed(host: str) -> str:
    """Re-add the brackets urllib strips from IPv6 literals."""
    return f"[{host}]" if ":" in host else host


def _known_error_code(code: str) -> str:
    """Echo a navigation error code only when it is one of the runner's known codes."""
    return code if code in _KNOWN_NAVIGATION_ERRORS else "unrecognised navigation error"


def _display_url(url: str) -> str:
    """Render a URL for a result string: http(s) only, no credentials, fragment or query string."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return "an unparseable address"
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return "a non-web address (not http or https)"
    host = _bracketed(parts.hostname)
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    shown = _clip(f"{scheme}://{host}{parts.path or '/'}")
    return f"{shown} (query string hidden)" if parts.query else shown


def _clip(text: str, limit: int = _MAX_SHOWN_CHARS) -> str:
    """Bound a display string and replace non-printable characters."""
    printable = "".join(ch if ch.isprintable() else "?" for ch in text)
    return printable if len(printable) <= limit else f"{printable[: limit - 3]}..."


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _expected_texts(scope: ScopeConfig) -> dict[CheckId, str]:
    """Expected strings, built only from the owner-approved scope."""
    heading = _clip(" ".join(scope.expected_heading.split()), _MAX_SCOPE_TEXT_CHARS)
    cta_name = _clip(" ".join(scope.cta_name.split()), _MAX_SCOPE_TEXT_CHARS)
    target = _display_url(scope.target_url)
    destination = _display_url(scope.cta_destination)
    desktop_w, desktop_h = scope.desktop_viewport
    mobile_w, mobile_h = scope.mobile_viewport
    tolerance = scope.mobile_overflow_tolerance_px
    return {
        CheckId.C1: f"{target} loads with an HTTP 2xx status on an approved host",
        CheckId.C2: f"a visible heading contains '{heading}' on the {desktop_w}x{desktop_h} desktop layout",
        CheckId.C3: f"no horizontal overflow beyond {tolerance} px on the {mobile_w}x{mobile_h} mobile viewport",
        CheckId.C4: f"a visible link named '{cta_name}' that points to {destination}",
        CheckId.C5: f"{destination} loads with an HTTP 2xx status on an approved host",
    }
