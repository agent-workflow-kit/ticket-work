"""The key table of the design document equals the binding list that generates the help (no
Textual). Until stage 7 moves the table into docs/interface.md it is read from where it lives."""

from __future__ import annotations

from pathlib import Path

from ticket_work.browse import keys

ROOT = Path(__file__).resolve().parent.parent
DESIGN = ROOT / "docs" / "design" / "browse-tui.md"


def table_rows() -> list[tuple[str, str]]:
    """The (keys, action) cells of the table under the ``## Keys`` heading, backticks removed."""
    lines = DESIGN.read_text(encoding="utf-8").splitlines()
    assert "## Keys" in lines, f"no '## Keys' heading in {DESIGN}"
    start = lines.index("## Keys")
    rows: list[tuple[str, str]] = []
    for line in lines[start + 1 :]:
        if line.startswith("## "):
            break
        if not line.startswith("|") or line.startswith("|---") or line.startswith("| Key "):
            continue
        cells = [c.strip().replace("`", "") for c in line.strip().strip("|").split("|")]
        assert len(cells) >= 2, f"a row of the key table has fewer than two cells: {line!r}"
        rows.append((cells[0], cells[1]))
    assert rows, "the key table under '## Keys' has no rows"
    return rows


def test_key_table_matches_bindings() -> None:
    assert table_rows() == [(b.keys, b.action) for b in keys.BINDINGS]


def test_every_key_name_is_bound_once() -> None:
    names = [name for binding in keys.BINDINGS for name in binding.names]
    assert len(names) == len(set(names))
    assert {"q", "ctrl+q", "ctrl+c", "?", "space", "o"} <= set(names)


def test_the_keys_of_this_stage_are_the_ones_that_act() -> None:
    available = {n for b in keys.BINDINGS if b.available for n in b.names}
    later = {n for b in keys.BINDINGS if not b.available for n in b.names}
    assert all(b.stage <= keys.LAST_STAGE_IMPLEMENTED for b in keys.BINDINGS if b.available)
    assert all(b.stage > keys.LAST_STAGE_IMPLEMENTED for b in keys.BINDINGS if not b.available)
    assert available and later and not available & later
    # the keys the stages up to this one promise (docs/interface.md, clarification 16 of stage 3
    # the stage 4 clarifications, the stage 5 ones and the stage 6 ones) are the available ones
    assert available == {
        *("up", "down", "k", "j", "pgup", "pgdn", "home", "end", "g", "G"),
        *("space", "o", "?", "escape", "q", "ctrl+q", "ctrl+c"),
        *("enter", "r"),
        *("F", "/", "a"),  # stage 5: the query panel, the filter, the retention toggle
        *("l", "L", "P", "U", "d"),  # stage 6: the captured actions
    }
