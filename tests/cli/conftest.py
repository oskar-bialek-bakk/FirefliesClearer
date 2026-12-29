"""Shared CLI fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from firefliesclearer.cli import _common


@pytest.fixture(autouse=True)
def _isolated_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep commands run without --config away from the real user folder."""
    monkeypatch.setattr(_common, "user_config_path", lambda: tmp_path / "user" / "config.toml")
