"""The checks of ``validate --probe``: they call the sibling tools (docs/interface.md, export, prune
and validate).

Only read-only calls are made: ``<tool> --version``, ``ticketctl whoami``, ``sites resolve
--project`` and ``sprints resolve``, ``wtctl locate`` (it may clone when wtctl's own
``auto_clone`` is on, and it needs no audit attempt), ``forgectl whoami`` and ``ticket-queue
validate`` (without its own ``--probe``, which can cost money). Every call goes through the
gateway and is mapped with ``exits.map_lower``. Sibling output is untrusted: nothing of it is
echoed except codes that match a closed grammar and sanitized, bounded text, and a shape that does
not fit is a note, never a traceback. Nothing here can change an exit code beyond what
``map_lower`` says.

A config value is never sent as an option: a repository id that starts with ``-`` is not sent
(wtctl documents no ``--`` separator) and is a warning. After a call to a tool fails to finish
(timeout, spawn failure, oversized output) the tool's remaining calls are skipped, with one
warning naming how many; what the size limits leave unchecked is reported as ``probe_truncated``.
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
    "ticketctl": "0.39.0",  # ``--dry-run --run-hooks`` (``sites resolve --project`` needs 0.32.0)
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
MAX_BOARD_ID_LENGTH = 128  # schemas/cli/validate.json, boards[].sprint_board.board

_VERSION_RE = re.compile(
    r"(?:[A-Za-z][\w-]* )?v?([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})([-+][\w.+-]{0,32})?",
    re.ASCII,
)
_PROJECT_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# wtctl exits that start maps to ``repo_unresolved`` (docs/interface.md, Start order step 4).
_UNRESOLVED_EXITS = frozenset({10, 12, 20, 21})


@dataclass
class ProbeOutcome:
    """What the probe found: the ``tools`` list, the repositories resolved per board, the sprint
    board ticketctl derived for each board that has none configured, and the problems and
    warnings (already in the shape of schemas/defs.json)."""

    tools: list[dict[str, Any]] = field(default_factory=lambda: [])
    repos_resolved: dict[str, int] = field(default_factory=lambda: {})
    sprint_boards: dict[str, str] = field(default_factory=lambda: {})  # board name -> board id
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


def _parse(text: str) -> tuple[tuple[int, int, int], bool] | None:
    """``((major, minor, patch), is_prerelease)`` of the first line of a ``--version`` output."""
    line = text.strip().splitlines()[0].strip() if text.strip() else ""
    match = _VERSION_RE.fullmatch(line) if len(line) <= 128 else None
    if match is None:
        return None
    suffix = match[4] or ""
    return (int(match[1]), int(match[2]), int(match[3])), suffix.startswith("-")


def parse_version(text: str) -> tuple[int, int, int] | None:
    """The ``(major, minor, patch)`` in the first line of a ``--version`` output, or ``None``."""
    parsed = _parse(text)
    return None if parsed is None else parsed[0]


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


def _described(result: LowerResult, outcome: LowerOutcome) -> str:
    """The mapped kind, the sibling's own exit code and its closed-grammar error code."""
    return (
        f"{outcome.kind}, sibling exit {result.exit_code}, ticket-work exit "
        f"{outcome.exit_code}, code {_lower_code(outcome)}"
    )


class _Probe:
    def __init__(self, config: Config, gateway: Gateway) -> None:
        self.config = config
        self.gateway = gateway
        self.out = ProbeOutcome()
        self.found: dict[str, bool] = {}
        self.dead: set[str] = set()  # tools with a call that failed to finish
        self.skipped: dict[str, int] = {}
        self.too_old: set[str] = set()  # tools below their minimum: no calls that need it

    # --- calls ----------------------------------------------------------------------------------

    def _call(
        self, tool: str, args: list[str], *, locate: bool = False
    ) -> tuple[LowerResult, LowerOutcome] | LowerFailure | None:
        """One read-only call: the result and its mapping, the failure the gateway raised (a
        missing tool, a timeout, oversized output), or ``None`` when the call was not made because
        an earlier call to the tool failed to finish (the budget: one failure per tool)."""
        if tool in self.dead:
            self.skipped[tool] = self.skipped.get(tool, 0) + 1
            return None
        try:
            result = self.gateway.call(tool, args, check=False, unaudited_locate=locate)
        except LowerFailure as failure:
            self.dead.add(tool)
            return failure
        return result, map_lower(result, CallContext())

    def _truncated(self, count: int, what: str, *, board: str | None, tool: str | None) -> None:
        if count > 0:
            self.out.warnings.append(
                note("probe_truncated", f"{count} {what} were not checked", board=board, tool=tool)
            )

    def finish(self) -> None:
        for tool in TOOLS:
            count = self.skipped.get(tool, 0)
            if count:
                self.out.warnings.append(
                    note(
                        "probe_calls_skipped",
                        f"{count} further call(s) to {tool} were not made after a call to it "
                        "failed to finish",
                        tool=tool,
                    )
                )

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
            elif answer is not None:
                result, _ = answer
                parsed = _parse(result.stdout) if result.exit_code == 0 else None
                if result.exit_code != 0:
                    self._unknown_version(tool, f"--version exited with {result.exit_code}")
                elif parsed is None:
                    self._unknown_version(tool, "its --version output is not a version")
                else:
                    version = _text(parsed[0])
                    self._check_minimum(tool, parsed[0], parsed[1], minimum)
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
        minimum = MINIMUM_VERSIONS.get(tool)
        tail = (
            f"so its minimum {minimum} was not checked"
            if minimum is not None
            else "(no minimum is pinned for it)"
        )
        self.out.warnings.append(
            note(
                "tool_version_unknown",
                f"the version of {tool} could not be read ({why}), {tail}",
                tool=tool,
            )
        )

    def _check_minimum(
        self, tool: str, version: tuple[int, int, int], prerelease: bool, minimum: str | None
    ) -> None:
        """A pre-release of the minimum's own core version is older than the minimum (semver)."""
        if minimum is None:
            return
        wanted = parse_version(minimum)
        if wanted is not None and (version < wanted or (version == wanted and prerelease)):
            self.too_old.add(tool)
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
            if answer is None:
                continue
            if isinstance(answer, LowerFailure):
                self._failed(answer, "site_check_failed", f"ticketctl whoami --site {site}", name)
                continue
            result, outcome = answer
            data = result.data
            if not outcome.ok:
                self.out.problems.append(
                    note(
                        "site_unusable",
                        f"ticketctl whoami --site {site} failed ({_described(result, outcome)})",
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

    @staticmethod
    def _projects(board: dict[str, Any]) -> tuple[list[str], int]:
        """The distinct ``match.project`` values of a board's rules that are safe to send, and
        how many distinct values are not (they are never sent: a value is not an option)."""
        projects: list[str] = []
        unsafe: set[str] = set()
        for rule in board["repos"]:
            project = rule["match"].get("project")
            if not isinstance(project, str):
                continue
            if not _PROJECT_RE.fullmatch(project):
                unsafe.add(project)
            elif project not in projects:
                projects.append(project)
        return projects, len(unsafe)

    def _project_sites(self, name: str, site: str, board: dict[str, Any]) -> None:
        """A rule's ``match.project`` resolves (offline in ticketctl) to the site of its board:
        ``sites resolve --project P`` (ticketctl 0.32.0)."""
        if "ticketctl" in self.too_old:
            return  # tool_too_old is already the problem; no extra site_resolve_failed noise
        projects, unsafe = self._projects(board)
        self._truncated(
            unsafe + max(0, len(projects) - MAX_PROJECTS_PER_BOARD),
            "projects of the rules (not a project key, or beyond the limit of "
            f"{MAX_PROJECTS_PER_BOARD})",
            board=name,
            tool="ticketctl",
        )
        for project in projects[:MAX_PROJECTS_PER_BOARD]:
            answer = self._call("ticketctl", ["sites", "resolve", "--project", project, "--json"])
            if answer is None:
                continue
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
                        f"({_described(result, outcome)})",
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
            self._truncated(
                len(repos) - MAX_REPOS_PER_BOARD,
                f"repositories (beyond the limit of {MAX_REPOS_PER_BOARD})",
                board=name,
                tool="wtctl",
            )
            for repo in repos[:MAX_REPOS_PER_BOARD]:
                if self._locate(name, repo):
                    self.out.repos_resolved[name] += 1
                    host = repo.split("/", 1)[0]
                    if host not in hosts:
                        hosts.append(host)
        return hosts

    def _locate(self, board: str, repo: str) -> bool:
        if repo.startswith("-"):
            # wtctl documents no ``--`` separator, so an id that looks like an option is not sent.
            self.out.warnings.append(
                note(
                    "repo_check_failed",
                    f"repository id {sanitize_text(repo, limit=64)} starts with '-' and was not "
                    "sent to wtctl",
                    board=board,
                    tool="wtctl",
                )
            )
            return False
        answer = self._call("wtctl", ["locate", repo, "--json"], locate=True)
        if answer is None:
            return False
        if isinstance(answer, LowerFailure):
            self._failed(answer, "repo_check_failed", f"wtctl locate {repo}", board)
            return False
        result, outcome = answer
        if outcome.ok:
            data = result.data
            clone = data.get("clone_path") if isinstance(data, dict) else None
            if isinstance(clone, str) and clone:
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
                    f"wtctl cannot resolve {repo} ({_described(result, outcome)})",
                    board=board,
                    tool="wtctl",
                )
            )
        else:
            self.out.warnings.append(
                note(
                    "repo_check_failed",
                    f"wtctl locate {repo} did not answer ({_described(result, outcome)})",
                    board=board,
                    tool="wtctl",
                )
            )
        return False

    # --- hosts ----------------------------------------------------------------------------------

    def hosts(self, hosts: list[str]) -> None:
        if self._skipped("forgectl"):
            return
        self._truncated(
            len(hosts) - MAX_HOSTS,
            f"hosts (beyond the limit of {MAX_HOSTS})",
            board=None,
            tool="forgectl",
        )
        for host in hosts[:MAX_HOSTS]:
            answer = self._call("forgectl", ["whoami", f"--host={host}", "--json"])
            if answer is None:
                continue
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
                        f"({_described(result, outcome)})",
                        tool="forgectl",
                    )
                )

    # --- ticket-queue ---------------------------------------------------------------------------

    def queue(self) -> None:
        if self._skipped("ticket-queue"):
            return
        answer = self._call("ticket-queue", ["validate", "--json"])
        if answer is None:
            return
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
            if isinstance(c, dict) and c.get("ok") is not True  # missing or odd counts as failed
        ]
        self._truncated(
            len(failed) - MAX_QUEUE_CHECKS,
            f"failed ticket-queue checks (beyond the limit of {MAX_QUEUE_CHECKS})",
            board=None,
            tool="ticket-queue",
        )
        for check in failed[:MAX_QUEUE_CHECKS]:
            name = check.get("name")
            message = check.get("message")
            label = sanitize_text(name, limit=128) if isinstance(name, str) else "?"
            text = f"ticket-queue check {label} failed"
            if isinstance(message, str):
                text += f": {sanitize_text(message, limit=512)}"
            self.out.warnings.append(note("ticket_queue_check_failed", text, tool="ticket-queue"))
        if not failed and (result.exit_code == 12 or data.get("ok") is False):
            self.out.warnings.append(
                note(
                    "ticket_queue_check_failed",
                    "ticket-queue validate reported a failure without naming a check",
                    tool="ticket-queue",
                )
            )

    # --- sprint board ---------------------------------------------------------------------------

    def sprint_boards(self) -> None:
        """A board whose ``started`` rule picks a sprint by ``open`` or ``next`` and has no
        ``sprint_board`` is asked once: the origin board of the sprint ticketctl picked is
        reported, and a board it cannot derive is a warning that names ``sprint_board`` (a
        configured value always wins and is never asked)."""
        if self._skipped("ticketctl") or "ticketctl" in self.too_old:
            return
        boards: dict[str, Any] = self.config.data["boards"]
        for name in sorted(boards):
            board = boards[name]
            started = board.get("status_map", {}).get("started", {})
            if board.get("sprint_board") or started.get("sprint") not in ("open", "next"):
                continue
            site = board["site"]
            projects, _ = self._projects(board)
            args = ["sprints", "resolve", started["sprint"], "--site", site]
            if projects:
                args += ["--project", projects[0]]
            answer = self._call("ticketctl", [*args, "--json"])
            if answer is None:
                continue
            if isinstance(answer, LowerFailure):
                self._failed(answer, "sprint_board_check_failed", "ticketctl sprints resolve", name)
                continue
            result, outcome = answer
            if outcome.ok:
                self._discovered(name, result.data)
                continue
            self._board_failure(name, site, result)

    def _check_failed(self, name: str, text: str) -> None:
        self.out.warnings.append(
            note(
                "sprint_board_check_failed",
                f"{text}: set boards.{name}.sprint_board to the board id to report it",
                board=name,
                tool="ticketctl",
            )
        )

    def _discovered(self, name: str, data: Any) -> None:
        """The origin board of the sprint ``sprints resolve`` printed (``sprint.board``, an
        integer; it is the board the sprint belongs to, not necessarily the board queried)."""
        sprint = data.get("sprint") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType]
        found = sprint.get("board") if isinstance(sprint, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(found, int) and not isinstance(found, bool) and found >= 0:
            text = str(found)
            if len(text) <= MAX_BOARD_ID_LENGTH:  # the payload schema bounds the value
                self.out.sprint_boards[name] = text
                return
        self._check_failed(name, "ticketctl sprints resolve printed no usable board")

    def _board_failure(self, name: str, site: str, result: LowerResult) -> None:
        """The failures of the board derivation, each by ticketctl's own code and reason (exit 21
        ``ambiguous_board``, exit 2 ``usage`` with reason ``missing_option``, exit 10 ``not_found``
        with ``details.option: board`` and exit 12 ``lookup_incomplete``); any other failure (a
        sprint that is not found or ambiguous, a provider error) is
        ``sprint_board_check_failed``."""
        error = result.error or {}
        lower = error.get("code")
        reason = error.get("reason")
        details = error.get("details")
        option = details.get("option") if isinstance(details, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        key = f"boards.{name}.sprint_board"
        if result.exit_code == 21 and lower == "ambiguous_board":
            code, text = (
                "sprint_board_missing",
                f"ticketctl finds several boards for site {site}: set {key} to the board id",
            )
        elif result.exit_code == 2 and lower == "usage" and reason == "missing_option":
            code, text = (
                "sprint_board_missing",
                "validate cannot derive a board for the first match.project (or a board without "
                "a match.project); start derives the board from the ticket's own project and may "
                f"still work, set {key} to the board id to be sure",
            )
        elif result.exit_code == 10 and lower == "not_found" and option == "board":
            code, text = (
                "sprint_board_not_found",
                f"ticketctl finds no board for site {site}: set {key} to the board id",
            )
        elif result.exit_code == 12 and lower == "lookup_incomplete":
            code, text = (
                "sprint_board_lookup_incomplete",
                "ticketctl's board or sprint lookup was cut off (it is not retried): set "
                f"{key} to the board id or use a numeric started.sprint",
            )
        else:
            self._check_failed(name, f"ticketctl sprints resolve failed (exit {result.exit_code})")
            return
        self.out.warnings.append(note(code, text, board=name, tool="ticketctl"))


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
    probe.finish()
    return probe.out
