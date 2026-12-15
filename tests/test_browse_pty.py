"""``browse`` on a real pseudo-terminal: draws, quits on ``q``, ends on the three signals and on a
hangup with the terminal restored and nothing written (docs/design/browse-tui.md, Terminal
behavior). These need the Textual extra (CI installs it with the dev group); without it they skip.

Every wait is on terminal output or on the exit of the one process the harness started, and is
bounded. Signals go to that process only.
"""

from __future__ import annotations

import json
import os
import re
import signal
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.helpers import require_textual, validate_against

require_textual()

from tests.ptyharness import PtySession  # noqa: E402

DRAWN = b"ticket-work browse"
LEAVE_ALT_SCREEN = b"\x1b[?1049l"


@pytest.fixture
def started(tmp_path: Path) -> Iterator[list[PtySession]]:
    sessions: list[PtySession] = []
    yield sessions
    for session in sessions:
        session.cleanup()


def start(
    started: list[PtySession],
    tmp_path: Path,
    *args: str,
    term: str | None = "xterm",
    extra_env: dict[str, str] | None = None,
    stderr_file: Path | None = None,
) -> PtySession:
    session = PtySession(
        ["browse", *args], tmp_path, term=term, extra_env=extra_env, stderr_file=stderr_file
    )
    started.append(session)
    return session


def visible_text_after_restore(output: bytes) -> str:
    """The text printed after the screen was left (escape sequences removed)."""
    tail = output.rsplit(LEAVE_ALT_SCREEN, 1)[1]
    return re.sub(rb"\x1b\[[0-9;?]*[ -/]*[@-~]", b"", tail).decode("utf-8", "replace").strip()


def test_q_exits_zero_with_the_terminal_restored(started: list[PtySession], tmp_path: Path) -> None:
    session = start(started, tmp_path)
    session.read_until(DRAWN)
    session.send(b"q")
    assert session.wait() == 0
    session.drain()
    assert LEAVE_ALT_SCREEN in session.output
    assert session.attributes_after() == session.before
    assert visible_text_after_restore(session.output) == ""


def test_q_writes_the_result_file_for_back(started: list[PtySession], tmp_path: Path) -> None:
    target = tmp_path / "out" / "result.json"
    target.parent.mkdir()
    session = start(started, tmp_path, "--result-file", str(target))
    session.read_until(DRAWN)
    assert not target.exists()  # nothing is written while the screen is open
    session.send(b"q")
    assert session.wait() == 0
    document = json.loads(target.read_text(encoding="utf-8"))
    assert document == {"intent": "back", "selected": []}
    validate_against("cli/browse-result.json", document)
    assert (target.stat().st_mode & 0o777) == 0o600
    assert [p.name for p in target.parent.iterdir()] == ["result.json"]


@pytest.mark.parametrize(
    ("signum", "code"),
    [(signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)],
)
def test_a_signal_ends_it_with_the_terminal_restored_and_nothing_written(
    started: list[PtySession], tmp_path: Path, signum: signal.Signals, code: int
) -> None:
    folder = tmp_path / "out"
    folder.mkdir()
    session = start(started, tmp_path, "--result-file", str(folder / "result.json"))
    session.read_until(DRAWN)
    session.signal(signum)
    assert session.wait() == code
    session.drain()
    assert session.attributes_after() == session.before
    assert LEAVE_ALT_SCREEN in session.output
    assert visible_text_after_restore(session.output) == ""  # nothing printed, no envelope
    assert list(folder.iterdir()) == []  # nothing written, the result file included


def test_closing_the_terminal_ends_the_process_with_129_and_writes_nothing(
    started: list[PtySession], tmp_path: Path
) -> None:
    folder = tmp_path / "out"
    folder.mkdir()
    session = start(started, tmp_path, "--result-file", str(folder / "result.json"))
    session.read_until(DRAWN)
    session.close_slave()
    session.close_master()
    assert session.process.wait(timeout=30) == 129
    assert list(folder.iterdir()) == []


def test_a_redirected_stderr_stays_clean_and_the_screen_draws_on_the_terminal(
    started: list[PtySession], tmp_path: Path
) -> None:
    """Textual draws to the stderr descriptor: with stderr redirected (an explicit human actor
    allows it) the screen still draws on the terminal and the redirect gets no escape code."""
    errors = tmp_path / "stderr.txt"
    session = start(started, tmp_path, "--actor", "human:x", stderr_file=errors)
    session.read_until(DRAWN)
    session.send(b"q")
    assert session.wait() == 0
    session.drain()
    assert b"\x1b[?1049h" in session.output and LEAVE_ALT_SCREEN in session.output
    assert errors.read_bytes() == b""


def test_stderr_is_restored_before_an_error_line_after_the_screen(
    started: list[PtySession], tmp_path: Path
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can write into a read-only directory")
    errors = tmp_path / "stderr.txt"
    folder = tmp_path / "out"
    folder.mkdir()
    target = folder / "result.json"
    session = start(
        started, tmp_path, "--actor", "human:x", "--result-file", str(target), stderr_file=errors
    )
    session.read_until(DRAWN)
    folder.chmod(0o500)  # the write after the screen fails
    try:
        session.send(b"q")
        assert session.wait() == 1
    finally:
        folder.chmod(0o700)
    session.drain()
    text = errors.read_text(encoding="utf-8")
    assert text.startswith("ticket-work: error: internal (result_file): ")
    assert "\x1b" not in text
    assert b"error: internal" not in session.output  # nothing of it on the terminal


def test_huge_columns_and_lines_do_not_hang_the_screen(
    started: list[PtySession], tmp_path: Path
) -> None:
    session = start(started, tmp_path, extra_env={"COLUMNS": "99999999999", "LINES": "-5"})
    session.read_until(DRAWN)
    session.send(b"q")
    assert session.wait() == 0


def test_ctrl_c_and_ctrl_q_quit_like_q(started: list[PtySession], tmp_path: Path) -> None:
    for key in (b"\x03", b"\x11"):
        session = start(started, tmp_path)
        session.read_until(DRAWN)
        session.send(key)
        assert session.wait() == 0, key
        assert session.attributes_after() == session.before


def test_other_keys_do_nothing(started: list[PtySession], tmp_path: Path) -> None:
    """A key with no binding does not end the screen: it still answers to ``q`` after."""
    session = start(started, tmp_path)
    session.read_until(DRAWN)
    session.send(b"xyz")
    session.send(b"q")
    assert session.wait() == 0


def test_dumb_terminal_is_refused_without_drawing(
    started: list[PtySession], tmp_path: Path
) -> None:
    session = start(started, tmp_path, term="dumb")
    assert session.wait() == 2
    session.drain()
    assert b"no_terminal" in session.output
    assert LEAVE_ALT_SCREEN not in session.output


def test_unset_term_is_refused(started: list[PtySession], tmp_path: Path) -> None:
    session = start(started, tmp_path, term=None)
    assert session.wait() == 2
    session.drain()
    assert b"no_terminal" in session.output


@pytest.mark.parametrize("piped", ["stdin", "stdout"])
def test_a_piped_stdin_or_stdout_is_refused(tmp_path: Path, piped: str) -> None:
    """The real command with a pipe on stdin (a terminal on stdout), then the reverse, exits 2
    within a bounded time and names the reason."""
    import os
    import pty
    import subprocess
    import sys

    from tests.helpers import ROOT, isolated_env

    env = isolated_env(tmp_path)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["TERM"] = "xterm"
    master, slave = pty.openpty()
    try:
        streams: dict[str, int] = {"stdin": slave, "stdout": slave}
        streams[piped] = subprocess.PIPE
        done = subprocess.run(
            [sys.executable, "-m", "ticket_work", "browse"],
            env=env,
            cwd=tmp_path,
            stdin=streams["stdin"],
            stdout=streams["stdout"],
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )
    finally:
        os.close(master)
        os.close(slave)
    assert done.returncode == 2, done
    assert b"no_terminal" in done.stderr


def seed_two_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A store with two items in the state directory the pty child will use, and a config file
    that names its instance. Returns the config path."""
    from tests.storefix import add_item, open_store

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    with open_store() as store:
        add_item(store, "s:K-1", title="first title")
        add_item(store, "s:K-2", title="second title")
    config = tmp_path / "config.yaml"
    config.write_text("instance: t\n", encoding="utf-8")
    return config


def test_the_list_draws_and_o_writes_the_marked_items(
    started: list[PtySession], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = seed_two_items(tmp_path, monkeypatch)
    target = tmp_path / "out.json"
    session = start(started, tmp_path, "--config", str(config), "--result-file", str(target))
    session.read_until(b"first title")
    session.send(b"j")
    session.send(b" ")
    session.read_until(b"1 marked")
    session.send(b"o")
    assert session.wait() == 0
    document = json.loads(target.read_text(encoding="utf-8"))
    assert document == {"intent": "open", "selected": ["s:K-2"]}
    validate_against("cli/browse-result.json", document)
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    session.drain()
    assert session.attributes_after() == session.before


# --- the read path on a real terminal: --focus, the detail pane and the refresh ------------------


def seed_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tests.storefix import add_item, open_store, setup_environment

    setup_environment(monkeypatch)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    with open_store() as store:
        add_item(store, "s:K-1", title="first item")


def test_focus_opens_the_detail_pane_of_the_item(
    started: list[PtySession], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_store(monkeypatch, tmp_path)
    session = start(started, tmp_path, "--focus", "K-1", extra_env={"TICKET_WORK_INSTANCE": "t"})
    session.read_until(b"detail: s:K-1")  # the pane replaces the list at 80 columns
    session.read_until(b"[-] 1 Facts")
    session.read_until(b"feat/k-1")  # filled from the show object, not only the list row
    session.send(b"q")
    assert session.wait() == 0
    session.drain()
    assert session.attributes_after() == session.before


def test_a_store_change_appears_without_a_key(
    started: list[PtySession], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stat check sees the new row (the interval is 1 second here); no key is pressed."""
    from tests.storefix import add_item, open_store

    seed_store(monkeypatch, tmp_path)
    config = tmp_path / "xdg-config" / "ticket-work"
    config.mkdir(parents=True)
    (config / "config.yaml").write_text("browse: {refresh_interval: 1s}\n", encoding="utf-8")
    session = start(started, tmp_path, extra_env={"TICKET_WORK_INSTANCE": "t"})
    session.read_until(b"first item")
    with open_store() as store:
        add_item(store, "s:K-2", title="arrived later")
    session.read_until(b"arrived later")
    session.read_until(b"[changed]")
    session.send(b"q")
    assert session.wait() == 0
