import os
from pathlib import Path

import jsonschema
import pytest

from tests import helpers
from tests.helpers import assert_golden, validate_against


def test_every_cli_schema_compiles() -> None:
    for path in sorted((helpers.SCHEMAS_DIR / "cli").glob("*.json")):
        # Resolving refs happens at validation; an empty instance exercises the schema load.
        with pytest.raises(jsonschema.ValidationError):
            validate_against(f"cli/{path.name}", 12345)


def test_validate_resolves_cross_file_refs() -> None:
    good = {
        "error": {
            "code": "internal",
            "message": "m",
            "reason": None,
            "details": {},
            "tool": None,
            "lower_code": None,
            "lower_error": None,
            "hook": None,
            "hook_stderr": None,
            "decision_ids": [],
        }
    }
    validate_against("cli/error.json", good)
    bad = {"error": {**good["error"], "code": "nonsense"}}
    with pytest.raises(jsonschema.ValidationError):
        validate_against("cli/error.json", bad)
    extra = {"error": {**good["error"], "surprise": 1}}
    with pytest.raises(jsonschema.ValidationError):
        validate_against("cli/error.json", extra)


def test_golden_mismatch_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(helpers, "GOLDEN_DIR", tmp_path)
    monkeypatch.delenv(helpers.UPDATE_ENV, raising=False)
    (tmp_path / "x.txt").write_text("one\n", encoding="utf-8")
    assert_golden("x.txt", "one\n")
    with pytest.raises(AssertionError):
        assert_golden("x.txt", "two\n")
    with pytest.raises(AssertionError):
        assert_golden("missing.txt", "one\n")


def test_golden_update_mode_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(helpers, "GOLDEN_DIR", tmp_path)
    monkeypatch.setenv(helpers.UPDATE_ENV, "1")
    assert_golden("sub/y.txt", "new\n")
    assert (tmp_path / "sub" / "y.txt").read_text(encoding="utf-8") == "new\n"
    assert os.environ[helpers.UPDATE_ENV] == "1"


def test_path_is_empty_in_tests() -> None:
    assert os.environ["PATH"] == ""
