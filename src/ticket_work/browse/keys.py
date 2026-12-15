"""The key bindings of ``browse``: one list that the reducer dispatches on, the help screen prints
and a test compares with the key table of docs/design/browse-tui.md, so help cannot drift.

``keys`` and ``action`` are the two first cells of a row of that table, without the backticks.
``names`` are the key names the reducer receives (a printable character is its own name, the rest
are ``up``, ``down``, ``pgup``, ``pgdn``, ``home``, ``end``, ``enter``, ``escape``, ``space`` and
``ctrl+x``). ``stage`` is the stage of the plan that implements the key (7 is the last one
implemented, so every key acts); a key of a later stage would stay in the list so the table is
whole, be marked in the help and only say so when pressed."""

from __future__ import annotations

from dataclasses import dataclass

LAST_STAGE_IMPLEMENTED = 7


@dataclass(frozen=True)
class Binding:
    keys: str
    action: str
    names: tuple[str, ...]
    stage: int

    @property
    def available(self) -> bool:
        return self.stage <= LAST_STAGE_IMPLEMENTED


BINDINGS: tuple[Binding, ...] = (
    Binding(
        "up down k j, pgup pgdn, home end (g G)",
        "move",
        ("up", "down", "k", "j", "pgup", "pgdn", "home", "end", "g", "G"),
        3,
    ),
    Binding("enter", "open or close the detail pane", ("enter",), 4),
    Binding("escape", "close pane, panel or dialog; clear the / filter", ("escape",), 3),
    Binding(
        "/",
        "one-line text filter over id, title and labels, ANDed with the query, "
        "never changes its text",
        ("/",),
        5,
    ),
    Binding("F", "query panel", ("F",), 5),
    Binding(
        "a",
        "show or hide finished items older than the retention window (list --all)",
        ("a",),
        5,
    ),
    Binding("r", "re-read the store now", ("r",), 4),
    Binding("space", "mark or unmark the item (for --result-file)", ("space",), 3),
    Binding(
        "o",
        "with --result-file: end with intent open; without it: refused with a status note, "
        "the TUI opens nothing",
        ("o",),
        3,
    ),
    Binding("s", "sync the item", ("s",), 7),
    Binding("S", "restart a stopped or failed item", ("S",), 7),
    Binding("u", "resume the item's parked agent", ("u",), 7),
    Binding("U", "resume with an answer (a text box; the text goes on stdin)", ("U",), 6),
    Binding(
        "c",
        "confirm the item's open pending record (a picker when there are several)",
        ("c",),
        7,
    ),
    Binding("x", "stop the item", ("x",), 7),
    Binding("X", "reject a pending record (picker)", ("X",), 7),
    Binding("l", "link a pull request (a text box checked against the PR grammar)", ("l",), 6),
    Binding("L", "unlink a pull request (a picker of the item's links)", ("L",), 6),
    Binding("P", "prune the finished item", ("P",), 6),
    Binding("d", "preview the item's events from live data", ("d",), 6),
    Binding("?", "help", ("?",), 3),
    Binding(
        "q, ctrl+q, ctrl+c",
        "quit (refused while a captured write is running, see A-6)",
        ("q", "ctrl+q", "ctrl+c"),
        3,
    ),
)

_BY_NAME = {name: binding for binding in BINDINGS for name in binding.names}


def binding_for(name: str) -> Binding | None:
    return _BY_NAME.get(name)
