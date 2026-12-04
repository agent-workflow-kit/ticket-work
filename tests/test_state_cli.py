"""State failures reach the CLI with the documented exit codes; the context owns the store."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from tests.helpers import validate_against
from ticket_work import cli
from ticket_work.cli import main
from ticket_work.context import build_context
from ticket_work.gateway import Gateway
from ticket_work.statedir import StateError


def fail_with(monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    def handler(args: argparse.Namespace) -> int:
        raise StateError(reason, "boom with a secret-looking detail")

    monkeypatch.setitem(cli.HANDLERS, "list", handler)


@pytest.mark.parametrize(
    ("reason", "exit_code", "code", "error_reason"),
    [
        ("unsafe_state_dir", 12, "lower_failed", "unsafe_state_dir"),
        ("schema_newer", 12, "schema_newer", None),
        ("instance_mismatch", 2, "invalid_argument", "invalid_config"),
        ("busy", 20, "refused", "busy"),
        ("lease_lost", 1, "internal", "lease_lost"),
        ("lease_timeout", 1, "internal", "lease_timeout"),
        ("state_io", 1, "internal", "state_io"),
        ("state_corrupt", 1, "internal", "state_corrupt"),
    ],
)
def test_state_error_exit_mapping(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    exit_code: int,
    code: str,
    error_reason: str | None,
) -> None:
    fail_with(monkeypatch, reason)
    assert main(["--json", "list"]) == exit_code
    envelope = json.loads(capsys.readouterr().out)
    validate_against("cli/error.json", envelope)
    assert envelope["error"]["code"] == code
    assert envelope["error"]["reason"] == error_reason


def test_state_error_without_json_prints_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fail_with(monkeypatch, "schema_newer")
    assert main(["list"]) == 12
    assert capsys.readouterr().err.startswith("ticket-work: error: schema_newer")


def test_context_builds_the_gateway_from_the_config_and_opens_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "c.yaml"
    config.write_text("instance: box-1\ntools:\n  forgectl: /opt/forgectl\n", encoding="utf-8")
    args = cli.parse_arguments(["--config", str(config), "list"])
    context = build_context(args)
    assert isinstance(context.gateway, Gateway)
    assert context.gateway.tools["forgectl"] == "/opt/forgectl"
    with context.open_store() as store:
        assert store.instance == "box-1"
        assert store.holder.startswith("ticket-work:box-1:")
    other = tmp_path / "d.yaml"
    other.write_text("instance: box-2\n", encoding="utf-8")
    with pytest.raises(StateError) as err:
        build_context(cli.parse_arguments(["--config", str(other), "list"])).open_store()
    assert err.value.reason == "instance_mismatch"
