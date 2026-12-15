"""The captured actions of ``browse``: the argument vectors, the checks of what the human types, the
dialog built from a command's own ``--dry-run --json`` answer and the result line (docs/design/
browse-tui.md, A-1, A-2, A-5; decisions BT-1 to BT-3, BT-8, BT-10, BT-17).

No Textual, no process and no clock (BT-10): the model asks this module for the vector and the
dialog, a runner (``children.py``, through the gateway) runs it. The set of commands is closed here
and in a test (B-1). The only values that reach a vector are a work id of the grammar, a pull
request reference normalized by the command's own grammar, the actor and fixed words (B-4); the
answer of ``U`` travels on stdin. Everything drawn comes back through the sanitizer.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, cast

from .. import linking, readside
from ..sanitize import sanitize_text
from . import panel as panels

ALLOWED_COMMANDS: Final = (
    "start",
    "resume",
    "sync",
    "stop",
    "confirm",
    "reject",
    "link",
    "unlink",
    "prune",
)  # B-1: the whole set the TUI may ever run
CAPTURED_COMMANDS: Final = ("resume", "sync", "link", "unlink", "prune")  # stage 6
TERMINAL_COMMANDS: Final = ("sync", "start", "resume", "stop", "confirm", "reject")  # stage 7
CHILD_SECONDS: Final = 120.0  # A-5: the bound on one child
OUTPUT_CAP: Final = 1024 * 1024  # A-5: bytes read per stream
MAX_ANSWER_BYTES: Final = 64 * 1024  # the answer of ``U`` (the command's own limit)
MAX_REF_CHARS: Final = 512
TEXT_CAP: Final = 300  # one shown line of a command's text
DIALOG_LINES: Final = 40  # the most lines of a plan or an error that a dialog carries
EARLY_Y_SECONDS: Final = 0.3  # a ``y`` sooner than this after the dialog opened is dropped

# a work id of schemas/defs.json; one that starts with ``-`` is safe because every vector puts the
# id after ``--`` or inside ``--item=ID`` (B-4)
_WORK_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_ACTOR = re.compile(r"(human|auto):[A-Za-z0-9._@-]{1,64}")
_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}")

_KINDS: Final = {
    "link": "link",
    "unlink": "unlink",
    "prune": "prune",
    "resume": "resume",
    "preview": "sync",
}

# A-1: the tools each command contacts, one fixed table (B-5); the words name them in a dialog
_TOOLS: Final = {
    "link": "forgectl (the pull request and your account) and agent-spawn (the pr label)",
    "unlink": "agent-spawn (the pr label)",
    "prune": "no other tool (the local store only)",
    "resume": "agent-spawn, jobsctl and ticket-queue",
    "preview": (
        "ticketctl, ticket-queue, agent-spawn, jobsctl, wtctl and forgectl, as configured "
        "(reads only: a dry run)"
    ),
}


@dataclass(frozen=True)
class Forward:
    """What every child is given: the actor the preflight resolved (BT-17) and the invocation's own
    ``--config``, ``--decision-id`` and ``--verbose``/``--quiet``."""

    actor: str
    config_path: str | None = None
    decision_ids: tuple[str, ...] = ()
    verbose: bool = False
    quiet: bool = False


@dataclass(frozen=True)
class Spec:
    """One command to run: ``kind`` is ``link``, ``unlink``, ``prune``, ``resume`` (with the answer
    on stdin) or ``preview`` (``sync --dry-run``, the one live read). ``arg`` is the normalized pull
    request reference of ``link`` and ``unlink``."""

    kind: str
    work_id: str
    arg: str | None = None
    dry_run: bool = False
    answer: str | None = None

    @property
    def command(self) -> str:
        try:
            return _KINDS[self.kind]
        except KeyError:
            raise ValueError(f"unknown action kind {self.kind!r}") from None

    @property
    def writes(self) -> bool:
        """Whether the child can change anything (everything but a dry run and the preview)."""
        return not self.dry_run and self.kind != "preview"

    @property
    def stdin(self) -> str | None:
        return self.answer


def work_id_ok(value: object) -> bool:
    return isinstance(value, str) and _WORK_ID.fullmatch(value) is not None


def ticket_key_ok(work_id: str) -> bool:
    """Whether ``link`` and ``unlink`` can take this work id: the commands read it as a ticket key
    (``KEY`` or ``site:KEY``) and fail on anything else, so the TUI refuses before a child runs."""
    try:
        readside.parse_typed_key(work_id)
    except readside.CommandError:
        return False
    return True


def _flag(name: str, value: str) -> str:
    return f"{name}={value}"  # one word: a value is never read as a flag of its own


def argv(spec: Spec, forward: Forward) -> list[str]:
    """The arguments after ``ticket-work`` (the gateway adds the interpreter): the forwarded flags,
    the actor, ``--json``, ``--dry-run`` for a dry run, the command and its words. Raises
    ``ValueError`` for anything outside the closed set or any value that is not of its grammar."""
    command = spec.command
    if command not in ALLOWED_COMMANDS:
        raise ValueError(f"{command!r} is not a command the browse runs")
    if command not in CAPTURED_COMMANDS:
        raise ValueError(f"{command!r} is not a captured command")
    if not work_id_ok(spec.work_id):
        raise ValueError("the work id is not of the work id grammar")
    if not _ACTOR.fullmatch(forward.actor):
        raise ValueError("the actor is not of the actor grammar")
    if spec.kind == "preview" and not spec.dry_run:
        raise ValueError("the preview is a dry run")
    out: list[str] = []
    if forward.config_path is not None:
        out.append(_flag("--config", forward.config_path))
    out += [_flag("--decision-id", i) for i in forward.decision_ids]
    if forward.verbose:
        out.append("--verbose")
    if forward.quiet:
        out.append("--quiet")
    out += [_flag("--actor", forward.actor), "--json"]
    if spec.dry_run:
        out.append("--dry-run")
    out.append(command)
    if spec.kind in ("link", "unlink"):
        if spec.arg is None or linking.normalize_ref(spec.arg) != spec.arg:
            raise ValueError("the pull request reference is not a normalized reference")
        out += ["--", spec.work_id, spec.arg]
    elif spec.kind == "prune":
        out.append(_flag("--item", spec.work_id))
    elif spec.kind == "resume":
        if spec.answer is None or check_answer(spec.answer) is not None:
            raise ValueError("the answer is not acceptable")
        out += [_flag("--prompt-file", "-"), "--", spec.work_id]
    else:
        out += ["--", spec.work_id]
    return out


def contacted(spec: Spec) -> str:
    """The tools the command contacts, as words for a dialog (B-5)."""
    return _TOOLS[spec.kind]


def command_line(spec: Spec, forward: Forward) -> str:
    """The command line as the human would type it: ``ticket-work`` and the words of the very
    vector that runs (the globals and ``--`` included; the answer text is never part of it)."""
    words = ["ticket-work", *argv(spec, forward)]
    return sanitize_text(" ".join(words), limit=TEXT_CAP)


# --- terminal children (stage 7, A-4) ----------------------------------------------------------

_PENDING_ID = re.compile(r"pd-[a-z2-7]{8}")
_TERMINAL_COMMAND: Final = {
    "sync": "sync",
    "restart": "start",
    "resume": "resume",
    "stop": "stop",
    "confirm": "confirm",
    "reject": "reject",
}
# A-1: the tools each terminal command contacts, one fixed table (B-5)
_TERMINAL_TOOLS: Final = {
    "sync": "ticketctl, ticket-queue, agent-spawn, jobsctl, wtctl and forgectl, as configured",
    "restart": "ticketctl, ticket-queue, agent-spawn, jobsctl, wtctl and forgectl, as configured",
    "resume": "agent-spawn, jobsctl and ticket-queue",
    "stop": "agent-spawn, jobsctl, ticket-queue and ticketctl",
    "confirm": "the tools of the record's write",
    "reject": "the tools of the record's write",
}
PAUSE_PROMPT: Final = "press enter to return"


@dataclass(frozen=True)
class TerminalSpec:
    """One command that runs on the human's terminal with the screen suspended. ``kind``: ``sync``,
    ``restart`` (``start KEY``), ``resume`` (no answer), ``stop``, ``confirm`` or ``reject``;
    ``pending_id`` is the record of ``confirm`` and ``reject``."""

    kind: str
    work_id: str
    pending_id: str | None = None

    @property
    def command(self) -> str:
        try:
            return _TERMINAL_COMMAND[self.kind]
        except KeyError:
            raise ValueError(f"unknown terminal action {self.kind!r}") from None


def pending_id_ok(value: object) -> bool:
    return isinstance(value, str) and _PENDING_ID.fullmatch(value) is not None


def terminal_argv(spec: TerminalSpec, forward: Forward) -> list[str]:
    """The arguments after ``ticket-work`` of a terminal child: the forwarded flags, the actor and
    the command with its one id after ``--``. Never ``--json`` (the command talks to the human),
    never ``--dry-run``, ``--yes`` or an override: the command asks its own question (B-3).
    Raises ``ValueError`` for anything outside the closed set or of another grammar."""
    command = spec.command
    if command not in ALLOWED_COMMANDS or command not in TERMINAL_COMMANDS:
        raise ValueError(f"{command!r} is not a terminal command the browse runs")
    if not _ACTOR.fullmatch(forward.actor):
        raise ValueError("the actor is not of the actor grammar")
    if spec.kind in ("confirm", "reject"):
        if spec.pending_id is None or _PENDING_ID.fullmatch(spec.pending_id) is None:
            raise ValueError("the pending id is not of the pending id grammar")
        target = spec.pending_id
    else:
        if spec.pending_id is not None:
            raise ValueError("this command takes no pending id")
        if not work_id_ok(spec.work_id):
            raise ValueError("the work id is not of the work id grammar")
        target = spec.work_id
    out: list[str] = []
    if forward.config_path is not None:
        out.append(_flag("--config", forward.config_path))
    out += [_flag("--decision-id", i) for i in forward.decision_ids]
    if forward.verbose:
        out.append("--verbose")
    if forward.quiet:
        out.append("--quiet")
    out += [_flag("--actor", forward.actor), command, "--", target]
    return out


def terminal_label(spec: TerminalSpec) -> str:
    """The fixed word the pause line and the status line name the command with."""
    return spec.command


def terminal_contacts(spec: TerminalSpec) -> str:
    return _TERMINAL_TOOLS[spec.kind]


def terminal_notice(spec: TerminalSpec, forward: Forward) -> str:
    """The one line shown before the child starts (A-2): the command as typed and the tools."""
    words = ["ticket-work", *terminal_argv(spec, forward)]
    line = sanitize_text(" ".join(words), limit=TEXT_CAP)
    return f"running `{line}` in the terminal; contacts {terminal_contacts(spec)}"


@dataclass(frozen=True)
class TerminalOutcome:
    """What a terminal child did. ``exit_code`` is None when it was killed by ``term_signal`` or
    never started (``start_error`` names the exception class). ``interrupted`` is the signal that
    ended the browse itself while the child ran, or ``SIGHUP`` for a hangup of the terminal that the
    gateway found (the child's group was stopped; the screen ends with 128 plus it)."""

    exit_code: int | None
    term_signal: int | None = None
    interrupted: int | None = None
    start_error: str | None = None


def terminal_result_line(spec: TerminalSpec, outcome: TerminalOutcome) -> str:
    """The status line after a terminal child: the command and its exit, and the tools it
    contacted (the reason of a failure is not known here, which is why the command's own words
    stay on the terminal above)."""
    subject = _text(spec.pending_id or spec.work_id, 80)
    if outcome.start_error is not None:
        return f"{spec.command} {subject}: the command could not be started"[:TEXT_CAP]
    if outcome.term_signal is not None:
        what = f"killed by signal {outcome.term_signal}"
    else:
        what = f"exited {outcome.exit_code}"
    return f"{spec.command} {subject} {what}; contacted {terminal_contacts(spec)}"[:TEXT_CAP]


# --- what the human types ----------------------------------------------------------------------


def check_pr(text: str) -> tuple[str | None, str | None]:
    """The pull request reference typed for ``l``: ``(normalized, None)`` when the command's own
    grammar accepts it, else ``(None, why)``. At most 512 characters, no control or format
    character, no leading ``-``; the vector gets the normalized form."""
    typed = text.strip(" ")
    if not typed:
        return None, "type a pull request URL or host/project#N"
    if len(typed) > MAX_REF_CHARS:
        return None, f"longer than {MAX_REF_CHARS} characters"
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in typed):
        return None, "contains a control or format character"
    if typed.startswith("-"):
        return None, "must not start with -"
    ref = linking.normalize_ref(typed)
    if ref is None or ref.startswith("-"):
        return None, "not a pull request URL or host/project#N"
    return ref, None


def check_answer(text: str) -> str | None:
    """Why the answer of ``U`` cannot be sent, or ``None``: non-blank, at most 64 KiB, UTF-8, no
    NUL (the command's own rules, checked here so a dry run is not needed)."""
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        return "not UTF-8 text"
    if len(raw) > MAX_ANSWER_BYTES:
        return "longer than 64 KiB"
    if "\x00" in text:
        return "holds a NUL character"
    if not text.strip():
        return "the answer is empty"
    return None


# --- outcomes ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """What a child did. ``exit_code`` is None when it was stopped (a bound or a cancel) or never
    started (``start_error`` names the exception class). The text is raw: only the envelope parsed
    from it, and only through the sanitizer, is ever shown."""

    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    too_large: bool = False
    cancelled: bool = False
    start_error: str | None = None


def _envelope(outcome: Outcome) -> dict[str, Any] | None:
    """The JSON object on stdout, or None."""
    try:
        data = json.loads(outcome.stdout) if outcome.stdout.strip() else None
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _text(value: object, limit: int = TEXT_CAP) -> str:
    return sanitize_text(value if isinstance(value, str) else "", limit=limit)


def _error_of(data: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    error = data.get("error") if data is not None else None
    return error if isinstance(error, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _stopped(outcome: Outcome) -> str | None:
    """The sentence for a child that did not finish by itself."""
    if outcome.start_error is not None:
        return "the command could not be started"
    if outcome.timed_out:
        return f"timed out after {CHILD_SECONDS:g} seconds; the command was stopped"
    if outcome.too_large:
        return "the command wrote too much output and was stopped"
    if outcome.cancelled:
        return "cancelled; the command was stopped"
    return None


def _failure(outcome: Outcome) -> str:
    """One line for a command that ended with a failure: the envelope's own reason and message,
    or a sanitized excerpt of stderr when it printed none."""
    code = outcome.exit_code
    if code == 13:
        return "waiting for confirmation: c on this item"
    error = _error_of(_envelope(outcome))
    if error is not None:
        reason = error.get("reason")
        shown = reason if isinstance(reason, str) and _REASON.fullmatch(reason) else None
        kind = error.get("code")
        name = kind if isinstance(kind, str) and _CODE.fullmatch(kind) else "error"
        message = _text(error.get("message"))
        if code == 20:
            return f"refused ({shown or name}): {message}"
        return f"exited {code} ({name}{'/' + shown if shown else ''}): {message}"
    excerpt = _text(outcome.stderr.strip().splitlines()[-1] if outcome.stderr.strip() else "", 200)
    return f"exited {code}" + (f": {excerpt}" if excerpt else "")


def result_line(spec: Spec, outcome: Outcome) -> str:
    """The status line after a write: built from the parsed envelope and the exit code, never from
    raw output (A-5). A write that was stopped part-way may have changed the item."""
    subject = _text(spec.work_id, 80)
    stopped = _stopped(outcome)
    if stopped is not None:
        if spec.writes and outcome.start_error is None:
            stopped += "; the item may have changed and the list was re-read"
        return f"{spec.command} {subject}: {stopped}"[:TEXT_CAP]
    if outcome.exit_code != 0:
        return f"{spec.command} {subject}: {_failure(outcome)}"[:TEXT_CAP]
    data = _envelope(outcome) or {}
    changed = data.get("changed")
    if spec.kind == "link":
        word = "already linked (no change)" if changed is False else "linked"
        return f"{spec.command} {subject}: {word} {_text(spec.arg, 120)}"[:TEXT_CAP]
    if spec.kind == "unlink":
        word = "no such link (no change)" if changed is False else "unlinked"
        return f"{spec.command} {subject}: {word} {_text(spec.arg, 120)}"[:TEXT_CAP]
    if spec.kind == "prune":
        return f"{spec.command} {subject}: pruned"[:TEXT_CAP]
    if spec.kind == "resume":
        return f"{spec.command} {subject}: resumed with your answer"[:TEXT_CAP]
    return f"{spec.command} {subject}: exited 0"[:TEXT_CAP]


# --- dialogs -----------------------------------------------------------------------------------


@dataclass
class Dialog:
    """The open dialog or text box. ``kind``: ``box`` (a text box: ``l``, ``U``), ``pick`` (``L``),
    ``check`` (a dry run is in flight), ``confirm`` (the plan, ``y`` runs ``run``), ``refused``
    and ``info`` (read only, ``escape`` closes), ``run`` (a write is in flight). ``opened_at`` is
    the clock reading when ``confirm`` was shown (the 300 ms rule)."""

    kind: str
    title: str
    lines: list[str] = field(default_factory=lambda: [])
    run: Spec | None = None
    purpose: str = ""
    note: str = ""
    opened_at: float = 0.0
    subject: str = ""
    choices: list[str] = field(default_factory=lambda: [])
    line: panels.Line | None = None
    dry: Spec | None = None  # the dry run a ``check`` dialog waits for
    clip: tuple[int, int] = (0, 0)  # the lines [start, end) that may be cut to fit a small screen


def _refusal_lines(spec: Spec, outcome: Outcome) -> list[str]:
    stopped = _stopped(outcome)
    if stopped is not None:
        text = f"the check did not finish: {stopped}"
        if outcome.start_error is not None:
            text += f" ({_text(outcome.start_error, 60)})"
        return [text]
    code = outcome.exit_code
    if code == 0:
        data = _envelope(outcome)
        if data is None:
            return ["the command printed no JSON answer"]
        if data.get("dry_run") is not True:
            return ["the answer is not a dry run, so nothing was run for real"]
        return ["the dry run's answer has an unexpected shape"]
    return [f"{spec.command} {_failure(outcome)}"]


def _count(n: object, singular: str, plural: str | None = None) -> str:
    number = n if isinstance(n, int) and not isinstance(n, bool) else 0
    return f"{number} {singular if number == 1 else (plural or singular + 's')}"


def _objects(value: object, limit: int) -> list[Mapping[str, Any]]:
    """The first ``limit`` members of a JSON array that are objects (anything else is skipped)."""
    if not isinstance(value, list):
        return []
    found: list[Mapping[str, Any]] = []
    for member in cast("list[Any]", value):
        if isinstance(member, dict):
            found.append(cast("Mapping[str, Any]", member))
        if len(found) >= limit:
            break
    return found


def _object(value: object) -> Mapping[str, Any] | None:
    return cast("Mapping[str, Any]", value) if isinstance(value, dict) else None


def _is_str(value: object) -> bool:
    return isinstance(value, str)


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _shaped(data: Mapping[str, Any], required: Mapping[str, Callable[[object], bool]]) -> bool:
    """Whether every key the schema requires is there with a value of the wanted type."""
    return all(key in data and check(data[key]) for key, check in required.items())


_LINK_KEYS: Final[dict[str, Callable[[object], bool]]] = {
    "pr": _is_str,
    "repo": _is_str,
    "tier": _is_str,
    "state": _is_str,
}
_PRUNE_COUNTS: Final[dict[str, Callable[[object], bool]]] = dict.fromkeys(
    ("work_items", "links", "pending_resolved", "pending_expired"), _is_count
)


def _plan_lines(spec: Spec, data: Mapping[str, Any]) -> list[str] | None:
    """What the dry run says the command would do (None: an answer that lacks what the command's
    schema requires, or holds it with another type)."""
    out: list[str] = []
    if spec.kind == "link":
        link = _object(data.get("link"))
        if link is None or not _shaped(link, _LINK_KEYS):
            return None
        shape = {"work": _is_str, "changed": _is_bool, "promoted": _is_bool}
        if not _shaped(data, shape) or not isinstance(data.get("applied"), list):
            return None
        out.append(f"pull request: {_text(link.get('pr'), 200)} in {_text(link.get('repo'), 200)}")
        out.append(f"tier {_text(link.get('tier'), 40)}, state {_text(link.get('state'), 40)}")
        if data.get("promoted") is True:
            out.append("a candidate link is promoted")
        out.append(
            "nothing to change: it is linked already"
            if data.get("changed") is False
            else "the link is recorded (tier manual) and the pr label is added to the agent"
        )
    elif spec.kind == "unlink":
        shape = {"work": _is_str, "changed": _is_bool, "ignored": _is_bool}
        pr_id = data.get("pr_id", 0)
        if not _shaped(data, shape) or not (pr_id is None or isinstance(pr_id, str)):
            return None
        out.append(f"pull request: {_text(spec.arg, 200)} (id {_text(pr_id, 80)})")
        out.append(
            "nothing to change: there is no such link"
            if data.get("changed") is False
            else "the link is removed and the pull request is ignored for this item"
        )
    elif spec.kind == "prune":
        counts = _object(data.get("removed"))
        if counts is None or not _shaped(counts, _PRUNE_COUNTS):
            return None
        if not _is_count(data.get("skipped")) or not isinstance(data.get("warnings"), list):
            return None
        out.append(
            "would delete "
            + _count(counts.get("work_items"), "work item")
            + ", "
            + _count(counts.get("links"), "link")
            + ", "
            + _count(counts.get("pending_resolved"), "resolved record")
            + " and "
            + _count(counts.get("pending_expired"), "expired record")
        )
        skipped = data.get("skipped")
        if isinstance(skipped, int) and skipped:
            out.append(f"the item is kept: {_count(skipped, 'item')} skipped")
        for warning in _objects(data.get("warnings"), 20):
            code, message = _text(warning.get("code"), 40), _text(warning.get("message"), 200)
            out.append(f"warning {code}: {message}")
    return out


def _preview_lines(data: Mapping[str, Any]) -> list[str] | None:
    if not isinstance(data.get("items"), list) or not isinstance(data.get("errors"), list):
        return None
    out: list[str] = []
    for item in _objects(data.get("items"), 20):
        events = item.get("would_events")
        names = ", ".join(_text(e, 40) for e in events[:16]) if isinstance(events, list) else ""
        out.append(
            f"{_text(item.get('id'), 80)} [{_text(item.get('phase'), 20)}]: "
            f"would evaluate {names or 'no event'}"
        )
        for failure in _objects(item.get("errors"), 10):
            out.append(f"  {_text(failure.get('step'), 20)}: {_text(failure.get('message'), 200)}")
    for failure in _objects(data.get("errors"), 10):
        out.append(f"error {_text(failure.get('step'), 20)}: {_text(failure.get('message'), 200)}")
    return out or ["no event would be evaluated"]


_NO_FORWARD: Final = Forward(actor="human:unknown")  # only for a caller with no run context


def dialog_for(
    spec: Spec, subject: str, outcome: Outcome, forward: Forward | None = None
) -> Dialog:
    """The dialog built from the answer of a dry run (``spec`` is the dry spec): a plan with ``y``
    (``confirm``), a refusal with no ``y`` (``refused``) or, for the preview, information
    (``info``). ``subject`` is the item's id, phase and title, already sanitized."""
    title = f"ticket-work browse - {spec.command}"
    head = [subject]
    if outcome.exit_code == 0 and not _stopped(outcome):
        data = _envelope(outcome)
        if data is not None and data.get("dry_run") is True:
            plan = _preview_lines(data) if spec.kind == "preview" else _plan_lines(spec, data)
            if plan is not None:
                lines = [*head, *plan[:DIALOG_LINES], f"contacts: {contacted(spec)}"]
                if spec.kind == "preview":
                    return Dialog(
                        "info",
                        title,
                        [*lines, "escape closes"],
                        subject=subject,
                        clip=(1, 1 + len(plan[:DIALOG_LINES])),
                    )
                write = Spec(spec.kind, spec.work_id, spec.arg)
                lines = [
                    *head,
                    f"command: {command_line(write, forward or _NO_FORWARD)}",
                    *plan[:DIALOG_LINES],
                    f"contacts: {contacted(write)}",
                    "y runs it   n or escape cancels",
                ]
                return Dialog(
                    "confirm",
                    title,
                    lines,
                    run=write,
                    subject=subject,
                    clip=(2, 2 + len(plan[:DIALOG_LINES])),
                )
    reason = _refusal_lines(spec, outcome)
    lines = [*head, "refused:", *reason[:DIALOG_LINES], "escape closes"]
    return Dialog(
        "refused", title, lines, subject=subject, clip=(2, 2 + len(reason[:DIALOG_LINES]))
    )
