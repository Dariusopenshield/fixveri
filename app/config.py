"""Runtime settings loaded from environment variables.

Safety-relevant defaults are conservative: live (real public website) targets are OFF unless
explicitly allowed AND network-level egress enforcement has been verified at runtime.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    secret_key: str
    public_base_url: str
    operator_token: str
    # Live targets require BOTH this flag and a passing runtime egress self-test.
    allow_live_targets: bool
    # "none" (dev / Windows: fixture-only) or "iptables-owner" (Linux: the runner OS user may reach only the
    # egress proxy address; see deploy/egress-firewall.sh). Live mode also needs the runtime self-test to pass.
    egress_enforcement: str
    kill_switch: bool

    # Budget (integer micro-USD; 1 USD = 1_000_000).
    global_budget_micro_usd: int
    job_reservation_micro_usd: int
    runtime_rate_micro_usd_per_sec: int

    # Bounded execution.
    job_timeout_s: int
    nav_timeout_s: int
    max_requests_per_job: int
    max_redirects: int
    max_artifact_bytes: int
    lease_s: int
    max_attempts: int
    per_owner_active_jobs: int
    max_queue_depth: int
    retention_days: int
    report_link_ttl_s: int

    # Browser isolation: the egress proxy bind address and an optional command prefix that runs the
    # browser subprocess as a separate, network-confined OS user (e.g. "sudo -n -u shipcheck-runner --").
    proxy_bind_host: str = "127.0.0.1"
    # 0 = ephemeral port (dev). On the server a FIXED port lets the firewall allow exactly one destination.
    proxy_port: int = 0
    runner_prefix: tuple[str, ...] = ()
    # Command that kills every process of the confined runner user (a service user cannot signal processes
    # owned by another uid), e.g. "sudo -n -u shipcheck-runner /usr/bin/pkill -KILL -u shipcheck-runner".
    runner_kill: tuple[str, ...] = ()
    fixture_port: int = 8701

    # Fixed viewports + mobile overflow tolerance (part of the evaluator contract).
    desktop_viewport: tuple[int, int] = (1280, 800)
    mobile_viewport: tuple[int, int] = (390, 844)
    mobile_overflow_tolerance_px: int = 4

    extra: dict[str, str] = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "shipcheck.db"

    @property
    def evidence_dir(self) -> Path:
        return self.data_dir / "evidence"

    @staticmethod
    def from_env() -> Settings:
        data_dir = Path(os.environ.get("SHIPCHECK_DATA_DIR") or (Path.cwd() / "data"))
        return Settings(
            data_dir=data_dir,
            secret_key=os.environ.get("SHIPCHECK_SECRET_KEY", ""),
            public_base_url=os.environ.get("SHIPCHECK_PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/"),
            operator_token=os.environ.get("SHIPCHECK_OPERATOR_TOKEN", ""),
            allow_live_targets=_bool("SHIPCHECK_ALLOW_LIVE_TARGETS", False),
            egress_enforcement=os.environ.get("SHIPCHECK_EGRESS_ENFORCEMENT", "none").strip().lower() or "none",
            kill_switch=_bool("SHIPCHECK_KILL_SWITCH", False),
            global_budget_micro_usd=_int("SHIPCHECK_GLOBAL_BUDGET_MICRO_USD", 5_000_000),
            job_reservation_micro_usd=_int("SHIPCHECK_JOB_RESERVATION_MICRO_USD", 20_000),
            runtime_rate_micro_usd_per_sec=_int("SHIPCHECK_RUNTIME_RATE_MICRO_USD_PER_SEC", 100),
            job_timeout_s=_int("SHIPCHECK_JOB_TIMEOUT_S", 75),
            nav_timeout_s=_int("SHIPCHECK_NAV_TIMEOUT_S", 15),
            max_requests_per_job=_int("SHIPCHECK_MAX_REQUESTS", 200),
            max_redirects=_int("SHIPCHECK_MAX_REDIRECTS", 5),
            max_artifact_bytes=_int("SHIPCHECK_MAX_ARTIFACT_BYTES", 1_500_000),
            lease_s=_int("SHIPCHECK_LEASE_S", 30),
            max_attempts=_int("SHIPCHECK_MAX_ATTEMPTS", 2),
            per_owner_active_jobs=_int("SHIPCHECK_PER_OWNER_ACTIVE_JOBS", 1),
            max_queue_depth=_int("SHIPCHECK_MAX_QUEUE_DEPTH", 20),
            retention_days=_int("SHIPCHECK_RETENTION_DAYS", 7),
            report_link_ttl_s=_int("SHIPCHECK_REPORT_LINK_TTL_S", 7 * 24 * 3600),
            proxy_bind_host=os.environ.get("SHIPCHECK_PROXY_BIND", "127.0.0.1").strip() or "127.0.0.1",
            proxy_port=_int("SHIPCHECK_PROXY_PORT", 0),
            runner_prefix=tuple(os.environ.get("SHIPCHECK_RUNNER_PREFIX", "").split()),
            runner_kill=tuple(os.environ.get("SHIPCHECK_RUNNER_KILL", "").split()),
            fixture_port=_int("SHIPCHECK_FIXTURE_PORT", 8701),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
