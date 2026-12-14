# The live suite

The `live` tests run the real sibling tools against real hosts. They are deselected by default (`addopts` has `-m 'not live'`) and fail when `CI` is set, so they never run in CI. They live in `tests/live/`, one file per area.

## Limits

- Real hosts are only read: `forgectl prs`, `show`, `snapshot --no-bodies` and `whoami` against one public repository, plus the host-wide `prs --author me` and `whoami` calls that read the user's own listing and login through forgectl's credentials (only counts and key names are recorded, never a login, repository name or title), and `git ls-remote --heads` of public repositories. No ticket, claim, pull request, label, comment or push is ever written.
- A check that needs a write runs only against a throwaway project the owner names (`TICKET_WORK_LIVE_THROWAWAY_CONFIG` and `TICKET_WORK_LIVE_THROWAWAY_KEY`), and confirms with `TICKET_WORK_LIVE_THROWAWAY=yes` (`start --yes` writes to the tracker and launches a billed agent); without all three it is skipped as "needs a throwaway project, not run". The test asserts that `start` exits 0 and prints a result object with `work`, `claim` and `job`.
- The agent run is one tiny headless `implement` run on `claude-haiku-5-5`, capped at 3 turns and 180 seconds, in a throwaway git repository under the system temp directory (no remote). It is billed (a few cents at most) and runs at most once per suite run. It runs with an allowlisted environment (PATH, HOME, LANG, TERM, TMPDIR, `SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, the proxy variables in upper and lower case, `XDG_*`, `ANTHROPIC_*`, `CLAUDE_*`; no `GH_TOKEN`, `GITHUB_TOKEN` or `GITLAB_TOKEN`) and the real HOME, because claude-session authenticates through the user's own claude login there; only the git commands of the stub use a private HOME.
- A tool that is not installed skips its tests with the reason; the suite never installs or authenticates anything. A test never prints or records a login, token, credential URL or ticket text.
- Every program a test starts through the suite's runner (all sibling and git calls, and the gateway's calls) runs in its own process group and is stopped by that group id only, also on an interrupt; the runner never signals by name or pattern. Failure messages and `live-results.json` carry the first line of an assertion text (which may include public values such as branch names), exit codes, error codes and schema paths, never tool output, stderr or ticket text (`make live` also passes `--tb=no`).

## Running

```text
make live
```

This runs `pytest tests/live -m live` under a 4 GiB memory cap (`systemd-run --user --scope -p MemoryMax=4G -p MemorySwapMax=0`) and a 900 second limit. Without systemd, run the same pytest command under `(ulimit -v 8000000; timeout 900 ...)`.

Each test ends as `PASS`, `FAIL` or `SKIP` and prints one `LIVE <outcome> <test id>` line. The run also writes `live-results.json` (git-ignored; the path can be set with `TICKET_WORK_LIVE_RESULTS`) with the outcome, reason, duration and evidence of every test. Copy the outcome of a run into the table below and into the live-verification checklist (issue 4).

## What is covered

| File | Tests |
|---|---|
| `test_forgectl_live.py` | forgectl version, `prs` listing (schema, parser, timestamps, `is_fork`), a missing repository, `show` (ref echo, exit 10), `snapshot --no-bodies` (idle signal), `--updated-since`, the host-wide `--author me` form and the `--host=H` form, `whoami` |
| `test_keys_live.py` | the key matcher and the branch grammar against about 1700 real branch names (public repositories through `git ls-remote` and forgectl head refs) |
| `test_runner_offline.py` | offline checks of the runner (redacted repr, process-group cleanup on an interrupt, span splicing); no network, no sibling |
| `test_tools_live.py` | the `--version` of the six siblings, the headless haiku stub through claude-session, the job command end to end on a throwaway project |

## Results

First run, 2026-12-14, Linux (WSL), Python 3.13: forgectl 0.56.0, ticketctl 0.42.2, the other siblings and claude-session not installed. 13 passed, 7 skipped, 0 failed, about 95 seconds, no billed agent run.

| Check | Outcome | Evidence |
|---|---|---|
| forgectl `--version` parses | PASS | `forgectl 0.56.0` |
| ticketctl `--version` parses | PASS | `ticketctl 0.42.2` |
| `prs --repo` listing fits the pinned schema and the parser | PASS | 30 items, `complete: false` at the limit |
| Timestamps are `YYYY-MM-DDTHH:MM:SSZ` | PASS | asserted for every `created_at` and `updated_at` of 30 items |
| `head.is_fork` in list items | recorded | `true`, `false` and `null` all occurred on that day (public data, not asserted) |
| A missing repository (A7) | PASS | asserted: exit 0, `items: []`, `complete: true` |
| `show` echoes the requested ref and `pr_id`; fits the schema | PASS | GitHub only |
| `show` of a missing pull request | PASS | exit 10 |
| `snapshot --no-bodies` carries an activity time | PASS | `head.pushed_at` is present, with `pushed_at_source: commit_date` |
| `snapshot --no-bodies` fits the pinned schema | SKIP | the pin is v0.57.0, the installed forgectl is 0.56.0; its reviews lack `minimized`, which the pinned no-bodies review requires |
| `prs --updated-since` | PASS | the bound is inclusive and every item is at or after it |
| Host-wide `prs --host H --author me --state all` and the `--host=H` form | PASS | 5 items, schema fits |
| `whoami --host=github.com` | PASS | exit 0 asserted; logged in (recorded); keys `backend host id login me me_matches_login scopes token_source` |
| Real branch names fit the branch grammar | PASS | 0 of 1769 names outside the grammar |
| Whole-token key matching on real names | PASS | 519 key-shaped tokens matched as whole tokens, none inside a longer token |
| agent-spawn, jobsctl, ticket-queue, wtctl `--version` | SKIP | not installed |
| Headless haiku stub through claude-session | SKIP | claude-session not installed |
| Job command end to end | SKIP | needs a throwaway project, not run |

The 2026-12-14 run (13 passed, 7 skipped, 20 tests) predates the review-round-1 fixes (new assertions, offline runner tests, the allowlisted environment), so rows marked asserted were observed in that run but are only asserted from the next run on.

The `snapshot --no-bodies` activity-time row and its schema check are one pytest test, so the `13 passed` count above counts tests, not rows. A forgectl prerelease of the pin parses as the pin itself, so it fails the schema check rather than skipping.

Manual read-only probes during the same session: `forgectl whoami --host gitlab.com` answers exit 0 with `login: null` and `token_source: none`; `forgectl prs --repo gitlab.com/<public project>` answers exit 12 `auth_required` (no credential), so GitLab discovery was not verified.
