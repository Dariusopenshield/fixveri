"""Deterministic conversation engine for the ASI:One / Agent Chat Protocol interface (Directive K, D02-05).

Pure with respect to networking: it reads/writes the store through ShipcheckService and returns the
text replies. It never runs a browser (jobs are admitted to the durable queue). User text is never
treated as identity: the principal is the SDK-verified sender address. Page-derived text only ever
reaches the user through the escaping renderers.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from app.brand import AGENT_HANDLE, PRODUCT, SLOGAN, VERIFICATION_META
from app.domain.catalogue import render_catalogue_text
from app.domain.models import (
    ALL_CHECKS,
    CHECK_TITLES,
    TERMINAL_JOB_STATES,
    CheckId,
    CheckStatus,
    Job,
    JobState,
    Owner,
    Report,
    RunMode,
    ScopeState,
    utcnow,
)
from app.domain.render_text import render_comparison, render_repair_prompt, render_report_summary
from app.security.redact import redact_text
from app.service import WELL_KNOWN_PATH, ServiceError, ShipcheckService
from app.storage.repo import AdmissionRejected

URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
CHECK_RE = re.compile(r"\bc\s*([1-5])\b", re.IGNORECASE)
QUOTED_RE = re.compile(r"[\"“”']([^\"“”']{1,200})[\"“”']")
# ASI:One delivers the @mention that addressed this agent inside the message text ("@agent1q... demo",
# "@fixveri demo"). A mention of an agent address or of our own handle, standing as its own word, carries
# no meaning for a command, so it is removed before parsing. Mentions inside URLs or emails are not words.
MENTION_RE = re.compile(
    r"(?<!\S)@(?:agent1[0-9a-z]{20,}" + (r"|" + re.escape(AGENT_HANDLE) if AGENT_HANDLE else "") + r")(?![\w-])[\s,:;]*",
    re.IGNORECASE,
)


def strip_mentions(text: str) -> str:
    """Remove @mentions of agent addresses and of this agent's handle; any other text is returned unchanged."""
    if "@" not in text:
        return text
    stripped = MENTION_RE.sub(" ", text)
    if stripped == text:
        return text
    return re.sub(r"[ \t]{2,}", " ", stripped).strip()

HELP = f"""**{PRODUCT}**: {SLOGAN}

Tell me what's broken. I open a website you own in an isolated browser, run five read-only checks and explain in plain English what a first visitor would hit:
C1 Reachability · C2 Primary content · C3 Mobile fit · C4 Call-to-action present · C5 Call-to-action destination
Then I give you a copy-ready repair prompt for your own coding tool and re-test after you fix it, with a before/after comparison.

- Try it now on a safe synthetic demo site: say **demo**
- Check your own website: say **check https://your-site.com** (you prove you control it first)
- Other commands: **status** · **report** · **details** · **prompt C5** · **retest** · **cancel** · **plans** · **delete my data**

I never submit forms, sign up, log in or pay, and I only check sites whose owner proved control. Results are five narrow checks, not a full QA, security or accessibility audit."""

REJECTION_TEXT = {
    "OWNER_BUSY": "You already have a check in progress. Say **status** to follow it or **cancel** to stop it.",
    "QUEUE_FULL": "The check queue is full right now. Please try again in a few minutes.",
    "BUDGET_EXHAUSTED": "The pilot's execution budget is fully used, so I can't start new checks right now.",
    "KILL_SWITCH": "New checks are paused by the operator at the moment. Please try again later.",
    "LIVE_TARGETS_DISABLED": "Real-site checks are switched off on this server. You can still try **demo**.",
    "SCOPE_NOT_ACTIVE": "The approved scope for that site is no longer active (expired or revoked). Start again with **check <url>**.",
    "SCOPE_VERSION_MISMATCH": "The approved scope changed since you asked. Please confirm again.",
    "SCOPE_NOT_FOUND": "I can't find an approved scope for that site.",
    "RETEST_SOURCE_INVALID": "The original report is no longer available, so a comparable retest isn't possible. Run a fresh check instead.",
    "IDEMPOTENCY_CONFLICT": "That request conflicts with an earlier one. Please ask again.",
}


def _clean(text: str, n: int = 200) -> str:
    return " ".join("".join(ch for ch in text if ch.isprintable()).split())[:n]


class ChatEngine:
    def __init__(self, service: ShipcheckService, *, evidence_dir: Path | None = None,
                 clock: Callable[[], datetime] = utcnow) -> None:
        self.svc = service
        self.store = service.store
        self.clock = clock
        self.evidence_dir = evidence_dir or service.settings.evidence_dir
        self.lock = threading.Lock()  # agent handlers and the notifier share one sqlite connection

    # ------------------------------------------------------------------ entry points
    def handle(self, principal: str, text: str, msg_id: str) -> list[str]:
        with self.lock:
            if not self.store.mark_message_seen(msg_id, principal, now=self.clock()):
                return []  # duplicate delivery: already processed, acknowledge only
            owner = self.svc.owner_for(principal)
            state = self.store.get_conversation(principal)
            try:
                replies = self._dispatch(owner, state, strip_mentions((text or "").strip()), msg_id)
            except ServiceError as exc:
                replies = [exc.message]
            self.store.put_conversation(principal, state, now=self.clock())
            return replies

    def welcome(self) -> list[str]:
        return [HELP]

    def pending_notifications(self) -> list[tuple[str, str, str]]:
        """(job_id, principal, text) for finished jobs that have not been announced yet."""
        with self.lock:
            out = []
            for job, principal in self.store.pending_notifications():
                out.append((job.job_id, principal, self._notification_text(job, principal)))
            return out

    def mark_notified(self, job_id: str) -> None:
        with self.lock:
            self.store.mark_notified(job_id, now=self.clock())

    # ------------------------------------------------------------------ dispatch
    def _dispatch(self, owner: Owner, st: dict[str, Any], text: str, msg_id: str) -> list[str]:
        low = text.lower().strip(" .!?")
        if not low or low in {"help", "hi", "hello", "hey", "start", "menu", "?"}:
            return [HELP]

        draft = st.get("draft")
        if draft and draft.get("step") in {"heading", "cta", "destination"} and not self._is_command(low):
            return self._draft_answer(owner, st, text)

        # Exact multi-word phrases first, so prefix rules below cannot swallow them
        # ("check again" is a retest, "demo fix" is the demo fix, "check proof" is verify).
        if low in {"fix demo", "apply demo fix", "demo fix", "fix the demo"}:
            return self._fix_demo(owner)
        if low in {"reset demo", "break demo", "demo reset"}:
            self.svc.set_demo_variant(owner, "A")
            return ["The demo site is back to its original version with both planted problems."]
        if low.startswith("retest") or low in {"re-test", "test again", "check again", "run again", "check it again"}:
            return self._retest(owner, st)
        if low in {"verify", "verified", "done", "i added it", "check proof"} or low.startswith("verify"):
            return self._verify(owner, st)
        if low in {"demo", "try demo", "run demo", "demo please", "show me", "try it"} or low.startswith("demo"):
            return self._demo(owner, st)
        if low.startswith("check ") or (URL_RE.search(text) and not draft):
            return self._check_url(owner, st, text)
        if low in {"confirm", "yes", "y", "run", "go", "ok", "start check", "run it"} or low.startswith("confirm"):
            return self._confirm(owner, st, msg_id)
        if low in {"cancel", "stop", "abort"}:
            return self._cancel(owner, st)
        if low in {"status", "progress", "where is it", "how is it going"}:
            return self._status(owner)
        if low in {"report", "results", "result", "show report", "summary"}:
            st["detail"] = "simple"
            return self._report(owner, st, "simple")
        if low in {"details", "detail", "technical", "more", "show details", "technical details"}:
            st["detail"] = "technical"
            return self._report(owner, st, "technical")
        if low.startswith(("prompt", "repair", "fix prompt", "how do i fix", "how to fix")):
            return self._prompt(owner, text)
        if low in {"link", "report link", "share link"}:
            return self._link(owner)
        if low in {"plans", "pricing", "price", "prices", "plan", "tiers"}:
            return [render_catalogue_text()]
        if low in {"delete report", "delete the report"}:
            return self._delete_report(owner)
        if low in {"forget me", "delete my data", "delete everything", "erase my data"}:
            st["pending"] = {"kind": "forget"}
            return ["This deletes all your reports, evidence, approved scopes and conversation state. "
                    "Reply **confirm** to delete, or anything else to keep them."]
        if low in {"revoke", "revoke scope", "revoke access"}:
            return self._revoke(owner, st)
        if low in {"screenshots on", "screenshots off"}:
            return self._screenshots(st, low.endswith("on"))
        if low in {"why", "about", "what is this", "who are you"}:
            return [HELP]
        return ["I didn't catch that. Say **demo** to see a check on a safe test site, "
                "**check https://your-site.com** for your own site, or **help** for all commands."]

    @staticmethod
    def _is_command(low: str) -> bool:
        """While a draft question is open, only unmistakable commands interrupt it; anything else (for
        example a heading such as "Check out our app") is the answer to the question."""
        if URL_RE.search(low) and low.startswith("check "):
            return True
        return low in {"help", "demo", "verify", "confirm", "cancel", "status", "report", "details", "retest",
                       "plans", "pricing", "revoke", "link", "reset", "start over", "forget me", "delete my data"}

    # ------------------------------------------------------------------ demo
    def _demo(self, owner: Owner, st: dict[str, Any]) -> list[str]:
        scope = self.svc.demo_scope(owner)
        self.svc.set_demo_variant(owner, "A")
        st["pending"] = {"kind": "run", "scope_id": scope.scope_id}
        st.pop("draft", None)
        return [
            f"**Demo on a synthetic {PRODUCT} test site (FIXTURE)** with two planted problems. "
            "Nothing real is touched.\n\n"
            "I'll check, in an isolated browser:\n"
            "1. the page loads\n"
            f"2. the heading \"{scope.config.expected_heading}\" is visible\n"
            "3. the page fits a 390 px phone screen\n"
            f"4. a visible \"{scope.config.cta_name}\" link exists\n"
            "5. that link leads to a working page\n\n"
            "Reply **confirm** to run it (usually under a minute)."
        ]

    def _fix_demo(self, owner: Owner) -> list[str]:
        self.svc.set_demo_variant(owner, "B")
        return ["Done. I applied the fix to **your synthetic demo site only**: it simulates you fixing your own site "
                f"with your coding tool. ({PRODUCT} never edits real websites.)\n\nNow say **retest** to verify it "
                "with the same five checks and compare before vs after."]

    # ------------------------------------------------------------------ live scope proposal
    def _check_url(self, owner: Owner, st: dict[str, Any], text: str) -> list[str]:
        m = URL_RE.search(text)
        if not m:
            return ["Send the full address, for example: **check https://your-site.com**"]
        if not self.svc.live_allowed():
            return ["Real-site checks are switched off on this server until its network-isolation self-test passes, "
                    "so I can't open other websites yet. You can run the complete flow on the demo site: say **demo**."]
        url = m.group(0).rstrip(").,;")
        quoted = QUOTED_RE.findall(text)
        draft: dict[str, Any] = {"step": "heading", "target_url": url}
        rest = text[m.end():]
        lower_rest = rest.lower()
        if quoted and ("heading" in lower_rest or "title" in lower_rest):
            draft["heading"] = _clean(quoted[0])
            if len(quoted) > 1:
                draft["cta"] = _clean(quoted[1], 120)
        path = re.search(r"(?:goes to|to|destination|->|→)\s+(/[^\s\"']*)", rest)
        if path:
            draft["destination"] = path.group(1)
        st["draft"] = draft
        st.pop("pending", None)
        return self._next_draft_question(owner, st)

    def _draft_answer(self, owner: Owner, st: dict[str, Any], text: str) -> list[str]:
        draft = st["draft"]
        value = (QUOTED_RE.findall(text) or [text])[0]
        if draft["step"] == "heading":
            draft["heading"] = _clean(value)
        elif draft["step"] == "cta":
            draft["cta"] = _clean(value, 120)
        elif draft["step"] == "destination":
            draft["destination"] = _clean(value, 300)
        return self._next_draft_question(owner, st)

    def _next_draft_question(self, owner: Owner, st: dict[str, Any]) -> list[str]:
        d = st["draft"]
        if not d.get("heading"):
            d["step"] = "heading"
            return ["What main heading should a first visitor see on that page? Send the exact text, "
                    "for example: Welcome to Acme"]
        if not d.get("cta"):
            d["step"] = "cta"
            return ["What is the exact text of the button or link you care most about? For example: Sign up"]
        if not d.get("destination"):
            d["step"] = "destination"
            return ["Where should that link take people? Send the path on the same site, for example: /signup"]
        try:
            proposal = self.svc.propose_live_scope(
                owner, target_url=d["target_url"], expected_heading=d["heading"], cta_name=d["cta"],
                cta_destination=d["destination"], screenshots_consented=bool(st.get("screenshots")),
            )
        except ServiceError as exc:
            st.pop("draft", None)
            return [exc.message + " Start again with **check https://your-site.com**."]
        host = proposal.scope.config.allowed_hosts[0]
        st["draft"] = {"step": "proof", "scope_id": proposal.scope.scope_id}
        return [
            f"Got it. Before I open **{host}** I need proof that you control it (a public address is not permission).\n\n"
            "Add ONE of these, then say **verify**:\n"
            f"1. In the page's <head>: `<meta name=\"{VERIFICATION_META}\" content=\"{proposal.token}\">`\n"
            f"2. Or a file at `https://{host}{WELL_KNOWN_PATH}` containing only: `{proposal.token}`\n\n"
            "The token expires in 48 hours. Screenshots of your site stay off unless you say **screenshots on**. "
            f"Approved scope: page {proposal.scope.config.target_url}, heading \"{d['heading']}\", "
            f"link \"{d['cta']}\" -> {proposal.scope.config.cta_destination}."
        ]

    def _screenshots(self, st: dict[str, Any], on: bool) -> list[str]:
        st["screenshots"] = on
        return [("Screenshots ON for your next scope: private, deleted after the retention period."
                 if on else "Screenshots OFF: reports will contain structured observations only.")]

    def _verify(self, owner: Owner, st: dict[str, Any]) -> list[str]:
        draft = st.get("draft") or {}
        scope_id = draft.get("scope_id")
        if not scope_id:
            return ["There is nothing to verify yet. Start with **check https://your-site.com**."]
        result, scope = self.svc.verify_live_scope(owner, scope_id)
        if not result.ok or scope is None:
            return [f"I couldn't verify ownership yet: {result.detail}. Check the tag or file is published, "
                    "then say **verify** again."]
        st.pop("draft", None)
        st["pending"] = {"kind": "run", "scope_id": scope.scope_id}
        method = "meta tag" if result.method and result.method.value == "META_TAG" else "verification file"
        return [f"Ownership verified via {method}. Approved scope is active for 14 days (say **revoke** to end it). "
                "Reply **confirm** to run the five checks now."]

    # ------------------------------------------------------------------ jobs
    def _confirm(self, owner: Owner, st: dict[str, Any], msg_id: str) -> list[str]:
        pending = st.get("pending")
        if not pending:
            return ["There's nothing waiting for confirmation. Say **demo** or **check https://your-site.com**."]
        if pending.get("kind") == "forget":
            st.clear()
            paths = self.svc.forget_owner(owner)
            self._purge(paths)
            return ["Deleted: your reports, evidence, approved scopes and conversation state. "
                    "Only anonymous counters (job timings and status counts) remain."]
        scope = self.store.get_scope_for_owner(pending["scope_id"], owner.owner_id)
        if scope is None or scope.state != ScopeState.ACTIVE:
            st.pop("pending", None)
            return [REJECTION_TEXT["SCOPE_NOT_ACTIVE"]]
        try:
            admission = self.svc.request_check(owner, scope, idempotency_key=f"chat:{msg_id}",
                                               retest_of_report_id=pending.get("report_id"))
        except AdmissionRejected as exc:
            return [REJECTION_TEXT.get(exc.code, f"I couldn't start the check ({exc.code}).")]
        st.pop("pending", None)
        job = admission.job
        st["last_job_id"] = job.job_id
        pos = self.svc.queue_position(job)
        label = "retest" if pending.get("report_id") else "check"
        where = f" (queue position {pos})" if pos else ""
        mode = "synthetic FIXTURE site" if scope.mode == RunMode.FIXTURE else "your verified site"
        return [f"Queued your {label} of the {mode}: job `{job.job_id}`{where}. "
                "I'll post the results here when it finishes. Say **status** any time."]

    def _cancel(self, owner: Owner, st: dict[str, Any]) -> list[str]:
        st.pop("pending", None)
        job = self.svc.latest_job(owner)
        if job is None or job.state in TERMINAL_JOB_STATES:
            return ["You have no check in progress."]
        state = self.svc.cancel(owner, job)
        if state == JobState.CANCELLED:
            return [f"Cancelled job `{job.job_id}` before it started."]
        return [f"Stopping job `{job.job_id}`: the isolated browser will be shut down and no result will be kept as a pass."]

    def _status(self, owner: Owner) -> list[str]:
        job = self.svc.latest_job(owner)
        if job is None:
            return ["You haven't run a check yet. Say **demo** to try one."]
        if job.state == JobState.QUEUED:
            pos = self.svc.queue_position(job)
            return [f"Job `{job.job_id}` is QUEUED" + (f" (position {pos})." if pos else ".")]
        if job.state == JobState.RUNNING:
            started = job.started_at.strftime("%H:%M:%S UTC") if job.started_at else "just now"
            return [f"Job `{job.job_id}` is RUNNING in the isolated browser (started {started}, attempt {job.attempts})."]
        extra = f" ({job.error_code})" if job.error_code else ""
        return [f"Job `{job.job_id}` finished: {job.state.value}{extra}. Say **report** for the results."]

    # ------------------------------------------------------------------ reports
    def _latest_report(self, owner: Owner) -> Report | None:
        return self.svc.latest_report(owner)

    def _report(self, owner: Owner, st: dict[str, Any], detail: str) -> list[str]:
        report = self._latest_report(owner)
        if report is None:
            job = self.svc.latest_job(owner)
            if job is not None and job.state not in TERMINAL_JOB_STATES:
                return self._status(owner)
            return ["No report available yet (or it was deleted / expired). Say **demo** to run one."]
        guidance = self.svc.guidance(report)
        text = render_report_summary(report, guidance, link=self.svc.report_link(owner, report),
                                     detail=detail)  # type: ignore[arg-type]
        out = [text]
        if report.comparison:
            out.append(render_comparison(report.comparison, report.retest_of_report_id or "?", report.report_id))
        return out

    def _prompt(self, owner: Owner, text: str) -> list[str]:
        report = self._latest_report(owner)
        if report is None:
            return ["No report yet. Run a check first (say **demo**)."]
        guidance = self.svc.guidance(report)
        m = CHECK_RE.search(text)
        if m:
            cid = CheckId(f"C{m.group(1)}")
            g = next((x for x in guidance if x.check_id == cid), None)
        else:
            g = next((x for x in guidance if x.original_status == CheckStatus.FAIL), None)
            if g is None:
                return ["No check failed in your latest report, so there is nothing to repair. "
                        "INCONCLUSIVE or SKIPPED checks get an explanation instead of a repair prompt (say **report**)."]
        if g is None:
            return ["Say **prompt C1** … **prompt C5**."]
        return [render_repair_prompt(g)]

    def _retest(self, owner: Owner, st: dict[str, Any]) -> list[str]:
        report = self._latest_report(owner)
        if report is None:
            return ["There's no earlier report to compare against. Run a check first."]
        scope = self.svc.scope_for_report(owner, report)
        if scope is None or not scope.is_usable(self.clock()):
            return [REJECTION_TEXT["SCOPE_NOT_ACTIVE"]]
        st["pending"] = {"kind": "run", "scope_id": scope.scope_id, "report_id": report.report_id}
        site = "the synthetic demo site" if scope.mode == RunMode.FIXTURE else scope.config.target_url
        return [f"I'll re-run the same five checks on {site} with the same scope and evaluator, as a NEW job linked to "
                f"report `{report.report_id}` (the original stays unchanged). Reply **confirm** to start."]

    def _link(self, owner: Owner) -> list[str]:
        report = self._latest_report(owner)
        if report is None:
            return ["No report available."]
        link = self.svc.report_link(owner, report)
        if not link:
            return ["Private report links are not enabled on this server; the chat report above is complete."]
        return [f"Private report (only for you, expires; don't share it): {link}"]

    def _delete_report(self, owner: Owner) -> list[str]:
        report = self._latest_report(owner)
        if report is None:
            return ["No report to delete."]
        paths = self.svc.delete_report(owner, report) or []
        self._purge(paths)
        return [f"Deleted report `{report.report_id}` and {len(paths)} evidence file(s)."]

    def _revoke(self, owner: Owner, st: dict[str, Any]) -> list[str]:
        live = [s for s in self.store.list_scopes(owner.owner_id)
                if s.mode == RunMode.LIVE and s.state in (ScopeState.ACTIVE, ScopeState.PENDING_PROOF)]
        if not live:
            return ["You have no active website approvals to revoke."]
        n = sum(self.svc.revoke(owner, s.scope_id) for s in live)
        st.pop("pending", None)
        st.pop("draft", None)
        return [f"Revoked {len(live)} approval(s); {n} queued check(s) cancelled. I won't open those sites again "
                "unless you re-verify."]

    # ------------------------------------------------------------------ notifications
    def _notification_text(self, job: Job, principal: str) -> str:
        owner = self.svc.owner_for(principal)
        if job.state == JobState.CANCELLED:
            return f"Job `{job.job_id}` was cancelled ({job.error_code or 'by request'}). No results were kept as passes."
        report = self.svc.report_for_job(owner, job)
        if report is None:
            return (f"Job `{job.job_id}` ended as {job.state.value} ({job.error_code or 'no details'}) without a report. "
                    "Nothing was marked as passed. Say **demo** or **retest** to try again.")
        guidance = self.svc.guidance(report)
        text = render_report_summary(report, guidance, link=self.svc.report_link(owner, report), detail="simple")
        if report.comparison:
            text += "\n\n" + render_comparison(report.comparison, report.retest_of_report_id or "?", report.report_id)
        elif any(c.status == CheckStatus.FAIL for c in report.checks) and report.mode == RunMode.FIXTURE:
            text += "\n\nNext: say **prompt C5** for a copy-ready repair prompt, then **fix demo** and **retest**."
        return text

    # ------------------------------------------------------------------ files
    def _purge(self, rel_paths: list[str]) -> None:
        root = self.evidence_dir.resolve()
        for rel in rel_paths:
            p = (root / rel).resolve()
            if root in p.parents:
                p.unlink(missing_ok=True)


def check_title(cid: CheckId) -> str:
    return CHECK_TITLES[cid]


__all__ = ["ChatEngine", "HELP", "ALL_CHECKS", "check_title", "redact_text"]
