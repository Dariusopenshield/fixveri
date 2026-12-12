"""SQLite persistence: one durable file, WAL mode, explicit IMMEDIATE transactions.

Several processes (agent, worker, API) open their own connection to the same file. Every state
change runs inside BEGIN IMMEDIATE, which takes SQLite's single write lock, so claims, admissions,
completions and recoveries are serialised and atomic.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS owners (
  owner_id   TEXT PRIMARY KEY,
  principal  TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scopes (
  scope_id                TEXT PRIMARY KEY,
  owner_id                TEXT NOT NULL,
  version                 INTEGER NOT NULL,
  state                   TEXT NOT NULL,
  mode                    TEXT NOT NULL,
  config_json             TEXT NOT NULL,
  fingerprint             TEXT NOT NULL,
  verification_method     TEXT NOT NULL,
  verification_token_hash TEXT,
  verified_at             TEXT,
  expires_at              TEXT,
  revoked_at              TEXT,
  created_at              TEXT NOT NULL,
  updated_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_scopes_owner ON scopes(owner_id, state);

CREATE TABLE IF NOT EXISTS jobs (
  job_id              TEXT PRIMARY KEY,
  owner_id            TEXT NOT NULL,
  scope_id            TEXT NOT NULL,
  scope_version       INTEGER NOT NULL,
  scope_fingerprint   TEXT NOT NULL,
  mode                TEXT NOT NULL,
  state               TEXT NOT NULL,
  idempotency_key     TEXT NOT NULL,
  request_hash        TEXT NOT NULL,
  retest_of_report_id TEXT,
  attempts            INTEGER NOT NULL DEFAULT 0,
  max_attempts        INTEGER NOT NULL,
  fence               INTEGER NOT NULL DEFAULT 0,
  lease_owner         TEXT,
  lease_expires_at    TEXT,
  heartbeat_at        TEXT,
  cancel_requested    INTEGER NOT NULL DEFAULT 0,
  error_code          TEXT,
  created_at          TEXT NOT NULL,
  started_at          TEXT,
  finished_at         TEXT,
  elapsed_ms          INTEGER,
  notified_at         TEXT,
  UNIQUE (owner_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS ix_jobs_state ON jobs(state, created_at);
CREATE INDEX IF NOT EXISTS ix_jobs_owner ON jobs(owner_id, state);

CREATE TABLE IF NOT EXISTS check_results (
  job_id            TEXT NOT NULL,
  check_id          TEXT NOT NULL,
  status            TEXT NOT NULL,
  result_json       TEXT NOT NULL,
  PRIMARY KEY (job_id, check_id)
);

CREATE TABLE IF NOT EXISTS evidence (
  artifact_id TEXT PRIMARY KEY,
  job_id      TEXT NOT NULL,
  owner_id    TEXT NOT NULL,
  kind        TEXT NOT NULL,
  rel_path    TEXT NOT NULL,
  sha256      TEXT NOT NULL,
  bytes       INTEGER NOT NULL,
  created_at  TEXT NOT NULL,
  expires_at  TEXT,
  deleted_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_evidence_job ON evidence(job_id);

CREATE TABLE IF NOT EXISTS reports (
  report_id           TEXT PRIMARY KEY,
  job_id              TEXT NOT NULL UNIQUE,
  owner_id            TEXT NOT NULL,
  mode                TEXT NOT NULL,
  created_at          TEXT NOT NULL,
  report_json         TEXT,
  manifest_json       TEXT,
  manifest_sha256     TEXT,
  retest_of_report_id TEXT,
  link_nonce          TEXT NOT NULL,
  expires_at          TEXT,
  deleted_at          TEXT,
  -- non-identifying aggregates kept after deletion (disclosed in docs/SECURITY.md)
  agg_counts_json     TEXT
);
CREATE INDEX IF NOT EXISTS ix_reports_owner ON reports(owner_id, created_at);

CREATE TABLE IF NOT EXISTS budget (
  reservation_id   TEXT PRIMARY KEY,
  job_id           TEXT NOT NULL UNIQUE,
  owner_id         TEXT NOT NULL,
  amount_micro_usd INTEGER NOT NULL,
  state            TEXT NOT NULL,        -- RESERVED | RECONCILED | RELEASED
  actual_micro_usd INTEGER,
  basis            TEXT,                 -- measured | conservative_full | released_unspent
  created_at       TEXT NOT NULL,
  settled_at       TEXT
);

CREATE TABLE IF NOT EXISTS provider_usage (
  usage_id       TEXT PRIMARY KEY,
  job_id         TEXT,
  provider       TEXT NOT NULL,
  operation      TEXT NOT NULL,
  model          TEXT,
  input_tokens   INTEGER,
  output_tokens  INTEGER,
  latency_ms     INTEGER,
  cost_micro_usd INTEGER,
  cost_basis     TEXT NOT NULL,
  created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resources (
  resource_id TEXT PRIMARY KEY,
  job_id      TEXT NOT NULL,
  kind        TEXT NOT NULL,             -- runner_process | tmpdir | sandbox
  ref         TEXT NOT NULL,
  state       TEXT NOT NULL,             -- OPEN | RELEASED | ORPHANED
  created_at  TEXT NOT NULL,
  released_at TEXT
);

CREATE TABLE IF NOT EXISTS chat_dedup (
  msg_id      TEXT PRIMARY KEY,
  sender      TEXT NOT NULL,
  received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
  principal  TEXT PRIMARY KEY,
  state_json TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flags (
  name       TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
  seq     INTEGER PRIMARY KEY AUTOINCREMENT,
  at      TEXT NOT NULL,
  kind    TEXT NOT NULL,
  job_id  TEXT,
  detail  TEXT
);
"""


def iso(dt: datetime | None) -> str | None:
    """Fixed-width UTC ISO-8601 so string comparison in SQL equals time comparison."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        raise ValueError("naive datetime not allowed")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO NOTHING",
        (str(SCHEMA_VERSION),),
    )


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialised write transaction (takes the database write lock up-front)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
