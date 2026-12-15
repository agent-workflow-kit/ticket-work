"""Test helpers: schema validation against ``schemas/``, golden files and a CLI runner."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = ROOT / "schemas"
GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
UPDATE_ENV = "TICKET_WORK_UPDATE_GOLDEN"


@cache
def _registry() -> Registry:
    """Every schema file, keyed by its ``$id`` so relative ``$ref``s resolve offline."""
    registry: Registry = Registry()
    for path in sorted(SCHEMAS_DIR.rglob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        resource = Resource.from_contents(document, default_specification=DRAFT202012)
        registry = registry.with_resource(document["$id"], resource)
    return registry


def validate_against(schema_name: str, instance: Any) -> None:
    """Validate ``instance`` against ``schemas/<schema_name>`` (e.g. ``cli/error.json``).

    Raises ``jsonschema.ValidationError`` on the first violation.
    """
    path = SCHEMAS_DIR / schema_name
    schema = json.loads(path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, registry=_registry())
    validator.validate(instance)


def validate_def(name: str, instance: Any) -> None:
    """Validate ``instance`` against ``$defs/<name>`` of ``schemas/defs.json``."""
    defs = json.loads((SCHEMAS_DIR / "defs.json").read_text(encoding="utf-8"))
    schema = {"$ref": f"{defs['$id']}#/$defs/{name}"}
    Draft202012Validator(schema, registry=_registry()).validate(instance)


def assert_golden(name: str, actual: str) -> None:
    """Compare ``actual`` with ``tests/golden/<name>``.

    With ``TICKET_WORK_UPDATE_GOLDEN=1`` the file is (re)written instead; review the diff.
    """
    path = GOLDEN_DIR / name
    if os.environ.get(UPDATE_ENV) == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
        return
    assert path.exists(), f"missing golden file {path}; create it with {UPDATE_ENV}=1"
    assert actual == path.read_text(encoding="utf-8")


def isolated_env(root: Path) -> dict[str, str]:
    """A child environment with nothing inherited: PATH names one absolute nonexistent directory
    (an empty PATH string means the current directory) and HOME and every XDG directory live
    under ``root``."""
    return {
        "PATH": str(root / "no-such-bin"),
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "xdg-config"),
        "XDG_STATE_HOME": str(root / "xdg-state"),
        "XDG_DATA_HOME": str(root / "xdg-data"),
        "XDG_CACHE_HOME": str(root / "xdg-cache"),
    }


def run_cli(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    """Run ``python -m ticket_work`` in a child with an isolated, nonexistent-dir PATH and a
    private HOME and XDG tree (a fresh temporary directory per call)."""
    with tempfile.TemporaryDirectory(prefix="ticket-work-test-") as tmp:
        root = Path(tmp)
        return subprocess.run(
            [sys.executable, "-m", "ticket_work", *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=isolated_env(root),
            cwd=root,
            timeout=60,
            check=False,
        )


def require_textual() -> None:
    """Skip when the ``tui`` extra is missing, except in CI (the ``CI`` variable is set), where a
    missing Textual fails the import: dropping it from the dev group must not skip silently."""
    import pytest

    if os.environ.get("CI"):
        import textual  # noqa: F401
    else:
        pytest.importorskip("textual")
