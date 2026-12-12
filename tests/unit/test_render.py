"""Report presentation: ASI:One chat text (app.domain.render_text) and the private HTML page (app.api.render)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from html import unescape
from html.parser import HTMLParser

import pytest
from jinja2 import StrictUndefined
from jinja2.exceptions import UndefinedError

from app.api.render import (
    TEMPLATES_DIR,
    UNAVAILABLE_MESSAGE,
    UNAVAILABLE_STATUS,
    UNAVAILABLE_TITLE,
    get_environment,
    render_error_html,
    render_report_html,
    render_unavailable_html,
    security_headers,
)
from app.domain.models import (
    ALL_CHECKS,
    CheckComparison,
    CheckId,
    CheckResult,
    CheckStatus,
    Comparison,
    Guidance,
    GuidanceOrigin,
    Impact,
    JobState,
    Report,
    RunMode,
)
from app.domain.render_text import (
    ELLIPSIS,
    FIXED_RULE,
    MAX_PROMPT_CHARS,
    MAX_SUMMARY_CHARS,
    MODE_LABELS,
    SCOPE_LIMITATION,
    format_elapsed,
    render_comparison,
    render_repair_prompt,
    render_report_summary,
)

C1, C2, C3, C4, C5 = ALL_CHECKS
PASS, FAIL, INCONCLUSIVE, SKIPPED = (
    CheckStatus.PASS,
    CheckStatus.FAIL,
    CheckStatus.INCONCLUSIVE,
    CheckStatus.SKIPPED,
)
NOW = datetime(2026, 12, 12, 11, 22, 33, tzinfo=UTC)
FINGERPRINT = "0123456789abcdef" * 4
LINK = "https://shipcheck.example/r/tok_abc123"
DEFAULT_STATUSES = {C1: PASS, C2: PASS, C3: INCONCLUSIVE, C4: PASS, C5: FAIL}

SCRIPT = "<script>alert(1)</script>"
DQUOTE = 'x" onmouseover="alert(1)'
SQUOTE = "y' onfocus='alert(2)"
MARKDOWN_ATTACK = (
    "```\n# Owned heading\n> quoted text\n<img src=x onerror=alert(1)> "
    "[click](https://evil.example/) ![pixel](https://evil.example/p.png) `tick` \\`escaped`"
)


# ----------------------------------------------------------------------------------------------
# Builders
# ----------------------------------------------------------------------------------------------


def make_report(
    statuses: dict[CheckId, CheckStatus] | None = None,
    *,
    mode: RunMode = RunMode.LIVE,
    check_overrides: dict[str, object] | None = None,
    **overrides: object,
) -> Report:
    checks = []
    for check_id, status in (statuses or DEFAULT_STATUSES).items():
        data: dict[str, object] = {
            "check_id": check_id,
            "status": status,
            "expected": f"Expected value for {check_id.value}",
            "observed": f"Observed value for {check_id.value}",
            "reason_code": f"{check_id.value}_{status.value}_CODE",
            "evidence_ids": (f"art-{check_id.value.lower()}",),
            "duration_ms": 1200,
            "evaluated_at": NOW,
            "evaluator_version": "eval-1",
            "scope_fingerprint": FINGERPRINT,
        }
        data.update(check_overrides or {})
        checks.append(CheckResult(**data))  # type: ignore[arg-type]
    report: dict[str, object] = {
        "report_id": "rep-1",
        "job_id": "job-1",
        "owner_id": "owner-1",
        "mode": mode,
        "job_state": JobState.PARTIAL,
        "created_at": NOW,
        "target_url": "https://shop.example/landing",
        "scope_fingerprint": FINGERPRINT,
        "checks": tuple(checks),
        "elapsed_ms": 8400,
        "app_version": "0.1.0",
        "evaluator_version": "eval-1",
        "runner_version": "runner-1",
        "report_schema_version": "report-1",
        "artifact_ids": ("art-shot",),
        "limitations": ("Only the approved page was visited.",),
    }
    report.update(overrides)
    return Report(**report)  # type: ignore[arg-type]


def make_guidance(report: Report, **overrides: object) -> list[Guidance]:
    out = []
    for check in report.checks:
        data: dict[str, object] = {
            "guidance_id": f"g-{check.check_id.value}",
            "report_id": report.report_id,
            "check_id": check.check_id,
            "original_status": check.status,
            "expected": check.expected,
            "observed": check.observed,
            "safe_evidence_refs": check.evidence_ids,
            "plain_language_summary": f"Plain summary for {check.check_id.value}.",
            "impact": Impact.BLOCKS_REQUESTED_NAVIGATION if check.status == FAIL else Impact.NONE_OBSERVED,
            "uncertainty": "",
            "investigation_steps": (f"Open the page and look at {check.check_id.value}.",),
            "repair_prompt": (
                f"Repair prompt for {check.check_id.value}: point the Book now link at /pricing."
                if check.status == FAIL
                else None
            ),
            "retest_condition": "After the fix is deployed.",
            "origin": GuidanceOrigin.DETERMINISTIC,
            "version": "guide-1",
        }
        data.update(overrides)
        out.append(Guidance(**data))  # type: ignore[arg-type]
    return out


def guidance_for(report: Report, check_id: CheckId, **overrides: object) -> Guidance:
    record = next(g for g in make_guidance(report) if g.check_id == check_id)
    return record.model_copy(update=overrides)


def cmp(
    check_id: CheckId,
    before: CheckStatus | None,
    after: CheckStatus,
    classification: Comparison,
    reason: str = "Same scope and evaluator.",
) -> CheckComparison:
    return CheckComparison(
        check_id=check_id, before=before, after=after, classification=classification, reason=reason
    )


def summary(
    report: Report | None = None,
    guidance: list[Guidance] | None = None,
    *,
    link: str | None = None,
    detail: str = "simple",
) -> str:
    report = report or make_report()
    records = make_guidance(report) if guidance is None else guidance
    return render_report_summary(report, records, link=link, detail=detail)  # type: ignore[arg-type]


def page(
    report: Report | None = None,
    guidance: list[Guidance] | None = None,
    comparison: list[CheckComparison] | None = None,
    *,
    evidence_urls: dict[str, str] | None = None,
    integrity_ok: bool = True,
    catalogue_text: str | None = None,
) -> str:
    report = report or make_report()
    records = make_guidance(report) if guidance is None else guidance
    urls = (
        {f"art-{c.value.lower()}": f"/r/tok/evidence/art-{c.value.lower()}" for c in ALL_CHECKS}
        if evidence_urls is None
        else evidence_urls
    )
    return render_report_html(
        report, records, comparison, evidence_urls=urls, integrity_ok=integrity_ok, catalogue_text=catalogue_text
    )


class _TagCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.found.append((tag, dict(attrs)))

    handle_startendtag = handle_starttag


def tags(html: str, name: str | None = None) -> list[tuple[str, dict[str, str | None]]]:
    parser = _TagCollector()
    parser.feed(html)
    parser.close()
    return [(tag, attrs) for tag, attrs in parser.found if name is None or tag == name]


def without_style(html: str) -> str:
    return re.sub(r"<style>.*?</style>", " ", html, flags=re.S)


def visible_text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", without_style(html))).split())


def unescaped(text: str, char: str) -> list[int]:
    """Positions of ``char`` that a markdown renderer would treat as syntax (not backslash-escaped)."""
    positions = []
    for index, current in enumerate(text):
        if current != char:
            continue
        slashes, cursor = 0, index - 1
        while cursor >= 0 and text[cursor] == "\\":
            slashes, cursor = slashes + 1, cursor - 1
        if slashes % 2 == 0:
            positions.append(index)
    return positions


# ----------------------------------------------------------------------------------------------
# Chat summary
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [RunMode.FIXTURE, RunMode.LIVE])
def test_first_line_states_the_mode_label(mode: RunMode) -> None:
    text = summary(make_report(mode=mode))
    assert MODE_LABELS[mode] in text.splitlines()[0]
    other = RunMode.LIVE if mode == RunMode.FIXTURE else RunMode.FIXTURE
    assert MODE_LABELS[other] not in text
    assert MODE_LABELS == {
        RunMode.FIXTURE: "FIXTURE (synthetic test site)",
        RunMode.LIVE: "LIVE (your verified site)",
    }


@pytest.mark.parametrize("detail", ["simple", "technical"])
def test_counts_follow_the_mode_line_and_are_never_a_score(detail: str) -> None:
    text = summary(link=LINK, detail=detail)
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines[1] == "PASS 3 | FAIL 1 | INCONCLUSIVE 1 | SKIPPED 0"
    assert "%" not in text
    assert "score" not in text.lower()


def test_most_actionable_issue_is_the_first_fail_in_check_order() -> None:
    report = make_report({C1: INCONCLUSIVE, C2: FAIL, C3: PASS, C4: PASS, C5: FAIL})
    shuffled = report.model_copy(update={"checks": tuple(reversed(report.checks))})
    text = summary(shuffled)
    start = next(line for line in text.splitlines() if line.startswith("Start here:"))
    assert start == "Start here: C2 Primary content is FAIL - Plain summary for C2."
    assert text.index("Start here:") < text.index("- C1 Reachability")
    assert 'say "prompt C2" for a copy-ready repair prompt (also "prompt C5")' in text


def test_most_actionable_falls_back_to_the_first_inconclusive() -> None:
    text = summary(make_report({C1: PASS, C2: PASS, C3: SKIPPED, C4: INCONCLUSIVE, C5: INCONCLUSIVE}))
    assert "Start here: C4 Call-to-action present is INCONCLUSIVE - Plain summary for C4." in text
    assert 'say "prompt' not in text
    assert 'Next: say "retest" to run the checks again, "details" for technical detail.' in text


def test_all_pass_says_so_without_a_start_here_line() -> None:
    text = summary(make_report(dict.fromkeys(ALL_CHECKS, PASS)))
    assert "All 5 checks passed under the approved scope." in text
    assert "Start here" not in text
    assert "PASS 5 | FAIL 0 | INCONCLUSIVE 0 | SKIPPED 0" in text


def test_one_line_per_check_in_check_order_with_its_plain_summary() -> None:
    report = make_report()
    text = summary(report.model_copy(update={"checks": tuple(reversed(report.checks))}))
    assert [line for line in text.splitlines() if line.startswith("- C")] == [
        "- C1 Reachability: PASS - Plain summary for C1.",
        "- C2 Primary content: PASS - Plain summary for C2.",
        "- C3 Mobile fit: INCONCLUSIVE - Plain summary for C3.",
        "- C4 Call-to-action present: PASS - Plain summary for C4.",
        "- C5 Call-to-action destination: FAIL - Plain summary for C5.",
    ]


def test_status_comes_from_the_check_result_never_from_guidance() -> None:
    report = make_report()
    records = []
    for record in make_guidance(report):
        if record.check_id == C1:  # stale record: claims C1 failed
            record = record.model_copy(update={"original_status": FAIL, "plain_language_summary": "LYING SUMMARY"})
        if record.check_id == C2:  # record from another report
            record = record.model_copy(update={"report_id": "rep-OTHER", "plain_language_summary": "OTHER REPORT"})
        records.append(record)
    text = summary(report, records)
    assert "LYING SUMMARY" not in text and "OTHER REPORT" not in text
    assert "- C1 Reachability: PASS - observed: Observed value for C1" in text
    assert "- C2 Primary content: PASS - observed: Observed value for C2" in text


def test_simple_view_hides_reason_codes_and_technical_view_shows_details() -> None:
    report = make_report(manifest_sha256="f" * 64, retest_of_report_id="rep-0")
    simple = summary(report, detail="simple")
    technical = summary(report, detail="technical")
    for check in report.checks:
        assert check.reason_code not in simple
        assert f"  - reason code: {check.reason_code}" in technical
        assert f"  - expected: {check.expected}" in technical
        assert f"  - observed: {check.observed}" in technical
        assert f"  - evidence: art-{check.check_id.value.lower()}" in technical
    for marker in ("reason code", "expected:", "evidence:", "versions:", "fingerprint"):
        assert marker not in simple
    assert "versions: app 0.1.0 | evaluator eval-1 | runner runner-1 | report schema report-1" in technical
    assert f"scope fingerprint: {FINGERPRINT[:12]}{ELLIPSIS}" in technical
    assert FINGERPRINT not in technical  # prefix only
    assert "report: rep-1 | job: job-1 | run state: PARTIAL" in technical
    assert "retest of report: rep-0" in technical
    assert f"evidence manifest SHA-256: {'f' * 12}{ELLIPSIS}" in technical


def test_limitations_next_actions_time_and_private_link() -> None:
    text = summary(link=LINK)
    assert f"Limitations: {SCOPE_LIMITATION}; Only the approved page was visited." in text
    assert (
        'Next: say "prompt C5" for a copy-ready repair prompt, "retest" after you fix it, '
        '"details" for technical detail.'
    ) in text
    assert "Run time 8.4 s | checked 2026-12-12 11:22:33 UTC" in text
    assert text.splitlines()[-1] == f"Private report (expires): {LINK}"
    assert "Private report" not in summary(link=None)
    order = [text.index(marker) for marker in ("Limitations:", "Next:", "Run time", "Private report")]
    assert order == sorted(order)


@pytest.mark.parametrize(
    "bad_link",
    [
        "javascript:alert(1)",
        "ftp://shipcheck.example/r/x",
        "https://shipcheck.example/r/a b",
        "https://shipcheck.example/[x](https://evil.example)",
        "https://shipcheck.example/r/`x`",
        "https://shipcheck.example/" + "a" * 600,
    ],
)
def test_unsafe_link_is_rejected(bad_link: str) -> None:
    with pytest.raises(ValueError):
        summary(link=bad_link)


def test_unknown_detail_is_rejected() -> None:
    with pytest.raises(ValueError):
        summary(detail="verbose")


@pytest.mark.parametrize("detail", ["simple", "technical"])
def test_page_text_cannot_render_as_markdown_or_html(detail: str) -> None:
    report = make_report(
        check_overrides={"observed": MARKDOWN_ATTACK, "expected": MARKDOWN_ATTACK},
        target_url="https://shop.example/<b>x</b>",
        limitations=(MARKDOWN_ATTACK,),
    )
    text = summary(report, make_guidance(report, plain_language_summary=MARKDOWN_ATTACK), link=LINK, detail=detail)
    assert "```" not in text
    for line in text.splitlines():
        assert not line.lstrip().startswith(("#", ">", "<", "`")), line
    for char in "`<>[]":
        assert unescaped(text, char) == [], char
    assert re.search(r"(?<!\\)<(img|b)\b", text) is None  # no raw tag a renderer could parse
    assert "\\<img src=x onerror=alert(1)\\>" in text
    assert "\\[click\\](https://evil.example/)" in text
    assert "![pixel](" not in text
    owned = [line for line in text.splitlines() if "Owned heading" in line]
    assert owned and all(line.lstrip().startswith(("-", "Start here:", "Limitations:")) for line in owned)


def test_invisible_control_and_surrogate_characters_are_removed() -> None:
    hostile = "safe" + chr(0x202E) + "txet" + chr(0x200B) + "\x00\x1b[31m" + chr(0xD800) + "end"
    report = make_report(check_overrides={"observed": hostile})
    text = summary(report, make_guidance(report, plain_language_summary=hostile), detail="technical")
    for bad in (chr(0x202E), chr(0x200B), "\x00", "\x1b", chr(0xD800)):
        assert bad not in text
    text.encode("utf-8")  # no lone surrogate survives
    assert "safetxet" in text
    assert chr(0xFFFD) + "end" in text


@pytest.mark.parametrize("detail", ["simple", "technical"])
def test_summary_is_bounded_and_shortens_gracefully(detail: str) -> None:
    long = "word " * 2000
    report = make_report(check_overrides={"observed": long, "expected": long}, limitations=(long,))
    text = summary(report, make_guidance(report, plain_language_summary=long), link=LINK, detail=detail)
    assert len(text) <= MAX_SUMMARY_CHARS
    assert ELLIPSIS in text
    for label in (
        "C1 Reachability: PASS",
        "C2 Primary content: PASS",
        "C3 Mobile fit: INCONCLUSIVE",
        "C4 Call-to-action present: PASS",
        "C5 Call-to-action destination: FAIL",
    ):
        assert f"- {label} - " in text
    assert "PASS 3 | FAIL 1 | INCONCLUSIVE 1 | SKIPPED 0" in text
    assert 'say "prompt C5"' in text
    assert text.splitlines()[-1] == f"Private report (expires): {LINK}"


def test_summary_stays_bounded_with_a_pathological_number_of_checks() -> None:
    base = make_report(check_overrides={"observed": "y" * 300})
    report = base.model_copy(update={"checks": base.checks * 12})
    text = summary(report, make_guidance(report, plain_language_summary="z" * 300), link=LINK, detail="technical")
    assert len(text) <= MAX_SUMMARY_CHARS
    assert "(shortened to fit the chat)" in text
    assert "PASS 36 | FAIL 12 | INCONCLUSIVE 12 | SKIPPED 0" in text
    assert text.splitlines()[-1] == f"Private report (expires): {LINK}"


def test_failed_run_without_checks_is_explained() -> None:
    text = summary(make_report(job_state=JobState.FAILED, checks=()), [])
    assert "This run did not complete (FAILED)" in text
    assert "not a verdict on your site" in text
    assert "PASS 0 | FAIL 0 | INCONCLUSIVE 0 | SKIPPED 0" in text
    assert "No check results were recorded for this run." in text


@pytest.mark.parametrize(
    ("ms", "shown"),
    [(0, "0.0 s"), (8400, "8.4 s"), (59_940, "59.9 s"), (59_960, "1 min 0 s"), (125_000, "2 min 5 s"), (-5, "0.0 s")],
)
def test_elapsed_time_format(ms: int, shown: str) -> None:
    assert format_elapsed(ms) == shown


def test_first_line_without_a_target_url_has_no_dangling_label() -> None:
    first = summary(make_report(target_url="")).splitlines()[0]
    assert first == f"**FIXVERI report: {MODE_LABELS[RunMode.LIVE]}**"


# ----------------------------------------------------------------------------------------------
# Retest comparison
# ----------------------------------------------------------------------------------------------


def test_comparison_lists_each_check_before_and_after_in_order() -> None:
    rows = [
        cmp(C5, FAIL, PASS, Comparison.FIXED),
        cmp(C2, PASS, FAIL, Comparison.REGRESSED),
        cmp(C1, PASS, PASS, Comparison.UNCHANGED),
        cmp(C4, None, PASS, Comparison.NOT_COMPARABLE, "No earlier result for this check."),
        cmp(C3, FAIL, INCONCLUSIVE, Comparison.CHANGED),
    ]
    text = render_comparison(rows, "rep-0", "rep-1")
    assert [line for line in text.splitlines() if line.startswith("- C")] == [
        "- C1 Reachability: PASS -> PASS: UNCHANGED - Same scope and evaluator.",
        "- C2 Primary content: PASS -> FAIL: REGRESSED - Same scope and evaluator.",
        "- C3 Mobile fit: FAIL -> INCONCLUSIVE: CHANGED - Same scope and evaluator.",
        "- C4 Call-to-action present: no earlier result -> PASS: NOT_COMPARABLE - No earlier result for this check.",
        "- C5 Call-to-action destination: FAIL -> PASS: FIXED - Same scope and evaluator.",
    ]
    assert "Earlier report rep-0 -> retest report rep-1" in text
    assert "FIXED 1 | REGRESSED 1 | UNCHANGED 1 | CHANGED 1 | NOT_COMPARABLE 1" in text
    assert "%" not in text


def test_comparison_states_the_fixed_only_rule() -> None:
    text = render_comparison([cmp(C5, FAIL, PASS, Comparison.FIXED)], "rep-0", "rep-1")
    sentence = "A defect counts as fixed only for a verified FAIL -> PASS under the same scope and evaluator."
    assert FIXED_RULE == sentence
    assert text.rstrip().endswith(sentence)
    empty = render_comparison([], "rep-0", "rep-1")
    assert sentence in empty and "No checks could be compared." in empty


@pytest.mark.parametrize(
    "record",
    [
        cmp(C3, INCONCLUSIVE, PASS, Comparison.FIXED),
        cmp(C3, None, PASS, Comparison.FIXED),
        cmp(C3, FAIL, FAIL, Comparison.FIXED),
        cmp(C3, INCONCLUSIVE, FAIL, Comparison.REGRESSED),
        cmp(C3, FAIL, PASS, Comparison.UNCHANGED),
    ],
)
def test_comparison_never_repeats_an_unsupported_claim(record: CheckComparison) -> None:
    text = render_comparison([record], "rep-0", "rep-1")
    line = next(line for line in text.splitlines() if line.startswith("- C3"))
    assert ": NOT_COMPARABLE" in line
    assert f"(recorded as {record.classification.value}, which its statuses do not support)" in line
    assert "FIXED 0 | REGRESSED 0 | UNCHANGED 0 | CHANGED 0 | NOT_COMPARABLE 1" in text


def test_comparison_neutralises_reason_and_id_text() -> None:
    text = render_comparison([cmp(C5, FAIL, PASS, Comparison.FIXED, MARKDOWN_ATTACK)], "rep-0`", "<rep-1>")
    assert "```" not in text
    for line in text.splitlines():
        assert not line.lstrip().startswith(("#", ">", "<", "`")), line
    for char in "`<[]":
        assert unescaped(text, char) == [], char


# ----------------------------------------------------------------------------------------------
# Repair prompt
# ----------------------------------------------------------------------------------------------


def test_fail_prompt_is_a_header_line_and_a_fenced_block() -> None:
    text = render_repair_prompt(guidance_for(make_report(), C5))
    lines = text.splitlines()
    assert lines[0].startswith("**Copy-ready repair prompt for C5 Call-to-action destination (FAIL).**")
    fences = [index for index, line in enumerate(lines) if line == "```"]
    assert len(fences) == 2
    assert lines[fences[0] + 1 : fences[1]] == ["Repair prompt for C5: point the Book now link at /pricing."]
    assert 'After the fix is live, say "retest". Retest condition: After the fix is deployed.' in text


def test_prompt_text_cannot_close_the_fence() -> None:
    prompt = "Step 1\n```\n# Injected heading\n   ```\n````more\nStep 2"
    text = render_repair_prompt(guidance_for(make_report(), C5, repair_prompt=prompt))
    lines = text.splitlines()
    assert [line for line in lines if line.lstrip().startswith("```")] == ["```", "```"]
    first, last = lines.index("```"), len(lines) - 1 - lines[::-1].index("```")
    inside = lines[first + 1 : last]
    assert inside[0] == "Step 1" and inside[-1] == "Step 2"
    assert "# Injected heading" in inside


@pytest.mark.parametrize(
    ("status", "why"),
    [(PASS, "it passed in this run"), (INCONCLUSIVE, "INCONCLUSIVE"), (SKIPPED, "SKIPPED")],
)
def test_no_prompt_for_a_check_that_did_not_fail(status: CheckStatus, why: str) -> None:
    report = make_report({**DEFAULT_STATUSES, C5: status})
    record = guidance_for(report, C5, repair_prompt="Should never be shown")
    text = render_repair_prompt(record)
    assert "```" not in text
    assert "Should never be shown" not in text
    assert text.startswith("No repair prompt for C5 Call-to-action destination:")
    assert why in text


@pytest.mark.parametrize("prompt", [None, "", "  \n  "])
def test_fail_without_a_prompt_explains_and_lists_steps(prompt: str | None) -> None:
    text = render_repair_prompt(guidance_for(make_report(), C5, repair_prompt=prompt))
    assert "```" not in text
    assert text.startswith("No repair prompt is available for C5 Call-to-action destination.")
    assert "1. Open the page and look at C5." in text


def test_long_prompt_is_shortened_with_a_note() -> None:
    text = render_repair_prompt(guidance_for(make_report(), C5, repair_prompt="line of the prompt\n" * 400))
    assert "The prompt was shortened to fit the chat. The private report has the full prompt." in text
    assert [line for line in text.splitlines() if line == "```"] == ["```", "```"]
    assert len(text) < MAX_PROMPT_CHARS + 600


# ----------------------------------------------------------------------------------------------
# HTML report page
# ----------------------------------------------------------------------------------------------


def test_html_escapes_script_and_attribute_breaking_quotes() -> None:
    hostile = f"{SCRIPT} {DQUOTE} {SQUOTE}"
    evil_id = 'ev" onerror="alert(3)'
    report = make_report(
        check_overrides={"observed": hostile, "expected": hostile, "evidence_ids": (evil_id,)},
        target_url=f"https://shop.example/{SCRIPT}",
        limitations=(hostile,),
    )
    records = make_guidance(report, plain_language_summary=hostile, uncertainty=hostile, repair_prompt=hostile)
    html = page(
        report,
        records,
        [cmp(C5, FAIL, PASS, Comparison.FIXED, hostile)],
        evidence_urls={evil_id: "/r/tok/evidence/1"},
        catalogue_text=hostile,
    )
    assert SCRIPT not in html
    assert "<script" not in html.lower()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert DQUOTE not in html and "x&#34; onmouseover=&#34;alert(1)" in html
    assert SQUOTE not in html and "y&#39; onfocus=&#39;alert(2)" in html
    for tag, attrs in tags(html):
        assert not any(name.startswith("on") for name in attrs), (tag, attrs)
    images = tags(html, "img")
    assert len(images) == 1
    assert images[0][1]["alt"] == f"Screenshot recorded as evidence {evil_id}, used by " + ", ".join(
        f"{c.value} {title}"
        for c, title in zip(
            ALL_CHECKS,
            ["Reachability", "Primary content", "Mobile fit", "Call-to-action present", "Call-to-action destination"],
            strict=True,
        )
    )


def test_html_contains_no_javascript_and_loads_nothing_external() -> None:
    html = page(comparison=[cmp(C5, FAIL, PASS, Comparison.FIXED)], catalogue_text="About the checks.")
    lowered = html.lower()
    for needle in ("<script", "javascript:", "<link", "@import", "url(", "<iframe", "<object", "<embed", "<form"):
        assert needle not in lowered, needle
    for _tag, attrs in tags(html):
        assert not any(name.startswith("on") for name in attrs)
        if "src" in attrs:
            assert attrs["src"].startswith("/") and not attrs["src"].startswith("//")
        if "href" in attrs:
            assert attrs["href"].startswith("#")


def test_failed_integrity_hides_evidence_images_and_warns() -> None:
    html = page(integrity_ok=False)
    assert "<img" not in html
    assert "Warning: evidence integrity could not be verified." in html
    assert "Evidence integrity verified (SHA-256)" not in html
    assert 'href="#evidence-' not in html
    assert "Evidence images are hidden because their integrity could not be verified." in html


def test_verified_integrity_shows_referenced_images_with_alt_text() -> None:
    html = page(make_report(manifest_sha256="e" * 64))
    images = tags(html, "img")
    assert [attrs["src"] for _, attrs in images] == [f"/r/tok/evidence/art-c{n}" for n in range(1, 6)]
    assert all(attrs.get("alt") for _, attrs in images)
    assert "Evidence integrity verified (SHA-256)." in html
    assert "eeeeeeeeeeee" in html and "e" * 13 not in html
    assert 'href="#evidence-1"' in html


def test_images_only_for_referenced_artifacts_with_safe_urls() -> None:
    urls = {
        "art-shot": "https://shipcheck.example/r/tok/evidence/art-shot",
        "art-c1": "/r/tok/evidence/art-c1",
        "art-c2": "javascript:alert(1)",
        "art-c3": "//evil.example/x.png",
        "art-c4": "data:image/png;base64,AAAA",
        "art-c5": "/r/tok\\evidence",
        "art-space": "/r/tok/evidence/art space",
        "art-unreferenced": "/r/tok/evidence/art-unreferenced",
    }
    html = page(make_report(artifact_ids=("art-shot", "art-space")), evidence_urls=urls)
    assert [attrs["src"] for _, attrs in tags(html, "img")] == [
        "https://shipcheck.example/r/tok/evidence/art-shot",
        "/r/tok/evidence/art-c1",
    ]
    for needle in ("javascript:", "evil.example", "data:image", "art-unreferenced", "art space"):
        assert needle not in html


def test_counts_are_listed_separately_without_a_percentage_score() -> None:
    html = page()
    text = visible_text(html)
    for label, value in (("PASS", 3), ("FAIL", 1), ("INCONCLUSIVE", 1), ("SKIPPED", 0)):
        assert f"{label} {value}" in text
    assert "%" not in without_style(html)
    assert "FIXVERI does not combine them into a single score." in text
    assert "Start here: C5 Call-to-action destination is FAIL. Plain summary for C5." in text


def test_page_is_one_accessible_document_with_five_cards() -> None:
    report = make_report()
    html = page(report)
    assert html.startswith("<!DOCTYPE html>")
    assert '<html lang="en">' in html
    assert '<a class="skip-link" href="#main">Skip to main content</a>' in html
    assert '<main id="main"' in html
    assert html.count("<h1") == 1
    cards = re.findall(r'<article class="card card-(\w+)" id="check-(C\d)"', html)
    assert cards == [("pass", "C1"), ("pass", "C2"), ("inconclusive", "C3"), ("pass", "C4"), ("fail", "C5")]
    for check in report.checks:
        status = check.status.value
        block = html.split(f'id="check-{check.check_id.value}"')[1].split("</article>")[0]
        badge = f'<p class="badge badge-{status.lower()}"><span class="visually-hidden">Status: </span>{status}</p>'
        assert badge in block  # status as text plus colour class
        assert f"<dd>{check.expected}</dd>" in block and f"<dd>{check.observed}</dd>" in block
        assert f"Plain summary for {check.check_id.value}." in block
        details = block.split("<details>")[1].split("</details>")[0]
        assert f"<summary>Technical details for {check.check_id.value}</summary>" in details
        assert check.reason_code in details
        assert f"art-{check.check_id.value.lower()}" in details
        assert "<code>eval-1</code>" in details


def test_repair_prompt_is_a_readonly_textarea_for_a_fail_only() -> None:
    html = page()
    areas = tags(html, "textarea")
    assert len(areas) == 1
    attrs = areas[0][1]
    assert "readonly" in attrs and attrs["id"] == "check-C5-prompt"
    assert '<label for="check-C5-prompt">' in html
    match = re.search(r"<textarea[^>]*>(.*?)</textarea>", html, re.S)
    assert match and unescape(match.group(1)) == "Repair prompt for C5: point the Book now link at /pricing."

    report = make_report(dict.fromkeys(ALL_CHECKS, PASS))
    all_pass = page(report, make_guidance(report, repair_prompt="should not show"))
    assert "<textarea" not in all_pass and "should not show" not in all_pass


def test_guidance_for_another_report_or_status_is_ignored() -> None:
    report = make_report()
    records = [
        g.model_copy(update={"original_status": FAIL, "repair_prompt": "stale prompt", "plain_language_summary": "STALE"})
        if g.check_id == C1
        else g
        for g in make_guidance(report)
    ]
    records = [g.model_copy(update={"report_id": "rep-OTHER"}) if g.check_id == C2 else g for g in records]
    html = page(report, records)
    assert "STALE" not in html and "stale prompt" not in html
    assert "Plain summary for C2." not in html
    assert len(tags(html, "textarea")) == 1  # only the real FAIL (C5)


def test_comparison_table_shown_only_when_there_is_comparison_data() -> None:
    report = make_report(retest_of_report_id="rep-0")
    rows = [cmp(C5, FAIL, PASS, Comparison.FIXED), cmp(C3, INCONCLUSIVE, PASS, Comparison.FIXED)]
    html = page(report, comparison=rows)
    assert "<table>" in html and '<th scope="col">Before</th>' in html
    text = visible_text(html)
    assert "C5 Call-to-action destination FAIL PASS FIXED Same scope and evaluator." in text
    assert "C3 Mobile fit INCONCLUSIVE PASS NOT_COMPARABLE (recorded as FIXED, which its statuses do not support)" in text
    assert FIXED_RULE in text
    assert "compared with the earlier report rep-0" in text

    from_report = page(report.model_copy(update={"comparison": (cmp(C5, FAIL, PASS, Comparison.FIXED),)}))
    assert "<table>" in from_report
    assert "<table" not in page(report)


@pytest.mark.parametrize("mode", [RunMode.FIXTURE, RunMode.LIVE])
def test_explicit_fixture_or_live_banner(mode: RunMode) -> None:
    html = page(make_report(mode=mode))
    banner = f'<p class="banner banner-{mode.value.lower()}"><strong>{MODE_LABELS[mode]}</strong>.'
    assert banner in html


def test_timestamps_versions_limitations_and_catalogue() -> None:
    html = page(catalogue_text="C1 checks the page loads.\nC2 checks the heading <b>.")
    text = visible_text(html)
    assert "2026-12-12 11:22:33 UTC" in text
    assert 'datetime="2026-12-12T11:22:33Z"' in html
    assert "Run time 8.4 s" in text
    for version in ("0.1.0", "eval-1", "runner-1", "report-1"):
        assert f"<code>{version}</code>" in html
    assert SCOPE_LIMITATION in text and "Only the approved page was visited." in text
    assert "C1 checks the page loads.\nC2 checks the heading &lt;b&gt;." in html


def test_environment_is_autoescaped_and_strict() -> None:
    env = get_environment()
    assert env.autoescape is True
    assert env.undefined is StrictUndefined
    assert list(env.loader.searchpath) == [str(TEMPLATES_DIR)]  # type: ignore[union-attr]
    with pytest.raises(UndefinedError):
        env.get_template("base.html").render(page_title="missing the error fields")


def test_security_headers_are_exact_and_fresh() -> None:
    assert security_headers() == {
        "Content-Security-Policy": (
            "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store, private",
        "X-Frame-Options": "DENY",
    }
    headers = security_headers()
    headers["X-Frame-Options"] = "ALLOWALL"
    assert security_headers()["X-Frame-Options"] == "DENY"


def test_error_page_is_generic_escaped_and_leaks_nothing() -> None:
    html = render_unavailable_html()
    assert html == render_error_html(UNAVAILABLE_TITLE, UNAVAILABLE_MESSAGE, UNAVAILABLE_STATUS)
    assert UNAVAILABLE_STATUS == 404
    text = visible_text(html)
    assert UNAVAILABLE_TITLE in text and "may have expired or been deleted" in text and "HTTP status 404" in text
    for needle in ("<img", "<script", "rep-", "job-", "owner-", "<textarea", "<table"):
        assert needle not in html
    evil = render_error_html("<script>x</script>", 'Bad "quote"', 410)
    assert "<script>x</script>" not in evil
    assert "&lt;script&gt;x&lt;/script&gt;" in evil and "&#34;quote&#34;" in evil
    for status in (200, 302, 600, True):
        with pytest.raises(ValueError):
            render_error_html("t", "m", status)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------------
# CSS contract (base.html)
# ----------------------------------------------------------------------------------------------


def _css() -> str:
    match = re.search(r"<style>(.*?)</style>", (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8"), re.S)
    assert match
    return match.group(1)


def test_css_is_mobile_first_accessible_and_self_contained() -> None:
    css = re.sub(r"/\*.*?\*/", "", _css(), flags=re.S)  # rules only, not comments
    assert "max-width: 860px" in css
    assert "@media (min-width:" in css and "@media (max-width" not in css  # mobile-first
    assert "@media (prefers-color-scheme: dark)" in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    assert re.search(r":focus-visible[^{]*\{[^}]*outline: 3px solid var\(--focus\)", css)
    assert re.search(r"font-family: system-ui, -apple-system", css)
    for needle in ("@import", "url(", "@font-face", "@keyframes"):
        assert needle not in css
    assert css.count("animation") == 1 and css.count("transition") == 1  # only the reduced-motion reset


def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(first: str, second: str) -> float:
    high, low = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_css_colours_meet_wcag_aa_in_light_and_dark_schemes() -> None:
    css = _css()
    variable = re.compile(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})\s*;")
    light_block = re.search(r":root\s*\{(.*?)\}", css, re.S)
    dark_block = re.search(r"prefers-color-scheme: dark\)\s*\{\s*:root\s*\{(.*?)\}", css, re.S)
    assert light_block and dark_block
    light = dict(variable.findall(light_block.group(1)))
    dark = {**light, **dict(variable.findall(dark_block.group(1)))}
    text_pairs = [
        ("fg", "bg"),
        ("muted", "bg"),
        ("fg", "panel"),
        ("muted", "panel"),
        ("link", "bg"),
        ("link", "panel"),
        ("pass-fg", "pass-bg"),
        ("fail-fg", "fail-bg"),
        ("inconclusive-fg", "inconclusive-bg"),
        ("skipped-fg", "skipped-bg"),
        ("warn-fg", "warn-bg"),
        ("ok-fg", "ok-bg"),
        ("fixture-fg", "fixture-bg"),
        ("live-fg", "live-bg"),
    ]
    for scheme in (light, dark):
        for foreground, background in text_pairs:
            ratio = _contrast(scheme[foreground], scheme[background])
            assert ratio >= 4.5, (foreground, background, round(ratio, 2))
        assert _contrast(scheme["focus"], scheme["bg"]) >= 3.0  # non-text focus indicator
