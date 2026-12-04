# Fake sibling binaries

The six fakes (ticketctl, ticket-queue, forgectl, agent-spawn, jobsctl, wtctl) share one engine, `fakecore.py`. `tests/fakes.py` writes a wrapper script per tool into a test directory, adds faults and reads the call log; the `fakes` fixture in `tests/conftest.py` puts them alone on the PATH.

## Pinned sibling schemas and samples

`tests/sibling_schemas/<tool>/` holds the `schemas/` files of the sibling release named in its `PIN` file (tag, then commit), limited to the commands ticket-work calls and the files they reference. `samples/<tool>/<schema stem>/<case>.json` holds the default answers. Samples of ticketctl, ticket-queue and forgectl are the siblings' own golden files at the pinned tag; the samples of agent-spawn, jobsctl and wtctl are adapted from their golden files or written by hand against the pinned schemas. Every sample and every answer a fake prints is validated against the pinned schema (`tests/test_sibling_schemas.py`, and exit 97 inside the fake).

To move a pin: copy the schemas of the new tag, refresh the samples, change `PINS` in `tests/test_sibling_schemas.py`, and fix what the tests report.

Schema drift is detected by the pin alone: the tests use no network, so a sibling release that changes its schemas is noticed only when someone moves the pin (the PIN file test checks that each holds a semver tag and a commit sha). Formats are checked with the installed `FORMAT_CHECKER` (date, email, ipv4, ipv6, regex, uuid); `date-time` and `uri`, which the pinned schemas use, need packages this project does not depend on and are not checked.

`ticket-queue validate` uses the sibling's pinned `schemas/cli/validate.json` and its golden files (`default` and `failed`) as samples.

## What the fakes model

- Argv grammar (`tables.py`): per command, the positionals, the flags that take a value, required and exclusive flags, and the write-only flags (`--dry-run`, `--yes`, ...); an unknown command or flag, or a combination the sibling refuses (`--yes` without `--expect-plan`, `sprint add` without `--sprint`, `locate --dry-run`, ...), exits 2 with the tool's usage envelope and is logged as a violation, so a test that did not mean to misuse the tool fails. `launch` and `resume` accept any other flag (claude-session pass-throughs).
- `--dry-run` answers the plan or dry-run shape of the sample set (`plan/<action>`, `claim/dry-run`, `add/dry-run`, `launch-dry-run/resume`, ...); only the flags before a `--` count.
- Arguments that select what is shown are applied before the answer is validated: `get --fields/--comments`, `snapshot --no-bodies`, `whoami --host`, `prs --state/--limit/--author`.
- `--result-file` of agent-spawn `launch`, `resume` and `wait` receives exactly the printed JSON, atomically, mode 0600.
- Error code, exit code and output shape go together (`tables.py`, from each sibling's Exit codes and Output by exit code): an impossible combination (`get` exit 10 with code `partial`, `next` empty with exit 0, forgectl `partial_results` as an envelope, `wait` done with exit 15, a refusal without a reason) is a violation (exit 97).
- `--version` and `--help` print `<tool> <semver>` (the pinned release) as plain text, exit 0, without `--json`, and are not logged.

## What the fakes do not model

- They are stateless: a `claim` does not make `claims` list the claim, a `transition` does not change `get`. A test sets the answer it needs with `respond`.
- Output is always JSON: a call without `--json` fails the test (exit 2 and a violation).
- Default answers are one fixed sample per command (or per dry-run); arguments not listed above (keys, sites, other filters) are recorded in the call log, never interpreted.
- Real tools take locks, read configuration and credentials, and print text without `--json`. The fakes do none of that. Their grammar covers the commands ticket-work calls, not every flag of every command.
