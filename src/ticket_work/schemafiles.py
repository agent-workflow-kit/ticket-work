"""Validators for the schema files under ``schemas/`` (found in the source tree or the wheel)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema import validators as _validators
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012


def schema_dir() -> Path:
    here = Path(__file__).resolve().parent
    for candidate in (here / "schemas", here.parent.parent / "schemas"):
        if (candidate / "defs.json").is_file():
            return candidate
    raise FileNotFoundError("the bundled schemas directory is missing")


def _fullmatch_pattern(
    validator: Any, pattern: str, instance: Any, schema: Any
) -> Iterator[ValidationError]:
    # The schemas anchor with `$`, which accepts a trailing newline; a record never may.
    if validator.is_type(instance, "string") and not re.fullmatch(pattern, instance):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


def _is_integer(_checker: Any, instance: Any) -> bool:
    return isinstance(instance, int) and not isinstance(instance, bool)


_Validator = _validators.extend(
    Draft202012Validator,
    {"pattern": _fullmatch_pattern},
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", _is_integer),
)


@cache
def _registry() -> Registry:
    registry: Registry = Registry()
    for path in sorted(schema_dir().rglob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        registry = registry.with_resource(
            document["$id"], Resource.from_contents(document, default_specification=DRAFT202012)
        )
    return registry


@cache
def load_schema(name: str) -> dict[str, Any]:
    """The schema document ``schemas/<name>`` (e.g. ``audit.json``)."""
    return json.loads((schema_dir() / name).read_text(encoding="utf-8"))


@cache
def validator(name: str) -> Any:
    """A strict validator for ``schemas/<name>`` (whole-string patterns, no bool as integer)."""
    return _Validator(load_schema(name), registry=_registry())
