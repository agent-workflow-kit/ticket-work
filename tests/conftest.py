"""Shared fixtures: no test reaches the ambient PATH."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fakes import FakeTools


@pytest.fixture(autouse=True)
def empty_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Start every test with a PATH that names one absolute, nonexistent directory.

    An empty PATH string would mean the current directory to a POSIX lookup, so it is never used.
    A test that needs a binary adds ``tests/fakebin`` (or another explicit directory) itself.
    """
    monkeypatch.setenv("PATH", str(tmp_path / "no-such-bin"))


@pytest.fixture(autouse=True)
def private_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """No test reads the real HOME or XDG directories or a TICKET_WORK_* override of the
    developer's shell: HOME and the XDG variables point into the test's own directory."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    for name in [
        n for n in os.environ if n.startswith("TICKET_WORK_") and n != "TICKET_WORK_UPDATE_GOLDEN"
    ]:
        monkeypatch.delenv(name)
    return home


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeTools]:
    """The six fake sibling binaries on an otherwise empty PATH.

    Teardown kills a fake that is still hanging (exactly the PIDs it logged) and fails the test
    when a fake answered with something that does not fit the pinned sibling schemas.
    """
    tools = FakeTools(tmp_path / "fakes")
    monkeypatch.setenv("PATH", str(tools.bin))
    yield tools
    tools.stop_leftovers()
    assert tools.violations() == []


@pytest.fixture(autouse=True)
def no_real_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No test opens the developer's controlling terminal: the confirmation dialog looks for its
    terminal at a nonexistent path unless the test points it at a pseudo-terminal."""
    from ticket_work import confirm

    monkeypatch.setattr(confirm, "TTY_PATH", str(tmp_path / "no-such-tty"))


def pytest_runtest_setup(item: pytest.Item) -> None:
    """A ``live`` test needs real models, hosts and credentials: it never runs in CI."""
    in_ci = any(
        os.environ.get(name, "").strip().lower() not in ("", "0", "false")
        for name in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "JENKINS_URL")
    )
    if item.get_closest_marker("live") is not None and in_ci:
        pytest.fail("a live test never runs in CI (it needs real models and hosts)", pytrace=False)
