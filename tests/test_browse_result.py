"""The ``--result-file`` of ``browse``: atomic, mode 0600, never a symbolic link, validated by
``schemas/cli/browse-result.json`` (docs/interface.md, browse)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from tests.helpers import validate_against
from ticket_work.browse import result


@pytest.fixture
def box(tmp_path: Path) -> Path:
    """An empty directory of the test's own (tmp_path also holds the private HOME)."""
    folder = tmp_path / "box"
    folder.mkdir()
    return folder


def test_back_with_no_ids_validates_against_the_schema(box: Path) -> None:
    target = box / "r.json"
    result.write(str(target), "back", [])
    document = json.loads(target.read_text(encoding="utf-8"))
    assert document == {"intent": "back", "selected": []}
    validate_against("cli/browse-result.json", document)


def test_the_file_is_mode_0600_whatever_the_umask(
    box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = os.umask(0o000)
    try:
        target = box / "r.json"
        result.write(str(target), "back", [])
    finally:
        os.umask(old)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_an_existing_file_is_replaced_and_no_temporary_file_stays(box: Path) -> None:
    target = box / "r.json"
    target.write_text("old", encoding="utf-8")
    target.chmod(0o644)
    result.write(str(target), "back", [])
    assert json.loads(target.read_text(encoding="utf-8"))["intent"] == "back"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert [p.name for p in box.iterdir()] == ["r.json"]


def test_a_failed_replace_leaves_the_old_file_and_removes_the_temporary_file(
    box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = box / "r.json"
    target.write_text("old", encoding="utf-8")

    def broken(src: str, dst: str) -> None:
        raise OSError("disk says no")

    monkeypatch.setattr(result.os, "replace", broken)
    with pytest.raises(result.ResultFileError):
        result.write(str(target), "back", [])
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in box.iterdir()] == ["r.json"]


def test_the_content_is_synced_before_the_rename(
    box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(result.os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd)))
    monkeypatch.setattr(
        result.os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))
    )
    result.write(str(box / "r.json"), "back", [])
    assert events[0] == "fsync" and "replace" in events
    assert events.index("fsync") < events.index("replace")


def test_a_symbolic_link_is_never_followed(box: Path) -> None:
    victim = box / "victim"
    victim.write_text("precious", encoding="utf-8")
    link = box / "r.json"
    link.symlink_to(victim)
    with pytest.raises(result.ResultFileError):
        result.write(str(link), "back", [])
    assert victim.read_text(encoding="utf-8") == "precious"
    assert link.is_symlink()
    assert sorted(p.name for p in box.iterdir()) == ["r.json", "victim"]


def test_a_directory_target_is_an_error_and_leaves_nothing(box: Path) -> None:
    (box / "r.json").mkdir()
    with pytest.raises(result.ResultFileError):
        result.write(str(box / "r.json"), "back", [])
    assert [p.name for p in box.iterdir()] == ["r.json"]


def test_a_missing_directory_is_an_error(box: Path) -> None:
    with pytest.raises(result.ResultFileError):
        result.write(str(box / "gone" / "r.json"), "back", [])


def test_an_unknown_intent_is_refused(box: Path) -> None:
    with pytest.raises(ValueError):
        result.write(str(box / "r.json"), "elsewhere", [])
    assert list(box.iterdir()) == []


def test_the_schema_rejects_a_wrong_document() -> None:
    from jsonschema.exceptions import ValidationError

    for bad in (
        {"intent": "elsewhere", "selected": []},
        {"intent": "back"},
        {"selected": []},
        {"intent": "back", "selected": [1]},
        {"intent": "back", "selected": [], "extra": 1},
        {"intent": "back", "selected": ["not a work id"]},
    ):
        with pytest.raises(ValidationError):
            validate_against("cli/browse-result.json", bad)
    validate_against("cli/browse-result.json", {"intent": "open", "selected": ["s:K-1"]})


def test_a_basename_too_long_for_the_temporary_name_is_refused(box: Path) -> None:
    assert result.path_problem(str(box / ("a" * 215))) is None
    for length in (216, 250):
        assert result.path_problem(str(box / ("a" * length))) is not None


def test_a_multibyte_basename_is_counted_in_bytes(box: Path) -> None:
    assert result.path_problem(str(box / ("\u00e9" * 107))) is None  # 214 bytes
    assert result.path_problem(str(box / ("\u00e9" * 108))) is not None  # 216 bytes


def test_a_component_over_255_bytes_is_refused(box: Path) -> None:
    assert result.path_problem(str(box / ("d" * 256) / "r.json")) is not None


def test_a_refused_long_basename_writes_nothing(box: Path) -> None:
    with pytest.raises(result.ResultFileError):
        result.write(str(box / ("a" * 250)), "back", [])
    assert list(box.iterdir()) == []
