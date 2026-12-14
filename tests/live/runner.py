"""Run one external program for a live test, in its own process group.

The child's PID (and so its group id) is known to the caller; on a timeout, an interrupt or any
other exception exactly that group is signalled, never a pattern or a name.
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

    def __repr__(self) -> str:
        # Output may hold ticket text or a private repository listing: never shown by a repr.
        sizes = f"stdout=<{len(self.stdout)} chars>, stderr=<{len(self.stderr)} chars>"
        return f"Ran(pid={self.pid}, code={self.code}, {sizes})"


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _drain(proc: subprocess.Popen[str], timeout: float) -> tuple[str, str]:
    """Collect what is left after a signal, bounded; on expiry close the pipes and give up."""
    try:
        out, err = proc.communicate(timeout=timeout)
        return out or "", err or ""
    except subprocess.TimeoutExpired:
        for pipe in (proc.stdout, proc.stderr, proc.stdin):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return "", ""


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
        _signal_group(pgid, signal.SIGTERM)
        out, err = _drain(proc, 10)
        # Always: the leader may have exited while a TERM-ignoring grandchild still holds the group.
        _signal_group(pgid, signal.SIGKILL)
        if proc.poll() is None:
            out, err = _drain(proc, 10)
        return Ran(tuple(argv), proc.pid, None, out, err)
    except BaseException:
        _signal_group(pgid, signal.SIGTERM)
        _drain(proc, 5)
        _signal_group(pgid, signal.SIGKILL)
        _drain(proc, 5)
        raise
