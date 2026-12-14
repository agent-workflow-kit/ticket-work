"""A stateful, file-backed fake of ``crontab(1)`` (the two forms ticket-work uses).

``crontab -l`` prints the stored text, or ``no crontab for <user>`` on stderr with exit 1 when
there is none. ``crontab -`` stores stdin (atomically). Any other argument exits 2, so a test that
makes ticket-work call another form (``-r``, ``-e``, a file name) fails. Every call is appended to
``calls.jsonl``; the control files ``fail-read`` and ``fail-write`` (their text is the exit code)
make that form fail without touching the stored text.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main(directory: str) -> None:
    root = Path(directory)
    argv = sys.argv[1:]
    data = sys.stdin.buffer.read() if argv == ["-"] else b""
    with (root / "calls.jsonl").open("a", encoding="utf-8") as log:
        entry = {"argv": argv, "env": sorted(os.environ), "lc_all": os.environ.get("LC_ALL")}
        log.write(json.dumps(entry) + "\n")
    stored = root / "crontab"
    if argv == ["-l"]:
        if (root / "fail-read").exists():
            message = root / "fail-read-message"
            sys.stderr.write(
                message.read_text() if message.exists() else "fake crontab: read failed\n"
            )
            raise SystemExit(int((root / "fail-read").read_text()))
        if not stored.exists():
            sys.stderr.write("no crontab for tester\n")
            raise SystemExit(1)
        sys.stdout.buffer.write(stored.read_bytes())
        sys.stdout.buffer.flush()
        raise SystemExit(0)
    if argv == ["-"]:
        if (root / "fail-write").exists():
            sys.stderr.write("fake crontab: write failed\n")
            raise SystemExit(int((root / "fail-write").read_text()))
        temporary = root / "crontab.tmp"
        temporary.write_bytes(data)
        os.replace(temporary, stored)
        raise SystemExit(0)
    sys.stderr.write(f"fake crontab: unsupported arguments {argv!r}\n")
    raise SystemExit(2)
