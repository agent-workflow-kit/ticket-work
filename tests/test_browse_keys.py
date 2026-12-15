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
    start = lines.index("## Keys")
    rows: list[tuple[str, str]] = []
    for line in lines[start + 1 :]:
        if line.startswith("## "):
            break
        if not line.startswith("|") or line.startswith("|---") or line.startswith("| Key "):
            continue
        cells = [c.strip().replace("`", "") for c in line.strip().strip("|").split("|")]
        rows.append((cells[0], cells[1]))
    return rows


def test_key_table_matches_bindings() -> None:
    assert table_rows() == [(b.keys, b.action) for b in keys.BINDINGS]


def test_every_key_name_is_bound_once() -> None:
    names = [name for binding in keys.BINDINGS for name in binding.names]
    assert len(names) == len(set(names))
    assert {"q", "ctrl+q", "ctrl+c", "?", "space", "o"} <= set(names)


def test_the_keys_of_this_stage_are_the_ones_that_act() -> None:
    available = {n for b in keys.BINDINGS if b.available for n in b.names}
    assert {"j", "k", "up", "down", "pgup", "pgdn", "home", "end", "g", "G"} <= available
    assert {"space", "o", "?", "escape", "q"} <= available
    assert (
        not {"s", "S", "u", "U", "c", "x", "X", "l", "L", "P", "d", "F", "a", "/", "r"} & available
    )
