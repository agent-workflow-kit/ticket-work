"""Human error text goes through the sanitizer; --json does not (docs/interface.md)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ticket_work.cli import main
from ticket_work.sanitize import LINE_LIMIT

HOSTILE = "\x1b[31m‮evil\x07\x9b"


def _forbidden(text: str) -> bool:
    return any(c in text for c in "\x1b\x07\x9b‮")


def test_usage_error_text_is_sanitized(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", HOSTILE]) == 2
    err = capsys.readouterr().err
    assert not _forbidden(err)
    assert "<U+001B>[31m<U+202E>evil<U+0007><U+009B>" in err
    assert err.count("\n") == 1


def test_usage_error_with_newline_stays_one_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "a\nforged: line"]) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1


def test_config_error_with_hostile_key_is_sanitized(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "c.yaml"
    config.write_text(json.dumps({HOSTILE: 1}), encoding="utf-8")
    assert main(["--config", str(config), "sync"]) == 2
    err = capsys.readouterr().err
    assert "invalid_config" in err
    assert not _forbidden(err)


def test_config_error_with_hostile_value_is_sanitized(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "c.yaml"
    config.write_text(json.dumps({"me": {"name": HOSTILE}}), encoding="utf-8")
    assert main(["--config", str(config), "sync"]) == 2
    err = capsys.readouterr().err
    assert not _forbidden(err)


def test_long_error_text_is_cut(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "x" * 100_000]) == 2
    err = capsys.readouterr().err
    assert len(err) < LINE_LIMIT + 200
    assert "<truncated>" in err


def test_json_error_is_not_sanitized(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--json", "list", HOSTILE]) == 2
    out = capsys.readouterr().out
    assert json.loads(out)["error"]["message"].count("\x1b[31m") == 1
