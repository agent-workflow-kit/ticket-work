"""The phase scope table (docs/interface.md, Phase scope)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ticket_work import cli, scope
from ticket_work.scope import ACTIVE, FINISHED, PHASES, STEPS, TRANSIENT, covers

ROOT = Path(__file__).resolve().parent.parent


def test_sets_partition_the_schema_phases() -> None:
    schema = json.loads((ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))
    assert set(PHASES) == set(schema["$defs"]["phase"]["enum"])
    assert ACTIVE | TRANSIENT | FINISHED == set(PHASES)
    assert not (ACTIVE & TRANSIENT or ACTIVE & FINISHED or TRANSIENT & FINISHED)
    assert ACTIVE == {"pending", "starting", "working", "in_review"}
    assert TRANSIENT == {"applying"}
    assert FINISHED == {"merged", "stopped", "failed"}


def test_cli_uses_the_same_phase_list() -> None:
    assert cli.PHASES is scope.PHASES


def test_is_active() -> None:
    assert [p for p in PHASES if scope.is_active(p)] == [p for p in PHASES if p in ACTIVE]
    assert not scope.is_active("bogus")


def _covered(step: str, **flags: bool) -> set[str]:
    return {p for p in PHASES if covers(step, p, **flags)}


def test_expiry_follows_open_pending_records_in_any_phase() -> None:
    assert _covered("expiry") == set()
    assert _covered("expiry", pending_open=True) == set(PHASES)


def test_repair_is_applying_only() -> None:
    assert _covered("repair") == {"applying"}
    assert _covered("repair", claim_held=True, pending_open=True) == {"applying"}


def test_claims_renew_needs_a_held_claim_in_active_or_merged() -> None:
    assert _covered("claims_renew") == set()
    assert _covered("claims_renew", claim_held=True) == ACTIVE | {"merged"}


def test_claims_release_needs_a_held_claim_in_stopped_or_failed() -> None:
    assert _covered("claims_release") == set()
    assert _covered("claims_release", claim_held=True) == {"stopped", "failed"}


def test_agents_cover_active_phases() -> None:
    assert _covered("agents") == ACTIVE


def test_jobs_cover_active_phases_with_a_job_reference() -> None:
    assert _covered("jobs") == set()
    assert _covered("jobs", job_ref=True) == ACTIVE


def test_discovery_read_covers_active_stopped_and_merged_with_cleanup() -> None:
    assert _covered("discovery_read") == ACTIVE | {"stopped"}
    assert _covered("discovery_read", cleanup_outstanding=True) == ACTIVE | {"stopped", "merged"}


@pytest.mark.parametrize("step", ["stale_flags", "rules"])
def test_stale_flags_and_rules_cover_active_phases(step: str) -> None:
    assert _covered(step) == ACTIVE


def test_cleanup_covers_merged() -> None:
    assert _covered("cleanup") == {"merged"}


def test_every_step_has_a_test_row() -> None:
    assert set(STEPS) == {
        "expiry",
        "repair",
        "claims_renew",
        "claims_release",
        "agents",
        "jobs",
        "discovery_read",
        "stale_flags",
        "rules",
        "cleanup",
    }


def test_unknown_phase_is_covered_by_nothing() -> None:
    for step in STEPS:
        assert not covers(
            step,
            "future_phase",
            claim_held=True,
            pending_open=True,
            job_ref=True,
            cleanup_outstanding=True,
        )


def test_unknown_step_is_a_bug() -> None:
    with pytest.raises(ValueError):
        covers("nope", "working")
