"""Run one external program for a live test, in its own process group.

The child's PID (and so its group id) is known to the caller; on a timeout exactly that group is
signalled, never a pattern or a name.
"""

from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Ran:
    argv: tuple[str, ...]
    pid: int
    code: int | None  # None: the run timed out and its group was stopped
    stdout: str
    stderr: str


def run_tracked(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout: float,
    cwd: Path | None = None,
    stdin: str | None = None,
) -> Ran:
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        cwd=cwd,
        text=True,
        start_new_session=True,
    )
    pgid = proc.pid  # a session leader is its own group leader
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
        return Ran(tuple(argv), proc.pid, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, err = proc.communicate()
        return Ran(tuple(argv), proc.pid, None, out or "", err or "")
