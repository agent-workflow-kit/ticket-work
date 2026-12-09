"""The ``start --auto`` scan loop (docs/interface.md, Start order step 2 and Claim release rules).

One run starts at most one ticket. It claims a candidate with ``next --claim``; when the start
order refuses that candidate permanently, the claim is released as the Claim release rules say
(done by ``Start``, which leaves the decision on ``Failure.decision``), the key goes on the run's
refused-key list and the run claims the next candidate with ``--query "key NOT IN (...)"``, so
every claim of one run is a distinct ticket. The gate (step 1) runs once, before the first claim.

Everything is bounded, because the loop claims real tickets:

* at most ``start.scan_limit`` claims per run, and never more than ``SCAN_CEILING`` whatever the
  configuration says (the refused-key list is then at most 19 keys, ticket-queue's query limit);
* no retry: a claim, a failure or a lease that is not a permanent refusal of one candidate ends
  the run (``Failure.decision.run_ends``, or no decision at all);
* a time budget (``TIME_BUDGET_SECONDS``) checked before each further claim;
* a candidate that ticket-queue returns although it is on the refused list ends the run.

An outcome that is not a permanent refusal ends the run with that outcome: a started ticket (exit
0), a pending start (exit 13: it counts as the run's one result, and its claim stays held), a
transient failure, a failure after a ticket write landed. A hook veto is a refusal and
continues. When no candidate was started the run exits 22: ``empty`` when nothing was refused,
``scan_exhausted`` (with ``refused``) otherwise.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Final

from .claims import MAX_REFUSED_KEYS
from .start import Failure, Services, Start, StartOutput, StartRequest
from .statedir import StateError

SCAN_CEILING: Final = MAX_REFUSED_KEYS + 1
TIME_BUDGET_SECONDS: Final = 600.0
REASON_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")

# replaced by tests
clock = time.monotonic


def refusal_reason(failure: Failure) -> str:
    """The closed-grammar reason of a refused candidate (``refused`` when it has none)."""
    for value in (failure.reason, failure.code):
        if isinstance(value, str) and REASON_RE.fullmatch(value):
            return value
    return "refused"


def exhausted(refused: list[dict[str, str]]) -> StartOutput:
    return StartOutput(
        22,
        {"nothing_to_start": True, "reason": "scan_exhausted", "refused": list(refused)},
        [
            "nothing to start (scan_exhausted)",
            *(f"  refused {item['key']}: {item['reason']}" for item in refused),
        ],
    )


def _after(action: Callable[[], None]) -> None:
    try:
        action()
    except StateError:
        pass  # the outbox is delivered again by a later command


def run(services: Services, request: StartRequest) -> StartOutput:
    """The scan loop. Raises ``Failure`` for the outcome that ends the run."""
    limit = max(1, min(int(services.config.data["start"]["scan_limit"]), SCAN_CEILING))
    deadline = clock() + TIME_BUDGET_SECONDS
    refused: list[dict[str, str]] = []
    for attempt in range(limit):
        if attempt > 0 and clock() > deadline:
            break
        step = replace(
            request,
            auto=True,
            refused_keys=tuple(item["key"] for item in refused),
            gated=attempt > 0,
        )
        start = Start(services, step)
        try:
            output = start.run()
        except Failure as exc:
            candidate = start.candidate
            decision = exc.decision
            if (
                candidate is None
                or decision is None
                or not decision.refused_key
                or decision.run_ends
                or candidate.key in step.refused_keys
            ):
                raise
            _after(exc.after_print)
            refused.append({"key": candidate.key, "reason": refusal_reason(exc)})
            continue
        if output.exit_code == 22 and output.data.get("reason") == "empty" and refused:
            _after(output.after_print)
            return exhausted(refused)
        return output
    return exhausted(refused)
