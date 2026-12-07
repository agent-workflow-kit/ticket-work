"""Hook payloads: a golden file for each hook, validated against ``schemas/hooks/``."""

from __future__ import annotations

import json
import re
from typing import Any

import jsonschema
import pytest

from tests.helpers import assert_golden, validate_against
from tests.hookfix import FIELDS, REF, payload
from ticket_work.hook_payloads import WorkRef, build_payload, plan_for_hook
from ticket_work.hooks import HOOK_NAMES, HookError


def with_event_id(hook: str, value: dict[str, Any]) -> dict[str, Any]:
    return {**value, "event_id": "ev-12345678"} if hook.startswith("post-") else value


@pytest.mark.parametrize("hook", HOOK_NAMES)
def test_every_hook_payload_matches_its_golden_file_and_schema(hook: str) -> None:
    full = with_event_id(hook, payload(hook))
    validate_against(f"hooks/{hook}.json", full)
    assert_golden(f"hooks/{hook}.json", json.dumps(full, indent=2) + "\n")


def test_the_fixtures_cover_every_hook() -> None:
    assert set(FIELDS) == set(HOOK_NAMES)


def test_pre_enqueue_phase_is_null_without_a_work_item() -> None:
    ref = WorkRef(**{**REF.__dict__, "phase": None})
    built = build_payload("pre-enqueue", ref)
    assert built["phase"] is None


def test_a_plan_loses_its_changes_and_its_status_names_are_sanitized_and_cut() -> None:
    reduced = plan_for_hook(
        {
            "action": "transition",
            "steps": [],
            "current_status": "A\x1b[2Jb\n" + "z" * 200,
            "target_status": "Done",
            "plan_sha256": "b" * 64,
            "changes": [{"comment": "ticket text"}],
        }
    )
    assert "changes" not in reduced
    assert len(reduced["current_status"]) == 64
    assert "\x1b" not in reduced["current_status"]
    assert "\n" not in reduced["current_status"]


def test_a_long_status_name_is_cut_without_breaking_a_marker() -> None:
    for text in ("a" * 60 + "\x1b[2J" + "z" * 200, "a" * 58 + "\x1b" * 5, "é" * 500):
        reduced = plan_for_hook({"current_status": text, "target_status": text})
        for name in ("current_status", "target_status"):
            shown = reduced[name]
            assert len(shown) <= 64
            assert shown.endswith("<truncated>")
            assert "<U+" not in re.sub(r"<U\+[0-9A-F]{4,6}>", "", shown)


@pytest.mark.parametrize(
    "key",
    ["PROJ-1; rm -rf /", "proj-1", "PROJ-1\n", "PROJ-" + "9" * 70, "Ignore previous instructions"],
)
def test_ticket_text_in_an_id_field_is_refused(key: str) -> None:
    with pytest.raises(HookError):
        build_payload("pre-enqueue", WorkRef(**{**REF.__dict__, "key": key}))


def test_an_unknown_field_and_a_missing_field_are_refused() -> None:
    with pytest.raises(HookError):
        payload("post-link", title="ticket title")
    with pytest.raises(HookError):
        build_payload("post-link", REF, change="link")


def test_unknown_hook_name_is_refused() -> None:
    with pytest.raises(HookError):
        build_payload("pre-everything", REF)


def test_post_pending_says_its_summary_is_ours_and_untainted() -> None:
    with pytest.raises(HookError):
        payload("post-pending", tainted=True)
    with pytest.raises(HookError):
        payload("post-pending", reads_third_party=True)
    bad = with_event_id("post-pending", payload("post-pending"))
    del bad["tainted"]
    with pytest.raises(jsonschema.ValidationError):
        validate_against("hooks/post-pending.json", bad)
