"""Fixtures for the adversarial SQLite store tests (Directive 01 E, Directive 02 AB and AC).

Contract of these fixtures:
  * ``store`` is a fresh :class:`Store` on a real database FILE in the test's own pytest temp
    directory, never ``:memory:``. WAL mode, SQLite's single write lock and visibility between
    independent connections only exist for a file, and those are exactly what is under attack.
  * ``store2`` is a second, independent connection to the same file. It stands in for another
    process (worker, API or agent) and may be driven from another thread.
  * ``clock`` is a fixed UTC clock: time moves only when a test calls ``clock.advance``.
  * ``owner`` / ``scope`` are the default verified owner and its ACTIVE FIXTURE scope for the
    planted-defect fixture site. ``other_owner`` / ``other_scope`` are an unrelated second owner
    with its own fixture site, used by cross-owner and global-limit tests.
Both connections are closed at teardown; the database files stay in the OS temp directory.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.domain.models import Owner, RunMode, ScopeConfig, ScopeState, VerificationMethod, VerifiedScope
from app.storage.repo import Limits, Store

#: Every test starts at this fixed, timezone-aware instant.
T0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=UTC)

#: Lifetime of the default fixture scopes: long enough that retention tests never expire them.
SCOPE_TTL = timedelta(days=30)

#: Verified uAgents sender addresses (principals) of the two test owners.
OWNER_PRINCIPAL = "agent1qshipcheck0wner0a000000000000000000000000000000000000000"
OTHER_PRINCIPAL = "agent1qshipcheck0wner0b000000000000000000000000000000000000000"


class Clock:
    """Deterministic UTC clock. ``now`` changes only through :meth:`advance`, never backwards."""

    def __init__(self, start: datetime = T0) -> None:
        if start.tzinfo is None:
            raise ValueError("Clock needs a timezone-aware start instant")
        self.now = start

    def advance(self, **delta: float) -> datetime:
        """Move forward by ``timedelta(**delta)`` and return the new ``now``."""
        step = timedelta(**delta)
        if step < timedelta(0):
            raise ValueError("Clock never moves backwards")
        self.now = self.now + step
        return self.now


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """Database file of this test, inside pytest's per-test temp directory."""
    return tmp_path / "shipcheck.db"


@pytest.fixture
def store(db_path: Path) -> Iterator[Store]:
    """A fresh store on a temp-file database (WAL), closed at teardown."""
    opened = Store.open(db_path)
    try:
        yield opened
    finally:
        opened.close()


@pytest.fixture
def store2(store: Store, db_path: Path) -> Iterator[Store]:
    """A second, independent connection to ``store``'s database file (another process)."""
    opened = Store.open(db_path)
    try:
        yield opened
    finally:
        opened.close()


@pytest.fixture
def clock() -> Clock:
    """A fixed clock starting at :data:`T0`."""
    return Clock()


@pytest.fixture
def limits() -> Limits:
    """Pilot limits, spelled out so a change of library defaults cannot silently change a test."""
    return Limits(
        per_owner_active_jobs=1,
        max_queue_depth=20,
        max_attempts=2,
        global_budget_micro_usd=5_000_000,
        job_reservation_micro_usd=20_000,
        retention_days=7,
        kill_switch=False,
    )


@pytest.fixture
def scope_config() -> ScopeConfig:
    """The owner-approved test contract for the planted-defect fixture site (Fixture A)."""
    return ScopeConfig(
        target_url="http://shop-broken.fixture.test:8701/",
        allowed_hosts=("shop-broken.fixture.test",),
        expected_heading="Ship faster with Acme Launch",
        cta_name="Register",
        cta_destination="http://shop-broken.fixture.test:8701/register",
    )


@pytest.fixture
def owner(store: Store, clock: Clock) -> Owner:
    """The default verified owner."""
    return store.get_or_create_owner(OWNER_PRINCIPAL, now=clock.now)


@pytest.fixture
def scope(store: Store, owner: Owner, scope_config: ScopeConfig, clock: Clock) -> VerifiedScope:
    """ACTIVE FIXTURE scope of ``owner`` (operator-owned fixture site), valid for 30 days."""
    return store.create_scope(
        owner.owner_id,
        RunMode.FIXTURE,
        scope_config,
        VerificationMethod.FIXTURE_OPERATOR,
        state=ScopeState.ACTIVE,
        now=clock.now,
        expires_at=clock.now + SCOPE_TTL,
    )


@pytest.fixture
def other_owner(store: Store, clock: Clock) -> Owner:
    """A second, unrelated verified owner."""
    return store.get_or_create_owner(OTHER_PRINCIPAL, now=clock.now)


@pytest.fixture
def other_scope(store: Store, other_owner: Owner, clock: Clock) -> VerifiedScope:
    """ACTIVE FIXTURE scope of ``other_owner`` for a different fixture site, valid for 30 days."""
    config = ScopeConfig(
        target_url="http://shop-fixed.fixture.test:8702/",
        allowed_hosts=("shop-fixed.fixture.test",),
        expected_heading="Launch sooner with Beta Build",
        cta_name="Join",
        cta_destination="http://shop-fixed.fixture.test:8702/join",
    )
    return store.create_scope(
        other_owner.owner_id,
        RunMode.FIXTURE,
        config,
        VerificationMethod.FIXTURE_OPERATOR,
        state=ScopeState.ACTIVE,
        now=clock.now,
        expires_at=clock.now + SCOPE_TTL,
    )
