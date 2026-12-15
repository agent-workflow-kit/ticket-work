"""The error reasons of ``docs/interface.md`` and of ``schemas/defs.json`` are the same set (a
reason documented in one and missing in the other fails here), and every reason the code raises
is in both."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from tests.helpers import ROOT, SCHEMAS_DIR

INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
REGISTRY_HEADING = "Reason registry."


def defs_reasons() -> list[str]:
    defs = json.loads((SCHEMAS_DIR / "defs.json").read_text(encoding="utf-8"))
    description: str = defs["$defs"]["error_reason"]["description"]
    match = re.search(r"ticket-work reasons: ([a-z0-9_, ]+);", description)
    assert match is not None, description
    return [name.strip() for name in match.group(1).split(",")]


def interface_reasons() -> list[str]:
    start = INTERFACE.index(REGISTRY_HEADING)
    paragraph = INTERFACE[start:].split("\n\n", 1)[0].split("The registry: ", 1)[1]
    return re.findall(r"`([a-z][a-z0-9_]*)`", paragraph)


def test_the_registry_is_not_empty_and_has_no_duplicates() -> None:
    for names in (defs_reasons(), interface_reasons()):
        assert len(names) >= 40
        assert len(names) == len(set(names))


def test_a_reason_documented_in_one_place_is_in_the_other() -> None:
    in_defs, in_interface = set(defs_reasons()), set(interface_reasons())
    assert sorted(in_defs - in_interface) == [], "in defs.json, missing in interface.md"
    assert sorted(in_interface - in_defs) == [], "in interface.md, missing in defs.json"


def test_the_comparison_can_fail() -> None:
    assert {"tui_missing", "no_terminal", "result_file", "bad_focus"} <= set(defs_reasons())
    assert {"tui_missing", "no_terminal", "result_file", "bad_focus"} <= set(interface_reasons())
    assert "no_such_reason" not in set(defs_reasons()) | set(interface_reasons())


def test_every_reason_the_browse_code_raises_is_registered() -> None:
    """A literal ``reason`` in the browse package is a documented one."""
    registered = set(defs_reasons())
    used: set[str] = set()
    for path in sorted((ROOT / "src" / "ticket_work" / "browse").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg == "reason" and isinstance(keyword.value, ast.Constant):
                        used.add(str(keyword.value.value))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "PreflightError" and len(node.args) >= 2:
                    arg = node.args[1]
                    if isinstance(arg, ast.Constant):
                        used.add(str(arg.value))
    assert used, "the scan found no reason; it would pass for any code"
    assert "result_file" in used  # the exit-1 reason of a result file that cannot be written
    assert sorted(used - registered) == []


def test_the_signal_exits_are_in_the_exit_code_table() -> None:
    table = INTERFACE.split("## Exit codes", 1)[1].split("\n## ", 1)[0]
    for code in ("129", "130", "143"):
        assert code in table, code
    assert Path(ROOT / "schemas" / "cli" / "browse-result.json").exists()
