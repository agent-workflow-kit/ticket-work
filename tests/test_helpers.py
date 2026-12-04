import json
import os
import subprocess
from pathlib import Path

import jsonschema
import pytest

from tests import helpers
from tests.helpers import assert_golden, isolated_env, validate_against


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


def test_path_is_an_absolute_nonexistent_directory() -> None:
    path = os.environ["PATH"]
    assert path != "" and ":" not in path
    assert Path(path).is_absolute() and not Path(path).exists()


def test_child_env_has_private_home_and_nonexistent_path(tmp_path: Path) -> None:
    env = isolated_env(tmp_path)
    assert Path(env["PATH"]).is_absolute() and not Path(env["PATH"]).exists()
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        assert Path(env[name]).is_relative_to(tmp_path)


def test_executable_in_cwd_is_not_launchable(tmp_path: Path) -> None:
    probe = tmp_path / "probe"
    probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    probe.chmod(0o755)
    with pytest.raises(FileNotFoundError):
        subprocess.run(["probe"], cwd=tmp_path, env=isolated_env(tmp_path), check=False)


def test_every_schema_is_a_valid_draft_2020_12_schema() -> None:
    paths = sorted(helpers.SCHEMAS_DIR.rglob("*.json"))
    assert paths
    for path in paths:
        jsonschema.Draft202012Validator.check_schema(json.loads(path.read_text(encoding="utf-8")))
