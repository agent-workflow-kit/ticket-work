"""Offline checks of the live runner (a harmless local ``sleep`` child; no network, no siblings).

Marked ``live`` so a default run deselects them like the rest of the directory.
"""

from __future__ import annotations

import os
import shutil
import time

import pytest

from tests.live.runner import Ran, run_tracked
from tests.live.test_keys_live import NAIVE, splice

pytestmark = pytest.mark.live


def test_ran_repr_never_shows_output() -> None:
    ran = Ran(("x",), 1, 0, "SECRET-OUT", "SECRET-ERR")
    assert "SECRET" not in repr(ran)


def test_a_base_exception_stops_the_child_group(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = shutil.which("sleep", path="/usr/bin:/bin")
    if sleep is None:
        pytest.skip("no sleep binary")
    started: list[int] = []
    import subprocess

    real_communicate = subprocess.Popen.communicate

    def boom(self: subprocess.Popen[str], *a: object, **k: object) -> tuple[str, str]:
        if not started:
            started.append(self.pid)
            raise KeyboardInterrupt
        return real_communicate(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(subprocess.Popen, "communicate", boom)
    with pytest.raises(KeyboardInterrupt):
        run_tracked([sleep, "30"], env={"PATH": "/usr/bin:/bin"}, timeout=60)
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.killpg(started[0], 0)


@pytest.mark.parametrize("name", ["ABC-1x-abc-1", "foo-1/o-1", "ABC-1/abc-1"])
def test_splice_edits_the_matched_spans_not_the_first_text_occurrence(name: str) -> None:
    found = [(m.start(1), m.end(1)) for m in NAIVE.finditer(name)]
    edited = splice(name, found, end="7")
    for lo, hi in found:
        assert edited.count("7") == len(found)
        assert name[lo:hi] in edited
