"""The agent identity seed: explicit env wins; otherwise generated once, persisted privately, reused, never replaced."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.main import agent_seed


@pytest.fixture(autouse=True)
def _no_seed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_SEED", raising=False)
    monkeypatch.delenv("SHIPCHECK_AGENT_SEED", raising=False)


def test_generated_once_then_reused(tmp_path: Path) -> None:
    first = agent_seed(tmp_path / "data")
    assert first.startswith("fixveri-") and len(first) >= 64
    assert agent_seed(tmp_path / "data") == first  # stable identity across restarts
    assert (tmp_path / "data" / "agent_seed").read_text(encoding="utf-8") == first


def test_explicit_seed_wins_and_nothing_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = "explicit-" + "x" * 40
    monkeypatch.setenv("SHIPCHECK_AGENT_SEED", explicit)
    assert agent_seed(tmp_path / "data") == explicit
    assert not (tmp_path / "data" / "agent_seed").exists()


def test_a_damaged_seed_file_is_refused_not_replaced(tmp_path: Path) -> None:
    path = tmp_path / "agent_seed"
    path.write_text("short", encoding="utf-8")
    with pytest.raises(ValueError, match="restore it from backup"):
        agent_seed(tmp_path)
    assert path.read_text(encoding="utf-8") == "short"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_seed_file_is_private_on_posix(tmp_path: Path) -> None:
    agent_seed(tmp_path)
    assert (tmp_path / "agent_seed").stat().st_mode & 0o077 == 0
