"""Records that a child process reads cannot expire because the test clock is frozen in the past.

The tests freeze the clock of the process under test (``startfix.NOW``), but a child process
(``python -m ticket_work`` started through ``StartEnv.child``, ``stopfix.stop_child``, ``popen`` and
the like) runs with the real clock. A pending record written with a short expiry from the frozen
clock expires once the real date passes it, and the test then fails on a date, not on a change
(#110, #113).

The guard parses every test module with ``ast``. In a module that starts a child it evaluates the
constant value of every expiry (a keyword argument or an assignment named ``expir*``, or a dict key
named so): ``timedelta`` calls with constant arguments (constant arithmetic and module-level
constants resolved) and ISO date strings. A value shorter than a year after the frozen test clock
is an offender, unless the module is in ``DELIBERATELY_EXPIRED``."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.fakes import FakeTools
from tests.startfix import NOW, WORK_ID
from tests.stopfix import open_record, stop_env
from tests.storefix import add_item, add_pending, open_store, setup_environment
from ticket_work import durations

TESTS = Path(__file__).parent
MIN_DAYS = 365  # a record read by a child process outlives the real clock by at least a year
LIMIT = NOW + timedelta(days=MIN_DAYS)

# A module that starts a child: it calls one of the helpers that spawn ``python -m ticket_work``
# (pendfix.popen, stopfix.stop_child, rulesfix.sync_child, repairfix.repair_child,
# jobfix.child_cli / child_job, helpers.run_cli, ...), a ``.child(`` method of a test env, or
# ``subprocess`` itself.
CHILD_HELPERS = frozenset(
    {
        "popen",
        "Popen",
        "run_cli",
        "child_cli",
        "child_job",
        "stop_child",
        "sync_child",
        "repair_child",
        "resume_child",
        "run_child",
        "child_sync",
        "child_ok",
    }
)
EXPIRY_KEYWORDS = ("expires_in", "expires", "expires_at", "expiry")
TIMEDELTA_UNITS = ("weeks", "days", "hours", "minutes", "seconds", "milliseconds", "microseconds")

# Modules that start a child and still write a short or past expiry on purpose: the child must see
# the record as expired (or the expiry is of a lease, not of a pending record).
DELIBERATELY_EXPIRED: dict[str, str] = {
    "test_pending_crash.py": "EXPIRED (year 2000) is written to a record to make it expired",
    "test_sync_crash.py": "setup_expiry seeds a start record that is already expired before NOW",
}


def _const(node: ast.expr, consts: dict[str, object]) -> object | None:
    """The constant value of an expression: number, timedelta, datetime, or None if unknown."""
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            return value
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        return None
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _const(node.operand, consts)
        return -inner if isinstance(inner, int | float | timedelta) else None
    if isinstance(node, ast.BinOp):
        left, right = _const(node.left, consts), _const(node.right, consts)
        if left is None or right is None:
            return None
        try:
            if isinstance(node.op, ast.Add):
                return left + right  # type: ignore[operator]
            if isinstance(node.op, ast.Sub):
                return left - right  # type: ignore[operator]
            if isinstance(node.op, ast.Mult):
                return left * right  # type: ignore[operator]
            if isinstance(node.op, ast.FloorDiv | ast.Div):
                return left / right if isinstance(node.op, ast.Div) else left // right  # type: ignore[operator]
        except (TypeError, ZeroDivisionError):
            return None
        return None
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name != "timedelta":
            return None
        total = timedelta()
        for position, arg in enumerate(node.args):
            value = _const(arg, consts)
            if not isinstance(value, int | float) or position >= len(TIMEDELTA_UNITS):
                return None
            total += timedelta(**{TIMEDELTA_UNITS[position]: value})
        for keyword in node.keywords:
            value = _const(keyword.value, consts)
            if keyword.arg not in TIMEDELTA_UNITS or not isinstance(value, int | float):
                return None
            total += timedelta(**{keyword.arg: value})
        return total
    return None


def _uses_child(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name == "subprocess" for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (
            node.module == "subprocess" or any(a.name in CHILD_HELPERS for a in node.names)
        ):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in CHILD_HELPERS:
                return True
            if isinstance(func, ast.Attribute) and (
                func.attr == "child" or func.attr in CHILD_HELPERS
            ):
                return True
    return False


def _module_constants(tree: ast.Module) -> dict[str, object]:
    consts: dict[str, object] = {}
    for stmt in tree.body:  # in order, so a constant may use an earlier one
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        if isinstance(target, ast.Name) and value is not None:
            result = _const(value, consts)
            if result is not None:
                consts[target.id] = result
    return consts


def _is_expiry_name(name: str | None) -> bool:
    return name is not None and ("expir" in name.lower() or name in EXPIRY_KEYWORDS)


def _is_short(value: object) -> bool:
    if isinstance(value, timedelta):
        return value < timedelta(days=MIN_DAYS)
    if isinstance(value, datetime):
        return value < LIMIT
    return False


def short_expiries(source: str, filename: str = "<test>") -> list[str]:
    """The short expiries a module that starts a child writes; an empty list for any other."""
    tree = ast.parse(source, filename)
    if not _uses_child(tree):
        return []
    consts = _module_constants(tree)
    found: list[str] = []

    def check(name: str | None, value: ast.expr) -> None:
        if _is_expiry_name(name) and _is_short(_const(value, consts)):
            found.append(f"{filename}:{value.lineno}: {name}={ast.unparse(value)}")

    for node in ast.walk(tree):
        if isinstance(node, ast.keyword):
            check(node.arg, node.value)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    check(target.id, node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            check(node.target.id, node.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    check(key.value, value)
    return found


def test_a_file_that_runs_a_child_process_writes_no_short_expiry() -> None:
    offenders: list[str] = []
    for path in sorted(TESTS.glob("*.py")):
        if path.name == Path(__file__).name or path.name in DELIBERATELY_EXPIRED:
            continue
        offenders += short_expiries(path.read_text(encoding="utf-8"), path.name)
    assert offenders == [], (
        "a pending record with a short expiry from the frozen test clock expires for a child "
        "process that uses the real clock; use stopfix.FAR_EXPIRY: " + ", ".join(offenders)
    )


def test_the_allowlist_names_only_files_that_still_need_it() -> None:
    for name in DELIBERATELY_EXPIRED:
        source = (TESTS / name).read_text(encoding="utf-8")
        assert short_expiries(source, name), f"{name} no longer writes a short expiry: remove it"


@pytest.mark.parametrize(
    "line",
    [
        "pend(expires_in=timedelta(hours=48))",
        "pend(expires_in=timedelta(weeks=1))",
        "pend(expires_in=timedelta(days=7 + 0))",
        "pend(expires_in=timedelta(7))",
        "pend(expires_in=WEEK)",
        "pend(expires_in=timedelta(days=100) * 3)",
        'pend(expires="2026-12-20T00:00:00Z")',
        'pend(expires_at="2026-12-20T00:00:00Z")',
        "pend(expiry=timedelta(minutes=5))",
        "pend(expires_in=timedelta(days=1))",
        'row = {"expires": "2026-12-20T00:00:00Z"}',
        "my_expiry = timedelta(days=2)",
    ],
)
def test_the_guard_flags_a_short_expiry(line: str) -> None:
    source = (
        "from datetime import timedelta\n"
        "from tests.pendfix import popen\n"
        "WEEK = timedelta(days=3 * 2 + 1)\n"
        f"{line}\n"
    )
    assert short_expiries(source)  # popen-only: no subprocess import, no .child( call


@pytest.mark.parametrize(
    "line",
    [
        "pend(expires_in=timedelta(days=3650))",
        "pend(expires_in=FAR)",
        "pend(expires_in=stopfix.FAR_EXPIRY)",
        'pend(expires="2036-12-05T00:00:00Z")',
        "pend(expires_in=timedelta(days=365))",
        "pend(other=timedelta(hours=1))",
    ],
)
def test_the_guard_accepts_a_far_expiry(line: str) -> None:
    source = (
        "from datetime import timedelta\n"
        "from tests.pendfix import popen\n"
        "FAR = timedelta(days=3650)\n"
        f"{line}\n"
    )
    assert short_expiries(source) == []


def test_the_guard_ignores_a_module_that_starts_no_child() -> None:
    source = "from datetime import timedelta\npend(expires_in=timedelta(hours=1))\n"
    assert short_expiries(source) == []


@pytest.mark.parametrize(
    "start", ["env.child('x')", "subprocess.run(['x'])", "stop_child(env)", "child_cli(env)"]
)
def test_the_guard_sees_every_way_to_start_a_child(start: str) -> None:
    source = f"{start}\npend(expires_in=timedelta(days=1))\n"
    if start.startswith("subprocess"):
        source = "import subprocess\n" + source
    assert short_expiries(source)


def test_the_stop_helper_record_outlives_the_real_clock(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    open_record(env, "launch", job_id="jb-aaaaaaaa")
    row = env.store.conn.execute(
        "SELECT created, expires FROM pending WHERE work_id = ?", (WORK_ID,)
    ).fetchone()
    assert row is not None
    created, expires = row[0], row[1]
    assert created == durations.format_ts(NOW)  # the test clock is the frozen one
    real_now = datetime.now(UTC)
    # the real clock may be well ahead of the frozen one; the record must outlive it anyway
    assert datetime.fromisoformat(expires) > real_now + timedelta(days=MIN_DAYS), expires


def test_the_default_pending_record_of_the_store_helper_outlives_the_frozen_clock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    setup_environment(monkeypatch)
    store = open_store()
    add_item(store, "s:K-1")
    add_pending(store, "s:K-1")
    row = store.conn.execute("SELECT expires FROM pending WHERE work_id = ?", ("s:K-1",)).fetchone()
    assert row is not None
    assert datetime.fromisoformat(row[0]) >= NOW + timedelta(days=MIN_DAYS), row[0]
