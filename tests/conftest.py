"""Shared fixtures: no test reaches the ambient PATH."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def empty_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with an empty PATH so no real sibling tool can be launched.

    A test that needs a binary adds ``tests/fakebin`` (or another explicit directory) itself.
    """
    monkeypatch.setenv("PATH", "")
