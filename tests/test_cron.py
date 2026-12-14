"""``cron install`` and ``cron uninstall`` (#39): the managed crontab block.

Every test runs against ``tests/fakebin/fakecrontab.py``: the ``crontab`` fixture puts the fake
alone on the PATH and fails the test when the program the PATH finds is not the fake, so the
real crontab of the developer is never read or written.
"""

from __future__ import annotations

import fcntl
import json
import os
import random
import shutil
import stat
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.helpers import validate_against
from ticket_work import cron
from ticket_work.cli import main

FAKECRONTAB = Path(__file__).resolve().parent / "fakebin"

CONFIG = """\
boards:
  alpha:
    site: s1
    queue_board: qa
    repos:
      - {match: {}, repo: host/o/r, base: main}
  beta:
    site: s3
    queue_board: qb
    repos:
      - {match: {}, repo: host/o/r, base: main}
  plain:
    site: s2
    repos:
      - {match: {}, repo: host/o/r, base: main}
"""

ONE_BOARD = """\
boards:
  plain:
    site: s2
    repos:
      - {match: {}, repo: host/o/r, base: main}
    status_map:
      started: {to: Doing, from: [Todo]}
"""

FOREIGN = (
    "# my own entries\n"
    "MAILTO=me@example.invalid\n"
    "SHELL=/bin/bash\n"
    "0 5 * * * /home/me/bin/backup --all   # nightly\n"
    "\n"
    "@reboot /home/me/bin/start-something\n"
)


@dataclass
class Crontab:
    """The fake crontab: its directory, and helpers to set and read what it stores."""

    root: Path
    bin: Path
    exe: Path

    @property
    def file(self) -> Path:
        return self.root / "crontab"

    def set(self, text: str | bytes) -> None:
        self.file.write_bytes(text.encode() if isinstance(text, str) else text)

    @property
    def text(self) -> str | None:
        return self.file.read_bytes().decode() if self.file.exists() else None

    def calls(self) -> list[list[str]]:
        log = self.root / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line)["argv"] for line in log.read_text().splitlines()]

    def writes(self) -> int:
        return sum(1 for argv in self.calls() if argv == ["-"])

    def fail(self, form: str, code: int = 3) -> None:
        (self.root / f"fail-{form}").write_text(str(code))


@pytest.fixture
def crontab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Crontab]:
    root = tmp_path / "fakecron"
    binary = tmp_path / "cronbin"
    exe_dir = tmp_path / "exebin"
    for directory in (root, binary, exe_dir):
        directory.mkdir()
        directory.chmod(0o755)
    wrapper = binary / "crontab"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"sys.path.insert(0, {str(FAKECRONTAB)!r})\n"
        "import fakecrontab\n"
        f"fakecrontab.main({str(root)!r})\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    exe = exe_dir / "ticket-work"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary}{os.pathsep}{exe_dir}")
    monkeypatch.setattr(sys, "argv", [str(exe)])
    # The guard: the only crontab on the PATH is the fake, and it is ours.
    found = shutil.which("crontab")
    assert found is not None and found == str(wrapper)
    assert "fakecrontab" in Path(found).read_text(encoding="utf-8")
    yield Crontab(root, binary, exe)


@pytest.fixture
def config(tmp_path: Path) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    return str(path)


def run(
    capsys: pytest.CaptureFixture[str], config: str, *argv: str, actor: str | None = "human:me"
) -> tuple[int, dict]:
    flags = ["--actor", actor] if actor is not None else []
    code = main(["--json", "--config", config, *flags, *argv])
    out = capsys.readouterr().out
    return code, json.loads(out)


def install(capsys: pytest.CaptureFixture[str], config: str, *argv: str) -> tuple[int, dict]:
    return run(capsys, config, "cron", "install", *argv)


def reason(envelope: dict) -> str | None:
    validate_against("cli/error.json", envelope)
    return envelope["error"]["reason"]


def block_lines(crontab: Crontab) -> list[str]:
    text = crontab.text
    assert text is not None
    lines = text.split("\n")
    return lines[lines.index(cron.START_LINE) : lines.index(cron.END_LINE) + 1]


def state_dir(tmp_path: Path) -> Path:
    return tmp_path / "xdg-state" / "ticket-work"


# --------------------------------------------------------------------------- the block


def test_install_into_an_empty_crontab_writes_exactly_the_block(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, payload = install(capsys, config)
    assert code == 0, payload
    validate_against("cli/cron-install.json", payload)
    exe = str(crontab.exe)
    expected = [
        "# ticket-work managed",
        f"PATH={crontab.exe.parent}:/usr/local/bin:/usr/bin:/bin",
        f"XDG_CONFIG_HOME={tmp_path / 'xdg-config'}",
        f"XDG_STATE_HOME={tmp_path / 'xdg-state'}",
        f"*/10 * * * * {exe} sync --quiet --actor auto:cron",
        "# ticket-work managed end",
    ]
    assert crontab.text == "\n".join(expected) + "\n"
    assert payload == {
        "installed": True,
        "changed": True,
        "sync_interval": "10m",
        "start_interval": None,
        "block": expected,
        "dry_run": False,
    }
    # Only the two documented forms of crontab(1) were used, with no shell and no file name.
    assert crontab.calls() == [["-l"], ["-"]]


def test_the_cron_environment_is_minimal_and_lists_no_values(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SECRET_TOKEN_FOR_TEST", "x")
    install(capsys, config)
    log = (crontab.root / "calls.jsonl").read_text().splitlines()
    for line in log:
        names = set(json.loads(line)["env"])
        assert "SECRET_TOKEN_FOR_TEST" not in names
        assert {"PATH", "HOME", "LC_ALL"} <= names


@pytest.mark.parametrize(
    ("interval", "fields"),
    [
        ("1m", "*/1 * * * *"),
        ("2m", "*/2 * * * *"),
        ("30m", "*/30 * * * *"),
        ("1h", "0 */1 * * *"),
        ("6h", "0 */6 * * *"),
        ("12h", "0 */12 * * *"),
        ("24h", "0 0 * * *"),
    ],
)
def test_every_interval_has_its_schedule(
    interval: str,
    fields: str,
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, payload = install(capsys, config, "--sync-interval", interval)
    assert code == 0 and payload["sync_interval"] == interval
    assert any(line.startswith(f"{fields} ") for line in block_lines(crontab))


def test_the_whole_closed_set_of_intervals_makes_a_valid_line() -> None:
    from ticket_work.cli import INTERVALS

    for interval in INTERVALS:
        assert cron._OWN_LINE.fullmatch(
            f"{cron.schedule(interval)} /bin/x sync --quiet --actor auto:cron"
        )  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("value", ["7m", "0m", "10", "10s", "1d", "", "*/5", "10m;id", "$(id)"])
def test_an_interval_outside_the_closed_set_exits_two_and_writes_nothing(
    value: str,
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for flag in ("--sync-interval", "--start-interval"):
        extra = ["--with-start"] if flag == "--start-interval" else []
        code, payload = install(capsys, config, *extra, flag, value)
        assert code == 2
        assert payload["error"]["code"] == "invalid_argument"
    assert crontab.calls() == []


def test_with_start_writes_one_entry_per_board_with_a_queue_board(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = install(capsys, config, "--with-start", "--start-interval", "2h")
    assert code == 0
    validate_against("cli/cron-install.json", payload)
    exe = str(crontab.exe)
    assert payload["start_interval"] == "2h"
    start_lines = [line for line in payload["block"] if " start " in line]
    assert start_lines == [
        f"0 */2 * * * {exe} start --auto --quiet --actor auto:cron --board alpha",
        f"0 */2 * * * {exe} start --auto --quiet --actor auto:cron --board beta",
    ]


def test_with_start_defaults_to_thirty_minutes(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, payload = install(capsys, config, "--with-start")
    assert payload["start_interval"] == "30m"
    assert any(line.startswith("*/30 * * * * ") for line in payload["block"])


def test_with_start_and_no_queue_board_writes_one_entry_without_board(
    crontab: Crontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "one.yaml"
    path.write_text(ONE_BOARD, encoding="utf-8")
    _, payload = install(capsys, str(path), "--with-start")
    starts = [line for line in payload["block"] if " start " in line]
    assert len(starts) == 1 and "--board" not in starts[0]


def test_starting_automatically_is_opt_in(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, config)
    assert " start --auto" not in " ".join(block_lines(crontab))


def test_no_entry_ever_passes_yes_or_a_human_actor(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, config, "--with-start")
    entries = [line for line in block_lines(crontab) if line[0] in "*0"]
    assert entries
    for line in entries:
        assert "--yes" not in line and "--actor auto:cron" in line and "human:" not in line


def test_the_xdg_lines_are_written_only_when_set(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("XDG_STATE_HOME", "relative/dir")  # ignored by the tool itself
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    code, payload = install(capsys, config)
    assert code == 0
    assert not any(line.startswith("XDG_") for line in payload["block"])


def test_the_path_line_holds_the_sibling_directories_found_and_local_bin(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fakes,  # noqa: ANN001
) -> None:
    local = tmp_path / "home" / ".local" / "bin"
    local.mkdir(parents=True)
    local.chmod(0o755)
    fakes.bin.chmod(0o755)
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(crontab.bin), str(crontab.exe.parent), str(fakes.bin)])
    )
    code, payload = install(capsys, config)
    assert code == 0, payload
    path_line = next(line for line in payload["block"] if line.startswith("PATH="))
    assert path_line == (
        f"PATH={crontab.exe.parent}:{fakes.bin}:{local}:/usr/local/bin:/usr/bin:/bin"
    )


# --------------------------------------------------------------------------- idempotence


def test_a_second_install_changes_nothing_and_writes_nothing(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, config, "--with-start")
    first = crontab.text
    writes = crontab.writes()
    code, payload = install(capsys, config, "--with-start")
    assert code == 0 and payload["changed"] is False
    assert crontab.text == first and crontab.writes() == writes


def test_install_preserves_the_rest_of_the_crontab_byte_for_byte(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(FOREIGN)
    install(capsys, config)
    text = crontab.text
    assert text is not None and text.startswith(FOREIGN)
    assert text[len(FOREIGN) :] == "\n".join(block_lines(crontab)) + "\n"


def test_uninstall_restores_the_crontab_exactly(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(FOREIGN)
    install(capsys, config, "--with-start")
    code, payload = run(capsys, config, "cron", "uninstall")
    assert code == 0
    validate_against("cli/cron-uninstall.json", payload)
    assert payload == {"installed": False, "changed": True, "dry_run": False}
    assert crontab.text == FOREIGN


def test_a_crontab_without_a_final_newline_gets_one_before_the_block(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set("0 1 * * * /bin/job")
    install(capsys, config)
    text = crontab.text
    assert text is not None and text.startswith("0 1 * * * /bin/job\n# ticket-work managed\n")


def test_reinstall_replaces_the_block_in_place(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, config)
    block = crontab.text or ""
    crontab.set("# top\n" + block + "# bottom\nMAILTO=x\n")
    code, payload = install(capsys, config, "--sync-interval", "1h", "--with-start")
    assert code == 0 and payload["changed"] is True
    text = crontab.text or ""
    assert text.startswith("# top\n# ticket-work managed\n")
    assert text.endswith("# ticket-work managed end\n# bottom\nMAILTO=x\n")
    assert text.count(cron.START_LINE + "\n") == 1


def test_markers_with_trailing_blanks_and_carriage_returns_are_recognized(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, config)
    own = (crontab.text or "").replace("# ticket-work managed\n", "# ticket-work managed \t\r\n")
    crontab.set("a\r\n" + own)
    code, payload = run(capsys, config, "cron", "uninstall")
    assert code == 0 and payload["changed"] is True
    assert crontab.text == "a\r\n"


def test_uninstall_of_a_crontab_without_the_block_writes_nothing(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(FOREIGN)
    code, payload = run(capsys, config, "cron", "uninstall")
    assert code == 0 and payload["changed"] is False
    assert crontab.writes() == 0 and crontab.text == FOREIGN


def test_uninstall_without_any_crontab_writes_nothing(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = run(capsys, config, "cron", "uninstall")
    assert code == 0 and payload["changed"] is False
    assert crontab.writes() == 0 and crontab.text is None


_PIECES = [
    "# comment\n",
    "\n",
    "MAILTO=a@b.invalid\n",
    "*/5 * * * * /bin/x % y\n",
    "  indented  \n",
    "PATH=/a:/b\n",
    "# ticket-work managed but with more words\n",
    "unicode \u00e9\u4e2d\n",
    "\r\n",
    "\t\n",
    "no newline at the end",
]
_BLOCK = ["# ticket-work managed", "PATH=/bin", "# ticket-work managed end"]


def test_merge_then_removal_restores_random_crontabs_exactly() -> None:
    rng = random.Random(39)
    for _ in range(500):
        parts = [rng.choice(_PIECES) for _ in range(rng.randint(0, 8))]
        text = "".join(parts)
        if text and not text.endswith("\n"):
            text += "\n"  # the one documented change: a final newline before an appended block
        installed = cron.merge(text, _BLOCK)
        assert installed.startswith(text) and installed == text + "\n".join(_BLOCK) + "\n"
        assert cron.merge(installed, _BLOCK) == installed  # idempotent
        assert cron.merge(installed, None) == text


def test_install_then_uninstall_round_trips_through_the_cli(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for text in ("", "# c\n\n  x  \r\n", "no newline\n", "\n\n"):
        crontab.file.unlink(missing_ok=True)
        if text:
            crontab.set(text)
        assert install(capsys, config)[0] == 0
        assert run(capsys, config, "cron", "uninstall")[0] == 0
        assert (crontab.text or "") == text


# --------------------------------------------------------------------------- dry run


def test_dry_run_writes_nothing_and_creates_no_file(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    crontab.set(FOREIGN)
    code, payload = install(capsys, config, "--dry-run", "--with-start")
    assert code == 0 and payload["dry_run"] is True and payload["changed"] is True
    validate_against("cli/cron-install.json", payload)
    assert crontab.text == FOREIGN and crontab.writes() == 0
    assert not state_dir(tmp_path).exists()


def test_dry_run_of_a_current_block_reports_no_change(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, config)
    code, payload = install(capsys, config, "--dry-run")
    assert code == 0 and payload["changed"] is False


def test_dry_run_prints_the_resulting_crontab_in_text_mode(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(FOREIGN)
    assert main(["--config", config, "--actor", "human:me", "--dry-run", "cron", "install"]) == 0
    out = capsys.readouterr().out
    assert "(dry run, nothing written)" in out
    assert "MAILTO=me@example.invalid" in out and "# ticket-work managed end" in out
    assert crontab.text == FOREIGN


def test_dry_run_of_uninstall_shows_the_crontab_without_the_block(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(FOREIGN)
    install(capsys, config)
    before = crontab.text
    assert before != FOREIGN
    code, payload = run(capsys, config, "cron", "uninstall", "--dry-run")
    assert code == 0 and payload == {"installed": False, "changed": True, "dry_run": True}
    assert crontab.text == before


def test_dry_run_still_refuses_what_a_real_run_refuses(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set("# ticket-work managed\n")
    code, payload = install(capsys, config, "--dry-run")
    assert code == 12 and reason(payload) == "crontab_unusable"


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    "text",
    [
        "# ticket-work managed\nPATH=/bin\n",  # no end line
        "PATH=/bin\n# ticket-work managed end\n",  # no start line
        "# ticket-work managed end\n# ticket-work managed\n",  # end before start
        ("# ticket-work managed\n# ticket-work managed end\n") * 2,
        "# ticket-work managed\n# ticket-work managed\n# ticket-work managed end\n",
    ],
    ids=["end-less", "start-less", "reversed", "two-blocks", "two-starts"],
)
@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_a_malformed_block_is_never_replaced_or_removed(
    text: str,
    action: str,
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    crontab.set(text)
    code, payload = run(capsys, config, "cron", action)
    assert code == 12 and reason(payload) == "crontab_unusable"
    assert crontab.text == text and crontab.writes() == 0


@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_a_foreign_line_inside_the_block_is_never_overwritten(
    action: str, crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "# ticket-work managed\nPATH=/bin\n"
        "0 0 * * * /home/me/important --keep\n"
        "# ticket-work managed end\n"
    )
    crontab.set(text)
    code, payload = run(capsys, config, "cron", action)
    assert code == 12 and reason(payload) == "unsafe_block"
    assert crontab.text == text and crontab.writes() == 0


def test_a_line_that_only_looks_like_ours_is_foreign(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "# ticket-work managed\n"
        "*/10 * * * * /bin/x sync --quiet --actor auto:cron; rm -rf /tmp/nope\n"
        "# ticket-work managed end\n"
    )
    crontab.set(text)
    code, payload = run(capsys, config, "cron", "uninstall")
    assert code == 12 and reason(payload) == "unsafe_block"
    assert crontab.text == text


@pytest.mark.parametrize(
    "data", [b"0 0 * * * /bin/\xff\xfe\n", b"a\x00b\n", "caf\u00e9 \ufffd\n".encode()]
)
def test_a_crontab_that_is_not_clean_utf8_text_is_refused(
    data: bytes, crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(data)
    code, payload = install(capsys, config)
    assert code == 12 and reason(payload) == "crontab_unusable"
    assert crontab.file.read_bytes() == data and crontab.writes() == 0


def test_a_failing_crontab_l_is_refused_as_unreadable(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(FOREIGN)
    crontab.fail("read", 3)
    code, payload = install(capsys, config)
    assert code == 12 and reason(payload) == "crontab_failed"
    assert crontab.text == FOREIGN and crontab.writes() == 0


def test_exit_one_without_the_no_crontab_message_is_a_failure_not_an_empty_crontab(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(FOREIGN)
    crontab.fail("read", 1)  # exit 1, other message
    code, payload = install(capsys, config)
    assert code == 12 and reason(payload) == "crontab_failed" and crontab.writes() == 0


def test_a_failing_write_leaves_the_crontab_as_it_was(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set(FOREIGN)
    crontab.fail("write", 1)
    code, payload = install(capsys, config)
    assert code == 12 and reason(payload) == "crontab_failed"
    assert crontab.text == FOREIGN


def test_without_a_crontab_program_nothing_is_reached(
    config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # The autouse PATH of the suite names one nonexistent directory: no crontab can be found.
    assert shutil.which("crontab") is None
    code, payload = install(capsys, config)
    assert code == 12 and reason(payload) == "crontab_failed"


def test_an_unsafe_value_is_refused_before_anything_is_read_or_written(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for bad in ("100%", "has space", "quote'd", "semi;colon", "new\nline", "$(id)", "back`tick"):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / bad))
        code, payload = install(capsys, config)
        assert code == 2 and reason(payload) == "unsafe_value", bad
    assert crontab.writes() == 0 and crontab.text is None


def test_an_executable_path_with_a_percent_or_space_is_refused(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    directory = tmp_path / "odd dir%"
    directory.mkdir()
    directory.chmod(0o755)
    exe = directory / "ticket-work"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    sys.argv[0] = str(exe)
    code, payload = install(capsys, config)
    assert code == 2 and reason(payload) == "unsafe_value" and crontab.writes() == 0


def _own_group(directory: Path) -> None:
    if directory.stat().st_gid != os.getegid():
        pytest.skip("the temporary directory does not take the primary group of the user")


def _groups(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user: str = "me",
    group: str = "me",
    members: list[str] | None = None,
) -> None:
    """Replace the user and group databases seen by ``cron`` (never the real ones)."""

    def getgrgid(gid: int) -> SimpleNamespace:
        if group == "missing":
            raise KeyError(gid)
        return SimpleNamespace(gr_name=group, gr_mem=members or [])

    monkeypatch.setattr(
        cron, "pwd", SimpleNamespace(getpwuid=lambda _u: SimpleNamespace(pw_name=user))
    )
    monkeypatch.setattr(cron, "grp", SimpleNamespace(getgrgid=getgrgid))


def test_a_private_group_writable_program_directory_is_accepted(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _own_group(crontab.exe.parent)
    _groups(monkeypatch)
    crontab.exe.parent.chmod(0o775)
    code, payload = install(capsys, config)
    assert code == 0, payload
    assert f"PATH={crontab.exe.parent}:" in payload["block"][1]


def test_a_private_group_writable_sibling_directory_is_accepted(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fakes,  # noqa: ANN001
) -> None:
    _own_group(fakes.bin)
    _groups(monkeypatch)
    fakes.bin.chmod(0o775)
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(crontab.bin), str(crontab.exe.parent), str(fakes.bin)])
    )
    code, payload = install(capsys, config)
    assert code == 0, payload
    assert str(fakes.bin) in payload["block"][1]


def test_a_group_writable_directory_of_another_group_is_refused(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crontab.exe.parent.chmod(0o775)
    other_group = os.stat(crontab.exe.parent).st_gid + 1
    _patch_os(monkeypatch, getegid=lambda: other_group)
    code, payload = install(capsys, config)
    assert code == 2 and reason(payload) == "unsafe_path" and crontab.writes() == 0
    assert str(crontab.exe.parent) in payload["error"]["message"]
    assert payload["error"]["details"]["directory"] == str(crontab.exe.parent)


def test_an_other_writable_directory_is_refused_whatever_its_group(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.exe.parent.chmod(0o757)
    code, payload = install(capsys, config)
    assert code == 2 and reason(payload) == "unsafe_path" and crontab.writes() == 0
    crontab.exe.parent.chmod(0o777)
    code, payload = install(capsys, config)
    assert code == 2 and reason(payload) == "unsafe_path" and crontab.writes() == 0


class _Stat:
    def __init__(self, mode: int, uid: int, gid: int) -> None:
        self.st_mode, self.st_uid, self.st_gid = mode, uid, gid


class _OsProxy:
    """``os`` with some functions replaced, installed as ``cron.os`` only."""

    def __init__(self, **overrides: object) -> None:
        self.__dict__.update(overrides)

    def __getattr__(self, name: str) -> object:
        return getattr(os, name)


def _patch_os(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    monkeypatch.setattr(cron, "os", _OsProxy(**overrides))


def test_a_directory_owned_by_someone_else_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_os(
        monkeypatch, stat=lambda _p: _Stat(stat.S_IFDIR | 0o755, os.geteuid() + 1, os.getegid())
    )
    with pytest.raises(cron.CommandError) as caught:
        cron._trusted_directory("/some/dir", "a directory")  # pyright: ignore[reportPrivateUsage]
    assert caught.value.details["directory"] == "/some/dir"
    assert "/some/dir" in str(caught.value)


def test_a_root_owned_group_writable_directory_is_refused_unless_root_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = {"geteuid": lambda: 1000, "getegid": lambda: 1000}
    _patch_os(monkeypatch, stat=lambda _p: _Stat(stat.S_IFDIR | 0o775, 0, 1000), **ids)
    with pytest.raises(cron.CommandError):
        cron._trusted_directory("/some/dir", "a directory")  # pyright: ignore[reportPrivateUsage]
    _patch_os(monkeypatch, stat=lambda _p: _Stat(stat.S_IFDIR | 0o755, 0, 0), **ids)
    cron._trusted_directory("/some/dir", "a directory")  # pyright: ignore[reportPrivateUsage]


def _group_writable(
    monkeypatch: pytest.MonkeyPatch, group: str = "me", members: list[str] | None = None
) -> None:
    ids = {"geteuid": lambda: 1000, "getegid": lambda: 1000}
    _patch_os(monkeypatch, stat=lambda _p: _Stat(stat.S_IFDIR | 0o775, 1000, 1000), **ids)
    _groups(monkeypatch, group=group, members=members)


def test_a_group_writable_directory_of_a_private_group_is_trusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _group_writable(monkeypatch, members=["me"])
    cron._trusted_directory("/some/dir", "a directory")  # pyright: ignore[reportPrivateUsage]


def test_a_group_writable_directory_of_a_shared_group_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _group_writable(monkeypatch, members=["me", "other"])
    with pytest.raises(cron.CommandError) as caught:
        cron._trusted_directory("/some/dir", "a directory")  # pyright: ignore[reportPrivateUsage]
    assert caught.value.reason == "unsafe_path"


def test_a_group_writable_directory_of_a_group_with_another_name_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _group_writable(monkeypatch, group="staff")
    with pytest.raises(cron.CommandError) as caught:
        cron._trusted_directory("/some/dir", "a directory")  # pyright: ignore[reportPrivateUsage]
    assert caught.value.reason == "unsafe_path"


def test_a_group_writable_directory_is_refused_when_the_group_lookup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _group_writable(monkeypatch, group="missing")
    with pytest.raises(cron.CommandError) as caught:
        cron._trusted_directory("/some/dir", "a directory")  # pyright: ignore[reportPrivateUsage]
    assert caught.value.reason == "unsafe_path"


def test_the_effective_ids_decide_the_owner_and_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = {
        "geteuid": lambda: 1000,
        "getegid": lambda: 1000,
        "getuid": lambda: 0,
        "getgid": lambda: 0,
    }
    _patch_os(monkeypatch, stat=lambda _p: _Stat(stat.S_IFDIR | 0o775, 1000, 1000), **ids)
    _groups(monkeypatch)
    cron._trusted_directory("/some/dir", "a directory")  # pyright: ignore[reportPrivateUsage]


def test_a_file_where_a_directory_is_expected_is_refused(
    tmp_path: Path,
) -> None:
    file = tmp_path / "plain"
    file.write_text("x", encoding="utf-8")
    with pytest.raises(cron.CommandError) as caught:
        cron._trusted_directory(str(file), "a directory")  # pyright: ignore[reportPrivateUsage]
    assert caught.value.reason == "unsafe_path"


def test_a_directory_with_a_colon_cannot_be_on_the_path_line(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    directory = tmp_path / "a:b"
    directory.mkdir()
    directory.chmod(0o755)
    exe = directory / "ticket-work"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    sys.argv[0] = str(exe)
    code, payload = install(capsys, config)
    assert code == 2 and reason(payload) == "unsafe_value" and crontab.writes() == 0


def test_an_unsafe_local_bin_is_left_out_not_fatal(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    local = tmp_path / "home" / ".local" / "bin"
    local.mkdir(parents=True)
    local.chmod(0o757)
    code, payload = install(capsys, config)
    assert code == 0 and str(local) not in " ".join(payload["block"])


def test_an_unsafe_board_name_cannot_reach_a_line() -> None:
    with pytest.raises(Exception, match="board name"):
        cron.build_block(
            words=["/bin/ticket-work"],
            directories=["/bin"],
            environment={},
            sync_interval="10m",
            start_interval="30m",
            boards=["a b; rm -rf /"],
        )


# --------------------------------------------------------------------------- actor, lock, state


def test_an_explicit_auto_actor_never_edits_the_crontab(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for action in ("install", "uninstall"):
        code, payload = run(capsys, config, "cron", action, actor="auto:cron")
        assert code == 2 and reason(payload) == "human_only"
    assert crontab.calls() == []


def test_without_an_actor_and_without_a_terminal_a_harness_may_install(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = run(capsys, config, "cron", "install", actor=None)
    assert code == 0 and payload["changed"] is True


def test_a_concurrent_install_is_refused_by_the_lock(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    install(capsys, config, "--dry-run")  # a dry run creates nothing
    directory = state_dir(tmp_path)
    directory.mkdir(parents=True, mode=0o700)
    fd = os.open(directory / cron.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        for action in ("install", "uninstall"):
            code, payload = run(capsys, config, "cron", action)
            assert code == 20 and reason(payload) == "busy"
        assert crontab.writes() == 0
        code, _ = install(capsys, config, "--dry-run")  # takes no lock
        assert code == 0
    finally:
        os.close(fd)
    assert install(capsys, config)[0] == 0  # the lock was released with the descriptor


def test_the_previous_crontab_is_kept_privately(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    crontab.set(FOREIGN)
    install(capsys, config)
    directory = state_dir(tmp_path)
    previous = directory / cron.PREVIOUS_FILE
    assert previous.read_text(encoding="utf-8") == FOREIGN
    assert stat.S_IMODE(previous.stat().st_mode) == 0o600
    assert stat.S_IMODE((directory / cron.LOCK_FILE).stat().st_mode) == 0o600
    assert not [p for p in directory.iterdir() if p.name.endswith(".tmp")]


def test_an_unsafe_state_directory_stops_the_install(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    directory = state_dir(tmp_path)
    directory.mkdir(parents=True)
    directory.chmod(0o777)
    crontab.set(FOREIGN)
    for action in ("install", "uninstall"):
        code, payload = run(capsys, config, "cron", action)
        assert code == 12 and reason(payload) == "unsafe_state_dir" and crontab.writes() == 0
        assert crontab.text == FOREIGN


# --------------------------------------------------------------------------- arguments


def test_start_interval_needs_with_start(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = install(capsys, config, "--start-interval", "1h")
    assert code == 2 and reason(payload) == "invalid_combination"


@pytest.mark.parametrize(
    "flags",
    [["--sync-interval", "1h"], ["--with-start"], ["--with-start", "--start-interval", "1h"]],
)
def test_uninstall_takes_no_interval_or_start_flag(
    flags: list[str], crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = run(capsys, config, "cron", "uninstall", *flags)
    assert code == 2 and reason(payload) == "invalid_combination"


# --------------------------------------------------------------------------- the executable


def test_executable_words_for_each_way_of_running(tmp_path: Path) -> None:
    exe = tmp_path / "bin" / "ticket-work"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    other = tmp_path / "other"
    other.mkdir()
    link = other / "ticket-work"
    link.symlink_to(exe)
    on_path = str(exe.parent)
    assert cron.executable_words(str(exe), "") == [str(exe)]
    assert cron.executable_words("ticket-work", on_path) == [str(exe)]
    # a link is not resolved
    assert cron.executable_words(str(link), "") == [str(link)]
    # `python -m ticket_work`: the executable on the PATH, else the interpreter and the module
    assert cron.executable_words("/x/__main__.py", on_path) == [str(exe)]
    assert cron.executable_words("/x/__main__.py", "") == [sys.executable, "-m", "ticket_work"]


def test_the_module_form_is_a_valid_own_line(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shutil_which = shutil.which
    monkeypatch.setattr(
        cron.shutil,
        "which",
        lambda name, path=None: None if name == "ticket-work" else shutil_which(name, path=path),
    )
    sys.argv[0] = "/x/__main__.py"
    code, payload = install(capsys, config)
    assert code == 0
    assert any(f"{sys.executable} -m ticket_work sync" in line for line in payload["block"])
    assert run(capsys, config, "cron", "uninstall")[0] == 0 and crontab.text == ""


# --------------------------------------------------------------------------- unattended notice


SOURCES = "agent: {mode: interactive, setting_sources: [user]}\n"


def _validate(capsys: pytest.CaptureFixture[str], path: Path) -> list[str]:
    code, payload = run(capsys, str(path), "validate")
    assert code == 0
    return [w["code"] for w in payload["warnings"]]


def test_the_unattended_notice_follows_the_installed_start_entry(
    crontab: Crontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "n.yaml"
    path.write_text(ONE_BOARD + SOURCES + "jobs: {pass_env: [TMUX]}\n", encoding="utf-8")
    code = "global_setting_sources_unattended"
    assert code not in _validate(capsys, path)
    run(capsys, str(path), "cron", "install")  # sync only: starts nothing unattended
    assert code not in _validate(capsys, path)
    run(capsys, str(path), "cron", "install", "--with-start")
    assert code in _validate(capsys, path)
    run(capsys, str(path), "cron", "install")
    assert code not in _validate(capsys, path)
    run(capsys, str(path), "cron", "install", "--with-start")
    run(capsys, str(path), "cron", "uninstall")
    assert code not in _validate(capsys, path)


def test_validate_never_starts_a_process_for_the_notice(
    crontab: Crontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "n.yaml"
    path.write_text(ONE_BOARD + SOURCES, encoding="utf-8")
    _validate(capsys, path)
    assert crontab.calls() == []


def test_a_corrupt_marker_means_no_notice(tmp_path: Path) -> None:
    for content in (b"", b"[", b'{"with_start": "yes"}', b"x" * 10_000, b"[true]"):
        (tmp_path / cron.MARKER_FILE).write_bytes(content)
        assert cron.start_installed(tmp_path) is False
    (tmp_path / cron.MARKER_FILE).unlink()
    (tmp_path / cron.MARKER_FILE).symlink_to(tmp_path / "elsewhere")
    assert cron.start_installed(tmp_path) is False


# --------------------------------------------------------------------------- review round 1


def _crlf(lines: list[str]) -> str:
    return "".join(line + "\r\n" for line in lines)


def test_a_crlf_block_is_replaced_and_removed_exactly(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, config)
    block = block_lines(crontab)
    crontab.set("a\r\n" + _crlf(block) + "b\r\n")
    code, payload = install(capsys, config, "--sync-interval", "1h")
    assert code == 0 and payload["changed"] is True
    assert (crontab.text or "").startswith("a\r\n# ticket-work managed\n")
    assert (crontab.text or "").endswith("# ticket-work managed end\nb\r\n")
    assert "*/10" not in (crontab.text or "")
    crontab.set("a\r\n" + _crlf(block) + "b\r\n")
    code, payload = run(capsys, config, "cron", "uninstall")
    assert code == 0 and crontab.text == "a\r\nb\r\n"


def test_trailing_blanks_on_inner_lines_are_ours_too(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    install(capsys, config)
    block = block_lines(crontab)
    padded = [block[0], *(line + " \t" for line in block[1:-1]), block[-1]]
    crontab.set("a\n" + "\n".join(padded) + "\nb\n")
    code, _ = run(capsys, config, "cron", "uninstall")
    assert code == 0 and crontab.text == "a\nb\n"


def test_one_start_line_and_two_end_lines_is_unusable(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "# ticket-work managed\nPATH=/bin\n# ticket-work managed end\n# ticket-work managed end\n"
    )
    for action in ("install", "uninstall"):
        crontab.set(text)
        code, payload = run(capsys, config, "cron", action)
        assert code == 12 and reason(payload) == "crontab_unusable"
        assert crontab.text == text and crontab.writes() == 0


@pytest.mark.parametrize("bad", ["a$b", "a`b", "a;b", "a|b", "a&b", "a>b", "a<b", "a(b", "a*b"])
def test_shell_characters_in_an_xdg_value_are_unsafe(
    bad: str,
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / bad))
        code, payload = install(capsys, config)
        assert code == 2 and reason(payload) == "unsafe_value", (name, bad)
        monkeypatch.setenv(name, str(tmp_path / "ok"))
    assert crontab.writes() == 0 and crontab.text is None


@pytest.mark.parametrize("bad", ["a$b", "a`b", "a;b", "a|b", "a&b"])
def test_shell_characters_in_the_executable_path_are_unsafe(
    bad: str, crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    directory = tmp_path / bad
    directory.mkdir()
    directory.chmod(0o755)
    exe = directory / "ticket-work"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    sys.argv[0] = str(exe)
    code, payload = install(capsys, config)
    assert code == 2 and reason(payload) == "unsafe_value" and crontab.writes() == 0


def test_another_actor_on_a_sync_line_makes_the_block_foreign(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for actor, expected in (("auto:other", 12), ("auto:cron", 0)):
        text = (
            f"# ticket-work managed\n*/10 * * * * /bin/x sync --quiet --actor {actor}\n"
            "# ticket-work managed end\n"
        )
        crontab.set(text)
        code, payload = run(capsys, config, "cron", "uninstall")
        assert code == expected, actor
        if expected == 12:
            assert reason(payload) == "unsafe_block" and crontab.text == text
        else:
            assert crontab.text == ""


def test_no_crontab_message_with_another_exit_code_is_a_failure(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (crontab.root / "fail-read-message").write_text("no crontab for tester\n")
    crontab.fail("read", 2)
    code, payload = install(capsys, config)
    assert code == 12 and reason(payload) == "crontab_failed" and crontab.writes() == 0


def test_a_crontab_program_that_vanishes_before_the_write_changes_nothing(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_work.gateway import Gateway

    crontab.set(FOREIGN)
    original = Gateway.run

    def run_without_write(self, argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        if list(argv) == ["crontab", "-"]:
            raise FileNotFoundError("crontab")
        return original(self, argv, **kwargs)

    monkeypatch.setattr(Gateway, "run", run_without_write)
    code, payload = install(capsys, config)
    assert code == 12 and reason(payload) == "crontab_failed"
    assert crontab.text == FOREIGN and crontab.writes() == 0


def test_a_marker_over_the_size_cap_is_ignored(tmp_path: Path) -> None:
    body = json.dumps({"with_start": True, "pad": "x" * cron.MAX_MARKER_BYTES}).encode()
    assert len(body) > cron.MAX_MARKER_BYTES
    (tmp_path / cron.MARKER_FILE).write_bytes(body)
    assert cron.start_installed(tmp_path) is False
    (tmp_path / cron.MARKER_FILE).write_bytes(b'{"with_start": true}')
    assert cron.start_installed(tmp_path) is True


def test_a_marker_that_is_a_directory_gives_no_notice(tmp_path: Path) -> None:
    (tmp_path / cron.MARKER_FILE).mkdir()
    assert cron.start_installed(tmp_path) is False


def test_boards_are_written_sorted_whatever_their_order_in_the_config(
    crontab: Crontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "reversed.yaml"
    path.write_text(
        "boards:\n"
        "  beta:\n    site: s3\n    queue_board: qb\n"
        "    repos:\n      - {match: {}, repo: host/o/r, base: main}\n"
        "  alpha:\n    site: s1\n    queue_board: qa\n"
        "    repos:\n      - {match: {}, repo: host/o/r, base: main}\n",
        encoding="utf-8",
    )
    _, payload = install(capsys, str(path), "--with-start")
    starts = [line for line in payload["block"] if " start " in line]
    assert [line.rsplit(" ", 1)[1] for line in starts] == ["alpha", "beta"]


def test_crontab_runs_with_the_c_locale(
    crontab: Crontab,
    config: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    install(capsys, config)
    log = (crontab.root / "calls.jsonl").read_text().splitlines()
    assert log and all(json.loads(line)["lc_all"] == "C" for line in log)


def test_dry_run_text_never_prints_control_bytes(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set("0 5 * * * /bin/x \x1b[31mred\x07\n")
    assert main(["--config", config, "--actor", "human:me", "--dry-run", "cron", "install"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out and "/bin/x" in out


def test_dry_run_of_an_empty_result_says_so(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    crontab.set("")
    assert main(["--config", config, "--actor", "human:me", "--dry-run", "cron", "uninstall"]) == 0
    assert "resulting crontab: (empty)" in capsys.readouterr().out


def test_a_relative_executable_path_is_made_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bin").mkdir()
    exe = tmp_path / "bin" / "ticket-work"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    assert cron.executable_words("bin/ticket-work", "") == [str(exe)]
    assert cron.executable_words("/x/__main__.py", "bin") == [str(exe)]


REMINDER = "reminder: schedule"


def test_a_text_install_reminds_to_schedule_the_queue_refresh(
    crontab: Crontab, config: str, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--config", config, "--actor", "human:me"]
    assert main([*base, "cron", "install"]) == 0
    assert REMINDER in capsys.readouterr().out
    assert main([*base, "--dry-run", "cron", "install"]) == 0
    assert REMINDER in capsys.readouterr().out
    assert main([*base, "--quiet", "cron", "install"]) == 0
    assert REMINDER not in capsys.readouterr().out
    assert main([*base, "cron", "uninstall"]) == 0
    assert REMINDER not in capsys.readouterr().out
    code, payload = install(capsys, config)
    validate_against("cli/cron-install.json", payload)
    assert code == 0 and REMINDER not in json.dumps(payload)
