"""The checks of ``validate --probe``: they call the sibling tools (docs/interface.md, export, prune
and validate).

Only read-only calls are made: ``<tool> --version``, ``ticketctl whoami`` and ``sites resolve`` and
``sprints resolve``, ``wtctl locate`` (it may clone when wtctl's own ``auto_clone`` is on, and it
needs no audit attempt), ``forgectl whoami`` and ``ticket-queue validate`` (without its own
``--probe``, which can cost money). Every call goes through the gateway and is mapped with
``exits.map_lower``. Sibling output is untrusted: nothing of it is echoed except codes that match
a closed grammar and sanitized, bounded text, and a shape that does not fit is a note, never a
traceback. Nothing here can change an exit code beyond what ``map_lower`` says.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .config import Config
from .exits import CallContext, LowerOutcome, map_lower
from .gateway import INSTALL_COMMANDS, TOOLS, Gateway, LowerFailure, LowerResult
from .sanitize import sanitize_text

MAX_MESSAGE = 1024
# The minimum versions that the design pins. The other siblings' minimums are "pinned when
# implementation starts" (docs/interface.md, Dependencies), so they are null until then.
MINIMUM_VERSIONS: dict[str, str | None] = {
    "ticketctl": None,
    "ticket-queue": None,
    "forgectl": "0.52.0",
    "agent-spawn": None,
    "jobsctl": None,
    "wtctl": None,
}
# Bounds of what one run asks the siblings (config values are bounded by the schema, but a run
# must not make an unbounded number of calls).
MAX_REPOS_PER_BOARD = 64
MAX_PROJECTS_PER_BOARD = 8
MAX_HOSTS = 16
MAX_QUEUE_CHECKS = 16

_VERSION_RE = re.compile(
    r"(?:[A-Za-z][\w-]* )?v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})(?:[-+][\w.+-]{0,32})?"
)
_PROJECT_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# wtctl exits that start maps to ``repo_unresolved`` (docs/interface.md, Start order step 4).
_UNRESOLVED_EXITS = frozenset({10, 12, 20, 21})


@dataclass
class ProbeOutcome:
    """What the probe found: the ``tools`` list, the repositories resolved per board, and the
    problems and warnings (already in the shape of schemas/defs.json)."""

    tools: list[dict[str, Any]] = field(default_factory=lambda: [])
    repos_resolved: dict[str, int] = field(default_factory=lambda: {})
    problems: list[dict[str, Any]] = field(default_factory=lambda: [])
    warnings: list[dict[str, Any]] = field(default_factory=lambda: [])


def note(
    code: str, message: str, *, board: str | None = None, tool: str | None = None
) -> dict[str, Any]:
    """A problem or warning: the message is sanitized and bounded."""
    return {
        "code": code,
        "message": sanitize_text(message, limit=MAX_MESSAGE),
        "board": board,
        "tool": tool,
    }


def parse_version(text: str) -> tuple[int, int, int] | None:
    """The ``(major, minor, patch)`` in the first line of a ``--version`` output, or ``None``."""
    line = text.strip().splitlines()[0].strip() if text.strip() else ""
    match = _VERSION_RE.fullmatch(line) if len(line) <= 128 else None
    return None if match is None else (int(match[1]), int(match[2]), int(match[3]))


def _text(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def _lower_code(outcome: LowerOutcome) -> str:
    """The error code of an outcome, only when it fits the closed code grammar."""
    error = outcome.error or {}
    for key in ("lower_code", "code"):  # the lower tool's own code first
        code = error.get(key)
        if isinstance(code, str) and _CODE_RE.fullmatch(code):
            return code
    return "unknown"


def _described(outcome: LowerOutcome) -> str:
    return f"{outcome.kind}, exit {outcome.exit_code}, code {_lower_code(outcome)}"


class _Probe:
    def __init__(self, config: Config, gateway: Gateway) -> None:
        self.config = config
        self.gateway = gateway
        self.out = ProbeOutcome()
        self.found: dict[str, bool] = {}

    # --- calls ----------------------------------------------------------------------------------

    def _call(
        self, tool: str, args: list[str], *, locate: bool = False
    ) -> tuple[LowerResult, LowerOutcome] | LowerFailure:
        """One read-only call: the result and its mapping, or the failure the gateway raised
        (a missing tool, a timeout, oversized output)."""
        try:
            result = self.gateway.call(tool, args, check=False, unaudited_locate=locate)
        except LowerFailure as failure:
            return failure
        return result, map_lower(result, CallContext())

    def _skipped(self, tool: str) -> bool:
        return not self.found.get(tool, False)

    # --- tools ----------------------------------------------------------------------------------

    def tools(self) -> None:
        jobs_required = bool(self.config.get("jobs.enabled", True))
        for tool in TOOLS:
            minimum = MINIMUM_VERSIONS.get(tool)
            version: str | None = None
            found = True
            answer = self._call(tool, ["--version"])
            if isinstance(answer, LowerFailure):
                found = answer.code != "tool_missing"
                if not found:
                    self._missing(tool, jobs_required)
                else:
                    self._unknown_version(tool, f"the call failed ({answer.details.get('cause')})")
            else:
                result, _ = answer
                parsed = parse_version(result.stdout) if result.exit_code == 0 else None
                if parsed is None:
                    self._unknown_version(tool, "its --version output is not a version")
                else:
                    version = _text(parsed)
                    self._check_minimum(tool, parsed, minimum)
            self.found[tool] = found
            self.out.tools.append(
                {"name": tool, "found": found, "version": version, "minimum": minimum}
            )

    def _missing(self, tool: str, jobs_required: bool) -> None:
        message = (
            f"{tool} is not installed or not executable; install it with: "
            + (INSTALL_COMMANDS[tool])
        )
        if tool == "jobsctl" and not jobs_required:
            return  # optional unless jobs.enabled (start --auto needs it)
        self.out.problems.append(note("tool_missing", message, tool=tool))

    def _unknown_version(self, tool: str, why: str) -> None:
        if MINIMUM_VERSIONS.get(tool) is not None:
            self.out.warnings.append(
                note(
                    "tool_version_unknown",
                    f"the version of {tool} could not be read ({why}), so its minimum "
                    f"{MINIMUM_VERSIONS[tool]} was not checked",
                    tool=tool,
                )
            )

    def _check_minimum(self, tool: str, version: tuple[int, int, int], minimum: str | None) -> None:
        if minimum is None:
            return
        wanted = parse_version(minimum)
        if wanted is not None and version < wanted:
            self.out.problems.append(
                note(
                    "tool_too_old",
                    f"{tool} {_text(version)} is older than the minimum {minimum}; upgrade it "
                    f"with: {INSTALL_COMMANDS[tool]}",
                    tool=tool,
                )
            )

    # --- sites ----------------------------------------------------------------------------------

    def sites(self) -> None:
        if self._skipped("ticketctl"):
            return
        boards: dict[str, Any] = self.config.data["boards"]
        for name in sorted(boards):
            site = boards[name]["site"]
            answer = self._call("ticketctl", ["whoami", "--site", site, "--json"])
            if isinstance(answer, LowerFailure):
                self._failed(answer, "site_check_failed", f"ticketctl whoami --site {site}", name)
                continue
            result, outcome = answer
            data = result.data
            if not outcome.ok:
                self.out.problems.append(
                    note(
                        "site_unusable",
                        f"ticketctl whoami --site {site} failed ({_described(outcome)})",
                        board=name,
                        tool="ticketctl",
                    )
                )
            elif not (isinstance(data, dict) and isinstance(data.get("account_id"), str)):
                self.out.problems.append(
                    note(
                        "site_unusable",
                        f"ticketctl whoami --site {site} named no account",
                        board=name,
                        tool="ticketctl",
                    )
                )
            else:
                self._project_sites(name, site, boards[name])

    def _project_sites(self, name: str, site: str, board: dict[str, Any]) -> None:
        """A rule's ``match.project`` resolves (offline in ticketctl) to the site of its board."""
        projects: list[str] = []
        for rule in board["repos"]:
            project = rule["match"].get("project")
            if (
                isinstance(project, str)
                and _PROJECT_RE.fullmatch(project)
                and project not in projects
            ):
                projects.append(project)
        for project in projects[:MAX_PROJECTS_PER_BOARD]:
            answer = self._call("ticketctl", ["sites", "resolve", f"{project}-1", "--json"])
            if isinstance(answer, LowerFailure):
                self._failed(
                    answer, "site_check_failed", f"ticketctl sites resolve {project}", name
                )
                continue
            result, outcome = answer
            data = result.data
            resolved = data.get("site") if isinstance(data, dict) else None
            if not outcome.ok or not isinstance(resolved, str):
                self.out.warnings.append(
                    note(
                        "site_resolve_failed",
                        f"ticketctl could not resolve a site for project {project} "
                        f"({_described(outcome)})",
                        board=name,
                        tool="ticketctl",
                    )
                )
            elif resolved != site:
                self.out.warnings.append(
                    note(
                        "site_resolution_differs",
                        f"project {project} resolves to site "
                        f"{sanitize_text(resolved, limit=64)}, not to site {site} of this board",
                        board=name,
                        tool="ticketctl",
                    )
                )

    def _failed(self, failure: LowerFailure, code: str, what: str, board: str | None) -> None:
        """A call the gateway could not make or finish: a transient note, never a problem."""
        tool = failure.tool if failure.tool in TOOLS else None
        self.out.warnings.append(
            note(
                code,
                f"{what} could not be completed ({failure.code}: "
                f"{sanitize_text(str(failure.details.get('cause', '')), limit=64)})",
                board=board,
                tool=tool,
            )
        )

    # --- boards ---------------------------------------------------------------------------------

    def boards(self) -> list[str]:
        """Resolve every repository of every board with ``wtctl locate``; returns the hosts."""
        hosts: list[str] = []
        boards: dict[str, Any] = self.config.data["boards"]
        for name in sorted(boards):
            self.out.repos_resolved[name] = 0
            repos: list[str] = []
            for rule in boards[name]["repos"]:
                if rule["repo"] not in repos:
                    repos.append(rule["repo"])
            if self._skipped("wtctl"):
                continue
            for repo in repos[:MAX_REPOS_PER_BOARD]:
                if self._locate(name, repo):
                    self.out.repos_resolved[name] += 1
                    host = repo.split("/", 1)[0]
                    if host not in hosts:
                        hosts.append(host)
        return hosts

    def _locate(self, board: str, repo: str) -> bool:
        answer = self._call("wtctl", ["locate", repo, "--json"], locate=True)
        if isinstance(answer, LowerFailure):
            self._failed(answer, "repo_check_failed", f"wtctl locate {repo}", board)
            return False
        result, outcome = answer
        if outcome.ok:
            data = result.data
            if isinstance(data, dict) and isinstance(data.get("clone_path"), str):
                return True
            self.out.problems.append(
                note(
                    "repo_unresolved",
                    f"wtctl locate {repo} named no clone",
                    board=board,
                    tool="wtctl",
                )
            )
            return False
        if result.exit_code in _UNRESOLVED_EXITS:
            self.out.problems.append(
                note(
                    "repo_unresolved",
                    f"wtctl cannot resolve {repo} ({_described(outcome)})",
                    board=board,
                    tool="wtctl",
                )
            )
        else:
            self.out.warnings.append(
                note(
                    "repo_check_failed",
                    f"wtctl locate {repo} did not answer ({_described(outcome)})",
                    board=board,
                    tool="wtctl",
                )
            )
        return False

    # --- hosts ----------------------------------------------------------------------------------

    def hosts(self, hosts: list[str]) -> None:
        if self._skipped("forgectl"):
            return
        for host in hosts[:MAX_HOSTS]:
            answer = self._call("forgectl", ["whoami", f"--host={host}", "--json"])
            if isinstance(answer, LowerFailure):
                self._failed(answer, "host_login_unresolved", f"forgectl whoami {host}", None)
                continue
            result, outcome = answer
            clean_host = sanitize_text(host, limit=128)
            if not outcome.ok or not _has_login(result.data):
                self.out.warnings.append(
                    note(
                        "host_login_unresolved",
                        f"forgectl could not resolve the login on {clean_host}: "
                        "pull requests of that host cannot be linked "
                        f"({_described(outcome)})",
                        tool="forgectl",
                    )
                )

    # --- ticket-queue ---------------------------------------------------------------------------

    def queue(self) -> None:
        if self._skipped("ticket-queue"):
            return
        answer = self._call("ticket-queue", ["validate", "--json"])
        if isinstance(answer, LowerFailure):
            self._failed(answer, "ticket_queue_validate_failed", "ticket-queue validate", None)
            return
        result, _ = answer
        data = result.data
        # Exit 0, or exit 12 with a normal object when a check fails; anything else is a failure
        # of the call, not of a check.
        if result.exit_code not in (0, 12) or not isinstance(data, dict):
            self.out.warnings.append(
                note(
                    "ticket_queue_validate_failed",
                    f"ticket-queue validate gave no result (exit {result.exit_code})",
                    tool="ticket-queue",
                )
            )
            return
        checks = data.get("checks")
        failed = [
            c
            for c in (checks if isinstance(checks, list) else [])
            if isinstance(c, dict) and c.get("ok") is False
        ]
        for check in failed[:MAX_QUEUE_CHECKS]:
            name = check.get("name")
            message = check.get("message")
            label = sanitize_text(name, limit=128) if isinstance(name, str) else "?"
            text = f"ticket-queue check {label} failed"
            if isinstance(message, str):
                text += f": {sanitize_text(message, limit=512)}"
            self.out.warnings.append(note("ticket_queue_check_failed", text, tool="ticket-queue"))
        if data.get("ok") is False and not failed:
            self.out.warnings.append(
                note(
                    "ticket_queue_check_failed",
                    "ticket-queue validate reported a failure without naming a check",
                    tool="ticket-queue",
                )
            )

    # --- sprint board ---------------------------------------------------------------------------

    def sprint_boards(self) -> None:
        """A board whose ``started`` rule picks a sprint by ``open`` or ``next`` needs
        ``sprint_board`` when ticketctl finds several boards for the site."""
        if self._skipped("ticketctl"):
            return
        boards: dict[str, Any] = self.config.data["boards"]
        for name in sorted(boards):
            board = boards[name]
            started = board.get("status_map", {}).get("started", {})
            if board.get("sprint_board") or started.get("sprint") not in ("open", "next"):
                continue
            site = board["site"]
            answer = self._call(
                "ticketctl", ["sprints", "resolve", started["sprint"], "--site", site, "--json"]
            )
            if isinstance(answer, LowerFailure):
                continue
            result, outcome = answer
            lower = (result.error or {}).get("code")
            if not outcome.ok and lower == "ambiguous_board":
                self.out.warnings.append(
                    note(
                        "sprint_board_missing",
                        f"ticketctl finds several boards for site {site}: set "
                        f"boards.{name}.sprint_board",
                        board=name,
                        tool="ticketctl",
                    )
                )


def _has_login(data: Any) -> bool:
    """Whether a ``forgectl whoami`` object names at least one host with a login."""
    if not isinstance(data, dict):
        return False
    hosts = data.get("hosts")
    if not isinstance(hosts, list):
        return False
    return any(isinstance(h, dict) and isinstance(h.get("login"), str) for h in hosts)


def run_probe(config: Config, gateway: Gateway) -> ProbeOutcome:
    """Run every probe check; the order is fixed so the output is stable."""
    probe = _Probe(config, gateway)
    probe.tools()
    probe.sites()
    probe.hosts(probe.boards())
    probe.queue()
    probe.sprint_boards()
    return probe.out
