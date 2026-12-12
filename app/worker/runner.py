"""Controller side of browser execution (Directive G + F + AC).

For every job the controller:
  1. starts a dedicated egress proxy whose policy is derived ONLY from the owner-approved scope,
  2. launches the isolated browser subprocess with a minimal environment (no secrets, no DB path),
     optionally under a network-confined OS user (SHIPCHECK_RUNNER_PREFIX) that can reach nothing
     except the proxy address,
  3. enforces the overall deadline and cancellation by killing the whole process tree,
  4. converts the raw output into typed RunObservations, refining tunnel failures with the proxy's
     own decisions, and
  5. tears everything down in `finally` (proxy stopped, process tree killed, resource released).
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from app.config import Settings
from app.domain.models import (
    CtaCandidate,
    DestinationObservation,
    EgressDecision,
    Job,
    PageObservation,
    RunMode,
    RunnerErrorCode,
    RunObservations,
    VerifiedScope,
    utcnow,
)
from app.security.egress_proxy import EgressPolicy, ProxyThread
from app.version import RUNNER_VERSION

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Environment variables the browser subprocess may inherit. Everything else (API keys, agent seed,
# secret keys, database paths) is withheld by construction.
_ENV_ALLOW = (
    "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP", "TMPDIR", "LOCALAPPDATA",
    "APPDATA", "USERPROFILE", "HOME", "PLAYWRIGHT_BROWSERS_PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR",
)


def minimal_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_ALLOW if k in os.environ}
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def kill_confined(runner_kill: tuple[str, ...]) -> bool:
    """Kill every process of the confined runner user. Needed because the service user cannot signal
    processes owned by another uid; the command is a single sudo-permitted pkill (deploy/sudoers)."""
    if not runner_kill:
        return False
    try:
        subprocess.run(list(runner_kill), capture_output=True, timeout=15, check=False)  # noqa: S603 - fixed argv
        return True
    except Exception:  # noqa: BLE001
        return False


def kill_tree(proc: subprocess.Popen[bytes], runner_kill: tuple[str, ...] = ()) -> None:
    """Kill the runner and every child (Playwright driver, Chromium processes)."""
    if runner_kill:
        kill_confined(runner_kill)
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15)  # noqa: S603, S607 - fixed argv, Windows dev only
        else:
            import signal

            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001 - fall back to killing the direct child
        try:
            proc.kill()
        except Exception:  # noqa: BLE001, S110 - e.g. EPERM on a setuid wrapper; runner_kill covers it
            pass


@dataclass(frozen=True)
class RunnerOutput:
    observations: RunObservations
    screenshots: dict[str, bytes] = field(default_factory=dict)  # kind -> PNG bytes
    pid: int | None = None
    elapsed_ms: int = 0
    stderr_tail: str = ""


class BrowserRunner(Protocol):
    def run(
        self,
        job: Job,
        scope: VerifiedScope,
        *,
        cancel_check: Callable[[], bool],
        on_spawn: Callable[[int], None] | None = None,
    ) -> RunnerOutput: ...


def _host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return (urlsplit(url).hostname or "").lower() or None
    except ValueError:
        return None


def refine_tunnel_error(url: str | None, decisions: list[EgressDecision]) -> str:
    """Chromium reports every proxy refusal and upstream failure as a tunnel error; the proxy's own
    decision log says which it was."""
    host = _host(url)
    mine = [d for d in decisions if d.host == host]
    if any((not d.allowed) and d.reason == "DNS_FAILED" for d in mine):
        return "DNS_FAILED"
    if any(not d.allowed for d in mine):
        return "BLOCKED_BY_POLICY"
    if any(d.allowed for d in mine):
        return "CONNECTION_FAILED"
    return "NAVIGATION_ERROR"


def _page(raw: Mapping[str, Any] | None, decisions: list[EgressDecision], blocked: int) -> PageObservation | None:
    if not raw:
        return None
    nav_err = raw.get("navigation_error")
    if nav_err == "TUNNEL_FAILED":
        nav_err = refine_tunnel_error(raw.get("final_url") or raw.get("requested_url"), decisions)
    cands = tuple(
        CtaCandidate(role=str(c.get("role", "")), name=str(c.get("name", ""))[:120], href=c.get("href"),
                     visible=bool(c.get("visible")))
        for c in (raw.get("cta_candidates") or [])
    )
    return PageObservation(
        viewport=raw["viewport"],
        width=int(raw["width"]),
        height=int(raw["height"]),
        requested_url=str(raw.get("requested_url") or ""),
        final_url=raw.get("final_url"),
        status=raw.get("status"),
        redirect_chain=tuple(raw.get("redirect_chain") or ()),
        navigation_error=nav_err,
        visible_headings=tuple(str(h)[:200] for h in (raw.get("visible_headings") or ())),
        expected_text_visible=raw.get("expected_text_visible"),
        document_scroll_width=raw.get("document_scroll_width"),
        viewport_client_width=raw.get("viewport_client_width"),
        cta_candidates=cands,
        blocked_request_count=blocked,
        duration_ms=int(raw.get("duration_ms") or 0),
    )


def _destination(raw: Mapping[str, Any] | None, decisions: list[EgressDecision]) -> DestinationObservation | None:
    if not raw:
        return None
    nav_err = raw.get("navigation_error")
    if nav_err == "TUNNEL_FAILED":
        nav_err = refine_tunnel_error(raw.get("final_url") or raw.get("requested_url"), decisions)
    return DestinationObservation(
        requested_url=str(raw.get("requested_url") or ""),
        final_url=raw.get("final_url"),
        status=raw.get("status"),
        redirect_chain=tuple(raw.get("redirect_chain") or ()),
        navigation_error=nav_err,
        duration_ms=int(raw.get("duration_ms") or 0),
    )


class LocalPlaywrightRunner:
    """Runs the browser job as a local subprocess (optionally under a confined OS user)."""

    def __init__(
        self,
        settings: Settings,
        *,
        fixture_map: Mapping[str, tuple[str, int]] | None = None,
        resolver: Callable[..., Any] | None = None,
    ) -> None:
        self.settings = settings
        self.fixture_map = dict(fixture_map or {})
        self.resolver = resolver

    def command(self) -> list[str]:
        return [*self.settings.runner_prefix, sys.executable, "-m", "app.worker.browser_job"]

    def _spec(self, job: Job, scope: VerifiedScope, proxy_addr: tuple[str, int]) -> dict[str, Any]:
        cfg = scope.config
        s = self.settings
        return {
            "job_id": job.job_id,
            "mode": scope.mode.value,
            "target_url": cfg.target_url,
            "cta_destination": cfg.cta_destination,
            "expected_heading": cfg.expected_heading,
            "cta_name": cfg.cta_name,
            "navigation_hosts": sorted(h.lower() for h in cfg.allowed_hosts),
            "desktop_viewport": list(cfg.desktop_viewport),
            "mobile_viewport": list(cfg.mobile_viewport),
            "proxy": f"http://{proxy_addr[0]}:{proxy_addr[1]}",
            "nav_timeout_ms": s.nav_timeout_s * 1000,
            "max_redirects": s.max_redirects,
            "max_requests": s.max_requests_per_job,
            "max_artifact_bytes": s.max_artifact_bytes,
            # Fixture evidence is synthetic; live screenshots need the owner's explicit consent.
            "screenshots": scope.mode == RunMode.FIXTURE or cfg.screenshots_consented,
        }

    def run(
        self,
        job: Job,
        scope: VerifiedScope,
        *,
        cancel_check: Callable[[], bool],
        on_spawn: Callable[[int], None] | None = None,
    ) -> RunnerOutput:
        cfg = scope.config
        policy = EgressPolicy(
            mode=scope.mode,
            navigation_hosts=frozenset(h.lower() for h in cfg.allowed_hosts),
            subresource_hosts=frozenset(h.lower() for h in cfg.allowed_subresource_hosts),
            fixture_map=self.fixture_map if scope.mode == RunMode.FIXTURE else {},
            demo_host_pattern=scope.mode == RunMode.FIXTURE,
            max_requests=self.settings.max_requests_per_job,
        )
        started = utcnow()
        t0 = time.monotonic()
        proxy = ProxyThread(policy, resolver=self.resolver, bind_host=self.settings.proxy_bind_host)
        error_code: RunnerErrorCode | None = None
        detail: str | None = None
        raw: dict[str, Any] = {}
        pid: int | None = None
        stderr_tail = ""
        decisions: list[EgressDecision] = []
        proc: subprocess.Popen[bytes] | None = None
        try:
            try:
                proxy_addr = proxy.start()
            except Exception as exc:  # noqa: BLE001 - no proxy => no network path => fail closed
                error_code, detail = RunnerErrorCode.EGRESS_UNAVAILABLE, type(exc).__name__
                proxy_addr = None
            if proxy_addr is not None:
                spec = self._spec(job, scope, proxy_addr)
                popen_kw: dict[str, Any] = {}
                if os.name == "nt":
                    popen_kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
                else:
                    popen_kw["start_new_session"] = True
                proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                    self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=minimal_env(), cwd=str(PROJECT_ROOT), **popen_kw,
                )
                pid = proc.pid
                if on_spawn is not None:
                    on_spawn(pid)
                out_buf: list[bytes] = []
                err_buf: list[bytes] = []
                t_out = threading.Thread(target=lambda: out_buf.append(proc.stdout.read()), daemon=True)  # type: ignore[union-attr]
                t_err = threading.Thread(target=lambda: err_buf.append(proc.stderr.read()), daemon=True)  # type: ignore[union-attr]
                t_out.start()
                t_err.start()
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(spec).encode("utf-8"))
                proc.stdin.close()
                deadline = t0 + self.settings.job_timeout_s
                while proc.poll() is None:
                    if cancel_check():
                        kill_tree(proc, self.settings.runner_kill)
                        error_code = RunnerErrorCode.CANCELLED
                        break
                    if time.monotonic() > deadline:
                        kill_tree(proc, self.settings.runner_kill)
                        error_code = RunnerErrorCode.TIMEOUT
                        break
                    time.sleep(0.2)
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    kill_tree(proc, self.settings.runner_kill)
                t_out.join(timeout=10)
                t_err.join(timeout=10)
                stderr_tail = (b"".join(err_buf)[-2000:]).decode("utf-8", "replace")
                if error_code is None:
                    try:
                        raw = json.loads(b"".join(out_buf).decode("utf-8") or "{}")
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        error_code, detail = RunnerErrorCode.RUNNER_CRASH, "unparseable runner output"
                    if not raw and error_code is None:
                        error_code, detail = RunnerErrorCode.RUNNER_CRASH, f"runner exited {proc.returncode}"
        finally:
            if proc is not None:
                kill_tree(proc, self.settings.runner_kill)
            try:
                decisions = list(proxy.events())
            except Exception:  # noqa: BLE001
                decisions = []
            proxy.stop()

        if error_code is None and raw.get("error_code"):
            try:
                error_code = RunnerErrorCode(raw["error_code"])
            except ValueError:
                error_code = RunnerErrorCode.RUNNER_CRASH
            detail = raw.get("error_detail")

        blocked = sum(1 for d in decisions if not d.allowed) + int(raw.get("requests_blocked") or 0)
        screenshots: dict[str, bytes] = {}
        for art in raw.get("artifacts") or []:
            try:
                data = base64.b64decode(art["png_b64"], validate=True)
            except Exception:  # noqa: BLE001, S112 - malformed artifact is dropped, never trusted
                continue
            if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) <= self.settings.max_artifact_bytes:
                screenshots[str(art.get("kind"))] = data

        obs = RunObservations(
            job_id=job.job_id,
            mode=scope.mode,
            runner_version=RUNNER_VERSION,
            browser_version=raw.get("browser_version"),
            started_at=started,
            finished_at=utcnow(),
            desktop=_page(raw.get("desktop"), decisions, blocked),
            mobile=_page(raw.get("mobile"), decisions, 0),
            destination=_destination(raw.get("destination"), decisions),
            egress=tuple(decisions[:200]),
            error_code=error_code,
            error_detail=(detail or None) and str(detail)[:300],
        )
        return RunnerOutput(
            observations=obs,
            screenshots=screenshots,
            pid=pid,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            stderr_tail=stderr_tail,
        )


def egress_self_test(settings: Settings, timeout_s: int = 30) -> tuple[bool, str]:
    """Network-level enforcement check (Directive F / R08). Runs a probe under the SAME runner prefix
    the browser uses and requires that direct connections to public addresses FAIL. Without a
    confinement prefix there is no OS-level enforcement, so the answer is always False."""
    if settings.egress_enforcement == "none" or not settings.runner_prefix:
        return False, "no network-level egress enforcement configured (fixture-only mode)"
    cmd = [*settings.runner_prefix, sys.executable, "-m", "app.worker.egress_probe"]
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv
            cmd, capture_output=True, timeout=timeout_s, env=minimal_env(), cwd=str(PROJECT_ROOT), check=False
        )
        result = json.loads(out.stdout.decode("utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001 - any doubt fails closed
        return False, f"probe failed: {type(exc).__name__}"
    leaks = [r for r in result.get("probes", []) if r.get("connected")]
    if not result.get("probes"):
        return False, "probe returned no results"
    if leaks:
        return False, f"direct egress possible to {len(leaks)} probe target(s): enforcement NOT effective"
    return True, f"direct egress blocked for all {len(result['probes'])} probe targets"
