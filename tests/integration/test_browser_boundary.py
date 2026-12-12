"""R08/R09/D2-R05: the browser can only reach what the approved scope allows, through the per-job egress proxy.

Each case runs real Chromium against the isolated fixture network (no internet). We assert on the proxy's own
decision log and on the fixture server's request log, not on what the browser claims.
"""

from __future__ import annotations

import dataclasses
import os
import threading
import time

import pytest

from app.domain.checks import evaluate
from app.domain.models import (
    CheckId,
    CheckStatus,
    JobRequest,
    RunMode,
    RunnerErrorCode,
    ScopeConfig,
    ScopeState,
    VerificationMethod,
    utcnow,
)
from app.storage.repo import Limits
from app.worker.runner import LocalPlaywrightRunner

pytestmark = pytest.mark.browser

HOST = "shop-broken.fixture.test"


def _claimed(stack, path: str, *, host: str = HOST, allowed: tuple[str, ...] | None = None, key: str = "k"):
    store = stack.worker.store
    owner = store.get_or_create_owner(f"agent1qboundary{key}{path}", now=utcnow())
    base = f"http://{host}:{stack.port}"
    cfg = ScopeConfig(target_url=base + path, allowed_hosts=allowed or (host,), expected_heading="Ship faster with Acme Launch",
                      cta_name="Register", cta_destination=base + "/register", screenshots_consented=False)
    scope = store.create_scope(owner.owner_id, RunMode.FIXTURE, cfg, VerificationMethod.FIXTURE_OPERATOR,
                               state=ScopeState.ACTIVE, now=utcnow())
    store.admit_job(JobRequest(owner_id=owner.owner_id, scope_id=scope.scope_id, scope_version=1,
                               idempotency_key=f"idem-{key}-{path}"), now=utcnow(), limits=Limits(), live_allowed=False)
    job = store.claim_next_job("test-worker", now=utcnow(), lease_s=60)
    return job, scope


def _run(stack, job, scope, runner=None, cancel_after_s: float | None = None):
    t0 = time.monotonic()
    cancel = (lambda: time.monotonic() - t0 > cancel_after_s) if cancel_after_s else (lambda: False)
    return (runner or stack.runner).run(job, scope, cancel_check=cancel)


def _decisions(out, host):
    return [d for d in out.observations.egress if d.host == host]


def test_offsite_redirect_is_not_followed(stack):
    job, scope = _claimed(stack, "/redirect-offsite", key="r")
    out = _run(stack, job, scope)
    d = out.observations.desktop
    assert d is not None and d.final_url and "evil.example" in d.final_url
    assert all(not x.allowed for x in _decisions(out, "evil.example")), out.observations.egress
    checks = evaluate(out.observations, scope.config, scope_fingerprint="fp", now=utcnow())
    c1 = next(c for c in checks if c.check_id == CheckId.C1)
    assert c1.status == CheckStatus.INCONCLUSIVE and c1.reason_code == "REDIRECT_OUT_OF_SCOPE"


def test_page_script_post_never_leaves_the_browser(stack):
    before = len(stack.fixture.request_log())
    job, scope = _claimed(stack, "/beacon", key="b")
    _run(stack, job, scope)
    new = stack.fixture.request_log()[before:]
    assert not [x for x in new if x[0] not in ("GET", "HEAD")], new


def test_unapproved_third_party_subresources_are_blocked(stack):
    job, scope = _claimed(stack, "/third-party", key="t")
    out = _run(stack, job, scope)
    cdn = _decisions(out, "cdn.fixture.test")
    assert cdn and all(not x.allowed for x in cdn), out.observations.egress
    assert out.observations.desktop.blocked_request_count >= 1


def test_navigation_timeout_is_inconclusive_not_fail(stack):
    fast = dataclasses.replace(stack.settings, nav_timeout_s=3)
    runner = LocalPlaywrightRunner(fast, fixture_map=stack.runner.fixture_map)
    job, scope = _claimed(stack, "/slow", key="s")
    out = _run(stack, job, scope, runner=runner)
    assert out.observations.desktop.navigation_error == "NAV_TIMEOUT"
    checks = evaluate(out.observations, scope.config, scope_fingerprint="fp", now=utcnow())
    assert next(c for c in checks if c.check_id == CheckId.C1).status == CheckStatus.INCONCLUSIVE
    assert all(c.status != CheckStatus.PASS for c in checks)


def test_cancellation_kills_the_runner_process_tree(stack):
    job, scope = _claimed(stack, "/slow", key="c")
    pids: list[int] = []
    t0 = time.monotonic()
    out = stack.runner.run(job, scope, cancel_check=lambda: time.monotonic() - t0 > 2.0, on_spawn=pids.append)
    assert out.observations.error_code == RunnerErrorCode.CANCELLED
    assert pids
    time.sleep(1.0)
    if os.name == "nt":
        import subprocess

        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pids[0]}"], capture_output=True, text=True).stdout
        assert str(pids[0]) not in listing
    else:
        with pytest.raises(OSError):
            os.kill(pids[0], 0)


def test_loopback_scope_fails_closed_before_any_browser_starts(stack):
    """Even if a loopback URL slipped past URL validation into a stored scope, the per-job egress policy refuses
    IP-literal hosts at construction: the run fails closed before Chromium starts, so nothing reaches a local
    service."""
    before = len(stack.fixture.request_log())
    job, scope = _claimed(stack, "/", host="127.0.0.1", allowed=("127.0.0.1",), key="l")
    spawned: list[int] = []
    with pytest.raises(ValueError, match="not IP addresses"):
        stack.runner.run(job, scope, cancel_check=lambda: False, on_spawn=spawned.append)
    assert spawned == []
    assert stack.fixture.request_log()[before:] == []


def test_runner_environment_holds_no_secrets(monkeypatch):
    from app.worker.runner import minimal_env

    monkeypatch.setenv("NEBIUS_API_KEY", "should-not-leak")
    monkeypatch.setenv("AGENT_SEED", "should-not-leak")
    monkeypatch.setenv("SHIPCHECK_SECRET_KEY", "should-not-leak")
    env = minimal_env()
    assert "should-not-leak" not in "".join(env.values())
    assert not {"NEBIUS_API_KEY", "AGENT_SEED", "SHIPCHECK_SECRET_KEY"} & set(env)


_ = threading  # keep import for debugging hooks
