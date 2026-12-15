"""The key table of docs/interface.md (browse, Keys) equals the binding list that generates the
help (no Textual). Stage 7 moved the table there from the design document, so it is read from where
it lives and the design document must not carry a second copy."""

from __future__ import annotations

from pathlib import Path

from ticket_work.browse import keys

ROOT = Path(__file__).resolve().parent.parent
INTERFACE = ROOT / "docs" / "interface.md"
DESIGN = ROOT / "docs" / "design" / "browse-tui.md"
HEADING = "#### Keys"


def table_rows() -> list[tuple[str, str]]:
    """The (keys, action) cells of the table under the ``#### Keys`` heading, backticks removed."""
    lines = INTERFACE.read_text(encoding="utf-8").splitlines()
    assert lines.count(HEADING) == 1, f"want one '{HEADING}' heading in {INTERFACE}"
    start = lines.index(HEADING)
    rows: list[tuple[str, str]] = []
    for line in lines[start + 1 :]:
        if line.startswith("#"):
            break
        if not line.startswith("|") or line.startswith("|---") or line.startswith("| Key "):
            continue
        cells = [c.strip().replace("`", "") for c in line.strip().strip("|").split("|")]
        assert len(cells) >= 2, f"a row of the key table has fewer than two cells: {line!r}"
        rows.append((cells[0], cells[1]))
    assert rows, f"the key table under '{HEADING}' has no rows"
    return rows


def test_key_table_matches_bindings() -> None:
    assert table_rows() == [(b.keys, b.action) for b in keys.BINDINGS]


def test_the_design_document_holds_no_second_copy_of_the_table() -> None:
    text = DESIGN.read_text(encoding="utf-8")
    assert (
        "| Key | Action |" not in text
        and "|---|" not in text.split("## Keys")[1].split("## Actions")[0]
    )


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
