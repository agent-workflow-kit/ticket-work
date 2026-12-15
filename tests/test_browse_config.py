"""The configuration keys of ``browse``: ``browse.query`` and ``browse.refresh_interval``."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.helpers import ROOT
from ticket_work.config import ConfigError, load_config


def load_text(tmp_path: Path, text: str) -> dict[str, object]:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return load_config(str(path), hostname="box", user="sam").data["browse"]


def test_the_defaults(tmp_path: Path) -> None:
    assert load_text(tmp_path, "me: {name: sam}\n") == {"query": None, "refresh_interval": "5s"}


@pytest.mark.parametrize("value", ["1s", "5s", "30s", "5m", "1h", "24h", "1d", "0s", "0"])
def test_refresh_interval_accepts_zero_and_one_second_to_one_day(
    tmp_path: Path, value: str
) -> None:
    data = load_text(tmp_path, f"browse: {{refresh_interval: {value}}}\n")
    assert data["refresh_interval"] in (value, int(value) if value == "0" else value)


@pytest.mark.parametrize(
    "value", ["1", "-1s", "25h", "2d", "1000s", "1m30s", "fast", "''", "null", "1.5s", "5"]
)
def test_refresh_interval_refuses_anything_else(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError) as caught:
        load_text(tmp_path, f"browse: {{refresh_interval: {value}}}\n")
    assert caught.value.key == "browse.refresh_interval"


@pytest.mark.parametrize(
    "text", ["null", "''", "\"phase = 'working'\"", "'this is not a query at all ((('"]
)
def test_query_is_any_string_or_null_and_is_validated_where_it_is_used(
    tmp_path: Path, text: str
) -> None:
    """An invalid query must never fail the load: other commands never read the key."""
    load_text(tmp_path, f"browse: {{query: {text}}}\n")


@pytest.mark.parametrize("text", ["5", "[a]", "{a: b}", "true"])
def test_query_that_is_not_text_is_refused(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError) as caught:
        load_text(tmp_path, f"browse: {{query: {text}}}\n")
    assert caught.value.key == "browse.query"


def test_an_unknown_browse_key_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        load_text(tmp_path, "browse: {history: true}\n")
    assert caught.value.key == "browse.history"


def test_the_example_config_sets_both_keys_and_loads(tmp_path: Path) -> None:
    document = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert set(document["browse"]) == {"query", "refresh_interval"}
    data = load_config(str(ROOT / "config.example.yaml"), hostname="box", user="sam").data
    assert data["browse"]["refresh_interval"] == document["browse"]["refresh_interval"]


def test_the_interface_lists_both_keys() -> None:
    interface = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    table = interface.split("## Configuration", 1)[1].split("\n## ", 1)[0]
    assert "| `browse.query` |" in table and "| `browse.refresh_interval` |" in table
