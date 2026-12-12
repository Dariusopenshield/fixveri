"""Shared integration fixtures: real fixture network, real SQLite file, real Chromium runner."""

from __future__ import annotations

import dataclasses
import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.agent.chat import ChatEngine
from app.config import Settings
from app.main import fixture_map_for
from app.service import ShipcheckService
from app.storage.repo import Store
from app.worker.loop import Worker
from app.worker.runner import LocalPlaywrightRunner
from fixtures.server import FixtureServer


@pytest.fixture(scope="session")
def fixture_server() -> Iterator[FixtureServer]:
    srv = FixtureServer(host="127.0.0.1", port=0)
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    base = Settings.from_env()
    return dataclasses.replace(
        base,
        data_dir=tmp_path / "data",
        secret_key=secrets.token_urlsafe(32),  # generated per test run, never hard-coded
        public_base_url="https://reports.fixveri.test",  # links are only issued for a public HTTPS base URL
        allow_live_targets=False,
        egress_enforcement="none",
        kill_switch=False,
        nav_timeout_s=10,
        job_timeout_s=90,
        lease_s=30,
        runner_prefix=(),
    )


@dataclasses.dataclass
class Stack:
    settings: Settings
    fixture: FixtureServer
    port: int
    service: ShipcheckService
    engine: ChatEngine
    worker: Worker
    runner: LocalPlaywrightRunner

    def run_next(self) -> str | None:
        return self.worker.tick()


@pytest.fixture()
def stack(settings: Settings, fixture_server: FixtureServer) -> Iterator[Stack]:
    port = fixture_server.base_port
    runner = LocalPlaywrightRunner(settings, fixture_map=fixture_map_for(port))
    service = ShipcheckService(Store.open(settings.db_path), settings, fixture=fixture_server, fixture_port=port)
    engine = ChatEngine(service)
    worker = Worker(Store.open(settings.db_path), settings, runner)
    yield Stack(settings, fixture_server, port, service, engine, worker, runner)
    service.store.close()
    worker.store.close()
