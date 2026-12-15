"""A small pseudo-terminal harness for running the real ``ticket-work browse``.

Every wait is gated on output or on the exit of the one process the harness started, and is
bounded by a deadline; nothing sleeps for timing. The harness signals and kills only that
process (its recorded pid). The child gets the pty as its controlling terminal (a new session
with ``TIOCSCTTY``), so ``/dev/tty`` opens in it.
"""

from __future__ import annotations

import fcntl
import os
import pty
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

from tests.helpers import ROOT, isolated_env

# Runs in the child before the real program: take the pty (fd 0) as the controlling terminal,
# then replace this process by the program, so the pid the harness recorded is the program's.
_WRAPPER = (
    "import fcntl, os, sys, termios\n"
    "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
)

DEFAULT_TIMEOUT = 30.0


class PtyTimeout(AssertionError):
    pass


class PtySession:
    def __init__(
        self,
        args: list[str],
        root: Path,
        *,
        term: str | None = "xterm",
        size: tuple[int, int] = (24, 80),
        extra_env: dict[str, str] | None = None,
        stderr_file: Path | None = None,
        python_args: list[str] | None = None,
    ) -> None:
        """``args`` are the arguments of ``python -m ticket_work``; ``python_args`` replaces that
        whole command line (a driver script of the tests and its arguments)."""
        self.master, self.slave = pty.openpty()
        self._set_size(*size)
        self.before = termios.tcgetattr(self.slave)
        env = isolated_env(root)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if term is not None:
            env["TERM"] = term
        env.update(extra_env or {})
        self.output = b""
        redirected = None if stderr_file is None else stderr_file.open("wb")
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _WRAPPER,
                *(python_args if python_args is not None else ["-m", "ticket_work", *args]),
            ],
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave if redirected is None else redirected,
            env=env,
            cwd=root,
            start_new_session=True,
            close_fds=True,
        )
        if redirected is not None:
            redirected.close()
        self.pid = self.process.pid
        self._slave_open = True

    def _set_size(self, rows: int, columns: int) -> None:
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

    def read_until(self, marker: bytes, timeout: float = DEFAULT_TIMEOUT, after: int = 0) -> bytes:
        """Read terminal output until ``marker`` has appeared at or after offset ``after`` of the
        output so far (``len(session.output)`` taken earlier marks a point in time)."""
        deadline = time.monotonic() + timeout
        while self.output.find(marker, after) < 0:
            if not self._read_some(deadline):
                if self.output.find(marker, after) >= 0:
                    break
                raise PtyTimeout(f"{marker!r} not seen; output so far: {self.output[-400:]!r}")
        return self.output

    def drain(self) -> bytes:
        """Take what is already in the terminal's buffer (call it after the process exited: the
        harness keeps its own end open, so the terminal never reports an end by itself)."""
        while self.master >= 0:
            ready, _, _ = select.select([self.master], [], [], 0)
            if not ready:
                return self.output
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                return self.output
            if not chunk:
                return self.output
            self.output += chunk
        return self.output

    def _read_some(self, deadline: float) -> bool:
        """One bounded read; False at end of output (EIO or EOF); raises at the deadline."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PtyTimeout(f"timed out; output so far: {self.output[-400:]!r}")
        if self.master < 0:  # the master was closed by the test: nothing more can be read
            time.sleep(min(remaining, 0.05))
            return False
        ready, _, _ = select.select([self.master], [], [], min(remaining, 1.0))
        if not ready:
            return True
        try:
            chunk = os.read(self.master, 65536)
        except OSError:  # EIO: every slave end is closed
            return False
        if not chunk:
            return False
        self.output += chunk
        return True

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def signal(self, signum: int) -> None:
        """Signal the one process this session started."""
        os.kill(self.pid, signum)

    def wait(self, timeout: float = DEFAULT_TIMEOUT) -> int:
        """The exit code, after draining output (a child blocked on a full pty would not exit)."""
        deadline = time.monotonic() + timeout
        while self.process.poll() is None:
            if time.monotonic() > deadline:
                raise PtyTimeout(f"the process did not exit; output: {self.output[-400:]!r}")
            try:
                self._read_some(min(deadline, time.monotonic() + 0.5))
            except PtyTimeout:
                pass
        code = self.process.returncode
        assert code is not None
        return code

    def close_slave(self) -> None:
        """Drop the harness's own end, so closing the master hangs the terminal up."""
        if self._slave_open:
            slave, self.slave = self.slave, -1
            os.close(slave)
            self._slave_open = False

    def attributes_after(self) -> list[object]:
        return termios.tcgetattr(self.slave)

    def close_master(self) -> None:
        """Close the master (a hangup of the terminal when the slave end is closed too). The
        descriptor is forgotten, so ``cleanup`` never closes a number that was reused."""
        master, self.master = self.master, -1
        os.close(master)

    def cleanup(self) -> None:
        """Stop the recorded process if a failed test left it running; close the descriptors."""
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)
        for name in ("master", "slave"):
            if getattr(self, name) < 0:
                continue
            try:
                os.close(getattr(self, name))
            except OSError:
                pass
