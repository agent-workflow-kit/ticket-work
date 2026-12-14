"""Fixtures of the start-order tests: a configuration with one board, the fake siblings primed with
the answers of a clean start, and runners (in process, and as a child process for crash tests)."""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import claim_answer, next_answer
from tests.fakes import FakeTools
from tests.helpers import isolated_env, validate_against
from ticket_work import durations
from ticket_work.cli import main
from ticket_work.statedir import state_dir_path
from ticket_work.store import Store

INSTANCE = "t"
SITE = "main"
KEY = "DEMO-2"
WORK_ID = f"{SITE}:{KEY}"
NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
SAMPLES = Path(__file__).parent / "fakebin" / "samples"
ME = "acct-0001"
SHA_T = "a" * 64
SHA_S = "b" * 64
SHA_T2 = "c" * 64

CONFIG = """\
instance: t
boards:
  main:
    site: main
    queue_board: zeta
{sprint_board_line}    trusted_authors: []
    repos:
      - {{match: {{}}, repo: host.example/org/repo, base: main}}
    status_map:
      started: {started}
{board_extra}{extra}"""
STARTED = "{to: In Progress, from: [To Do], assign: me, confirm: auto}"


def sample(rel: str) -> Any:
    return json.loads((SAMPLES / f"{rel}.json").read_text(encoding="utf-8"))


def ticket_doc(
    key: str = KEY, status: str = "To Do", assignee: str | None = None, **over: Any
) -> dict[str, Any]:
    ticket = copy.deepcopy(sample("ticketctl/get/single")["tickets"][0])
    ticket.update(
        {
            "key": key,
            "title": "Fix the login page",
            "status": {"category": "new", "name": status},
            "assignee": None if assignee is None else {"account_id": assignee, "display_name": "A"},
            "incomplete": [],
            "sprints": [],
            "labels": [],
            "estimate": 3,
        }
    )
    ticket.update(over)
    return {"errors": [], "tickets": [ticket]}


def plan_doc(
    action: str, steps: list[dict[str, Any]], sha: str, *, key: str = KEY
) -> dict[str, Any]:
    base = copy.deepcopy(sample("ticketctl/plan/transition"))
    base.update({"action": action, "steps": steps, "plan_sha256": sha, "key": key, "site": SITE})
    base["changes"] = (
        []
        if not steps
        else [
            {
                "name": "status",
                "from": {"category": "new", "name": "To Do"},
                "to": {"category": "indeterminate", "name": "In Progress"},
            }
        ]
        if action == "transition"
        else [{"name": "sprints", "from": [], "to": ["7: Sprint 7"]}]
    )
    return base


TRANSITION_STEPS = [
    {"kind": "assign", "account": "me"},
    {"kind": "transition", "transition_id": "31", "to": "In Progress"},
]
SPRINT_STEPS = [{"kind": "sprint_add", "sprint": "7"}]


def result_doc(action: str, *, result: str = "ok", key: str = KEY) -> dict[str, Any]:
    base = copy.deepcopy(sample("ticketctl/transition/ok"))
    base.update({"action": action, "key": key, "result": result, "changed": result == "ok"})
    if result == "unchanged":
        base["steps"] = []
    return base


@dataclass
class StartEnv:
    fakes: FakeTools
    tmp_path: Path
    cfg: str
    store: Store
    holder: str
    state_dir: Path
    extra_args: list[str] = field(default_factory=lambda: [])
    hooks: list[str] = field(default_factory=lambda: [])

    # --- fakes -------------------------------------------------------------------------------

    def prime(
        self,
        *,
        sprint: bool = False,
        key: str = KEY,
        ticket: dict[str, Any] | None = None,
        claim_renewed: bool = False,
    ) -> None:
        f = self.fakes
        f.respond("ticketctl", "whoami", payload={**sample("ticketctl/whoami/provider")})
        f.respond("ticketctl", "get", payload=ticket or ticket_doc(key))
        f.respond(
            "ticket-queue",
            "claim",
            payload=claim_answer(key, holder=self.holder, renewed=claim_renewed),
            argv_has=("--holder", self.holder),
        )
        f.respond(
            "ticketctl",
            "transition",
            payload=plan_doc("transition", TRANSITION_STEPS, SHA_T),
            argv_has=("--dry-run",),
        )
        f.respond("ticketctl", "transition", payload=result_doc("transition"), argv_has=("--yes",))
        if sprint:
            f.respond(
                "ticketctl",
                "sprint add",
                payload=plan_doc("sprint_add", SPRINT_STEPS, SHA_S),
                argv_has=("--dry-run",),
            )
            f.respond(
                "ticketctl", "sprint add", payload=result_doc("sprint_add"), argv_has=("--yes",)
            )

    def next_claims(self, key: str = KEY) -> None:
        self.fakes.respond("ticket-queue", "next", payload=next_answer(key, holder=self.holder))

    # --- runs --------------------------------------------------------------------------------

    def customize(self, monkeypatch: pytest.MonkeyPatch, **over: Any) -> None:
        """Replace parts of the services of the next starts (a terminal, the confirmation policy,
        the restorer, the foreground runner)."""
        from ticket_work import cli

        original = cli.build_start_services

        def build(args: Any, context: Any, **kwargs: Any) -> Any:
            services = original(args, context, **kwargs)
            for name, value in over.items():
                setattr(services, name, value)
            return services

        monkeypatch.setattr(cli, "build_start_services", build)

    def args(self, *args: str, actor: str = "human:t") -> list[str]:
        return ["--json", "--config", self.cfg, "--actor", actor, *self.extra_args, *args]

    def start(
        self,
        capsys: pytest.CaptureFixture[str],
        *args: str,
        actor: str = "human:t",
        schema: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        code = main(self.args("start", *args, actor=actor))
        captured = capsys.readouterr()
        out = json.loads(captured.out or captured.err)
        if schema:
            validate_against("cli/error.json" if "error" in out else "cli/start.json", out)
        return code, out

    def child(
        self, *args: str, actor: str = "human:t", timeout: float = 90
    ) -> subprocess.CompletedProcess[str]:
        """The same invocation as a child process with the crash fault armed."""
        env = {
            **isolated_env(self.tmp_path),
            "PATH": str(self.fakes.bin),
            "TICKET_WORK_INSTANCE": INSTANCE,
            **self.fakes.child_env(),
        }
        return subprocess.run(
            [sys.executable, "-m", "ticket_work", *self.args("start", *args, actor=actor)],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def run_api(
        self,
        request: Any,
        *,
        actor: str = "human:t",
        tty: bool = False,
        **over: Any,
    ) -> Any:
        """Run ``Start`` directly (no CLI) with services built the way the CLI builds them, and
        return its ``StartOutput`` or the ``Failure`` it raised; ``after_print`` has run."""
        from ticket_work.config import load_config
        from ticket_work.gateway import Gateway
        from ticket_work.hooks import Hooks
        from ticket_work.start import Failure, Start, new_services

        config = load_config(self.cfg)
        gateway = Gateway.from_config(config.data)
        hooks = Hooks(gateway, config.data, cli_hooks=self.hooks, state_dir=self.state_dir)
        store = Store.open(INSTANCE)
        try:
            services = new_services(
                config=config,
                gateway=gateway,
                hooks=hooks,
                actor=actor,
                tty=tty,
                state_dir=self.state_dir,
                store=store,
                decision_ids=[],
                executable=("/usr/bin/ticket-work",),
            )
            for name, value in over.items():
                setattr(services, name, value)
            try:
                output = Start(services, request).run()
            except Failure as exc:
                exc.after_print()
                return exc
            output.after_print()
            return output
        finally:
            store.close()

    # --- state -------------------------------------------------------------------------------

    def row(self, work_id: str = WORK_ID) -> dict[str, Any] | None:
        cur = self.store.conn.execute("SELECT * FROM work_items WHERE id = ?", (work_id,))
        found = cur.fetchone()
        if found is None:
            return None
        return dict(zip([d[0] for d in cur.description], found, strict=True))

    def pending(self, work_id: str = WORK_ID) -> list[dict[str, Any]]:
        cur = self.store.conn.execute("SELECT * FROM pending WHERE work_id = ?", (work_id,))
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    def outbox(self) -> list[tuple[str, dict[str, Any]]]:
        rows = self.store.conn.execute("SELECT hook, payload FROM outbox ORDER BY seq").fetchall()
        return [(h, json.loads(p)) for h, p in rows]

    def audit(self) -> list[dict[str, Any]]:
        path = self.state_dir / "audit.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def calls(self, tool: str, *command: str) -> list[Any]:
        return [c for c in self.fakes.calls(tool) if c.command == command]


def make_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    *,
    started: str = STARTED,
    extra: str = "",
    board_extra: str = "",
    sprint_board: str | None = "sb",
) -> StartEnv:
    monkeypatch.setenv("TICKET_WORK_INSTANCE", INSTANCE)
    monkeypatch.setattr(durations, "now", lambda: NOW)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        CONFIG.format(
            started=started,
            extra=extra,
            board_extra=board_extra,
            sprint_board_line="" if sprint_board is None else f"    sprint_board: {sprint_board}\n",
        ),
        encoding="utf-8",
    )
    store = Store.open(INSTANCE)
    env = StartEnv(fakes, tmp_path, str(cfg), store, store.holder, state_dir_path())
    return env


def job_for(
    argv: tuple[str, ...], *, job_id: str = "jb-existing", status: str = "queued"
) -> dict[str, Any]:
    """The jobsctl job object that ``add`` with ``argv`` creates (for an existing-job answer)."""
    flags: dict[str, list[str]] = {}
    i = 1
    while i < len(argv) and argv[i] != "--":
        name = argv[i]
        if name in ("--dry-run", "--json"):
            i += 1
            continue
        flags.setdefault(name, []).append(argv[i + 1])
        i += 2
    command = list(argv[argv.index("--") + 1 :])
    job = copy.deepcopy(sample("jobsctl/add/default")["job"])
    job.update(
        {
            "id": job_id,
            "status": status,
            "queue": flags["--queue"][0],
            "unique_key": flags["--unique-key"][0],
            "cwd": flags["--cwd"][0],
            "argv": command,
            "labels": flags["--label"],
            "pass_env": flags.get("--pass-env", []),
            "env": dict(e.split("=", 1) for e in flags.get("--env", [])),
            "effective": {"timeout": None, "max_retries": 0, "kill_grace": 120},
            "overrides": {"timeout": "none", "max_retries": 0, "kill_grace": 120},
        }
    )
    return job


def add_answer(
    job: dict[str, Any] | None, *, created: bool, dry_run: bool = False
) -> dict[str, Any]:
    return {
        "created": created,
        "queue_created": False,
        "dry_run": dry_run,
        "waited": False,
        "warnings": [],
        "job": job,
    }


def normalized(out: dict[str, Any]) -> str:
    """A printed result with the random parts (attempt ids, the store id, pending ids) fixed."""
    text = json.dumps(out, indent=2, sort_keys=True)
    text = re.sub(r"at-[a-z2-7]{16}", "at-XXXXXXXXXXXXXXXX", text)
    text = re.sub(r"ticket-work:t:[a-z2-7]{26}", "ticket-work:t:STOREID", text)
    text = re.sub(r"pd-[a-z2-7]{8}", "pd-XXXXXXXX", text)
    return text + "\n"


def golden(name: str, out: dict[str, Any]) -> None:
    from tests.helpers import assert_golden

    assert_golden(f"start/{name}.json", normalized(out))


def install_outbox_spy(
    monkeypatch: pytest.MonkeyPatch, sink: list[tuple[str, dict[str, Any]]] | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """Record every ``(hook, payload)`` the start order enqueues in this process (delivered rows
    are deleted, so the table cannot say how many were written)."""
    from ticket_work import outbox

    seen: list[tuple[str, dict[str, Any]]] = [] if sink is None else sink
    real = outbox.enqueue

    def spy(conn: Any, hook: str, payload: Any, **kwargs: Any) -> Any:
        seen.append((hook, json.loads(json.dumps(payload))))
        return real(conn, hook, payload, **kwargs)

    monkeypatch.setattr(outbox, "enqueue", spy)
    return seen
