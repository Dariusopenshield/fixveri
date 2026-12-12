"""Single-process launcher: fixture network + worker + HTTP API + Fetch.ai uAgent.

    uv run python -m app.main            # everything (AGENT_SEED is optional, see agent_seed())
    uv run python -m app.main --no-agent # API + worker + fixtures only (local testing)

Without AGENT_SEED the agent generates its identity seed once and keeps it in data/agent_seed (git-ignored).

Browser work never runs in the chat handler or the API: the worker thread claims jobs from the durable
SQLite queue and runs each one in an isolated subprocess behind a per-job egress proxy.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import secrets
import threading
from pathlib import Path
from typing import Any

import uvicorn

from app.agent.chat import ChatEngine
from app.api.main import create_app
from app.brand import AGENT_HANDLE as BRAND_AGENT_HANDLE
from app.brand import AGENT_NAME as BRAND_AGENT_NAME
from app.brand import PRODUCT
from app.config import get_settings
from app.service import OwnershipVerifier, ShipcheckService
from app.storage.repo import Store
from app.version import APP_VERSION
from app.worker.loop import Worker
from app.worker.runner import LocalPlaywrightRunner, egress_self_test
from fixtures.server import FixtureServer

REPO_ROOT = Path(__file__).resolve().parent.parent

log = logging.getLogger("shipcheck")


def agent_seed(data_dir: Path) -> str:
    """The agent's identity seed: ``AGENT_SEED`` (or the keychain name ``SHIPCHECK_AGENT_SEED``) when given, else a
    seed this agent generated once and keeps in its private, git-ignored data folder. The address therefore stays
    stable across restarts without a secret ever being typed, pasted or printed. Back the file up: it IS the agent."""
    explicit = os.environ.get("AGENT_SEED") or os.environ.get("SHIPCHECK_AGENT_SEED")
    if explicit:
        return explicit
    path = data_dir / "agent_seed"
    if path.exists():
        stored = path.read_text(encoding="utf-8").strip()
        if len(stored) < 32:
            raise ValueError(f"{path} does not hold a valid agent seed; restore it from backup")
        return stored
    data_dir.mkdir(parents=True, exist_ok=True)
    seed = "fixveri-" + secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never overwrites an existing identity
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(seed)
    log.info("generated a new agent identity seed in %s (back this file up)", path)
    return seed


def fixture_map_for(port: int) -> dict[str, tuple[str, int]]:
    return {
        "shop-broken.fixture.test": ("127.0.0.1", port),
        "shop-fixed.fixture.test": ("127.0.0.1", port),
        "cdn.fixture.test": ("127.0.0.1", port),
        "*.fixture.test": ("127.0.0.1", port),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{PRODUCT} service")
    parser.add_argument("--no-agent", action="store_true", help="do not start the Fetch.ai agent")
    parser.add_argument("--api-host", default=os.environ.get("SHIPCHECK_API_HOST", "127.0.0.1"))
    parser.add_argument("--api-port", type=int, default=int(os.environ.get("SHIPCHECK_API_PORT", "8000")))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    settings = get_settings()
    if not settings.secret_key:
        log.warning("SHIPCHECK_SECRET_KEY not set: using an ephemeral key (report links die on restart)")
        settings = dataclasses.replace(settings, secret_key=secrets.token_urlsafe(32))
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    fixture = FixtureServer(host="127.0.0.1", port=settings.fixture_port)
    fport = fixture.start()
    fmap = fixture_map_for(fport)
    log.info("fixture network on 127.0.0.1:%s (isolated; never public)", fport)

    if settings.allow_live_targets:
        live_ok, live_reason = egress_self_test(settings)
    else:
        live_ok, live_reason = False, "SHIPCHECK_ALLOW_LIVE_TARGETS is off (fixture-only mode)"
    log.info("live targets: %s (%s)", "ENABLED" if live_ok else "DISABLED", live_reason)

    stop = threading.Event()
    worker = Worker(Store.open(settings.db_path), settings, LocalPlaywrightRunner(settings, fixture_map=fmap))
    threading.Thread(target=worker.run_forever, args=(stop,), name="worker", daemon=True).start()

    service = ShipcheckService(
        Store.open(settings.db_path), settings, fixture=fixture, fixture_port=fport,
        verifier=OwnershipVerifier(settings), live_allowed=lambda: live_ok and not settings.kill_switch,
    )
    engine = ChatEngine(service)
    agent_info: dict[str, Any] = {"agent_address": "not running"}

    def status() -> dict[str, Any]:
        return {"live_targets": live_ok, "live_reason": live_reason, "worker_id": worker.worker_id,
                "fixture_port": fport, **agent_info}

    app = create_app(settings=settings, store_factory=lambda: Store.open(settings.db_path), status=status)
    server = uvicorn.Server(uvicorn.Config(app, host=args.api_host, port=args.api_port, access_log=False,
                                           log_level="warning"))
    threading.Thread(target=server.run, name="api", daemon=True).start()
    log.info("%s %s API on http://%s:%s", PRODUCT, APP_VERSION, args.api_host, args.api_port)

    try:
        if args.no_agent:
            stop.wait()
        else:
            from app.agent.main import build_agent

            agent = build_agent(
                engine,
                name=os.environ.get("AGENT_NAME", BRAND_AGENT_NAME),
                seed=agent_seed(settings.data_dir),
                port=int(os.environ.get("AGENT_PORT", "8001")),
                readme_path=os.environ.get("AGENT_README", str(REPO_ROOT / "docs" / "AGENT_README.md")),
                handle=os.environ.get("AGENT_HANDLE") or BRAND_AGENT_HANDLE or None,
                inspector=os.environ.get("AGENT_INSPECTOR", "").strip() == "1",
            )
            agent_info["agent_address"] = agent.address
            log.info("agent address: %s", agent.address)
            agent.run()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.should_exit = True
        fixture.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
