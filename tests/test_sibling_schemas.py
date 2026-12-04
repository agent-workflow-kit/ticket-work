"""The pinned sibling schemas and the sample outputs the fakes answer with."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.fakebin import fakecore

# The sibling release each copy of schemas/ is pinned to. Changing a pin is a deliberate edit here
# plus a refreshed copy of the schemas and samples (tests/fakebin/README.md).
PINS = {
    "ticketctl": "v0.42.2",
    "ticket-queue": "v0.37.7",
    "forgectl": "v0.57.0",
    "agent-spawn": "v0.38.3",
    "jobsctl": "v0.36.2",
    "wtctl": "v1.2.2",
}
SAMPLE_FILES = sorted(fakecore.SAMPLES.glob("*/*/*.json"))


def test_every_sibling_has_a_pin() -> None:
    assert sorted(PINS) == sorted(fakecore.COMMANDS)
    for tool, tag in PINS.items():
        lines = (fakecore.SCHEMAS / tool / "PIN").read_text(encoding="utf-8").split()
        assert lines[0] == tag
        assert re.fullmatch(r"[0-9a-f]{40}", lines[1])


@pytest.mark.parametrize("tool", sorted(PINS))
def test_a_pin_file_is_exactly_a_release_tag_and_a_commit(tool: str) -> None:
    """Schema drift is detected by the pin alone (the tests never use the network): the file
    holds a semver tag and a full commit sha, nothing else, so a moved pin is a visible diff."""
    lines = (fakecore.SCHEMAS / tool / "PIN").read_text(encoding="utf-8").split()
    assert len(lines) == 2
    assert re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", lines[0])
    assert re.fullmatch(r"[0-9a-f]{40}", lines[1])


def test_the_validator_checks_the_formats_it_can() -> None:
    from jsonschema import Draft202012Validator

    validator = fakecore.validator_for("wtctl", "locate")
    assert validator.format_checker is Draft202012Validator.FORMAT_CHECKER


@pytest.mark.parametrize("tool", sorted(PINS))
def test_every_schema_resolves_its_references(tool: str) -> None:
    for path in sorted((fakecore.SCHEMAS / tool / "cli").glob("*.json")):
        # An unresolvable $ref raises when the instance reaches it; {} reaches the root only, so
        # compile every schema by validating an empty object (the result is ignored).
        fakecore.schema_problem(tool, path.stem, {})


@pytest.mark.parametrize("path", SAMPLE_FILES, ids=lambda p: "/".join(p.parts[-3:]))
def test_every_sample_fits_its_schema(path: Path) -> None:
    tool, stem = path.parts[-3], path.parts[-2]
    instance = json.loads(path.read_text(encoding="utf-8"))
    assert fakecore.schema_problem(tool, stem, instance) is None


def test_the_default_sample_of_every_command_exists() -> None:
    tables = [fakecore.COMMANDS, fakecore.DRY_RUN_COMMANDS]
    pairs = [
        (tool, entry) for table in tables for tool, cmds in table.items() for entry in cmds.values()
    ]
    pairs.append(("ticket-queue", fakecore.CLAIM_NEXT))
    pairs.append(("ticket-queue", fakecore.CLAIM_NEXT_DRY_RUN))
    for tool, (stem, case) in pairs:
        assert (fakecore.SAMPLES / tool / stem / f"{case}.json").is_file(), (tool, stem, case)


def test_the_schema_check_can_fail() -> None:
    assert fakecore.schema_problem("wtctl", "locate", {"unexpected": 1}) is not None
    assert fakecore.schema_problem("jobsctl", "error", {"error": {"code": "nope"}}) is not None
