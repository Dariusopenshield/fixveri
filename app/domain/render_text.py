"""Chat rendering for ASI:One: plain text with light markdown that degrades well (Directive M, D02-05/06).

Rules this module enforces:

- Statuses always come from the deterministic CheckResult. Guidance is only a view: a Guidance
  record is used for a check only when its report_id, check_id and original_status all match.
- Results are counted separately as ``PASS n | FAIL n | INCONCLUSIVE n | SKIPPED n``. There is never
  one percentage or score.
- Text that can come from the checked page (expected, observed, summaries, reasons, limitations) is
  neutralised before it reaches the chat. Lone surrogates become U+FFFD, bidi and zero-width controls
  are removed, and control characters and line breaks collapse to single spaces, so page text can
  never start a line. Markdown control characters (backslash, backtick, angle brackets, square
  brackets and a leading '#') are backslash-escaped. Page text therefore cannot render as a heading,
  quote, link, image, HTML or code. A chat client may still auto-link a bare URL, and that link
  shows its real target.
- Output is bounded. The summary never exceeds MAX_SUMMARY_CHARS. It first shortens the long text
  fields and then drops trailing check lines, always keeping the counts, next actions and link.

The plain-text helpers (clean_text, md_escape, format_utc, ordered_checks and the others) are shared
with the HTML renderer in app.api.render. This source file is pure ASCII: non-ASCII characters are
written as named escapes or built with chr().
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from app.brand import PRODUCT
from app.domain.models import (
    ALL_CHECKS,
    CHECK_TITLES,
    CheckComparison,
    CheckId,
    CheckResult,
    CheckStatus,
    Comparison,
    Guidance,
    JobState,
    Report,
    RunMode,
)

Detail = Literal["simple", "technical"]

MAX_SUMMARY_CHARS = 3500
MAX_PROMPT_CHARS = 3000
MAX_LINK_CHARS = 500
FINGERPRINT_PREFIX_CHARS = 12
ELLIPSIS = "\N{HORIZONTAL ELLIPSIS}"

MODE_LABELS: dict[RunMode, str] = {
    RunMode.FIXTURE: "FIXTURE (synthetic test site)",
    RunMode.LIVE: "LIVE (your verified site)",
}

FIXED_RULE = "A defect counts as fixed only for a verified FAIL -> PASS under the same scope and evaluator."

SCOPE_LIMITATION = (
    "Five bounded checks of one approved page at two fixed screen sizes. "
    "This is not a full QA, security, accessibility or performance audit."
)

RUN_NOTICES: dict[JobState, str] = {
    JobState.FAILED: (
        "This run did not complete (FAILED), so some checks could not be evaluated. "
        "That is an engine outcome, not a verdict on your site."
    ),
    JobState.CANCELLED: "This run was cancelled before it finished, so the results are incomplete.",
}

_CHECK_ORDER: dict[CheckId, int] = {check_id: index for index, check_id in enumerate(ALL_CHECKS)}

# Lone UTF-16 surrogates cannot be encoded as UTF-8; the range is built with chr() at runtime.
_SURROGATES = re.compile(f"[{chr(0xD800)}-{chr(0xDFFF)}]")
# Bidi embeddings, overrides, isolates and marks plus zero-width characters: they can reorder or
# hide text, so page text could otherwise spoof what the owner reads.
_INVISIBLE = re.compile(
    "[\N{ARABIC LETTER MARK}"
    "\N{ZERO WIDTH SPACE}-\N{RIGHT-TO-LEFT MARK}"
    "\N{LEFT-TO-RIGHT EMBEDDING}-\N{RIGHT-TO-LEFT OVERRIDE}"
    "\N{WORD JOINER}-\N{INVISIBLE PLUS}"
    "\N{LEFT-TO-RIGHT ISOLATE}-\N{POP DIRECTIONAL ISOLATE}"
    "\N{ZERO WIDTH NO-BREAK SPACE}]"
)
_LINE_BREAKS = re.compile("\r\n|[\r\x0b\x0c\x85\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}]")
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_MD_SPECIAL = re.compile(r"([\\`<>\[\]])")
_LEADING_HASH = re.compile(r"^(\s*)#", re.MULTILINE)
_FENCE_RUN = re.compile("`{3,}")
_LINK = re.compile(r"https?://[^\s<>\"'`\[\]\\]+")
# Looks like a backtick but is not markdown; replaces backtick runs inside a code fence.
_SAFE_BACKTICK = "\N{MODIFIER LETTER GRAVE ACCENT}"


# ----------------------------------------------------------------------------------------------
# Text safety helpers (shared with app.api.render)
# ----------------------------------------------------------------------------------------------


def truncate(text: str, limit: int) -> str:
    """Return ``text`` if it fits in ``limit`` characters. Otherwise cut it, at a space or line break
    when one falls in the last 40 percent of the allowance, and end it with an ellipsis. The result is
    never longer than ``limit``."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    boundary = max(cut.rfind(" "), cut.rfind("\n"))
    if boundary >= int(limit * 0.6):
        cut = cut[:boundary]
    return cut.rstrip() + ELLIPSIS


def clean_text(text: object, limit: int | None = None, *, multiline: bool = False) -> str:
    """Make untrusted text safe to display. Run this before any markdown or HTML escaping.

    Lone surrogates become U+FFFD, bidi and zero-width controls are removed, and other control
    characters become spaces. Single-line mode (the default) collapses all whitespace, line breaks
    included, to single spaces. Multiline mode keeps line breaks (normalised to LF) and tabs, trims
    trailing spaces and drops leading and trailing blank lines. With ``limit``, the result is
    shortened by ``truncate`` and is never longer than ``limit``. ``None`` becomes ``""``.
    """
    value = "" if text is None else str(text)
    value = _SURROGATES.sub("\N{REPLACEMENT CHARACTER}", value)
    value = _INVISIBLE.sub("", value)
    value = _LINE_BREAKS.sub("\n", value)
    value = _CONTROLS.sub(" ", value)
    if multiline:
        value = "\n".join(line.rstrip() for line in value.split("\n")).strip("\n")
    else:
        value = " ".join(value.split())
    return value if limit is None else truncate(value, limit)


def md_escape(text: str) -> str:
    """Backslash-escape markdown control characters so the text renders literally.

    Escapes backslash, backtick, angle brackets and square brackets everywhere, plus a '#' at the
    start of any line (headings). '>' is always escaped, which also neutralises block quotes.
    """
    return _LEADING_HASH.sub(r"\1\\#", _MD_SPECIAL.sub(r"\\\1", text))


def safe(text: object, limit: int) -> str:
    """Untrusted text, made single-line and bounded by ``clean_text``, then markdown-escaped."""
    return md_escape(clean_text(text, limit))


def fence_safe(text: str) -> str:
    """Neutralise backtick runs that could close a markdown code fence: any run of three or more
    backticks becomes the same number of U+02CB characters, which look alike and are not markdown."""
    return _FENCE_RUN.sub(lambda match: _SAFE_BACKTICK * len(match.group()), text)


# ----------------------------------------------------------------------------------------------
# Shared presentation helpers
# ----------------------------------------------------------------------------------------------


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def format_utc(value: datetime) -> str:
    """``2026-12-12 11:22:33 UTC``. A naive datetime is taken to already be UTC."""
    return _as_utc(value).strftime("%Y-%m-%d %H:%M:%S UTC")


def iso_utc(value: datetime) -> str:
    """``2026-12-12T11:22:33Z``, for machine-readable ``<time datetime>`` attributes."""
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_elapsed(ms: int) -> str:
    """``8.4 s`` below one minute, otherwise ``2 min 5 s``. Negative values count as zero."""
    seconds = max(0, int(ms)) / 1000
    if round(seconds, 1) < 60:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes} min {rest} s"


def check_label(check_id: CheckId) -> str:
    """``C1 Reachability``."""
    return f"{check_id.value} {CHECK_TITLES[check_id]}"


def ordered_checks(report: Report) -> list[CheckResult]:
    """The report's results in canonical check order C1..C5 (stable for duplicates)."""
    return sorted(report.checks, key=lambda check: _CHECK_ORDER[check.check_id])


def guidance_by_check(report: Report, guidance: Iterable[Guidance]) -> dict[CheckId, Guidance]:
    """Map each check to the guidance record that describes it (first match wins).

    A record is used only if its report_id is this report's and its original_status equals the
    check's deterministic status. Guidance is a view and never overrides or contradicts a result.
    """
    statuses: dict[CheckId, CheckStatus] = {}
    for check in report.checks:
        statuses.setdefault(check.check_id, check.status)
    chosen: dict[CheckId, Guidance] = {}
    for record in guidance:
        if record.report_id == report.report_id and statuses.get(record.check_id) == record.original_status:
            chosen.setdefault(record.check_id, record)
    return chosen


def guidance_for(check: CheckResult, by_check: Mapping[CheckId, Guidance]) -> Guidance | None:
    """The guidance for ``check``, or None when there is none or its status disagrees."""
    record = by_check.get(check.check_id)
    return record if record is not None and record.original_status == check.status else None


def most_actionable(report: Report) -> CheckResult | None:
    """The first FAIL in check order, else the first INCONCLUSIVE, else None."""
    checks = ordered_checks(report)
    for wanted in (CheckStatus.FAIL, CheckStatus.INCONCLUSIVE):
        for check in checks:
            if check.status == wanted:
                return check
    return None


def no_action_message(report: Report) -> str:
    """What to say first when no check is FAIL or INCONCLUSIVE."""
    if not report.checks:
        return "No check results were recorded for this run."
    if all(check.status == CheckStatus.PASS for check in report.checks):
        return f"All {len(report.checks)} checks passed under the approved scope."
    return "No check is FAIL or INCONCLUSIVE in this run."


def display_classification(comparison: CheckComparison) -> Comparison:
    """The classification that is safe to show for a comparison record.

    FIXED is shown only for FAIL -> PASS, REGRESSED only for PASS -> FAIL and UNCHANGED only when the
    two statuses are equal. A record whose classification its own statuses do not support is shown
    as NOT_COMPARABLE, so the renderer never repeats an unsupported claim.
    """
    kind, before, after = comparison.classification, comparison.before, comparison.after
    if kind == Comparison.FIXED and not (before == CheckStatus.FAIL and after == CheckStatus.PASS):
        return Comparison.NOT_COMPARABLE
    if kind == Comparison.REGRESSED and not (before == CheckStatus.PASS and after == CheckStatus.FAIL):
        return Comparison.NOT_COMPARABLE
    if kind == Comparison.UNCHANGED and before != after:
        return Comparison.NOT_COMPARABLE
    return kind


def limitation_items(report: Report, *, include_check_limitations: bool) -> list[str]:
    """SCOPE_LIMITATION first, then the report's (and optionally each check's) limitations, cleaned
    to single lines and de-duplicated in order."""
    items = [SCOPE_LIMITATION, *report.limitations]
    if include_check_limitations:
        for check in ordered_checks(report):
            items.extend(check.limitations)
    out: list[str] = []
    for item in items:
        text = clean_text(item, 400)
        if text and text not in out:
            out.append(text)
    return out


# ----------------------------------------------------------------------------------------------
# Report summary
# ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Caps:
    summary: int
    value: int
    ids: int
    limitations: int


# Tried in order until the summary fits MAX_SUMMARY_CHARS.
_CAP_LEVELS: tuple[_Caps, ...] = (
    _Caps(summary=280, value=160, ids=6, limitations=600),
    _Caps(summary=180, value=100, ids=4, limitations=400),
    _Caps(summary=110, value=60, ids=2, limitations=250),
    _Caps(summary=60, value=40, ids=1, limitations=160),
)

_SHORTENED_LINE = "- " + ELLIPSIS + " (shortened to fit the chat)"


def _join(head: Sequence[str], body: Sequence[str], tail: Sequence[str]) -> str:
    blocks = [*head, "\n".join(body), *tail] if body else [*head, *tail]
    return "\n\n".join(blocks)


def _fit(head: Sequence[str], body: Sequence[str], tail: Sequence[str], limit: int) -> str:
    """Drop trailing body lines (marking the cut) until the text fits ``limit``."""
    lines = list(body)
    while lines:
        text = _join(head, [*lines, _SHORTENED_LINE], tail)
        if len(text) <= limit:
            return text
        lines.pop()
    text = _join(head, [_SHORTENED_LINE], tail)
    return text if len(text) <= limit else truncate(text, limit)


def _plain(check: CheckResult, record: Guidance | None, caps: _Caps) -> str:
    if record is not None and record.plain_language_summary.strip():
        return safe(record.plain_language_summary, caps.summary)
    observed = safe(check.observed, caps.value)
    return f"observed: {observed}" if observed else "no summary available"


def _ids(ids: Sequence[str], limit: int) -> str:
    shown = [safe(item, 40) for item in ids[:limit]]
    if not shown:
        return "none"
    more = len(ids) - limit
    return ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")


def _prefix(value: str) -> str:
    value = clean_text(value)
    if len(value) <= FINGERPRINT_PREFIX_CHARS:
        return md_escape(value)
    return md_escape(value[:FINGERPRINT_PREFIX_CHARS]) + ELLIPSIS


def _link_block(link: str | None) -> str | None:
    if link is None:
        return None
    if not isinstance(link, str) or len(link) > MAX_LINK_CHARS or not _LINK.fullmatch(link):
        raise ValueError("link must be an absolute http(s) URL without spaces or markdown characters")
    return f"Private report (expires): {link}"


def _start_here(report: Report, by_check: Mapping[CheckId, Guidance], caps: _Caps) -> str:
    target = most_actionable(report)
    if target is None:
        return no_action_message(report)
    plain = _plain(target, guidance_for(target, by_check), caps)
    return f"Start here: {check_label(target.check_id)} is {target.status.value} - {plain}"


def _next_actions(report: Report, technical: bool) -> str:
    fails: list[str] = []
    for check in ordered_checks(report):
        if check.status == CheckStatus.FAIL and check.check_id.value not in fails:
            fails.append(check.check_id.value)
    parts: list[str] = []
    if fails:
        first = f'say "prompt {fails[0]}" for a copy-ready repair prompt'
        if len(fails) > 1:
            first += " (also " + ", ".join(f'"prompt {check_id}"' for check_id in fails[1:]) + ")"
        parts += [first, '"retest" after you fix it']
    else:
        parts.append('say "retest" to run the checks again')
    if not technical:
        parts.append('"details" for technical detail')
    return "Next: " + ", ".join(parts) + "."


def _technical_footer(report: Report) -> str:
    lines = [
        "Technical detail:",
        f"- report: {safe(report.report_id, 64)} | job: {safe(report.job_id, 64)} | run state: "
        f"{report.job_state.value}",
    ]
    if report.retest_of_report_id:
        lines.append(f"- retest of report: {safe(report.retest_of_report_id, 64)}")
    lines.append(
        f"- versions: app {safe(report.app_version, 32)} | evaluator {safe(report.evaluator_version, 32)} | "
        f"runner {safe(report.runner_version, 32)} | report schema {safe(report.report_schema_version, 32)}"
    )
    lines.append(f"- scope fingerprint: {_prefix(report.scope_fingerprint)}")
    if report.manifest_sha256:
        lines.append(f"- evidence manifest SHA-256: {_prefix(report.manifest_sha256)}")
    return "\n".join(lines)


def _summary_parts(
    report: Report,
    by_check: Mapping[CheckId, Guidance],
    technical: bool,
    caps: _Caps,
    link_block: str | None,
) -> tuple[list[str], list[str], list[str]]:
    counts = report.counts()
    target = safe(report.target_url, 120)
    head = [
        f"**{PRODUCT} report: {MODE_LABELS[report.mode]}**" + (f" - page {target}" if target else ""),
        " | ".join(f"{status.value} {counts[status.value]}" for status in CheckStatus),
    ]
    notice = RUN_NOTICES.get(report.job_state)
    if notice:
        head.append(notice)
    head.append(_start_here(report, by_check, caps))

    body: list[str] = []
    for check in ordered_checks(report):
        plain = _plain(check, guidance_for(check, by_check), caps)
        body.append(f"- {check_label(check.check_id)}: {check.status.value} - {plain}")
        if technical:
            body.append(f"  - reason code: {safe(check.reason_code, 80)}")
            body.append(f"  - expected: {safe(check.expected, caps.value)}")
            body.append(f"  - observed: {safe(check.observed, caps.value)}")
            body.append(f"  - evidence: {_ids(check.evidence_ids, caps.ids)}")
            if check.limitations:
                body.append(f"  - limitations: {safe('; '.join(check.limitations), caps.value)}")

    tail: list[str] = []
    if technical:
        tail.append(_technical_footer(report))
    limitations = "; ".join(limitation_items(report, include_check_limitations=not technical))
    tail.append("Limitations: " + md_escape(truncate(limitations, caps.limitations)))
    tail.append(_next_actions(report, technical))
    tail.append(f"Run time {format_elapsed(report.elapsed_ms)} | checked {format_utc(report.created_at)}")
    if link_block:
        tail.append(link_block)
    return head, body, tail


def render_report_summary(
    report: Report,
    guidance: Sequence[Guidance],
    *,
    link: str | None,
    detail: Detail = "simple",
) -> str:
    """Render a report for the ASI:One chat. Never longer than MAX_SUMMARY_CHARS.

    Layout: mode label (FIXTURE or LIVE) on the first line; then the four counts listed separately
    (never a percentage or score); a run notice if the job FAILED or was CANCELLED; the most
    actionable issue (first FAIL in check order, else first INCONCLUSIVE); one list line per check,
    ``C1 Reachability: PASS - <plain-language summary>``; then limitations, next actions, run time
    with a UTC timestamp and, if ``link`` is given, ``Private report (expires): <link>``.

    ``detail="simple"`` shows no reason codes. ``detail="technical"`` adds each check's reason code,
    expected and observed values, evidence ids and limitations, plus report ids, versions and the
    scope fingerprint prefix.

    Raises ValueError if ``detail`` is unknown, or if ``link`` is not an absolute http(s) URL of at
    most MAX_LINK_CHARS without whitespace or markdown characters.
    """
    if detail not in ("simple", "technical"):
        raise ValueError("detail must be 'simple' or 'technical'")
    link_block = _link_block(link)
    by_check = guidance_by_check(report, guidance)
    head: list[str] = []
    body: list[str] = []
    tail: list[str] = []
    for caps in _CAP_LEVELS:
        head, body, tail = _summary_parts(report, by_check, detail == "technical", caps, link_block)
        text = _join(head, body, tail)
        if len(text) <= MAX_SUMMARY_CHARS:
            return text
    return _fit(head, body, tail, MAX_SUMMARY_CHARS)


# ----------------------------------------------------------------------------------------------
# Retest comparison
# ----------------------------------------------------------------------------------------------


def render_comparison(
    comparisons: Sequence[CheckComparison],
    original_report_id: str,
    new_report_id: str,
) -> str:
    """Render a retest comparison for the chat. Never longer than MAX_SUMMARY_CHARS.

    One list line per check in C1..C5 order: ``C5 Call-to-action destination: FAIL -> PASS: FIXED -
    <reason>``. A missing earlier status reads ``no earlier result``. A tally of the five
    classifications follows, then FIXED_RULE: a defect counts as fixed only for a verified FAIL ->
    PASS under the same scope and evaluator. Classifications pass through display_classification,
    so an inconsistent record is shown as NOT_COMPARABLE and labelled as such.
    """
    head = [
        f"**{PRODUCT} retest comparison**",
        f"Earlier report {safe(original_report_id, 64)} -> retest report {safe(new_report_id, 64)}",
    ]
    tallies = dict.fromkeys(Comparison, 0)
    body: list[str] = []
    for record in sorted(comparisons, key=lambda c: _CHECK_ORDER[c.check_id]):
        shown = display_classification(record)
        tallies[shown] += 1
        before = record.before.value if record.before is not None else "no earlier result"
        line = f"- {check_label(record.check_id)}: {before} -> {record.after.value}: {shown.value}"
        if shown != record.classification:
            line += f" (recorded as {record.classification.value}, which its statuses do not support)"
        reason = safe(record.reason, 200)
        if reason:
            line += f" - {reason}"
        body.append(line)
    if not body:
        head.append("No checks could be compared.")
    tail = [" | ".join(f"{kind.value} {tallies[kind]}" for kind in Comparison), FIXED_RULE]
    text = _join(head, body, tail)
    return text if len(text) <= MAX_SUMMARY_CHARS else _fit(head, body, tail, MAX_SUMMARY_CHARS)


# ----------------------------------------------------------------------------------------------
# Repair prompt
# ----------------------------------------------------------------------------------------------


def _no_prompt_message(record: Guidance, label: str) -> str:
    status = record.original_status
    if status == CheckStatus.PASS:
        return f"No repair prompt for {label}: it passed in this run, so there is nothing to repair."
    if status == CheckStatus.SKIPPED:
        return (
            f"No repair prompt for {label}: it was SKIPPED (not evaluated in this run), so there is no "
            'observed defect to repair. Say "retest" after you change anything.'
        )
    if status == CheckStatus.INCONCLUSIVE:
        message = (
            f"No repair prompt for {label}: the result is INCONCLUSIVE, so {PRODUCT} could not confirm a "
            "defect. It writes repair prompts only for a verified FAIL."
        )
    else:
        message = (
            f"No repair prompt is available for {label}. The FAIL is real, but there is no copy-ready "
            "prompt for it. Use the steps below or the private report."
        )
    steps = [step for step in (safe(item, 200) for item in record.investigation_steps[:3]) if step]
    lines = [message]
    if steps:
        lines += ["", "What to check:"]
        lines += [f"{number}. {step}" for number, step in enumerate(steps, start=1)]
    lines += ["", 'Say "retest" after you change anything.']
    return "\n".join(lines)


def render_repair_prompt(g: Guidance) -> str:
    """Render the copy-ready repair prompt for one check.

    Only a FAIL with a non-empty ``repair_prompt`` gets a prompt: a header line, then the prompt
    inside a fenced code block whose opening and closing lines are exactly three backticks, then a
    retest hint. Inside the block, runs of three or more backticks are neutralised (fence_safe) so
    the text cannot close the fence. A prompt longer than MAX_PROMPT_CHARS is shortened, with a note.

    A PASS, INCONCLUSIVE or SKIPPED check, or a FAIL without a prompt, gets a plain message saying
    why there is no prompt and listing up to three investigation steps where they help. It never
    gets a code block, even if the record carries prompt text.
    """
    label = check_label(g.check_id)
    prompt = clean_text(g.repair_prompt, multiline=True)
    if g.original_status != CheckStatus.FAIL or not prompt:
        return _no_prompt_message(g, label)
    lines = [
        f"**Copy-ready repair prompt for {label} (FAIL).** Copy everything inside the box into your AI "
        "coding tool, or send it to your developer:",
        "",
        "```",
        fence_safe(truncate(prompt, MAX_PROMPT_CHARS)),
        "```",
        "",
    ]
    if len(prompt) > MAX_PROMPT_CHARS:
        lines.append("The prompt was shortened to fit the chat. The private report has the full prompt.")
    retest = 'After the fix is live, say "retest".'
    condition = safe(g.retest_condition, 240)
    if condition:
        retest += f" Retest condition: {condition}"
    lines.append(retest)
    return "\n".join(lines)
