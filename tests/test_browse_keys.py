"""The key table of docs/interface.md (browse, Keys) equals the binding list that generates the
help (no Textual). Stage 7 moved the table there from the design document, so it is read from where
it lives and the design document must not carry a second copy."""

from __future__ import annotations

from pathlib import Path

from ticket_work.browse import actions, keys

ROOT = Path(__file__).resolve().parent.parent
INTERFACE = ROOT / "docs" / "interface.md"
DESIGN = ROOT / "docs" / "design" / "browse-tui.md"
HEADING = "#### Keys"


def table() -> list[list[str]]:
    """The cells of every row of the table under the ``#### Keys`` heading (backticks removed)."""
    lines = INTERFACE.read_text(encoding="utf-8").splitlines()
    assert lines.count(HEADING) == 1, f"want one '{HEADING}' heading in {INTERFACE}"
    start = lines.index(HEADING)
    rows: list[list[str]] = []
    for line in lines[start + 1 :]:
        if line.startswith("#"):
            break
        if not line.startswith("|") or line.startswith("|---") or line.startswith("| Key "):
            continue
        cells = [c.strip().replace("`", "") for c in line.strip().strip("|").split("|")]
        assert len(cells) == 4, f"a row of the key table has {len(cells)} cells, not 4: {line!r}"
        rows.append(cells)
    assert rows, f"the key table under '{HEADING}' has no rows"
    return rows


def table_rows() -> list[tuple[str, str]]:
    """The (keys, action) cells of the table."""
    return [(row[0], row[1]) for row in table()]


def section(text: str, heading: str) -> str:
    """The lines under the line ``heading`` up to the next heading of the same or a higher level."""
    lines = text.splitlines()
    assert lines.count(heading) == 1, f"want one {heading!r} heading"
    level = len(heading) - len(heading.lstrip("#"))
    body: list[str] = []
    for line in lines[lines.index(heading) + 1 :]:
        if line.startswith("#") and len(line) - len(line.lstrip("#")) <= level:
            break
        body.append(line)
    return "\n".join(body)


def test_key_table_matches_bindings() -> None:
    assert table_rows() == [(b.keys, b.action) for b in keys.BINDINGS]


def test_the_command_and_mode_columns_match_the_commands_the_browse_runs() -> None:
    """The ``Command run`` and ``Mode`` cells name what ``browse.actions`` runs: a row that says
    terminal child is a command of ``TERMINAL_COMMANDS``, one that says captured child is one of
    ``CAPTURED_COMMANDS``, every command is in ``ALLOWED_COMMANDS`` and none is left out."""
    terminal: set[str] = set()
    captured: set[str] = set()
    for _keys, _action, command_cell, mode in table():
        if not command_cell:
            assert mode == "", f"a row with no command has a mode: {mode!r}"
            continue
        command = command_cell.split()[0]
        if command == "show":  # the read in process: no child
            assert mode == ""
            continue
        assert command in actions.ALLOWED_COMMANDS, command
        assert "--yes" not in command_cell and "--json" not in command_cell
        if mode.startswith("terminal child"):
            assert "--dry-run" not in command_cell and "--prompt-file" not in command_cell
            terminal.add(command)
        else:
            assert "captured child" in mode, f"{command_cell!r}: mode {mode!r}"
            captured.add(command)
    assert terminal == set(actions.TERMINAL_COMMANDS)
    assert captured == set(actions.CAPTURED_COMMANDS)


def test_the_design_document_holds_no_second_copy_of_the_table() -> None:
    keys_section = section(DESIGN.read_text(encoding="utf-8"), "## Keys")
    assert "| Key | Action |" not in keys_section
    assert "|---|" not in keys_section


def test_every_key_name_is_bound_once() -> None:
    names = [name for binding in keys.BINDINGS for name in binding.names]
    assert len(names) == len(set(names))
    assert {"q", "ctrl+q", "ctrl+c", "?", "space", "o"} <= set(names)


def test_every_key_of_the_table_acts_and_none_is_marked_unavailable() -> None:
    """Stage 7 is the last stage: every binding is available, so the help marks nothing."""
    assert keys.LAST_STAGE_IMPLEMENTED == max(b.stage for b in keys.BINDINGS) == 7
    assert all(b.available for b in keys.BINDINGS)
    available = {n for b in keys.BINDINGS for n in b.names}
    assert available == {
        *("up", "down", "k", "j", "pgup", "pgdn", "home", "end", "g", "G"),
        *("space", "o", "?", "escape", "q", "ctrl+q", "ctrl+c"),
        *("enter", "r"),
        *("F", "/", "a"),  # stage 5: the query panel, the filter, the retention toggle
        *("l", "L", "P", "U", "d"),  # stage 6: the captured actions
        *("s", "S", "u", "c", "x", "X"),  # stage 7: the terminal children
    }
