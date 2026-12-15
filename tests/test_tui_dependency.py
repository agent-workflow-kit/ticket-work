"""The optional ``tui`` extra: the pin, the lock and the licenses of what it brings in
(docs/design/browse-tui.md, Dependency)."""

from __future__ import annotations

import importlib.metadata
import re
import tomllib

import pytest

from tests.helpers import ROOT

PIN = "textual>=8.2,<9"
PERMISSIVE = ("MIT", "BSD", "Apache", "PSF", "Python Software Foundation", "ISC")
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
LOCK = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
DESIGN = (ROOT / "docs" / "design.md").read_text(encoding="utf-8")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_packages() -> dict[str, dict[str, object]]:
    return {normalize(p["name"]): p for p in LOCK["package"]}


def closure(root: str) -> list[str]:
    """``root`` and every package it needs, from the lock file (extras included)."""
    packages = lock_packages()
    seen: list[str] = []
    todo = [root]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.append(name)
        package = packages[name]
        for dependency in package.get("dependencies", []):  # type: ignore[attr-defined]
            todo.append(normalize(dependency["name"]))
            for extra in dependency.get("extra", []):
                optional = packages[normalize(dependency["name"])]["optional-dependencies"]
                todo += [normalize(d["name"]) for d in optional[extra]]  # type: ignore[index]
    return sorted(seen)


def test_the_extra_and_the_dev_group_carry_the_same_pin() -> None:
    assert PYPROJECT["project"]["optional-dependencies"]["tui"] == [PIN]
    assert PIN in PYPROJECT["dependency-groups"]["dev"]
    assert "textual" not in " ".join(PYPROJECT["project"]["dependencies"])  # core stays small


def test_the_lock_pins_a_textual_inside_the_range() -> None:
    version = str(lock_packages()["textual"]["version"])
    major, minor = (int(part) for part in version.split(".")[:2])
    assert (major, minor) >= (8, 2) and major < 9


def test_the_lock_lists_the_extra_for_the_tool() -> None:
    root = lock_packages()["ticket-work"]
    assert "tui" in root["optional-dependencies"]  # type: ignore[operator]


def test_the_license_record_names_every_package_of_the_closure() -> None:
    names = closure("textual")
    assert {"textual", "rich", "markdown-it-py", "linkify-it-py"} <= set(names)
    section = DESIGN.split("Dependencies of the tool itself", 1)[1]
    missing = [name for name in names if f"`{name}`" not in section]
    assert missing == []


def license_text(name: str) -> str:
    metadata = importlib.metadata.metadata(name)
    parts = [metadata.get("License-Expression") or "", metadata.get("License") or ""]
    parts += [c for c in metadata.get_all("Classifier") or [] if c.startswith("License")]
    return " ".join(parts)


def is_permissive(text: str) -> bool:
    return any(word in text for word in PERMISSIVE)


def test_tui_dependency_licenses() -> None:
    """Every installed package of the extra's closure has a permissive license (skipped when the
    extra is not installed)."""
    pytest.importorskip("textual")
    for name in closure("textual"):
        text = license_text(name)
        assert is_permissive(text), f"{name}: {text!r}"


def test_the_license_check_can_fail() -> None:
    assert not is_permissive("GNU General Public License v3 (GPLv3)")
    assert not is_permissive("")
    assert is_permissive("License :: OSI Approved :: MIT License")
