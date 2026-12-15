# ticket-work

Own the lifecycle of a worked ticket: claim it, apply the board's start changes after a confirmation, launch an implement agent in its own worktree, link the agent's pull requests to the ticket, apply a per-board status map as they move, and tear the work down after the merge.

## Status

Pre-1.0. The commands below are implemented; the interface can still change in a `feat` release that names the break. The normative rules are in [`docs/interface.md`](docs/interface.md); where this README and the interface differ, the interface wins.

## Layer

L3 (workflow). A skill-wrapper tool for the `implement-ticket` slot. It works standalone at a terminal and from cron.

## What it does

- `start` claims the next ranked ticket (or a given key) from ticket-queue, checks the board's preconditions, shows and confirms the assignment, sprint and status change (or records a pending confirmation when no human is present), and enqueues a job.
- The job launches an interactive implement agent (kind `implement`) in a new worktree through agent-spawn, labeled with the ticket. The agent opens a draft pull request itself.
- `sync` renews claims (and re-takes a lapsed one), repairs interrupted starts, finds and links the ticket's pull requests (with a recorded evidence tier), derives events from their state and applies the board's status map, tears the work down after the merge and releases the claim.
- `resume`, `stop`, `link` and `unlink` steer a work item; `pending`, `confirm` and `reject` handle confirmations.
- Organization rules (status names, resolutions, "needs an estimate to start") live in the user's config as per-board status maps and preconditions. Nothing organization-specific ships in this repository.

## Dependencies

| Tool | Binding | Role | Install |
|---|---|---|---|
| ticketctl | A (hard) | ticket reads and writes | `uv tool install git+https://github.com/agent-workflow-kit/ticketctl` |
| ticket-queue | A (hard) | which ticket next; claims | `uv tool install git+https://github.com/agent-workflow-kit/ticket-queue` |
| forgectl | A (hard) | pull request discovery and state | `uv tool install git+https://github.com/agent-workflow-kit/forgectl` |
| agent-spawn | A (hard) | launches, resumes and tears down agents | `uv tool install git+https://github.com/agent-workflow-kit/agent-spawn` |
| wtctl | A (hard) | repository check before a start, agent adoption | `uv tool install git+https://github.com/agent-workflow-kit/wtctl` |
| jobsctl | A (required for `start --auto`, optional otherwise) | the `tickets` job queue | `uv tool install git+https://github.com/agent-workflow-kit/jobsctl` |

A missing required tool is exit 12 `tool_missing`, and the message names its install command. Minimum versions: ticketctl 0.39.0 (`sites resolve --project` needs 0.32.0, which is below that minimum) and forgectl 0.52.0 (the others are not pinned yet). Linux, WSL and macOS are supported, with Python 3.12 or later; tmux is needed only for interactive agents (through agent-spawn), and `--mode headless` needs none.

## Install

```sh
uv tool install git+https://github.com/agent-workflow-kit/ticket-work
```

`ticket-work browse`, the terminal interface over your work items, needs the optional extra (Textual); every other command works without it:

```sh
uv tool install 'ticket-work[tui] @ git+https://github.com/agent-workflow-kit/ticket-work'
```

`browse` shows the work items of the local store with one query language (the one of `list --query`) and keys that run the existing commands on the selected item: `s` sync, `S` restart, `u` resume, `c` confirm, `x` stop and `X` reject run on your terminal with the screen suspended, so each command asks its own question and the interface never answers it; `l`, `L` and `P` (link, unlink, prune) and `U` (resume with an answer) show what the command would do first; `d` previews a sync from live data; `?` lists every key. It adds no state of its own, never passes `--yes`, and refuses to start without a terminal (`TERM=dumb` included).

### Early trigger from pr-watch

Cron stays the guaranteed path. If you also run pr-watch, a merged or closed pull request can start `sync` early (the example wires only those two events; `on-opened` and `on-ready` can be wired the same way), with `sync --early` in pr-watch's own hook configuration (ticket-work never reads that file and never calls pr-watch):

```yaml
hooks:
  on-merged: [{cmd: "ticket-work sync --early --quiet --actor auto:pr-watch", timeout: 600, async: true}]
  on-closed: [{cmd: "ticket-work sync --early --quiet --actor auto:pr-watch", timeout: 600, async: true}]
```

- It is the same `sync`, run unattended: pending confirmations are recorded, never asked, and `--early` refuses a human actor, a KEY and `--dry-run`. The hook payload is never read.
- A trigger that finds a `sync` running asks it for one more pass and exits 0; any number of triggers cost one extra pass. A trigger that arrives less than `sync.early_min_interval` (default `60s`; `0s` turns it off) after a full `sync` ended exits 0 with `throttled: true` and does nothing; the next cron run covers it.
- The tools must be on the `PATH` of the pr-watch process (hooks see only absolute `PATH` entries, and `HOME` and `XDG_*` only when absolute), or named in `tools.*`.
- A hook occupies one of pr-watch's `hooks.concurrency` pool slots and keeps the pr-watch poll process alive until the pool drains, so keep `timeout` close to the expected `sync` duration.

Install the six tools above the same way, then set up each of them (credentials, sites, repositories) as its own README says. ticket-work holds no credentials.

## Quick start

1. Copy [`config.example.yaml`](https://github.com/agent-workflow-kit/ticket-work/blob/main/config.example.yaml) (it is in the repository; the installed package does not include it) to `~/.config/ticket-work/config.yaml` (or `$XDG_CONFIG_HOME/ticket-work/config.yaml`) and replace the placeholder site, repository ids and status names with your own.
2. Check the configuration. Offline `validate` starts no process; `--probe` also calls each sibling tool (versions, `whoami` per site, `wtctl locate` per repository).
3. Start a ticket and watch it.

```sh
ticket-work validate
ticket-work validate --probe
ticket-work start --dry-run
ticket-work start PROJ-123
ticket-work list
ticket-work show PROJ-123
ticket-work sync
```

`PROJ-123` is a placeholder ticket key. `start --dry-run` reads and plans only: it claims nothing, writes nothing and runs no hook.

## Commands

```text
ticket-work start [KEY] [--auto] [--board B] [--skill S] [--mode interactive|headless] [--sandbox LEVEL] [--dry-run] [--yes]
ticket-work resume KEY [--mode interactive|headless] [--prompt-file F]
ticket-work sync [KEY | --early]
ticket-work list [--board B] [--phase P]... [--needs-attention] [--label k=v]... [--pr PR] [--all] [--query Q | --query-file F]
ticket-work show KEY
ticket-work browse [--focus KEY] [--query Q] [--result-file PATH]
ticket-work stop KEY
ticket-work link KEY PR
ticket-work unlink KEY PR
ticket-work pending [--all]
ticket-work confirm ID
ticket-work reject ID
ticket-work cron install [--sync-interval D] [--with-start [--start-interval D]] [--dry-run]
ticket-work cron uninstall [--dry-run]
ticket-work export [--since T] [--after-seq N] [--to PATH]
ticket-work prune [--older-than D] [--item KEY] [--dry-run]
ticket-work validate [--probe]
```

`KEY` is a ticket key or `site:KEY`. `PR` is a URL or `host/<full project path>#N`. Global flags: `--json`, `--config PATH`, `--verbose`, `--quiet`, `--dry-run`, `--yes`, `--actor ACTOR`, `--decision-id ID`, `--hook NAME=CMD`, `--version`. Every command that outputs data supports `--json`. The full surface, the exit codes and the order of each flow are in the interface document.

Examples (placeholders for the key, pull request and record id):

```sh
ticket-work start --board main
ticket-work resume PROJ-123 --mode interactive --prompt-file answer.txt
ticket-work list --needs-attention
ticket-work link PROJ-123 https://example.com/org/repo/pull/7
ticket-work unlink PROJ-123 example.com/org/repo#7
ticket-work pending
ticket-work confirm 1
ticket-work reject 2
ticket-work stop PROJ-123
ticket-work sync PROJ-123 --dry-run
ticket-work prune --older-than 30d
```

Notes on behavior that matter day to day:

- **Starting and restarting.** `start KEY` on a `stopped` or `failed` item is a restart; a `merged` item is not restarted (while its cleanup is outstanding, `stop KEY` first, then `prune --item KEY` once the cleanup is complete).
- **`resume` and `stop`.** `resume KEY` continues a parked agent of an unfinished item, optionally with a human's answer from `--prompt-file` (a file, or `-` for stdin). `stop KEY` ends ticket-work's activity: it refuses while the agent is live or the job is running (stop the agent with `agent-spawn stop` first), releases the claim and leaves the agent and worktree parked. A `stop` of a `merged` or `failed` item (a dismissal) needs a human actor (exit 2 `human_only`); for a `merged` item it releases the outstanding cleanup claim, and a `merged` item with no cleanup outstanding is exit 20 `not_active`.
- **Confirmation.** At a terminal, `start`, `confirm` and a human `sync` show the planned ticket changes and ask once on `/dev/tty`; only `y` or `yes` is a yes, and the dialog times out after 10 minutes (a no). Without a terminal, or with an `auto:` actor, the plan becomes a pending confirmation (exit 13) that `confirm ID` or `reject ID` resolves later. `--yes` means your own dialog already confirmed; it needs a human actor and never bypasses a precondition.
- **`link` and `unlink`** need a human actor. `link KEY PR` records a manual link after checking that the pull request is yours, lies in a mapped repository and is not linked to another item; `unlink` also makes discovery ignore that pull request for the item.
- **`sync` order.** One run holds the sync lease, then goes through: expiry of pending records, repair of interrupted starts, claims (renew or re-take), agents, jobs, discovery of pull requests, reading their state, stale flags, status-map rules, cleanup after a merge, and finally attention and hooks. A second `sync` while one runs exits 0 with `already_running`. Exit 12 means a lower tool failed (`partial_results` when only some items failed; the report is still printed).
- **Unattended runs.** `start --auto` is always unattended, also with a human actor: it never prompts, takes no `KEY` and no `--yes`, needs jobsctl, starts at most one ticket per run, and records a pending start unless the rule's `confirm` is `auto`. Any run in `--mode headless` or with an `auto:` actor is unattended too. An unattended run starts only tickets whose reporter is you or is listed in the board's `trusted_authors` (`["*"]` allows any reporter, never any comment), reads only unedited comments of trusted authors, and uses `setting_sources: []` unless `repos.<id>.agent.setting_sources` opts in.

### Exit codes

| Exit | Meaning |
|---|---|
| 0 | success (including `unchanged` and `already_running`) |
| 1 | internal error (for `browse` also reason `result_file`: the result file could not be written) |
| 2 | usage, invalid config, `human_only` (for `browse` also reasons `tui_missing`, `no_terminal`, `result_file`, `bad_focus`) |
| 10 | not found |
| 11 | a pre-hook vetoed |
| 12 | a lower tool failed or is missing |
| 13 | needs a human: a pending confirmation was recorded, a hook escalated, or the job was held |
| 14 to 18 | the job command and a foreground `start` only: the agent's outcome passed through (a foreground run also exits 130 on interrupt and 143 on SIGTERM or SIGHUP, and 1 `internal` with reason `foreground_exit` or `foreground_failed`) |
| 20 | refused, with a `reason` |
| 21 | ambiguous key |
| 22 | `start`: nothing to start (reasons `empty`, `no_capacity`, `pending_exists`, `scan_exhausted`) |
| 129, 130, 143 | `browse` only: SIGHUP, SIGINT or SIGTERM ended the screen; nothing is printed or written (the result file included) |

The refusal reasons and each command's own codes are in the interface.

## Stale and diverged work

Staleness never moves a ticket, tears down a worktree or closes a pull request; it only sets an attention reason, which `list --needs-attention` shows and the `post-attention` hook announces. `sync` judges the flags for items in an active phase. `ticket_diverged` also releases the claim and stops ticket writes for the item.

| Reason | Meaning |
|---|---|
| `pr_idle` | no activity on any open counting pull request for `sync.pr_idle_after` (default 14 days) |
| `pr_closed_unmerged` | every counting pull request is closed and none merged |
| `superseded` | a newer counting pull request on the same repository and base replaces an older open or closed one (ordered by the number in the stored url; stacked pull requests never pair) |
| `ticket_diverged` | someone else changed the ticket: reassigned, moved to done without a merge or a due rule, gone or hidden |

Reaching `merged` clears the three pull request flags; a `failed` item keeps them. `confirm` refuses the pending record of a diverged item (`item_diverged`).

### Attention reasons

All reasons an item can carry, as listed by `list` and `show`; when each is set and cleared is in the interface.

| Reason | Short meaning |
|---|---|
| `restore_failed` | the restore flow could not undo a step of a failed start |
| `pr_idle` | see above |
| `pr_closed_unmerged` | see above |
| `superseded` | see above |
| `ticket_diverged` | see above |
| `candidate_link` | a pull request may belong to the ticket; `link` it or leave it |
| `teardown_refused` | teardown after the merge was refused |
| `agent_blocked` | the agent is blocked or needs an answer (`resume --mode interactive`) |
| `agent_failed` | the agent failed, timed out, was lost or left no valid artifact |
| `job_held` | a held job with no agent report |
| `job_failed` | the job failed or was canceled while an agent ran |
| `pending_expired` | a pending start expired |
| `sync_failed` | a `sync` step failed for the item; the next run retries |
| `sprint_failed` | the sprint write failed after the transition landed |
| `claim_lost` | a lapsed claim could not be re-taken |
| `agent_missing` | the stored agent is gone or several candidates were found |
| `rule_failed` | a status-map rule failed permanently |

## Safe defaults

Starting a ticket is manual. Ticket status changes are shown and confirmed (a non-interactive run records a pending confirmation). Staleness never moves a ticket or removes a worktree. The agent opens draft pull requests only. The implement agent runs as a trusted session with the sandbox off by default; every safety setting is a config key. Unattended runs start only tickets from a trusted reporter and read only unedited comments of trusted authors.

## Configuration

`~/.config/ticket-work/config.yaml` plus `config.d/*.yaml`; see [`config.example.yaml`](config.example.yaml) for every key (CI loads it through the real config validator). State lives under `~/.local/state/ticket-work/` (`$XDG_STATE_HOME/ticket-work` when set to an absolute path): the database, `audit.jsonl` and `log.jsonl`, prompt files and the job directory.

`--config PATH` loads only that file. ticket-work holds no credentials: each sibling tool reads its own, and a job receives the variable names listed in `jobs.pass_env` from jobsctl's env file for ticket-work's own tool calls. The agent gets a fixed environment base plus the names in `agent.env_allowlist` only; `jobs.pass_env` names never reach the agent, so a variable the agent needs is listed in both.

Only a closed list of non-safety scalars can be set as `TICKET_WORK_<KEY>` (`me.name`, `instance`, `jobs.kill_grace`, `sync.overlap`, `sync.reread_open_after`, `sync.pr_idle_after`, `claim.ttl`, `claim.renew_below`, `pending.start_expiry`, `pending.expiry`, `retention.work`, `retention.pending`); everything else is config-file only. A nested key is joined with `__`, so `sync.overlap` is `TICKET_WORK_SYNC__OVERLAP`.

## Scheduling with cron

Run `sync` from cron: it is the guaranteed path that follows pull requests, renews claims and tears down after merges. ticket-work installs and removes its own block in your crontab.

```sh
ticket-work cron install --dry-run
ticket-work cron install
ticket-work cron install --sync-interval 5m
ticket-work cron install --with-start --start-interval 1h
ticket-work cron uninstall
```

### Cron

- **The block.** The lines from `# ticket-work managed` to `# ticket-work managed end` belong to ticket-work; nothing outside them is ever changed. Inside are a `PATH=` line, the `XDG_CONFIG_HOME` and `XDG_STATE_HOME` lines when those variables are set to absolute paths, and the schedule lines. The `PATH=` and `XDG_*` lines apply to every later line of your crontab, so keep your own entries above the block or expect them to see that environment. The `PATH=` line lists the directory of the `ticket-work` executable, the directory of each sibling tool found on the `PATH` of the installing process (or named in `tools.*`), `~/.local/bin` when it exists and is safe, then `/usr/local/bin:/usr/bin:/bin`; a tool that is not found is left out, so cron runs would fail with `tool_missing`. Run `cron install` where all six tools resolve, or set `tools.*`.
- **Schedule.** `ticket-work sync --quiet --actor auto:cron` runs every `--sync-interval` (default `10m`). `--sync-interval` and `--start-interval` accept only 1m 2m 3m 4m 5m 6m 10m 12m 15m 20m 30m 1h 2h 3h 4h 6h 8h 12h 24h.
- **`--with-start`** is opt-in. It adds one `ticket-work start --auto --quiet --actor auto:cron --board <name>` line per board that has a `queue_board` (a single line without `--board` when no board has one), every `--start-interval` (default `30m`). `--start-interval` without `--with-start`, and any interval or `--with-start` with `uninstall`, exit 2.
- **Actor.** `cron install` and `cron uninstall` need no terminal. An explicit `--actor auto:...` is refused (exit 2 `human_only`); without `--actor`, a run without a terminal is allowed (the default actor is `auto:unknown`). `--yes` is accepted with a human actor and changes nothing.
- **`--dry-run`** reads the crontab and prints the crontab that would result; it takes no lock and writes nothing.
- **Safety.** Every value written must be made of `[A-Za-z0-9_@+=:,./-]`, or install exits 2 `unsafe_value`; `%`, newlines and whitespace are rejected because cron treats `%` as a newline; a `PATH` directory whose name contains `:` is refused the same way. Every directory put on the `PATH=` line must be owned by root or you and not writable by others; a group-writable directory is accepted only when it is yours and its group is your private group (a `~/.local/bin` with mode 775 is fine; a shared group such as `staff` is refused with `unsafe_path`). A crontab that cannot be read or has a malformed, duplicated or hand-edited block is exit 12 and is never rewritten. The previous crontab text is kept in `crontab.previous` in the state directory, and writes run under a lock (a second run exits 20 `busy`).
- **Uninstall.** `install` followed by `uninstall` restores the previous crontab (apart from one added final newline); a user who had no crontab is left with an empty one, and `crontab -r` is never used. A repeated `install` with the same result and an `uninstall` with no block change nothing (`changed: false`). Exit codes: 0, 2, 12, 20.
- **`cron.json`.** `install` records in `cron.json` in the state directory whether the block starts tickets, so that offline `validate` can warn with `global_setting_sources_unattended` when a global `agent.setting_sources` is set and `start --auto` is scheduled.
- **Also schedule `ticket-queue refresh`.** Claim states are as fresh as ticket-queue's last refresh, so `done`, `gone` and `reassigned` are noticed late without it. A successful text-mode `install` (also with `--dry-run`) prints this reminder; `--quiet` suppresses it and `--json` output does not contain it.
- **Notifications.** The installed lines write no log: with `--quiet` a run prints nothing on success, so cron mails only errors. An unattended `sync` records pending confirmations and attention reasons, and the only notification for them is the `post-pending` and `post-attention` hooks, so configure them.
- The installed lines pass no `--config`; cron runs with the default configuration and the `XDG_*` lines of the block.

## Exports and housekeeping

`export` prints audit records as JSON lines. `prune` deletes finished work items older than `retention.work`; `prune --item KEY` deletes one finished item whose cleanup is complete (human actor only). Both read or write only ticket-work's own state.

## Documentation

- System architecture: [`../awkit-docs/architecture.md`](../awkit-docs/architecture.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/architecture.md))
- Tool design guide: [`../awkit-docs/design-guide.md`](../awkit-docs/design-guide.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/design-guide.md))
- This tool's design: [`docs/design.md`](docs/design.md)
- This tool's interface: [`docs/interface.md`](docs/interface.md)
- The `browse` TUI (1.x): the keys and the rules are in [`docs/interface.md`](docs/interface.md#browse), the rationale in [`docs/design/browse-tui.md`](docs/design/browse-tui.md)
- The checks a human runs on macOS before 1.0: [`docs/macos-checklist.md`](docs/macos-checklist.md)

## License

MIT, see LICENSE.
