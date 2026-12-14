"""The README and the example configuration agree with the code and the interface (#40).

The README's runnable examples are fenced ``sh`` blocks: every ``ticket-work`` line in them must
parse with the real argument parser, so a renamed flag or command fails here. The interface
document stays the normative text; these tests only pin that the README names what it must.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex

import pytest
import yaml

from tests.helpers import ROOT, SCHEMAS_DIR
from ticket_work import cli
from ticket_work.cli import UsageError, build_parser

README = (ROOT / "README.md").read_text(encoding="utf-8")
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")

SIBLINGS = ("ticketctl", "ticket-queue", "forgectl", "agent-spawn", "wtctl", "jobsctl")


def _sh_blocks(text: str) -> list[str]:
    return re.findall(r"^```sh\n(.*?)^```$", text, flags=re.DOTALL | re.MULTILINE)


def _ticket_work_lines() -> list[str]:
    lines: list[str] = []
    for block in _sh_blocks(README):
        for raw in block.splitlines():
            line = raw.split(" #", 1)[0].strip()
            if line.startswith("ticket-work "):
                lines.append(line)
    return lines


def test_readme_has_runnable_examples() -> None:
    assert len(_ticket_work_lines()) >= 15


@pytest.mark.parametrize("line", _ticket_work_lines())
def test_every_readme_command_parses(line: str) -> None:
    argv = shlex.split(line)[1:]
    try:
        build_parser().parse_args(argv)
        cli._check_combinations(build_parser().parse_args(argv))  # pyright: ignore[reportPrivateUsage]
    except UsageError as error:
        pytest.fail(f"{line!r} does not parse: {error}")


def test_a_bad_example_would_fail() -> None:
    with pytest.raises(UsageError):
        build_parser().parse_args(["cron", "install", "--sync-interval", "7m"])
    with pytest.raises(UsageError):
        cli._check_combinations(  # pyright: ignore[reportPrivateUsage]
            build_parser().parse_args(["cron", "install", "--start-interval", "1h"])
        )


def _parser_option_strings(parser: argparse.ArgumentParser) -> set[str]:
    options: set[str] = set()
    for action in parser._actions:  # pyright: ignore[reportPrivateUsage]
        options.update(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):  # pyright: ignore[reportPrivateUsage]
            for sub in action.choices.values():
                options |= _parser_option_strings(sub)
    return options


def _synopsis_flags() -> set[str]:
    block = re.search(r"^```text\n(.*?)^```$", README, flags=re.DOTALL | re.MULTILINE)
    assert block is not None
    return set(re.findall(r"--[a-z][a-z-]*", block.group(1)))


def test_every_flag_of_the_readme_synopsis_is_a_real_option() -> None:
    flags = _synopsis_flags()
    assert len(flags) >= 20
    assert sorted(flags - _parser_option_strings(build_parser())) == []


def test_a_wrong_synopsis_flag_would_fail() -> None:
    assert "--prompt-flie" not in _parser_option_strings(build_parser())
    assert "--prompt-file" in _parser_option_strings(build_parser())


def test_readme_documents_every_public_command() -> None:
    for command in cli.PUBLIC_COMMANDS:
        assert f"ticket-work {command}" in README, command


def test_readme_gives_an_install_command_for_every_sibling_and_itself() -> None:
    for tool in (*SIBLINGS, "ticket-work"):
        assert f"uv tool install git+https://github.com/agent-workflow-kit/{tool}" in README


def test_readme_does_not_claim_the_tool_is_unimplemented() -> None:
    assert "not yet implemented" not in README
    assert "Designed (interface" not in README


def test_readme_lists_every_attention_reason_of_the_interface() -> None:
    section = INTERFACE.split("### Attention reasons", 1)[1].split("\n### ", 1)[0]
    reasons = re.findall(r"^\| `([a-z_]+)` \|", section, flags=re.MULTILINE)
    assert len(reasons) >= 15
    readme_section = README.split("### Attention reasons", 1)[1].split("\n## ", 1)[0]
    missing = [reason for reason in reasons if f"`{reason}`" not in readme_section]
    assert missing == []


def test_readme_names_the_closed_interval_set() -> None:
    section = README.split("### Cron", 1)[1].split("\n## ", 1)[0]
    for interval in cli.INTERVALS:
        token = rf"(?<![0-9A-Za-z]){re.escape(interval)}(?![0-9A-Za-z])"
        assert re.search(token, section), interval


def test_example_config_sets_every_top_level_key_of_the_schema() -> None:
    schema = json.loads((SCHEMAS_DIR / "config.json").read_text(encoding="utf-8"))
    document = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert set(schema["properties"]) <= set(document)


def test_cron_module_has_no_open_todo_for_the_docs() -> None:
    source = (ROOT / "src" / "ticket_work" / "cron.py").read_text(encoding="utf-8")
    assert "TODO(#40)" not in source
