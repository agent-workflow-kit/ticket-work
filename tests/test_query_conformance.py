"""Conformance of ``ticket_work.query`` with ticket-queue's documented query grammar, pinned to
one sibling release (tests/sibling_queries/ticket-queue/)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tests.test_sibling_schemas import PINS
from ticket_work import query

DIRECTORY = Path(__file__).resolve().parent / "sibling_queries" / "ticket-queue"
PINNED = "v0.37.7"
VECTORS: dict[str, Any] = json.loads((DIRECTORY / "vectors.json").read_text(encoding="utf-8"))
NOW = datetime.strptime(VECTORS["now"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def row_named(name: str) -> dict[str, Any]:
    return {**VECTORS["base_row"], **VECTORS["rows"][name]}


def outcome(text: str) -> dict[str, Any]:
    try:
        query.parse(text)
    except query.QueryError as exc:
        return {
            "reason": exc.reason,
            **({} if exc.position is None else {"position": exc.position}),
        }
    return {"ok": True}


def test_the_pinned_version_is_the_one_the_vectors_and_the_schemas_name() -> None:
    lines = (DIRECTORY / "PIN").read_text(encoding="utf-8").split()
    assert lines[0] == PINNED == VECTORS["pin"] == PINS["ticket-queue"]
    assert re.fullmatch(r"[0-9a-f]{40}", lines[1])
    assert len(lines) == 2


def expected_of(vector: dict[str, Any]) -> dict[str, Any]:
    return (
        {"ok": True}
        if vector.get("ok")
        else {k: vector[k] for k in ("reason", "position") if k in vector}
    )


def run_vector(kind: str, v: dict[str, Any]) -> Any:
    if kind == "parse":
        return outcome(v["q"])
    if kind == "eval":
        return query.evaluate(query.parse(v["q"]), row_named(v["row"]), NOW)
    rows = [{**VECTORS["base_row"], **r} for r in v["rows"]]
    return [r["id"] for r in query.sort_rows(rows, query.parse(v["q"]), NOW)]


def test_conformance_vectors() -> None:
    """Every vector of the table: parse outcomes (reason and position), three-valued results
    and orders, and then the expected-difference vectors, each pinned on this side and really
    different from the sibling's recorded outcome (a drift toward the sibling fails)."""
    failures: list[str] = []
    for kind in ("parse", "eval", "order"):
        for v in VECTORS[kind]:
            got = run_vector(kind, v)
            want = {"parse": expected_of(v), "eval": v.get("expect"), "order": v.get("expect")}[
                kind
            ]
            if kind == "parse" and "position" not in want:
                got = {k: x for k, x in got.items() if k != "position"}  # none recorded
            if got != want:
                failures.append(f"{kind} {v['q']!r} ({v['from']}): got {got!r}, want {want!r}")
    for d in VECTORS["differences"]:
        got = run_vector(d["kind"], d)
        ours = d["ours"]["expect"] if "expect" in d["ours"] else d["ours"]
        sibling = d["sibling"]["expect"] if "expect" in d["sibling"] else d["sibling"]
        if got != ours:
            failures.append(f"difference {d['q']!r}: got {got!r}, want {ours!r}")
        if ours == sibling or not d["why"]:
            failures.append(f"difference {d['q']!r} is not a difference")
    assert not failures, "\n".join(failures[:20])
    assert len(VECTORS["parse"]) > 150 and len(VECTORS["eval"]) > 40 and len(VECTORS["order"]) >= 8
    assert {d["kind"] for d in VECTORS["differences"]} == {"parse", "eval", "order"}
    reasons = {v["reason"] for v in VECTORS["parse"] if "reason" in v}
    assert {"bad_query", "unknown_field"} <= reasons


def test_the_dialect_reasons_the_vectors_cannot_reach() -> None:
    """order_by_not_allowed and too_expensive appear only in this tool's dialect; the vectors
    record the first as a difference and test_query.py covers the second."""
    reasons = {d["ours"].get("reason") for d in VECTORS["differences"]}
    assert "order_by_not_allowed" in reasons
