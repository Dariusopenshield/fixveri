"""Service layer: the only orchestration surface used by the chat agent and the HTTP API.

AUTHORISE -> PLAN -> RUN -> ASSERT -> EXPLAIN -> GUIDE -> RETEST -> PROVE.
The chat handler calls these methods; none of them runs a browser (jobs are only admitted to the
durable queue; the worker executes them). Every operation is owner-bound.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from app.brand import USER_AGENT_PRODUCT, VERIFICATION_META
from app.brand import WELL_KNOWN_PATH as BRAND_WELL_KNOWN_PATH
from app.config import Settings
from app.domain.guidance import build_guidance
from app.domain.models import (
    Guidance,
    Job,
    JobRequest,
    JobState,
    Owner,
    Report,
    RunMode,
    ScopeConfig,
    ScopeState,
    VerificationMethod,
    VerifiedScope,
    sha256_hex,
    utcnow,
)
from app.security.egress_proxy import EgressPolicy, ProxyThread
from app.security.tokens import sign_report_link
from app.security.urlpolicy import PolicyViolation, validate_target_url
from app.storage.repo import Admission, AdmissionRejected, Limits, Store

FIXTURE_HEADING = "Ship faster with Acme Launch"
FIXTURE_CTA = "Register"
FIXTURE_CTA_PATH = "/register"
PROOF_TTL = timedelta(hours=48)
SCOPE_TTL = timedelta(days=14)
WELL_KNOWN_PATH = BRAND_WELL_KNOWN_PATH
_META_NAME = re.escape(VERIFICATION_META)
_META_RE = re.compile(
    r"""<meta\s+[^>]*?(?:name\s*=\s*["']""" + _META_NAME + r"""["'][^>]*?content\s*=\s*["']([A-Za-z0-9_\-]{16,80})["']"""
    r"""|content\s*=\s*["']([A-Za-z0-9_\-]{16,80})["'][^>]*?name\s*=\s*["']""" + _META_NAME + r"""["'])""",
    re.IGNORECASE,
)


class FixtureControl(Protocol):
    def set_variant(self, site_token: str, variant: str) -> None: ...


@dataclass(frozen=True)
class ProofResult:
    ok: bool
    method: VerificationMethod | None
    detail: str


@dataclass(frozen=True)
class Proposal:
    scope: VerifiedScope
    token: str


class ServiceError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def demo_token(owner_id: str) -> str:
    return hashlib.sha256(owner_id.encode()).hexdigest()[:12]


class OwnershipVerifier:
    """Fetches the owner's proof THROUGH the egress proxy (public IPs only, DNS pinned, approved host
    only, GET only, size-bounded). Never follows redirects."""

    def __init__(self, settings: Settings, *, resolver: Callable[..., Any] | None = None) -> None:
        self.settings = settings
        self.resolver = resolver

    def verify(self, target_url: str, token_hash: str) -> ProofResult:
        host = (urlsplit(target_url).hostname or "").lower()
        policy = EgressPolicy(
            mode=RunMode.LIVE, navigation_hosts=frozenset({host}), subresource_hosts=frozenset(),
            fixture_map={}, demo_host_pattern=False, max_requests=6,
        )
        proxy = ProxyThread(policy, resolver=self.resolver, bind_host=self.settings.proxy_bind_host)
        try:
            phost, pport = proxy.start()
            with httpx.Client(proxy=f"http://{phost}:{pport}", timeout=10.0, follow_redirects=False,
                              headers={"User-Agent": f"{USER_AGENT_PRODUCT} ownership verification"}) as client:
                body = self._get(client, f"https://{host}{WELL_KNOWN_PATH}", 4096)
                if body is not None and self._match(body.strip(), token_hash):
                    return ProofResult(True, VerificationMethod.WELL_KNOWN_FILE, "verification file found")
                page = self._get(client, target_url, 512_000)
                if page is not None:
                    for m in _META_RE.finditer(page):
                        cand = m.group(1) or m.group(2)
                        if cand and self._match(cand, token_hash):
                            return ProofResult(True, VerificationMethod.META_TAG, "verification meta tag found")
            return ProofResult(False, None, "token not found in the meta tag or the verification file")
        except Exception as exc:  # noqa: BLE001 - verification fails closed
            return ProofResult(False, None, f"could not fetch proof ({type(exc).__name__})")
        finally:
            proxy.stop()

    @staticmethod
    def _get(client: httpx.Client, url: str, limit: int) -> str | None:
        with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                return None
            buf = b""
            for chunk in resp.iter_bytes():
                buf += chunk
                if len(buf) > limit:
                    buf = buf[:limit]
                    break
            return buf.decode("utf-8", "replace")

    @staticmethod
    def _match(candidate: str, token_hash: str) -> bool:
        if not candidate or len(candidate) > 100:
            return False
        return hmac.compare_digest(sha256_hex(candidate), token_hash)


class ShipcheckService:
    def __init__(
        self,
        store: Store,
        settings: Settings,
        *,
        fixture: FixtureControl | None = None,
        fixture_port: int | None = None,
        verifier: OwnershipVerifier | None = None,
        live_allowed: Callable[[], bool] = lambda: False,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.store = store
        self.settings = settings
        self.fixture = fixture
        self.fixture_port = fixture_port if fixture_port is not None else settings.fixture_port
        self.verifier = verifier
        self.live_allowed = live_allowed
        self.clock = clock
        self.limits = Limits.from_settings(settings)

    # ------------------------------------------------------------------ owners
    def owner_for(self, principal: str) -> Owner:
        return self.store.get_or_create_owner(principal, now=self.clock())

    # ------------------------------------------------------------------ demo (FIXTURE)
    def demo_host(self, owner: Owner) -> str:
        return f"demo-{demo_token(owner.owner_id)}.fixture.test"

    def demo_scope(self, owner: Owner) -> VerifiedScope:
        """Create (or reuse) this owner's synthetic demo site scope. Operator-owned fixture: no proof needed."""
        host = self.demo_host(owner)
        for s in self.store.list_scopes(owner.owner_id):
            if s.mode == RunMode.FIXTURE and s.is_usable(self.clock()) and host in s.config.allowed_hosts:
                return s
        base = f"http://{host}:{self.fixture_port}"
        cfg = ScopeConfig(
            target_url=base + "/", allowed_hosts=(host,), expected_heading=FIXTURE_HEADING, cta_name=FIXTURE_CTA,
            cta_destination=base + FIXTURE_CTA_PATH, screenshots_consented=True,
        )
        return self.store.create_scope(owner.owner_id, RunMode.FIXTURE, cfg, VerificationMethod.FIXTURE_OPERATOR,
                                       state=ScopeState.ACTIVE, now=self.clock(),
                                       expires_at=self.clock() + timedelta(days=30))

    def set_demo_variant(self, owner: Owner, variant: str) -> None:
        if self.fixture is None:
            raise ServiceError("FIXTURE_UNAVAILABLE", "The demo site is not running on this server.")
        self.fixture.set_variant(demo_token(owner.owner_id), variant)

    # ------------------------------------------------------------------ live scopes
    def propose_live_scope(
        self, owner: Owner, *, target_url: str, expected_heading: str, cta_name: str, cta_destination: str,
        screenshots_consented: bool = False,
    ) -> Proposal:
        try:
            target = validate_target_url(target_url, mode=RunMode.LIVE)
        except PolicyViolation as exc:
            raise ServiceError("BAD_TARGET", f"That address cannot be checked ({exc.code}).") from exc
        host = (urlsplit(target).hostname or "").lower()
        dest = cta_destination.strip()
        if dest.startswith("/"):
            dest = f"https://{host}{dest}"
        try:
            dest = validate_target_url(dest, mode=RunMode.LIVE)
        except PolicyViolation as exc:
            raise ServiceError("BAD_DESTINATION", f"That link destination cannot be checked ({exc.code}).") from exc
        if (urlsplit(dest).hostname or "").lower() != host:
            raise ServiceError("DESTINATION_HOST", "For now the link destination must be on the same website.")
        cfg = ScopeConfig(target_url=target, allowed_hosts=(host,), expected_heading=expected_heading.strip(),
                          cta_name=cta_name.strip(), cta_destination=dest, screenshots_consented=screenshots_consented)
        token = secrets.token_urlsafe(24)
        scope = self.store.create_scope(owner.owner_id, RunMode.LIVE, cfg, VerificationMethod.META_TAG,
                                        state=ScopeState.PENDING_PROOF, now=self.clock(),
                                        expires_at=self.clock() + PROOF_TTL, verification_token_hash=sha256_hex(token))
        return Proposal(scope=scope, token=token)

    def verify_live_scope(self, owner: Owner, scope_id: str) -> tuple[ProofResult, VerifiedScope | None]:
        scope = self.store.get_scope_for_owner(scope_id, owner.owner_id)
        if scope is None or scope.state != ScopeState.PENDING_PROOF:
            raise ServiceError("NO_PENDING_SCOPE", "There is no website waiting for ownership proof.")
        if scope.expires_at is not None and self.clock() >= scope.expires_at:
            raise ServiceError("PROOF_EXPIRED", "That verification token expired. Start again with check <url>.")
        if self.verifier is None or not self.live_allowed():
            raise ServiceError("LIVE_DISABLED", "Real-site checks are not enabled on this server yet.")
        token_hash = self.store.scope_token_hash(scope_id, owner.owner_id)
        if not token_hash:
            raise ServiceError("NO_TOKEN", "No verification token on record.")
        result = self.verifier.verify(scope.config.target_url, token_hash)
        if not result.ok:
            return result, None
        active = self.store.activate_scope(scope_id, owner.owner_id, now=self.clock(),
                                           expires_at=self.clock() + SCOPE_TTL, method=result.method)
        return result, active

    def revoke(self, owner: Owner, scope_id: str) -> int:
        return self.store.revoke_scope(scope_id, owner.owner_id, now=self.clock())

    # ------------------------------------------------------------------ jobs
    def request_check(self, owner: Owner, scope: VerifiedScope, *, idempotency_key: str,
                      retest_of_report_id: str | None = None) -> Admission:
        req = JobRequest(owner_id=owner.owner_id, scope_id=scope.scope_id, scope_version=scope.version,
                         idempotency_key=idempotency_key, retest_of_report_id=retest_of_report_id)
        live_ok = scope.mode != RunMode.LIVE or self.live_allowed()
        return self.store.admit_job(req, now=self.clock(), limits=self.limits, live_allowed=live_ok)

    def latest_job(self, owner: Owner) -> Job | None:
        return self.store.latest_job_for_owner(owner.owner_id)

    def queue_position(self, job: Job) -> int | None:
        return self.store.queue_position(job.job_id)

    def cancel(self, owner: Owner, job: Job) -> JobState | None:
        return self.store.request_cancel(job.job_id, owner.owner_id, now=self.clock())

    # ------------------------------------------------------------------ reports
    def report_for_job(self, owner: Owner, job: Job) -> Report | None:
        return self.store.get_report_by_job(job.job_id, owner.owner_id, now=self.clock())

    def latest_report(self, owner: Owner) -> Report | None:
        return self.store.latest_report(owner.owner_id, now=self.clock())

    def guidance(self, report: Report) -> list[Guidance]:
        return build_guidance(report)

    def report_link(self, owner: Owner, report: Report) -> str | None:
        # A link is only useful to a remote ASI:One user when it points at a public HTTPS address: a loopback or
        # plain-HTTP base URL would hand judges and customers a dead (or insecure) link, so none is offered.
        if not self.settings.secret_key or not self.settings.public_base_url.startswith("https://"):
            return None
        rec = self.store.report_access_record(report.report_id)
        if rec is None or rec["deleted"]:
            return None
        exp = min(self.clock() + timedelta(seconds=self.settings.report_link_ttl_s), rec["expires_at"])
        token = sign_report_link(self.settings.secret_key, report_id=report.report_id, owner_id=owner.owner_id,
                                 nonce=rec["link_nonce"], expires_at_epoch=int(exp.timestamp()))
        return f"{self.settings.public_base_url}/r/{report.report_id}?t={token}"

    def delete_report(self, owner: Owner, report: Report) -> list[str] | None:
        return self.store.delete_report(report.report_id, owner.owner_id, now=self.clock())

    def forget_owner(self, owner: Owner) -> list[str]:
        return self.store.forget_owner(owner.owner_id, now=self.clock())

    def scope_for_report(self, owner: Owner, report: Report) -> VerifiedScope | None:
        job = self.store.get_job_for_owner(report.job_id, owner.owner_id)
        return self.store.get_scope_for_owner(job.scope_id, owner.owner_id) if job else None


__all__ = [
    "AdmissionRejected", "FixtureControl", "OwnershipVerifier", "Proposal", "ProofResult", "ServiceError",
    "ShipcheckService", "demo_token", "WELL_KNOWN_PATH", "Mapping",
]
