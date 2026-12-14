"""forgectl read-only discovery against a public repository (docs/design.md, live verification A1
to A9; the issue-4 checklist items for #34 and #35).

Only read commands run: ``prs``, ``show``, ``snapshot --no-bodies``, ``whoami``. One public
repository is named below; the host-wide ``--author me`` and ``whoami`` calls read the user's own
listing and login through forgectl's own credentials, and only counts and key names are recorded
(never a login, token, repository name or private pull request).
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.fakebin import fakecore
from tests.live.conftest import Evidence, tool_path
from ticket_work import prlist
from ticket_work.discovery import Forge
from ticket_work.gateway import Gateway
from ticket_work.probe_checks import parse_version

pytestmark = pytest.mark.live

REPO = "github.com/cli/cli"
MISSING_REPO = "github.com/cli/ticket-work-live-suite-no-such-repo"
STRICT_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


@pytest.fixture(autouse=True)
def _forgectl_installed() -> None:
    tool_path("forgectl")


def conforms(gateway: Gateway, stem: str, data: Any, evidence: Evidence) -> None:
    """The real output fits the pinned schema. A tool older than the pin may legitimately differ
    (the schema describes the pinned release): that case is a SKIP naming both versions and the
    violation, never a silent pass; at or above the pin it is a failure."""
    problem = fakecore.schema_problem("forgectl", stem, data)
    if problem is None:
        evidence.add(f"schema_{stem}", "fits the pinned schema")
        return
    installed = parse_version(gateway.call("forgectl", ["--version"]).stdout)
    pin = (fakecore.SCHEMAS / "forgectl" / "PIN").read_text(encoding="utf-8").split()[0]
    pinned = parse_version(pin.removeprefix("v"))
    # Only the tool, schema and path of the violation: its message may quote output values.
    where = problem.split(": ", 1)[0][:200]
    evidence.add(f"schema_{stem}_violation", where)
    if installed is not None and pinned is not None and installed < pinned:
        pytest.skip(f"installed forgectl {installed} is older than the pin {pin}: {where}")
    pytest.fail(where)


def raw(gateway: Gateway, *args: str, ok: tuple[int, ...] = (0,)) -> Any:
    result = gateway.call("forgectl", ["--json", *args], check=False)
    code = (result.error or {}).get("code")
    assert result.exit_code in ok, f"exit {result.exit_code} for {args[0]} (error code {code})"
    return result.data


def test_version_output_parses(gateway: Gateway, evidence: Evidence) -> None:
    result = gateway.call("forgectl", ["--version"])
    assert parse_version(result.stdout) is not None
    evidence.add("version_line", result.stdout.strip().splitlines()[0])


def test_prs_listing_fits_the_pinned_schema_and_the_parser(
    gateway: Gateway, evidence: Evidence
) -> None:
    data = raw(gateway, "prs", "--repo", REPO, "--state", "all", "--limit", "30")
    listing = Forge(gateway).prs(["--repo", REPO, "--state", "all", "--limit", "30"])
    assert 0 < len(listing.items) <= 30
    spellings = {bool(STRICT_TS.fullmatch(i.updated_at or "")) for i in listing.items}
    raw_ts = [i["updated_at"] for i in data["items"]] + [i["created_at"] for i in data["items"]]
    evidence.add("items", len(listing.items))
    evidence.add("complete_at_limit_30", listing.complete)
    evidence.add("timestamps_all_strict_Z_form", all(STRICT_TS.fullmatch(t) for t in raw_ts))
    evidence.add(
        "is_fork_values", sorted({repr(i.get("head", {}).get("is_fork")) for i in data["items"]})
    )
    assert spellings == {True}  # the parser's store form is strict
    assert all(STRICT_TS.fullmatch(t) for t in raw_ts), "a created_at or updated_at is not strict"
    conforms(gateway, "prs", data, evidence)


def test_a_missing_repository_is_an_empty_complete_list(
    gateway: Gateway, evidence: Evidence
) -> None:
    data = raw(gateway, "prs", "--repo", MISSING_REPO, "--state", "all")  # asserts exit 0
    listing = Forge(gateway).prs(["--repo", MISSING_REPO, "--state", "all"])
    assert data["items"] == [] and listing.items == () and listing.complete is True
    evidence.add("missing_repo", "exit 0, items [], complete true")


def test_show_echoes_the_requested_ref_and_fits_the_schema(
    gateway: Gateway, evidence: Evidence
) -> None:
    listing = Forge(gateway).prs(["--repo", REPO, "--state", "all", "--limit", "5"])
    ref = listing.items[0].pr
    data = raw(gateway, "show", ref)
    assert data["pr"] == ref
    assert data["pr_id"] == listing.items[0].pr_id
    item = Forge(gateway).show(ref)
    assert item is not None and item.pr == ref
    evidence.add(
        "show_fields_missing_from_list_items", sorted(set(data) - set(listing_keys(gateway)))
    )
    conforms(gateway, "show", data, evidence)


def listing_keys(gateway: Gateway) -> list[str]:
    data = raw(gateway, "prs", "--repo", REPO, "--state", "all", "--limit", "1")
    return list(data["items"][0])


def test_show_of_a_missing_pull_request_is_exit_10(gateway: Gateway) -> None:
    assert Forge(gateway).show(f"{REPO}#99999999") is None


def test_snapshot_no_bodies_gives_the_idle_signal(gateway: Gateway, evidence: Evidence) -> None:
    ref = Forge(gateway).prs(["--repo", REPO, "--state", "all", "--limit", "5"]).items[0].pr
    data = raw(gateway, "snapshot", ref, "--no-bodies")
    assert prlist.newest_activity(data) is not None
    evidence.add("head_pushed_at_source", (data.get("head") or {}).get("pushed_at_source"))
    evidence.add("snapshot_complete", data.get("complete"))
    conforms(gateway, "snapshot", data, evidence)


def test_updated_since_bound_is_inclusive_and_filters_on_updated_at(
    gateway: Gateway, evidence: Evidence
) -> None:
    base = ["--repo", REPO, "--state", "all"]
    items = Forge(gateway).prs([*base, "--limit", "10"]).items
    bound = sorted(i.updated_at for i in items)[len(items) // 2]
    # The store's form of the bound is the form forgectl is asked with.
    assert STRICT_TS.fullmatch(bound)
    since = Forge(gateway).prs([*base, "--updated-since", bound, "--limit", "50"]).items
    assert since, "the bound's own item must still be listed"
    assert all(i.updated_at >= bound for i in since)
    assert any(i.updated_at == bound for i in since) or len(since) == 50
    evidence.add("updated_since_inclusive", True)


def test_host_wide_author_me_listing_and_the_equals_host_form(
    gateway: Gateway, evidence: Evidence
) -> None:
    who = gateway.call("forgectl", ["--json", "whoami", "--host=github.com"], check=False)
    login = None
    if who.exit_code == 0 and isinstance(who.data, dict) and who.data.get("hosts"):
        login = who.data["hosts"][0].get("login")
    if who.exit_code != 0 or login is None:
        pytest.skip("forgectl is not logged in to github.com (--author me needs a login)")
    data = raw(
        gateway, "prs", "--host", "github.com", "--author", "me", "--state", "all", "--limit", "5"
    )
    equal = raw(
        gateway, "prs", "--host=github.com", "--author=me", "--state", "all", "--limit", "5"
    )
    evidence.add("host_wide_items", len(data["items"]))
    evidence.add("equals_form_accepted", True)
    conforms(gateway, "prs", data, evidence)
    conforms(gateway, "prs", equal, evidence)


def test_whoami_shape_without_recording_the_login(gateway: Gateway, evidence: Evidence) -> None:
    data = raw(gateway, "whoami", "--host=github.com")  # asserts exit 0
    (host,) = data["hosts"]
    evidence.add("whoami_logged_in", host["login"] is not None)
    evidence.add("whoami_keys", sorted(host))
    conforms(gateway, "whoami", data, evidence)
