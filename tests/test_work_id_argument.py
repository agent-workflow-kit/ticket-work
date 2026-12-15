"""A work id or KEY argument that is not a ticket key never ends in a traceback (docs/interface.md,
Lookup): every command that takes one exits 2 ``invalid_argument`` with the error envelope, with or
without a store, and also for values the work id grammar of the schemas allows (a leading ``-``,
``a/b``, unicode, a very long value)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests import test_linking_sync
from tests.helpers import validate_against
from tests.startfix import StartEnv
from tests.test_linking_sync import REPO
from tests.test_linking_sync import work as _work
from ticket_work.cli import main

env = test_linking_sync.env

NOT_KEYS = [
    "-x",
    "a/b",
    "a:b:c",
    "ünï-1",
    "abc-",
    "ABC-1" + "9" * 5000,
    "A" * 5000,
    "",
    " ",
    " ABC-1",
    "ABC-1\n",
    "AB\x00C-1",
    "site:",
    ":ABC-1",
    "bad site:ABC-1",
    "../../etc/passwd",
    "ABC-１２",  # fullwidth digits
]

# (command words before the key, words after it)
COMMANDS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("start",), ()),
    (("stop",), ()),
    (("resume",), ()),
    (("sync",), ()),
    (("show",), ()),
    (("link",), (f"{REPO}#4",)),
    (("unlink",), (f"{REPO}#4",)),
    (("prune", "--item"), ()),
]


def run_key(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    words: tuple[str, ...],
    tail: tuple[str, ...],
    key: str,
) -> tuple[int, dict[str, Any]]:
    if words[-1] == "--item":
        argv = env.args(*words[:-1], f"--item={key}")
    else:
        # ``--`` so a value that starts with a dash reaches the command as the key
        argv = env.args(*words, "--", key, *tail)
    code = main(argv)
    captured = capsys.readouterr()
    text = captured.out or captured.err
    assert "Traceback" not in captured.err
    out = json.loads(text)
    return code, out


# With a store only a representative few: the value never reaches the lookup differently by key
STORE_KEYS = ["-x", "a/b", "", "ABC-1\n"]


def check_not_a_key(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    words: tuple[str, ...],
    tail: tuple[str, ...],
    key: str,
) -> None:
    try:
        code, out = run_key(env, capsys, words, tail, key)
    except SystemExit as exc:  # argparse refusal (exit 2) is a clean usage error as well
        assert exc.code == 2
        return
    assert code == 2, out
    validate_against("cli/error.json", out)
    assert out["error"]["code"] == "invalid_argument"


@pytest.mark.parametrize("key", NOT_KEYS, ids=[repr(k)[:24] for k in NOT_KEYS])
@pytest.mark.parametrize("words,tail", COMMANDS, ids=[" ".join(w) for w, _ in COMMANDS])
def test_a_value_that_is_not_a_key_exits_2_without_a_store(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    words: tuple[str, ...],
    tail: tuple[str, ...],
    key: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # a state directory where no store was ever created
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "empty-state"))
    check_not_a_key(env, capsys, words, tail, key)


@pytest.mark.parametrize("key", STORE_KEYS, ids=[repr(k)[:24] for k in STORE_KEYS])
@pytest.mark.parametrize("words,tail", COMMANDS, ids=[" ".join(w) for w, _ in COMMANDS])
def test_a_value_that_is_not_a_key_exits_2_with_a_store(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    words: tuple[str, ...],
    tail: tuple[str, ...],
    key: str,
) -> None:
    _work(env, "demo:DEMO-2", phase="working")
    check_not_a_key(env, capsys, words, tail, key)


@pytest.mark.parametrize("with_store", [False, True], ids=["no-store", "store"])
@pytest.mark.parametrize("command", ["confirm", "reject", "_job"])
@pytest.mark.parametrize("value", ["-x", "a/b", "ünï-1", "A" * 5000, "", "AB\x00C"])
def test_other_id_arguments_fail_without_a_traceback(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    command: str,
    value: str,
    with_store: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    if with_store:
        _work(env, "demo:DEMO-2", phase="working")
    else:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "empty-state"))
    code = main(env.args(command, "--", value))
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert code != 0
    out = json.loads(captured.out or captured.err)
    validate_against("cli/error.json", out)
    assert out["error"]["code"] != "internal", out
