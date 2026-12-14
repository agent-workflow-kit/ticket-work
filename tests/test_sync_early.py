"""``sync --early``: the early trigger (docs/interface.md, Early trigger).

A hook of another tool starts ``sync --early``; it must do what cron's ``sync`` does, only sooner,
and a storm of triggers must cost at most one extra pass. The tests run the real command against
the fake siblings; the clock is ``durations.now`` (the throttle time is its Unix time).
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import entry, listing
from tests.fakes import FakeTools
from tests.helpers import validate_against
from tests.startfix import NOW, WORK_ID, StartEnv, make_env
from tests.storefix import add_item
from tests.test_sync import dump, run_sync
from ticket_work import durations, sync
from ticket_work.cli import main
from ticket_work.leases import Leases

EARLY = "--early"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    made = make_env(monkeypatch, fakes, tmp_path)
    fakes.respond("ticket-queue", "claims", payload=listing(entry("DEMO-2", holder=made.holder)))
    return made


def last_end(env: StartEnv) -> str | None:
    return env.store.meta("last_sync_end")


def at(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """The clock reads ``NOW`` plus ``seconds``."""
    monkeypatch.setattr(durations, "now", lambda: NOW + timedelta(seconds=seconds))


def count_passes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    passes: list[int] = []
    original = sync.Sync._pass  # pyright: ignore[reportPrivateUsage]

    def spy(self: sync.Sync, ps: Any) -> None:
        passes.append(1)
        original(self, ps)

    monkeypatch.setattr(sync.Sync, "_pass", spy)
    return passes


# --- the same outcome as cron --------------------------------------------------------------------


def test_an_early_run_does_what_a_cron_run_does(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cron_code, cron_out, _ = run_sync(env, capsys)
    after_cron = dump(env)
    at(monkeypatch, 3600)  # the throttle is open
    calls_before = len(env.fakes.calls())
    code, out, _ = run_sync(env, capsys, EARLY)
    assert code == cron_code == 0
    assert out.pop("throttled") is False
    cron_out["claims_released"] = out["claims_released"] = 0  # the first run released an orphan
    assert out == cron_out
    assert dump(env) == after_cron
    assert len(env.fakes.calls()) > calls_before  # it read the tools like any run


def test_an_early_run_takes_every_step_of_the_pass(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[str] = []
    for name in ("expiry", "repair", "claims", "agents", "jobs", "discovery", "read", "stale"):
        original = getattr(sync.Sync, f"_{name}")

        def spy(self: sync.Sync, ps: Any, original: Any = original, name: str = name) -> None:
            steps.append(name)
            original(self, ps)

        monkeypatch.setattr(sync.Sync, f"_{name}", spy)
    run_sync(env, capsys, EARLY)
    assert steps == ["expiry", "repair", "claims", "agents", "jobs", "discovery", "read", "stale"]


def test_a_plain_run_has_no_throttled_field(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = run_sync(env, capsys)
    assert "throttled" not in out


# --- the throttle --------------------------------------------------------------------------------


def test_a_full_run_stores_when_it_ended(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    assert last_end(env) is None
    run_sync(env, capsys)
    assert last_end(env) == str(NOW.timestamp())


def test_an_early_run_soon_after_a_run_is_throttled_and_touches_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_sync(env, capsys)
    stored = dump(env)
    stamp = last_end(env)
    calls = len(env.fakes.calls())
    passes = count_passes(monkeypatch)
    at(monkeypatch, 59)
    code, out, err = run_sync(env, capsys, EARLY)
    assert code == 0 and err == ""
    assert out["throttled"] is True and out["items"] == [] and out["rerun"] is False
    assert out["already_running"] is False and out["errors"] == []
    assert passes == [] and len(env.fakes.calls()) == calls
    assert dump(env) == stored and last_end(env) == stamp
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_the_throttle_opens_at_the_interval(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_sync(env, capsys)
    at(monkeypatch, 60)
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["throttled"] is False
    assert last_end(env) == str((NOW + timedelta(seconds=60)).timestamp())


def test_a_cron_run_is_never_throttled(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_sync(env, capsys)
    passes = count_passes(monkeypatch)
    run_sync(env, capsys)
    assert len(passes) == 1


def test_a_burst_of_triggers_after_a_run_costs_one_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    passes = count_passes(monkeypatch)
    results = [run_sync(env, capsys, EARLY)[1] for _ in range(25)]
    assert len(passes) == 1
    assert [r["throttled"] for r in results] == [False] + [True] * 24
    stamp = last_end(env)
    assert stamp is not None and float(stamp) == NOW.timestamp()


def test_triggers_while_a_run_is_going_cost_one_more_pass(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    passes: list[int] = []
    original = sync.Sync._pass  # pyright: ignore[reportPrivateUsage]
    answers: list[Any] = []

    def spy(self: sync.Sync, ps: Any) -> None:
        passes.append(1)
        if len(passes) <= 5:  # a trigger arrives during every pass, up to a cap
            for _ in range(30):
                answers.append(main(env.args("sync", EARLY, actor="auto:pr-watch")))
                capsys.readouterr()
        original(self, ps)

    monkeypatch.setattr(sync.Sync, "_pass", spy)
    code, out, _ = run_sync(env, capsys, EARLY)
    assert code == 0 and out["rerun"] is True
    assert len(passes) == 2  # the run and one repeat: a flag set in the repeat waits
    assert answers == [0] * 60


def test_a_trigger_that_finds_the_lease_held_asks_for_a_rerun_and_exits_zero(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    held = Leases(env.store).acquire_sync()
    assert held is not None
    code, out, _ = run_sync(env, capsys, EARLY)
    assert code == 0 and out["already_running"] is True and out["items"] == []
    assert "throttled" not in out or out["throttled"] is False
    assert env.fakes.calls() == []
    assert held.release_sync() is True


def test_a_trigger_during_the_throttle_does_not_bypass_the_lease(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lease decides first: a running ``sync`` is asked for a rerun even inside the window."""
    run_sync(env, capsys)
    at(monkeypatch, 5)
    held = Leases(env.store).acquire_sync()
    assert held is not None
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["already_running"] is True
    assert held.release_sync() is True


def test_only_a_full_run_counts_for_the_throttle(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_sync(env, capsys, "--dry-run")
    assert last_end(env) is None
    code = main(env.args("sync", "DEMO-2", actor="auto:cron"))
    capsys.readouterr()
    assert code == 10 and last_end(env) is None  # no such work item: no run
    passes = count_passes(monkeypatch)
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["throttled"] is False and len(passes) == 1


def test_a_run_that_failed_to_the_end_does_not_start_the_window(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: sync.Sync, ps: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(sync.Sync, "_expiry", boom)
    with pytest.raises(KeyboardInterrupt):
        main(env.args("sync", actor="auto:cron"))
    assert last_end(env) is None


@pytest.mark.parametrize("stored", ["", "abc", "nan", "inf", "-1e999", "1" * 400, "1e30"])
def test_an_unreadable_or_future_throttle_time_never_throttles(
    env: StartEnv, capsys: pytest.CaptureFixture[str], stored: str
) -> None:
    with env.store.transaction() as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'sync_rerun'", ("0",))
        conn.execute("INSERT INTO meta(key, value) VALUES ('last_sync_end', ?)", (stored,))
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["throttled"] is False


def test_a_zero_interval_turns_the_throttle_off(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = make_env(monkeypatch, fakes, tmp_path, extra="sync:\n  early_min_interval: 0s\n")
    fakes.respond("ticket-queue", "claims", payload=listing(entry("DEMO-2", holder=made.holder)))
    run_sync(made, capsys)
    _, out, _ = run_sync(made, capsys, EARLY)
    assert out["throttled"] is False


def test_a_longer_interval_widens_the_window(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = make_env(monkeypatch, fakes, tmp_path, extra="sync:\n  early_min_interval: 10m\n")
    fakes.respond("ticket-queue", "claims", payload=listing(entry("DEMO-2", holder=made.holder)))
    run_sync(made, capsys)
    at(monkeypatch, 599)
    assert run_sync(made, capsys, EARLY)[1]["throttled"] is True
    at(monkeypatch, 600)
    assert run_sync(made, capsys, EARLY)[1]["throttled"] is False


def test_a_request_that_arrives_while_the_throttle_ends_a_run_is_not_lost(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_sync(env, capsys)
    at(monkeypatch, 10)  # the window is closed
    passes = count_passes(monkeypatch)
    original = sync.Sync._throttled  # pyright: ignore[reportPrivateUsage]

    def throttled_after_a_request(self: sync.Sync) -> bool:
        answer = original(self)
        # another sync asks for a rerun while this trigger holds the lease
        assert main(env.args("sync", EARLY, actor="auto:pr-watch")) == 0
        capsys.readouterr()
        return answer

    monkeypatch.setattr(sync.Sync, "_throttled", throttled_after_a_request)
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["throttled"] is False and out["already_running"] is False
    assert len(passes) == 1
    assert env.store.meta("sync_rerun") == "0"


def test_a_throttled_run_with_no_request_runs_no_pass_and_leaves_the_flag_clear(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_sync(env, capsys)
    at(monkeypatch, 10)
    passes = count_passes(monkeypatch)
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["throttled"] is True and passes == []
    assert env.store.meta("sync_rerun") == "0"


def test_a_throttled_report_lists_no_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_item(env.store, WORK_ID, phase="working")
    env.store.conn.commit()
    run_sync(env, capsys)
    at(monkeypatch, 10)
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["throttled"] is True and out["items"] == []


def test_sync_for_one_item_does_not_start_the_window(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_item(env.store, WORK_ID, phase="working")
    env.store.conn.commit()
    main(env.args("sync", WORK_ID, actor="auto:cron"))
    capsys.readouterr()
    assert last_end(env) is None
    passes = count_passes(monkeypatch)
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["throttled"] is False and len(passes) == 1


def test_a_stored_time_a_little_in_the_future_never_throttles(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    at(monkeypatch, 0)
    with env.store.transaction() as conn:
        conn.execute("UPDATE meta SET value = '0' WHERE key = 'sync_rerun'")
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('last_sync_end', ?)",
            (str((NOW + timedelta(seconds=30)).timestamp()),),
        )
    _, out, _ = run_sync(env, capsys, EARLY)
    assert out["throttled"] is False


# --- refusals ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["sync", EARLY, "DEMO-2"],
        ["sync", "DEMO-2", EARLY],
        ["sync", EARLY, "--dry-run"],
    ],
)
def test_early_takes_no_key_and_no_dry_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    code = main(env.args(*argv, actor="auto:pr-watch"))
    err = json.loads(capsys.readouterr().err)
    assert code == 2 and err["error"]["reason"] == "invalid_combination"
    assert env.fakes.calls() == []


def test_early_refuses_a_human_actor(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_work import confirm

    def no_dialog(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a refused trigger opened the dialog")

    monkeypatch.setattr(confirm, "render_sync_dialog", no_dialog)
    code = main(env.args("sync", EARLY, actor="human:t"))
    err = json.loads(capsys.readouterr().err)
    assert code == 2 and err["error"]["reason"] == "invalid_combination"
    assert env.fakes.calls() == [] and last_end(env) is None


def test_the_other_commands_do_not_take_early(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(env.args("show", "DEMO-2", EARLY)) == 2
    assert "unrecognized arguments" in capsys.readouterr().err


# --- untrusted text ------------------------------------------------------------------------------


def test_the_hook_payload_on_stdin_is_never_read(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Hostile:
        def isatty(self) -> bool:  # the actor check asks, nothing else may touch it
            return False

        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"stdin was used: {name}")

    monkeypatch.setattr("sys.stdin", Hostile())
    code = main(env.args("sync", EARLY, "--quiet", actor="auto:pr-watch"))
    capsys.readouterr()
    assert code == 0 and last_end(env) is not None


def test_an_early_run_never_opens_the_confirmation_dialog(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_work import confirm

    def no_dialog(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a trigger opened the dialog")

    monkeypatch.setattr(confirm, "render_sync_dialog", no_dialog)
    code, out, _ = run_sync(env, capsys, EARLY)
    assert code == 0 and out["throttled"] is False


def test_the_report_fits_its_schema_when_throttled(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    run_sync(env, capsys)
    code = main(env.args("sync", EARLY, actor="auto:pr-watch"))
    out = json.loads(capsys.readouterr().out)
    validate_against("cli/sync.json", out)
    assert code == 0 and out["throttled"] is True


def test_the_text_report_names_a_throttled_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    run_sync(env, capsys)
    argv = ["--config", env.cfg, "--actor", "auto:pr-watch", "sync", EARLY]
    assert main(argv) == 0
    assert capsys.readouterr().out.strip() == "sync: 0 item(s), 0 error(s) (throttled)"


# --- the documented wiring -----------------------------------------------------------------------

REPO = Path(__file__).resolve().parent.parent
PINNED = REPO / "tests" / "sibling_schemas" / "pr-watch"


def documented_hook_config(
    path: str = "docs/interface.md", heading: str = "### Early trigger"
) -> dict[str, Any]:
    import re

    import yaml

    text = (REPO / path).read_text(encoding="utf-8")
    section = text.split(heading, 1)[1].split("\n### ", 1)[0]
    block = re.search(r"```yaml\n(.*?)```", section, re.S)
    assert block is not None
    return yaml.safe_load(block.group(1))


def test_the_pr_watch_pin_is_a_release_tag_and_a_commit() -> None:
    import re

    lines = (PINNED / "PIN").read_text(encoding="utf-8").split()
    assert re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", lines[0])
    assert re.fullmatch(r"[0-9a-f]{40}", lines[1])


def test_the_documented_hook_wiring_is_a_valid_pr_watch_config() -> None:
    from jsonschema import Draft202012Validator

    schema = json.loads((PINNED / "config.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    config = documented_hook_config()
    assert list(validator.iter_errors(config)) == []
    assert sorted(config["hooks"]) == ["on-closed", "on-merged"]
    for hooks in config["hooks"].values():
        for hook in hooks:
            assert hook["cmd"].split()[:3] == ["ticket-work", "sync", "--early"]
            assert hook["timeout"] <= 600


def test_the_readme_wiring_is_the_tested_wiring() -> None:
    readme = documented_hook_config("README.md", "### Early trigger from pr-watch")
    assert readme == documented_hook_config()


def test_the_pinned_schema_rejects_a_misspelled_wiring() -> None:
    from jsonschema import Draft202012Validator

    schema = json.loads((PINNED / "config.json").read_text(encoding="utf-8"))
    bad = {"hooks": {"on-merged": [{"command": "ticket-work sync --early"}]}}
    assert list(Draft202012Validator(schema).iter_errors(bad)) != []


def test_the_documented_command_parses_as_ticket_work_does() -> None:
    from ticket_work.cli import parse_arguments

    for hooks in documented_hook_config()["hooks"].values():
        words = hooks[0]["cmd"].split()[1:]
        parsed = parse_arguments(words)
        assert parsed.command == "sync" and parsed.early is True and parsed.key is None
