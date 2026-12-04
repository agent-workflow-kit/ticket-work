# Fake sibling binaries

The six fakes (ticketctl, ticket-queue, forgectl, agent-spawn, jobsctl, wtctl) share one engine, `fakecore.py`. `tests/fakes.py` writes a wrapper script per tool into a test directory, adds faults and reads the call log; the `fakes` fixture in `tests/conftest.py` puts them alone on the PATH.

## Pinned sibling schemas and samples

`tests/sibling_schemas/<tool>/` holds the `schemas/` files of the sibling release named in its `PIN` file (tag, then commit), limited to the commands ticket-work calls and the files they reference. `samples/<tool>/<schema stem>/<case>.json` holds the default answers. Samples of ticketctl, ticket-queue and forgectl are the siblings' own golden files at the pinned tag; the samples of agent-spawn, jobsctl and wtctl are adapted from their golden files or written by hand against the pinned schemas. Every sample and every answer a fake prints is validated against the pinned schema (`tests/test_sibling_schemas.py`, and exit 97 inside the fake).

To move a pin: copy the schemas of the new tag, refresh the samples, change `PINS` in `tests/test_sibling_schemas.py`, and fix what the tests report.

## What the fakes do not model

- They are stateless: a `claim` does not make `claims` list the claim, a `transition` does not change `get`. A test sets the answer it needs with `respond`.
- Output is always JSON: a call without `--json` fails the test (exit 2 and a violation).
- Default answers are one fixed sample per command; arguments (keys, sites, filters) are recorded in the call log, never interpreted.
- Real tools validate their arguments, take locks, read configuration and credentials, and print text without `--json`. The fakes do none of that.
