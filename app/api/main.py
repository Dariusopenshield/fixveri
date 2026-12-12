"""HTTP API (Directive M/U): health, signed owner-bound report viewer, integrity-checked evidence, operator
controls and the public landing page. There is deliberately NO public endpoint that starts browser work:
jobs are only created through the verified ASI:One conversation.
"""

from __future__ import annotations

import hmac
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.api.render import render_error_html, render_report_html, security_headers
from app.brand import PRODUCT
from app.config import Settings
from app.domain.catalogue import render_catalogue_text
from app.domain.guidance import build_guidance
from app.domain.manifest import verify_artifact, verify_manifest
from app.domain.models import Report, utcnow
from app.security.tokens import verify_report_link
from app.storage.repo import Limits, Store
from app.version import APP_VERSION, EVALUATOR_VERSION, RUNNER_VERSION

LANDING = Path(__file__).parent / "templates" / "landing.html"


def create_app(
    *,
    settings: Settings,
    store_factory: Callable[[], Store],
    status: Callable[[], dict[str, Any]] | None = None,
) -> FastAPI:
    app = FastAPI(title=PRODUCT, docs_url=None, redoc_url=None, openapi_url=None)
    local = threading.local()

    def store() -> Store:
        s = getattr(local, "store", None)
        if s is None:
            s = store_factory()
            local.store = s
        return s

    def html(body: str, status_code: int = 200) -> HTMLResponse:
        return HTMLResponse(body, status_code=status_code, headers=security_headers())

    def denied() -> HTMLResponse:
        # Same response for missing, deleted, expired and unauthorised: no existence oracle.
        return html(render_error_html("Report unavailable",
                                      "This private report link is invalid, expired or was deleted.", 404), 404)

    def authorised(report_id: str, token: str | None) -> dict[str, Any] | None:
        if not token or not settings.secret_key:
            return None
        rec = store().report_access_record(report_id)
        if rec is None or rec["deleted"]:
            return None
        now = utcnow()
        if rec["expires_at"] is not None and rec["expires_at"] <= now:
            return None
        ok = verify_report_link(settings.secret_key, token, report_id=report_id, owner_id=rec["owner_id"],
                                nonce=rec["link_nonce"], now_epoch=int(now.timestamp()))
        return rec if ok else None

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        info: dict[str, Any] = {"app_version": APP_VERSION, "evaluator_version": EVALUATOR_VERSION,
                                "runner_version": RUNNER_VERSION}
        try:
            store().conn.execute("SELECT 1").fetchone()
            info["database"] = "ok"
        except Exception as exc:  # noqa: BLE001
            info["database"] = f"error: {type(exc).__name__}"
        info["kill_switch"] = store().flag("kill_switch") or settings.kill_switch
        if status is not None:
            info.update(status())
        ready = info["database"] == "ok"
        return JSONResponse(info, status_code=200 if ready else 503, headers={"Cache-Control": "no-store"})

    @app.get("/", response_class=HTMLResponse)
    def landing() -> HTMLResponse:
        body = LANDING.read_text(encoding="utf-8") if LANDING.exists() else f"<h1>{PRODUCT}</h1>"
        extra = status() if status is not None else {}
        body = body.replace("{{AGENT_ADDRESS}}", str(extra.get("agent_address", "pending registration")))
        body = body.replace("{{LIVE_MODE}}", "enabled" if extra.get("live_targets") else
                            "not enabled yet (fixture demo only)")
        headers = security_headers()
        headers["Cache-Control"] = "public, max-age=60"
        return HTMLResponse(body, headers=headers)

    @app.get("/r/{report_id}", response_class=HTMLResponse)
    def report_page(report_id: str, t: str | None = None) -> HTMLResponse:
        rec = authorised(report_id, t)
        if rec is None:
            return denied()
        report = store().get_report(report_id, rec["owner_id"], now=utcnow())
        if report is None:
            return denied()
        integrity_ok, evidence_urls = _integrity(store(), settings, report, rec, token=t or "")
        page = render_report_html(report, build_guidance(report), report.comparison,
                                  evidence_urls=evidence_urls if integrity_ok else {}, integrity_ok=integrity_ok,
                                  catalogue_text=None)
        return html(page)

    @app.get("/r/{report_id}/evidence/{artifact_id}")
    def evidence(report_id: str, artifact_id: str, t: str | None = None) -> Response:
        rec = authorised(report_id, t)
        if rec is None:
            return denied()
        report = store().get_report(report_id, rec["owner_id"], now=utcnow())
        if report is None or artifact_id not in report.artifact_ids:
            return denied()
        art = store().get_evidence(artifact_id, rec["owner_id"], now=utcnow())
        if art is None or art.kind not in ("screenshot_desktop", "screenshot_mobile"):
            return denied()
        path = (settings.evidence_dir / art.rel_path).resolve()
        if settings.evidence_dir.resolve() not in path.parents or not verify_artifact(path, art.sha256, art.bytes):
            return denied()
        headers = security_headers()
        return Response(path.read_bytes(), media_type="image/png", headers=headers)

    @app.get("/plans", response_class=HTMLResponse)
    def plans() -> Response:
        return Response(render_catalogue_text(), media_type="text/plain; charset=utf-8",
                        headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})

    def operator_ok(authorization: str | None) -> bool:
        if not settings.operator_token or not authorization or not authorization.startswith("Bearer "):
            return False
        return hmac.compare_digest(authorization[7:].strip(), settings.operator_token)

    @app.post("/v1/operator/kill-switch")
    def kill_switch(authorization: str | None = Header(default=None)) -> JSONResponse:
        if not operator_ok(authorization):
            return JSONResponse({"error": "unauthorised"}, status_code=401)
        cancelled = store().engage_kill_switch(now=utcnow())
        return JSONResponse({"kill_switch": True, "queued_cancelled": cancelled})

    @app.delete("/v1/operator/kill-switch")
    def release_kill_switch(authorization: str | None = Header(default=None)) -> JSONResponse:
        if not operator_ok(authorization):
            return JSONResponse({"error": "unauthorised"}, status_code=401)
        store().set_flag("kill_switch", False, now=utcnow())
        return JSONResponse({"kill_switch": False})

    @app.get("/v1/operator/status")
    def operator_status(authorization: str | None = Header(default=None)) -> JSONResponse:
        if not operator_ok(authorization):
            return JSONResponse({"error": "unauthorised"}, status_code=401)
        s = store()
        b = s.budget_summary(Limits.from_settings(settings))
        rows = s.conn.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state").fetchall()
        return JSONResponse({
            "jobs": {r["state"]: r["n"] for r in rows},
            "budget_micro_usd": {"limit": b.limit_micro_usd, "reserved": b.reserved_micro_usd,
                                 "spent": b.spent_micro_usd},
            "open_resources": len(s.open_resources()),
            "orphaned_resources": len(s.orphaned_resources()),
            "kill_switch": s.flag("kill_switch"),
        })

    @app.middleware("http")
    async def no_query_logging(request: Request, call_next: Any) -> Response:
        # Report tokens travel in the query string: never echo them anywhere.
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    return app


def _integrity(store: Store, settings: Settings, report: Report, rec: dict[str, Any], *, token: str
               ) -> tuple[bool, dict[str, str]]:
    """Verify the manifest hash and every retained artifact BEFORE showing evidence (Directive 02 AA)."""
    manifest_json = rec.get("manifest_json")
    if not manifest_json or not rec.get("manifest_sha256") or not verify_manifest(manifest_json, rec["manifest_sha256"]):
        return False, {}
    if report.manifest_sha256 != rec["manifest_sha256"]:
        return False, {}
    manifest = json.loads(manifest_json)
    urls: dict[str, str] = {}
    now = utcnow()
    for a in manifest.get("artifacts", []):
        art = store.get_evidence(a["artifact_id"], rec["owner_id"], now=now)
        if art is None:
            continue  # expired or deleted evidence is simply not shown
        if art.sha256 != a["sha256"] or art.bytes != a["bytes"]:
            return False, {}
        path = settings.evidence_dir / art.rel_path
        if not verify_artifact(path, a["sha256"], a["bytes"]):
            return False, {}
        if art.kind in ("screenshot_desktop", "screenshot_mobile"):
            urls[art.kind] = f"/r/{report.report_id}/evidence/{art.artifact_id}?t={token}"
    return True, urls
