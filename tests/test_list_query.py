"""``list --query`` and ``--query-file``: the query ANDed with the flags, retention, errors, the
query file and standard input, and the flag equivalence (docs/interface.md, list and show)."""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import assert_golden, validate_against
from tests.storefix import (
    add_finished,
    add_item,
    add_link,
    add_pending,
    open_store,
    run,
    setup_environment,
    state_path,
)
from tests.test_readside import BOARDS, attention, ids, seed_mixed
from ticket_work import readside


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_environment(monkeypatch)


def error_of(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[dict[str, Any], str, str]:
    """Run ``list`` in JSON mode expecting exit 2: the error object, stdout and stderr."""
    code = readside_main(argv)
    captured = capsys.readouterr()
    assert code == 2, captured
    return json.loads(captured.out)["error"], captured.out, captured.err


def readside_main(argv: tuple[str, ...]) -> int:
    from ticket_work.cli import main

    return main(["--json", *argv])


# --- the query and the flags ---------------------------------------------------------------------


def test_query_filters_and_the_output_validates_against_the_schema(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_mixed()
    code, out, _ = run(capsys, "list", "--query", "phase IN ('working', 'in_review')")
    assert code == 0
    validate_against("cli/list.json", out)
    assert ids(out) == ["s:K-2", "s:K-1"] and out["count"] == 2
    assert_golden("readside/list_query.json", json.dumps(out, indent=1) + "\n")


def test_query_orders_the_result_and_ties_end_on_the_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_mixed()
    out = run(capsys, "list", "--all", "--query", "ORDER BY title")[1]
    titles = [i["title"].lower() for i in out["items"]]
    assert titles == sorted(titles)
    # K-6, K-1 and K-2 were last updated at 09:00, 11:00 and 11:30 (distinct values)
    pick = "key IN ('K-1', 'K-2', 'K-6')"
    assert ids(run(capsys, "list", "--query", f"{pick} ORDER BY updated")[1]) == [
        "s:K-6",
        "s:K-1",
        "s:K-2",
    ]
    assert ids(run(capsys, "list", "--query", f"{pick} ORDER BY updated DESC")[1]) == [
        "s:K-2",
        "s:K-1",
        "s:K-6",
    ]
    # K-3, K-4 and K-5 share one timestamp, so they end on the id ascending in both directions
    old = "key IN ('K-3', 'K-4', 'K-5')"
    for direction in ("", " DESC"):
        out = run(capsys, "list", "--all", "--query", f"{old} ORDER BY updated{direction}")[1]
        assert ids(out) == ["s:K-3", "s:K-4", "s:K-5"]


def test_default_order_ties_use_the_key_number_not_the_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with open_store() as store:
        for key in ("K-10", "K-9", "K-2"):
            add_item(store, f"s:{key}")
    assert ids(run(capsys, "list")[1]) == ["s:K-2", "s:K-9", "s:K-10"]
    assert ids(run(capsys, "list", "--query", "")[1]) == ["s:K-2", "s:K-9", "s:K-10"]


def test_query_and_flags_are_anded(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    both = run(capsys, "list", "--phase", "working", "--phase", "in_review", "--query", "prs > 0")
    assert ids(both[1]) == ["s:K-2", "s:K-1"]
    assert ids(run(capsys, "list", "--phase", "working", "--query", "phase = 'in_review'")[1]) == []
    assert ids(run(capsys, "list", "--label", "board=other", "--query", "needs_attention")[1]) == [
        "s:K-2"
    ]
    assert ids(run(capsys, "list", "--needs-attention", "--query", "phase = 'stopped'")[1]) == [
        "s:K-4"
    ]


def test_a_query_never_widens_retention(capsys: pytest.CaptureFixture[str]) -> None:
    """Finished items older than 24 hours stay omitted unless --all is given."""
    seed_mixed()
    wide = "phase IN ('merged', 'stopped', 'failed')"
    shown = ids(run(capsys, "list", "--query", wide)[1])
    assert "s:K-3" not in shown and shown == ["s:K-6", "s:K-4", "s:K-5"]
    assert "s:K-3" in ids(run(capsys, "list", "--all", "--query", wide)[1])
    assert "s:K-3" not in ids(run(capsys, "list", "--query", "key = 'K-3'")[1])
    assert "s:K-3" not in ids(run(capsys, "list", "--query", "NOT needs_attention")[1])
    assert "s:K-3" not in ids(run(capsys, "list", "--query", "age > 1d ORDER BY age")[1])
    assert ids(run(capsys, "list", "--all", "--query", "key = 'K-3'")[1]) == ["s:K-3"]


def test_a_query_that_matches_nothing_is_an_empty_success(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_mixed()
    code, out, _ = run(capsys, "list", "--query", "phase = 'nope'")
    assert code == 0 and out == {"items": [], "count": 0}


def test_query_without_a_state_directory_is_empty_and_creates_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = run(capsys, "list", "--query", "needs_attention")
    assert code == 0 and out == {"items": [], "count": 0}
    assert not state_path().exists()


def test_text_output_of_a_query(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    code, out, _ = run(capsys, "list", "--query", "pr_state = 'open'", json_mode=False)
    assert code == 0 and out.startswith("s:K-2") and out.count("\n") == 1


def test_pr_state_and_pending_fields_read_the_store(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    assert ids(run(capsys, "list", "--query", "pr_state = 'open'")[1]) == ["s:K-2"]
    # K-1's linked pull request counts? it is a 'linked' link with no read yet: unknown.
    out = run(capsys, "list", "--query", "pr_state IS NULL")[1]
    assert "s:K-2" not in ids(out)
    assert ids(run(capsys, "list", "--query", "pending = 1")[1]) == ["s:K-2"]
    assert ids(run(capsys, "list", "--query", "job = 'running' AND agent = 'live'")[1]) == ["s:K-2"]
    assert ids(run(capsys, "list", "--query", "attention = 'pr_idle'")[1]) == ["s:K-2"]
    assert ids(run(capsys, "list", "--query", "foreground")[1]) == []


def test_foreground_reads_the_job_of_the_item(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    with open_store() as store:
        add_item(
            store,
            "s:K-7",
            title="foreground job",
            updated="2026-12-07T10:00:00Z",
            job=json.dumps({"id": "job-7", "status": "running", "foreground": True}),
        )
    assert ids(run(capsys, "list", "--query", "foreground")[1]) == ["s:K-7"]
    shown = ids(run(capsys, "list", "--query", "NOT foreground")[1])
    assert "s:K-7" not in shown and shown == ["s:K-2", "s:K-1", "s:K-6", "s:K-4", "s:K-5"]
    assert ids(run(capsys, "list", "--query", "foreground = true")[1]) == ["s:K-7"]


# --- errors --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "reason", "position"),
    [
        ("phase = 'x' AND", "bad_query", 15),
        ("phase = ", "bad_query", 8),
        ("foo = 1", "unknown_field", 0),
        ("ORDER BY nosuch", "unknown_field", 9),
        ("ORDER BY labels", "order_by_not_allowed", 9),
        ("needs_attention\t", "bad_query", 15),
        ("x" * 1001, "bad_query", 1000),
    ],
)
def test_a_bad_query_exits_2_with_a_position_and_prints_nothing_else(
    query: str, reason: str, position: int, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_mixed()
    error, out, _ = error_of(capsys, "list", "--query", query)
    assert error["code"] == "invalid_argument" and error["reason"] == reason
    assert error["details"] == {"position": position}
    assert json.loads(out) == {"error": error}  # the envelope and nothing else
    validate_against("cli/error.json", {"error": error})


def test_a_bad_query_in_text_mode_prints_one_error_line_on_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_mixed()
    code, out, err = run(capsys, "list", "--query", "phase =", json_mode=False)
    assert code == 2 and out == ""
    assert err.count("\n") == 1 and "invalid_argument (bad_query)" in err


def test_a_bad_query_is_refused_before_the_store_is_opened(
    capsys: pytest.CaptureFixture[str],
) -> None:
    error_of(capsys, "list", "--query", "phase =")
    assert not state_path().exists()


def test_a_hostile_query_is_never_echoed_raw(capsys: pytest.CaptureFixture[str]) -> None:
    for query in ("\x1b[31mphase", "phase = '‮'", "\ud800", "zz\x00"):
        error, out, err = error_of(capsys, "list", "--query", query)
        assert "\x1b" not in out + err and "‮" not in out + err and "\x00" not in out + err


def test_too_expensive_exits_2_without_a_position(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store() as store:
        add_item(store, "s:K-1", title="a" * 1000)
    heavy = " OR ".join(["title LIKE '%aaaaaaaab'"] * 37)
    error, _, _ = error_of(capsys, "list", "--query", heavy)
    assert error["reason"] == "too_expensive" and error["details"] == {}
    # the same query is fine for a row whose text is short, and cheap rows never raise
    with open_store() as store:
        store.conn.execute("UPDATE work_items SET title = 'short'")
    assert run(capsys, "list", "--query", heavy)[1]["count"] == 0


def test_the_largest_query_inside_the_limits_runs_through_the_cli(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_mixed()
    big = " AND ".join(["NOT foreground"] * 50)
    assert len(big) <= 1000
    assert run(capsys, "list", "--query", big)[1]["count"] == 5


# --- --query-file --------------------------------------------------------------------------------


def write(tmp_path: Path, content: bytes, name: str = "q.txt") -> str:
    path = tmp_path / name
    path.write_bytes(content)
    return str(path)


def test_query_file_reads_a_file_and_removes_one_trailing_newline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_mixed()
    for content in (b"needs_attention", b"needs_attention\n", b"needs_attention\r\n"):
        out = run(capsys, "list", "--query-file", write(tmp_path, content))[1]
        assert ids(out) == ["s:K-2", "s:K-4"]
    error, _, _ = error_of(capsys, "list", "--query-file", write(tmp_path, b"needs_attention\n\n"))
    assert error["reason"] == "bad_query" and error["details"] == {"position": 15}
    error, _, _ = error_of(
        capsys, "list", "--query-file", write(tmp_path, b"needs_attention \n \n")
    )
    assert error["reason"] == "bad_query"
    error, _, _ = error_of(capsys, "list", "--query-file", write(tmp_path, b"phase\n= 'x'\n"))
    assert error["reason"] == "bad_query" and error["details"] == {"position": 5}


def test_an_empty_query_file_matches_everything(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_mixed()
    everything = ids(run(capsys, "list")[1])
    assert everything
    assert ids(run(capsys, "list", "--query-file", write(tmp_path, b""))[1]) == everything
    assert ids(run(capsys, "list", "--query-file", write(tmp_path, b"\n"))[1]) == everything
    assert ids(run(capsys, "list", "--query", "")[1]) == everything
    assert ids(run(capsys, "list", "--query", "   ")[1]) == everything


def test_query_file_cap_is_4_kib(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    edge = write(tmp_path, b"needs_attention" + b" " * (4096 - 15))
    error, _, _ = error_of(capsys, "list", "--query-file", edge)
    assert (
        error["reason"] == "bad_query"
    )  # read in full: it is the 1000-character bound that refuses it
    over = write(tmp_path, b"needs_attention" + b" " * (4097 - 15), "over.txt")
    error, _, _ = error_of(capsys, "list", "--query-file", over)
    assert error["reason"] == "query_file" and error["details"] == {}
    assert "4 KiB" in error["message"]
    ok = write(tmp_path, b"needs_attention" + b" " * 985, "ok.txt")
    assert ids(run(capsys, "list", "--query-file", ok)[1]) == ["s:K-2", "s:K-4"]


def test_query_file_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = write(tmp_path, b"needs_attention")
    (tmp_path / "link").symlink_to(target)
    os.mkfifo(tmp_path / "fifo")
    for path in (
        str(tmp_path / "missing"),
        str(tmp_path),  # a directory
        str(tmp_path / "link"),  # never through a symbolic link
        str(tmp_path / "fifo"),
        write(tmp_path, b"\xff\xfe", "bin.txt"),  # not UTF-8
        "",
    ):
        error, out, _ = error_of(capsys, "list", "--query-file", path)
        assert error["reason"] == "query_file", path
        assert json.loads(out) == {"error": error}
    error, _, _ = error_of(capsys, "list", "--query-file", write(tmp_path, b"phase\x00", "nul.txt"))
    assert error["reason"] == "bad_query" and error["details"] == {"position": 5}


def stdin_of(monkeypatch: pytest.MonkeyPatch, content: bytes) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(content)))


def test_query_file_dash_reads_standard_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_mixed()
    stdin_of(monkeypatch, b"needs_attention\n")
    assert ids(run(capsys, "list", "--query-file", "-")[1]) == ["s:K-2", "s:K-4"]
    stdin_of(monkeypatch, b"x" * 4097)
    error, _, _ = error_of(capsys, "list", "--query-file", "-")
    assert error["reason"] == "query_file"
    stdin_of(monkeypatch, b"\xc3\x28")
    assert error_of(capsys, "list", "--query-file", "-")[0]["reason"] == "query_file"
    monkeypatch.setattr(sys, "stdin", None)
    assert error_of(capsys, "list", "--query-file", "-")[0]["reason"] == "query_file"


def test_standard_input_is_read_at_most_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Unreadable:
        @property
        def buffer(self) -> Any:
            raise AssertionError("standard input was read")

    monkeypatch.setattr(sys, "stdin", Unreadable())
    error, _, _ = error_of(capsys, "list", "--query-file", "-", "--query-file", "-")
    assert error["reason"] == "stdin_conflict"


def test_query_with_query_file_is_invalid_combination(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_mixed()
    path = write(tmp_path, b"needs_attention")
    for argv in (
        ("--query", "needs_attention", "--query-file", path),
        ("--query", "needs_attention", "--query-file", "-"),
        ("--query", "a", "--query", "b"),
        ("--query-file", path, "--query-file", path),
    ):
        error, _, _ = error_of(capsys, "list", *argv)
        assert error["reason"] == "invalid_combination", argv


def test_query_file_error_positions_count_characters_of_the_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path, "title = 'é中' AND".encode())
    error, _, _ = error_of(capsys, "list", "--query-file", path)
    assert error["details"] == {"position": 16}  # 19 would be bytes


# --- a field a newer store adds ------------------------------------------------------------------


def test_a_member_a_newer_store_changes_makes_the_condition_unknown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_mixed()
    original = readside.work_summary

    def newer(*args: Any, **kwargs: Any) -> dict[str, Any]:
        summary = original(*args, **kwargs)
        del summary["merge_wait"]  # a member this version expected, reshaped by a newer store
        summary["shiny"] = {"a": 1}  # a member this version does not know
        summary["job"] = None if summary["job"] is None else {"id": None, "status": 3}
        return summary

    plain = run(capsys, "list", "--query", "merge_wait != 'others_open'")[1]
    assert plain["count"] == 5
    monkeypatch.setattr(readside, "work_summary", newer)
    assert run(capsys, "list", "--query", "merge_wait != 'others_open'")[1]["items"] == []
    assert run(capsys, "list", "--query", "NOT merge_wait = 'others_open'")[1]["items"] == []
    assert run(capsys, "list", "--query", "merge_wait IS NULL")[1]["count"] == 5
    assert ids(run(capsys, "list", "--query", "phase = 'in_review'")[1]) == ["s:K-2"]
    # an unreadable job status is unknown for K-2 only, and `job IS NULL` is true for it
    assert ids(run(capsys, "list", "--query", "job != 'x'")[1]) == [
        "s:K-1",
        "s:K-6",
        "s:K-4",
        "s:K-5",
    ]


def test_a_field_that_is_not_in_the_table_is_unknown_field_even_when_rows_carry_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_mixed()
    original = readside.work_summary

    def newer(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {**original(*args, **kwargs), "shiny": "x"}

    monkeypatch.setattr(readside, "work_summary", newer)
    assert error_of(capsys, "list", "--query", "shiny = 'x'")[0]["reason"] == "unknown_field"
    assert error_of(capsys, "list", "--query", "base = 'main'")[0]["reason"] == "unknown_field"


# --- each existing flag equals its query form -----------------------------------------------------


@pytest.fixture
def boards(tmp_path: Path) -> tuple[str, str]:
    config = tmp_path / "boards.yaml"
    config.write_text(BOARDS, encoding="utf-8")
    return ("--config", str(config))


def seed_for_flags() -> None:
    seed_mixed()
    with open_store() as store:
        add_item(
            store,
            "s:K-7",
            phase="in_review",
            board="other",
            title="third",
            attention=attention(("job_failed", "2026-12-07T09:30:00Z")),
        )
        add_link(store, "s:K-7", "p7", url="https://host/o/r/pull/7")
        add_item(store, "s:K-8", phase="starting", title="starting")
        add_pending(store, "s:K-8", "pd-bbbbbbbb")
        add_finished(store, "s:K-9", "merged", updated="2026-12-07T08:00:00Z")  # recent finish


FLAG_QUERY_PAIRS = [
    (["--board", "other"], "board = 'other'"),
    (["--board", "main"], "board = 'main'"),
    (["--phase", "working"], "phase IN ('working')"),
    (["--phase", "working", "--phase", "in_review"], "phase IN ('working', 'in_review')"),
    (
        ["--phase", "merged", "--phase", "failed", "--phase", "starting"],
        "phase IN ('merged', 'failed', 'starting')",
    ),
    (["--needs-attention"], "needs_attention"),
    (["--label", "board=other"], "labels = 'board=other'"),
    (["--label", "ticket=K-1"], "labels = 'ticket=K-1'"),
    (
        ["--label", "repo=host/o/r", "--label", "board=other"],
        "labels = 'repo=host/o/r' AND labels = 'board=other'",
    ),
    (["--pr", "https://host/o/r/pull/2"], "pr = 'https://host/o/r/pull/2'"),
    (["--pr", "https://host/o/r/pull/7"], "pr = 'https://host/o/r/pull/7'"),
    (["--pr", "https://host/o/r/pull/99"], "pr = 'https://host/o/r/pull/99'"),
    (["--phase", "working", "--needs-attention"], "phase IN ('working') AND needs_attention"),
    (
        ["--board", "other", "--phase", "in_review", "--label", "ticket=K-7"],
        "board = 'other' AND phase IN ('in_review') AND labels = 'ticket=K-7'",
    ),
    (["--all"], ""),
    (["--all", "--phase", "merged"], "phase IN ('merged')"),
    ([], ""),
]


@pytest.mark.parametrize(
    ("flags", "text"), FLAG_QUERY_PAIRS, ids=lambda x: " ".join(x) if isinstance(x, list) else x
)
def test_each_flag_gives_the_same_result_as_its_query_form(
    flags: list[str], text: str, boards: tuple[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    seed_for_flags()
    by_flag = run(capsys, *boards, "list", *flags)[1]
    # the age rule is part of list, so the query form carries `--all` exactly when the flags do
    carry = ["--all"] if "--all" in flags else []
    by_query = run(capsys, *boards, "list", *carry, "--query", text)[1]
    assert by_flag == by_query


def test_the_flag_equivalence_cases_are_not_all_empty(
    boards: tuple[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    seed_for_flags()
    sizes = {
        " ".join(flags): run(capsys, *boards, "list", *flags)[1]["count"]
        for flags, _ in FLAG_QUERY_PAIRS
    }
    assert sizes["--board other"] == 2 and sizes["--needs-attention"] == 3
    assert sizes["--pr https://host/o/r/pull/99"] == 0
    assert sum(1 for n in sizes.values() if n > 0) >= 12
