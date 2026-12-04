"""Shared fixtures: no test reaches the ambient PATH."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def empty_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Start every test with a PATH that names one absolute, nonexistent directory.

    An empty PATH string would mean the current directory to a POSIX lookup, so it is never used.
    A test that needs a binary adds ``tests/fakebin`` (or another explicit directory) itself.
    """
    monkeypatch.setenv("PATH", str(tmp_path / "no-such-bin"))
