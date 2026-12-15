# ticket-work: browse TUI design

Status: designed (2026-12-14), implementation not started. Tracks issue #43 (1.x: work-item browse TUI). This document is the design that issue's first acceptance criterion asks for; the second criterion (every action calls an existing command and adds no new state) is a constraint on it, restated as rules B-1 and B-2 below. When the implementation stages land, the command surface moves into [`../interface.md`](../interface.md) (it carries the planned entries today) and this document keeps the rationale.

Section references (§N) point to `../../../awkit-docs/architecture.md` and design guide references to `../../../awkit-docs/design-guide.md` (§10 TUIs, §14 testing).

## Goal and non-goals

Goal: a terminal interface over the work items in ticket-work's own store, with one query language shared by `list --query` and `browse`, and keys that run existing ticket-work commands on the selected item.

Non-goals, each a deliberate cut:

- No new command logic and no new state. The TUI writes nothing except through the commands (B-1, B-2), and never writes a file of its own except an explicit `--result-file`.
- No query history file, no saved views and no "set as default" key. forgectl and ticket-queue write such files; ticket-work's rule is that the interface adds no state, so the default query is the config key `browse.query` that the user edits (decision Q-5).
- No live read on its own. Nothing contacts ticketctl, ticket-queue, forgectl, agent-spawn, jobsctl or wtctl unless the human presses the key of an action that says it will (decision B-5).
- No start of a new ticket from the TUI (`start` with no item); only the restart of a listed `stopped` or `failed` item. A new start stays `ticket-work start` (decision A-3).
- No mouse support is required, and none is designed in; whatever Textual gives for free is untested and not documented.
- No sort-by-header, no query form and no column configuration in the first version (decision Q-6, L-3).
- No Windows.

## Prior art

Findings from reading the current state of the sibling tools (origin/main, read-only, nothing run against real services).

### forgectl (the reference: pull request dashboard, `browse`)

Inventory, from `docs/interface.md` (TUI, Query language, Refresh, Merge from `browse`), `docs/design.md` (D-20, D-34 to D-44, D-54, D-59) and the closed issues (#38, #58 to #60, #73, #95 to #107, #114 to #120, #127, #139, #140, #147):

- Textual, behind the extra `forgectl[tui]` (`textual>=8.2,<9`, plus Rich, Pygments and markdown-it-py for detail rendering). The query engine modules import without the extra.
- A list with a header line, per-cell width cutting by terminal cell width, a `note` column (`[refreshing]`, `[stale: code]`, `[changed]`), horizontal scrolling, sorting by any column (`H` header cursor), a collapsible six-section detail pane, a modal query panel (`F`) with a form and a query line over one state, quick filter keys (`a`, `v`, `f`, `n`) that write terms into the query, `/` text filter, `o` open in a browser, `m` merge, `r` refresh the row, `R` refresh the list, `?` help, `q` quit, `--result-file` with `{intent, selected, merged}`.
- Query language: hand-written, bounded (1000 characters, depth 20, 50 conditions, 50 `IN` values), no `eval`, no regex built from text, three-valued (an unknown value matches no condition except `IS NULL`), `ORDER BY` with at most 8 keys, durations (`7d`, `1w2d`), `me`, `LIKE` with `*` and `?`. The text is the one state; the form is a second view of it. Computed sort-only keys (`ready`, `attention`) arrived later (#140). The same engine serves `prs --query` (#139, D-42), which is the lesson that the CLI and the TUI must share one implementation.
- Persistence: query history in `~/.local/state/forgectl/browse-history` and the default in `config.d/90-browse-query.yaml`, both written by the TUI.
- Actions: `m` runs the real `merge` command in process, first as a dry run whose result goes into a confirmation dialog, then for real with `--yes`, the shown head and base as `--expected-head` and `--expected-base`, and no override (D-54). It is refused unless stdin and stderr are terminals. Quitting is refused while the write is in flight.
- Refresh machinery is large (a light `poll` command, selective re-snapshot, backoff, a detail cache, neighbor prefetch, lazy diff) because every read costs host requests. None of it carries over: ticket-work's list and detail come from a local database (D-15).
- Lessons from its bug history that this design builds in: a very narrow terminal with the pane open crashed (#107, so narrow sizes are a test from the first stage); a refresh timer outlived a quit (#127, so every exit path stops timers); timing-sensitive TUI tests flaked under load (#114, so tests wait on state, never on sleeps); a test depended on `BROWSER` and `DISPLAY` from the developer's shell (#85, so tests build their own environment); `browse` does not refuse without a terminal (its macOS checklist row 7.7 records that it starts and runs until stopped), and SIGHUP leaves the terminal unrestored (a `TODO(#2)` in `tui/run.py`). ticket-work refuses without a terminal and restores on every signal. A ticket title or comment holding `[@click=...]` is a test case there; the same string is a test case here.

### Other awkit tools

- jobsctl: Textual behind `jobsctl[tui]` (`textual>=8.1,<9`). Preflight order: the extra (exit 2 `tui_missing`), a terminal on stdin and stdout (exit 2), the database read-only, the result-file path, then the screen. Every action builds an argument list and calls `jobsctl.cli.main` in process with `--actor human:<me.name>`; the module that builds the lists knows nothing about Textual. SIGINT, SIGTERM and SIGHUP end the TUI through its normal exit and exit 130. `--focus` and `--result-file` with `{intent: back|open, selected}`.
- ticket-queue: Textual behind `ticket-queue[tui]` (`textual>=8.2`). Its query language is documented in its interface (the grammar ticket-work adopts, decision Q-1), one engine for `list --query`, `next --query`, the panel and `browse.query`. It also writes a history file and saved views (config drop-ins), and calls its writers in process with an `actor_source: tui`.
- ticket-create: Textual behind `ticket-create[tui]` (`textual>=8,<9`). The closest design to this one (a picker over a local store of items with their own commands). Every action is the command of the same name run as a child process with the same flags and exit code; commands that need the human's terminal (`create`, `draft --continue`, `discard`) run with the screen suspended, `/dev/tty` as the child's terminal, a termios snapshot restored with `TCSAFLUSH`, signals forwarded to the child's group; captured children get stdin closed and 1 MiB of output. `browse` refuses without a terminal (exit 2 `no_terminal`, before any file is opened). Titles are drawn as plain text, never as markup. The command's own yes is the gate: the picker passes no `--yes`.
- agent-spawn and pr-watch: Textual (`>=8,<9`, `>=8.1,<9`); pr-watch has its own `browse_model.py` separate from `browse_app.py`.
- ticketctl, gatectl and wtctl ship stdlib `curses` browsers with the view state in a plain class that produces lines (testable with a fake window); gatectl has real pty tests (`tests/test_browse_pty.py`: draws, quits on `q`, refuses a pipe, exits 128 plus the signal with the terminal restored, ends when the terminal disappears; every wait is gated on output and bounded).
- Design guide §10 is the contract: `<tool> browse`, `--focus`, `--result-file` (nothing written without it; temp file, sync, rename), keys `q ? / enter r`, header, footer with key hints, status line, explicit empty and error states, terminal colors respected (no hard-coded background), selection kept across refreshes, data age shown, a failed read marked instead of blanking, every external string sanitized, children that need the terminal get SIGTERM and SIGHUP forwarded and typeahead flushed, a dialog waits for an explicit key and shows sanitized text. §3 names Textual as the TUI library. §14 sets the test rules.

### What ticket-work has today and what the issue wants

- Has: `list` (store only; fixed filters `--board`, `--phase`, `--needs-attention`, `--label`, `--pr`, `--all`; one line per item) and `show` (store only), with the sanitizer (`sanitize.py`) and `--json` shapes validated by `schemas/cli/list.json` and `show.json`. Every action the issue wants exists as a command: `start KEY` (restart), `resume`, `sync [KEY]`, `stop`, `confirm`, `reject`, `link`, `unlink`, `prune --item`, `pending`. There is no TUI, no query language and no `--query` flag (D-15 deferred both to this issue).
- Wants: one query language shared with `list`; list and detail panes; actions that call the existing commands; no new state.
- Therefore: nothing is duplicated. The only new code is the query engine, the view model, the thin Textual layer and the argument builders.

## Rules

- **B-1 Every action is a command.** A key that changes anything runs one public ticket-work command (`start`, `resume`, `sync`, `stop`, `confirm`, `reject`, `link`, `unlink`, `prune`) through the same CLI entry as a shell would, as a child process (A-1). The set of runnable commands is closed in code and in a test; `_job`, `cron`, `export` and `validate` are not in it.
- **B-2 No state of its own.** The TUI opens the store through the read path of `list` and `show`, takes no lease, writes no row, no audit record, no log record and no file. The one exception is `--result-file`, which the caller asked for and which follows design guide §10. Any UI state (selection, scroll, query text, history of the session) lives in memory and dies with the process. A test runs a session that presses every key and asserts the state directory is byte-identical afterwards (except the migration the read commands already do, see Read path).
- **B-3 Guards stay where they are.** Leases, claims, the confirmation matrix, `--yes` rules, hooks, the human-only rules and the Lookup rule are the commands'. The TUI does not pre-check them, does not retry a refusal and never passes `--yes`, `--override-escalation` or any other override (a stricter rule than design guide §10, which allows `--yes` after the TUI's own dialog: the commands of ticket-work that ask a question ask it themselves, with the terminal).
- **B-4 Untrusted text never reaches argv, env or markup.** The only values the TUI puts in an argument vector are a work id taken from a listed row (checked again against the work id grammar), a pending id (`pd-` plus 8 characters of `[a-z2-7]`), a pull request reference typed by the human and checked against the PR grammar (A-5), and fixed words. The answer text of `resume` goes on the child's stdin with `--prompt-file -`. Everything shown passes `sanitize.py` and is rendered as plain text with Textual markup turned off.
- **B-5 Offline by default.** Opening, scrolling, filtering, querying, refreshing and showing the detail read the local store only. An action that contacts another tool says so in its dialog before it runs (A-2). The `d` key (live preview) is the one read of live data, explicit and never automatic.
- **B-6 Terminal only.** `browse` refuses without a terminal and never hangs (T-1).

## Command surface (planned)

```text
ticket-work browse [--focus KEY] [--query Q] [--result-file PATH]
ticket-work list ... [--query Q | --query-file F]
```

Both are planned entries in [`../interface.md`](../interface.md) (marked planned until implemented). Global flags `--config`, `--actor`, `--decision-id`, `--verbose` and `--quiet` apply; `--actor` must be human (an `auto:` actor exits 2 `human_only`), `--yes` and `--dry-run` are refused (exit 2 `invalid_combination`: the TUI is never a way around a dialog).

- `--focus KEY`: a ticket key or `site:KEY` resolved against the store only (the Lookup rule without the `sites resolve` fallback, as `show`); selects that item and opens its detail. A key with no item, or an ambiguous one, leaves the selection alone and shows a notice; a value that is not a key exits 2 `invalid_argument`.
- `--query Q`: the initial query; wins over `browse.query`. A bad query exits 2 `invalid_argument`, reason `bad_query`, before the screen opens.
- `--result-file PATH`: on exit 0 writes `{"intent": "back"|"open", "selected": [<work id>...]}` (`schemas/cli/browse-result.json`). `q` gives `back` with no ids; `o` gives `open` with the marked items (the highlighted one when none is marked), meaning the caller should open them in its own view. Atomic (temp file in the same directory, `fsync`, rename), mode 0600, an existing file replaced, never a symbolic link; the path is checked before the screen opens (exit 2 `invalid_argument`, reason `result_file`). Nothing is written on any other exit. Without the flag nothing is written.
- Exit codes: 0 quit; 1 internal error (the terminal is restored first, no traceback); 2 usage (`tui_missing`, `no_terminal`, `human_only`, `invalid_combination`, `invalid_argument` with `bad_query`, `result_file`, `invalid_config`); 12 the store cannot be used (`schema_newer`, `unsafe_state_dir`, as `list`); 129, 130 and 143 for SIGHUP, SIGINT and SIGTERM, with nothing written. Exit 13, 20, 21 and 22 never occur: those belong to the actions, whose result the status line shows.
- Preflight order, each before the next and all before the screen changes or any file is created: configuration (invalid exits 2 as for every command), the extra, the terminal (T-1), the store open (read path), the query, the result-file path.

`list --query` is specified under Query language. `list` keeps all its flags; a flag and a query are ANDed, so a flag can only narrow the query (the retention rule of `list`, "finished items older than 24 hours are omitted", also applies to a query and only `--all` lifts it, so a query never widens what `list` shows).

## Query language

### Q-1 One language, ticket-queue's grammar

One engine in one UI-free module (`src/ticket_work/query.py`, no Textual, no store access: it takes work summaries) serves `list --query`, `browse`, the browse panel, `browse.query` and `--query`.

The grammar is ticket-queue's documented one (its interface, Query language), implemented again here (no sibling import, repository rule) and held to it by a conformance vector table in `tests/`: `query := [expr] [ORDER BY key [ASC|DESC] (',' key [ASC|DESC])*]` with at most 8 keys; `expr := term (OR term)*`; `term := factor (AND factor)*`; `factor := NOT factor | '(' expr ')' | condition | boolean-field`; operators `= != <> < <= > >=`, `LIKE`, `NOT LIKE`, `IN (...)`, `NOT IN (...)`, `IS NULL`, `IS NOT NULL`; strings single-quoted with `''` for a quote; durations `1w2d`, `90m`; keywords and fields case-insensitive (ASCII only); `LIKE` with `%` and `_` and `\` as the escape; bounds of 1000 characters, 200 per word or string, depth 20, 50 conditions, 50 `IN` entries, a `LIKE` pattern of at most 64 characters with at most 4 `%`; compared text is cut at 512 characters; a per-row evaluation budget (100,000 character comparisons, then `too_expensive`).

Why ticket-queue's and not forgectl's: ticket-work's users already write `ticket-queue list --query` (and ticket-work itself passes `--query` to `ticket-queue next`), the objects are the same kind (tickets, not pull requests), and the grammar is the more recent and stricter one. forgectl's dialect differs in three places that a user moving between tools would trip on, so the design lists them and does not blend them:

| Point | ticket-queue (adopted) | forgectl |
|---|---|---|
| quoting | `'x'`, `''` for a quote | `'x'` or `"x"`, backslash escapes |
| `LIKE` wildcards | `%` and `_`, `\` escape | `*` and `?` |
| `me` | the ticket's account | the viewer, for `author` only |

`me` is not part of the ticket-work dialect: a work item has no per-viewer meaning (it is the user's own by construction).

Safety is the same shape in both siblings and is kept: hand-written total parser that never raises on any input, no `eval`, no regular expression built from the text, control, format, bidi and surrogate characters refused anywhere with the character shown as `U+XXXX`, errors that name a 0-based character offset (`details.position`) and quote at most a short sanitized snippet.

### Q-2 Fields

Fields are the columns of `list --json` (the work summary, `schemas/cli/list.json`), so the language adds no read: the TUI evaluates a query over the rows it already holds, and `list --query` over the rows `list` already selects.

| Field | Type | Notes |
|---|---|---|
| `id`, `key`, `site`, `board`, `phase`, `title`, `repo`, `branch` | text | `id` is `site:KEY`; `title` is untrusted and only compared |
| `job`, `agent` | text | job status and agent status; null when the item has none (known absent) |
| `merge_wait` | text | `agent_unfinished`, `others_open`, `not_landed`; null when none (known absent) |
| `attention` | set of text | the reason names; `attention = 'sync_failed'` means the set contains it |
| `labels` | set of text | `k=v` entries (`ticket=<KEY>`, `owner=ticket-work`, `repo=...`, `board=...`) |
| `pr` | set of text | the display pull request references of the item's links |
| `pr_state` | set of text | `open`, `closed`, `merged` over the links that count; an item whose first read has not happened has null (`pr_state` of that link unknown) |
| `text` | free text | `LIKE` only; over `title`, `id` and `labels` (any matches) |
| `pending` | number | the count of open pending records |
| `prs` | number | the count of linked pull requests |
| `age`, `updated` | duration | since `created`, since `updated` |
| `needs_attention`, `foreground` | boolean | usable bare; `needs_attention` is the summary's own flag |

Evaluation is three-valued as in both siblings: a value that is unknown (a link whose `pr_state` is null before the first read; a field a newer store reports that this version does not know) makes a condition unknown, `IS NULL` is true for it, a row is kept only when the whole expression is true, and a known absent value (no job, no agent) is null with `=` false and `!=` true. `ORDER BY` accepts scalar fields only (not `attention`, `labels`, `pr`, `pr_state`, `text`); an unknown or absent value sorts last in both directions; ties end on `id` ascending (site as text, key by project then number, so `A-2` before `A-10`). The default order without `ORDER BY` is the one `list` has today (`updated` descending, ties on `id`).

### Q-3 Flags are sugar over the language

`list --phase P --phase Q` is `phase IN ('P','Q')`, `--needs-attention` is `needs_attention`, `--label k=v` is `labels = 'k=v'`, `--pr PR` is a `pr` condition (kept as a flag because it also matches by `pr_id`, which the language does not expose), `--board B` is `board = 'B'`. The implementation builds the flag filter and the parsed query as two predicates and ANDs them; flags are not rewritten into query text (so no text is built from user input). The flags keep their documented behavior, and a golden test per flag asserts `list --flag` and `list --query <the equivalent text>` return the same items.

### Q-4 Errors and exits

A syntax or type error exits 2 `invalid_argument`, reason `bad_query`, `details.position`. `--query` and `--query-file` together exit 2 `invalid_combination`; `--query-file` reads a regular file of at most 64 KiB (`-` is stdin; at most one `-` source per command) and a query that comes from a file may end in a newline. `too_expensive` exits 2 with that reason. In the TUI the same errors show in the query panel under the line, with the position marked in a second line, and nothing is applied.

### Q-5 Default and persistence: config only

`browse.query` (default `null`) is the query browse starts with; validated when used; an invalid one is a warning on the status line and is ignored (it never fails other commands, as ticket-queue's). It is a normal config key (a closed key added to `schemas/config.json` and `config.example.yaml`; today the schema is closed, so this is an interface change that lands with the stage that uses it). The TUI never writes it. There is no history file and no saved view: the rule is that the interface adds no state, and a file the TUI writes next to the config is state. Within a session the panel keeps the applied queries in memory (up and down step through them); they are gone at exit. Cost accepted: a user who wants a default edits a YAML file, and a user who retypes a long query uses `--query-file` or a shell alias. If a durable need appears it is a later issue that adds the key to the interface first.

### Q-6 Panel and quick keys

`F` opens a modal panel: one query line (a Textual input, plain text), the error line, the match count and the count the query cannot decide (unknown), the list of session queries, and four presets that write a term into the line with `AND` (and remove it when it is already a top-level term): `1` `needs_attention`, `2` `phase IN ('working', 'in_review')`, `3` `pending > 0`, `4` `phase IN ('merged', 'failed', 'stopped')`. `enter` applies, `escape` cancels, `ctrl+u` clears the line. There is no form (forgectl's two-view form is the largest piece of its panel and the line is the language; adding a form later is additive). Applying a query never reads anything but the rows in memory. Presets are text, so what is shown is what is applied.

## Screens and states

Layout: header line (tool name, store path age marker), the list, a one-line status bar, a footer with key hints. At 100 columns or more the detail pane sits to the right of the list (list at least 50 columns); below that the pane replaces the list (`enter` opens, `escape` closes). At fewer than 40 columns or 10 rows a single message "terminal too small (need 40x10)" is shown and only `q` and `ctrl+c` act; no widget is laid out. Resize re-lays out on every size event, never raises, and keeps the selection (test: every size from 1x1 to 200x60 on every screen, the forgectl #107 lesson).

### Main list

Columns: selection marker (`>`) and mark (`*` for a marked item), `id` (cut from the left so the key stays visible), `phase`, `attn` (`!` and the count of attention reasons, or `-`), `pr` (the first counting pull request as `#N open|closed|merged|draft`, plus `+k` for more), `age` (since `updated`), `title`. Each cell is cut to its width by terminal cell width with a trailing `…`; below 80 columns `title` and then `pr` are dropped before `id`, `phase` and `attn`. The selection stays on the same work id across a refresh while that item is listed; when it is gone it moves to the nearest row and the status line says so.

### Detail pane

The output of `show` as sections, `1` to `5` toggling while the pane has focus: Facts (id, board, repo, branch, base, phase, job, agent, claim, cleanup, lease age), Pull requests (the links with tier, state, counts, and `merge_wait`), Attention (reasons with their detail, sanitized), Pending (the records, with their ids and summaries) and Events (the last 20) with Last report (status and summary, untrusted). It paints from the list row at once, then fills from one `show` read in a worker thread; an answer for an item the user has left is dropped.

### Dialog, query panel, help

`?` shows the key table generated from the same binding list the app uses (one source, so help cannot drift). A dialog waits for an explicit `y`; `n` and `escape` cancel; no other key does anything; it shows only sanitized text (A-2).

### States

| State | What the user sees | Keys |
|---|---|---|
| Loading | `reading store...` (the first read is local and short) | `q` |
| Empty store (no `state.db`, or no items) | "No work items. Start one with `ticket-work start`." | `q`, `?`, `r` |
| Empty result (query or retention hides everything) | "N items hidden by the query and M by the age rule (`A` shows finished items)"; the query is shown | all list keys |
| Stale (last read failed) | rows stay; the header says `read failed <time>: <code>, data from <time>`; the code is the command error code (`state_io`, `unsafe_state_dir`, ...) | `r` retries |
| Fatal store (newer schema, unsafe directory) at start | not entered: exit 12 before the screen | |
| Newer schema or unsafe directory during a session | the rows stay, marked stale as above, with the code | `q` |
| Action running | the status bar names it; during a terminal child the screen is suspended (A-4) | |
| Too small | the single message above | `q` |

Data age: the header always shows the age of the last successful read (`read 3s ago`), so a user can tell a frozen screen from a quiet store.

## Keys

No mouse is needed for anything. `?` generates the table. Keys on the list (the pane has `up`, `down`, `pgup`, `pgdn`, `home`, `end`, `1` to `5`, `escape`):

| Key | Action | Command run (A-1) | Needs |
|---|---|---|---|
| `up` `down` `k` `j`, `pgup` `pgdn`, `home` `end` (`g` `G`) | move | | |
| `enter` | open or close the detail pane | `show` (in process read) | |
| `escape` | close pane, panel or dialog; clear the `/` filter | | |
| `/` | one-line text filter over `id`, `title` and `labels`, ANDed with the query, never changes its text | | |
| `F` | query panel | | |
| `a` | show or hide finished items older than the retention window (`list --all`) | | |
| `r` | re-read the store now | | |
| `space` | mark or unmark the item (for `--result-file`) | | |
| `o` | with `--result-file`: end with intent `open`; without it: refused with a status note, the TUI opens nothing | | |
| `s` | sync the item | `sync KEY` | terminal child |
| `d` | preview the item's events from live data | `sync --dry-run KEY` | captured child, contacts tools |
| `S` | restart a `stopped` or `failed` item | `start KEY` | terminal child |
| `u` | resume the item's parked agent | `resume KEY` | terminal child |
| `U` | resume with an answer (a text box; the text goes on stdin) | `resume KEY --prompt-file -` | terminal child |
| `c` | confirm the item's open pending record (a picker when there are several) | `confirm ID` | terminal child |
| `x` | stop the item | `stop KEY` | dialog, captured child |
| `X` | reject a pending record (picker) | `reject ID` | dialog, captured child |
| `l` | link a pull request (a text box checked against the PR grammar) | `link KEY PR` | dialog, captured child |
| `L` | unlink a pull request (a picker of the item's links) | `unlink KEY PR` | dialog, captured child |
| `P` | prune the finished item | `prune --item KEY` | dialog, captured child |
| `?` | help | | |
| `q`, `ctrl+q`, `ctrl+c` | quit (refused while a captured action is running, see A-6) | | |

Design guide §10 keys `q ? / enter r` are all present. Textual's command palette is disabled (its screenshot command writes screen contents, which hold titles, to disk), and the footer shows only the keys valid in the current context. A key whose action does not apply to the selected item's phase is not hidden; it runs the command's own refusal, shown in the status bar (B-3 means the TUI holds no rule about phases). The sole exceptions are keys that need an argument the item lacks (`c` and `X` with no open pending record; `L` with no links), which say so without running anything.

## Actions

### A-1 How a command runs

Every action is a child process: `<python> -P -m ticket_work <forwarded flags> <command> <args>`, started through `gateway.py` (a new `Gateway` entry for starting this tool itself, so the fakes of the tests plug in at the same place as every other process). The forwarded flags are the browse invocation's own `--config`, `--decision-id` and `--verbose`/`--quiet` values; `--actor` is added as `human:<me.name>` for a captured child (stdin is `/dev/null` there, so the default actor would be `auto:unknown` and the human-only commands would refuse). A terminal child inherits the terminal, so its default actor is the human one by the command's own rule, and no `--actor` is passed. A child uses the CLI entry, so usage checks, the Lookup rule, hooks, leases, audit and refusals are exactly the shell's, and the child's exit code and `--json` error envelope are the result. In-process calls (jobsctl's choice) were rejected: the commands take the terminal for their own dialogs and read `/dev/tty`, hold leases and install signal handlers, which must not happen inside a process that owns a full-screen terminal.

### A-2 Dialogs: dry run first, then the command

For a command with no question of its own (`stop`, `reject`, `link`, `unlink`, `prune --item`) the TUI runs the command with `--dry-run --json` as a captured child first and shows a dialog built from its answer: the exact command line (the fixed words and the id), the item's title and phase (sanitized), the plan fields the dry run returned, and, for a refusal (`would_refuse` style exit 20 or any error), the refusal and no `y` (the dialog is informational). On `y` it runs the same command without `--dry-run`, with `--actor human:<me.name>`, captured. This is forgectl's D-54 pattern with ticket-work's `--dry-run` (which `stop`, `link`, `unlink`, `confirm`, `resume` and `prune` all support), so the dialog shows what the command checked and not a guess. No `--yes` is passed, and none of these commands has a dialog that needs one. A dialog line names the tools the action contacts (for example "contacts ticketctl and ticket-queue") from a fixed table in the model, so B-5 holds visibly. A `y` that arrives within 300 ms of the dialog opening is dropped (typeahead protection; the keys typed before the dialog are flushed).

For `sync`, `start` (restart), `resume` and `confirm` the command asks its own question (the sync dialog, the start confirmation matrix, the confirm review) with the terminal, so the TUI shows no dialog of its own for them: it shows a one-line notice ("running `ticket-work sync KEY` in the terminal") for a moment, then runs the child.

### A-3 Why no `start` of a new ticket

`start` with no key claims whatever ticket-queue ranks first, and `start KEY` needs a ticket that is not yet an item. Both begin outside the list the TUI shows, and an `--auto` start is cron's. A restart of a listed `stopped` or `failed` item (D-18, D-32) is within the list, so `S` offers that only. Everything else is `ticket-work start` in a shell.

### A-4 Terminal children

A terminal child (`sync`, `start`, `resume`, `confirm`) runs with the screen suspended: the app leaves its screen and raw mode (Textual's `suspend`), takes a termios snapshot of `/dev/tty`, discards pending input (`tcflush`), starts the child through the gateway in its own session with `/dev/tty` as stdin, stdout and stderr and its process group as the terminal's foreground group, draws and reads nothing until the child ends, restores the snapshot with `tcsetattr(TCSAFLUSH)`, and redraws. While the child runs, SIGTERM and SIGHUP are forwarded to its group (SIGKILL after a 5-second grace) and then end the browse with 143 or 129; a SIGINT sent to the browse is a no-op handler (not ignored, so the child does not inherit an ignore), because a real Ctrl-C reaches the child's foreground group. The handlers are installed before the screen is suspended, so a signal in the moments around the start is not lost. The child's output is on the real terminal, so after the child ends the TUI prints on that terminal `[<command> exited N] press enter to return` and waits for a key before it restores the screen, so the human can read it. The status bar then shows `<command> exited N` (and the reason from `--json` is not available here, which is why captured actions are used wherever the command has no dialog). After any child that may have changed a work item the list is re-read.

### A-5 Captured children

A captured child gets stdin `/dev/null` (or, for `U`, a pipe holding the answer text, at most 64 KiB, closed after writing), a new session, `--json`, a 120-second timeout (the command's own `sync.call_timeout` governs what it does inside), and its stdout and stderr read up to 1 MiB each; the shown text is at most 64 KiB, sanitized as a body. The result line is built from the parsed envelope: exit code, `code`, `reason` and the sanitized message, never from raw output. A child that exceeds a bound is stopped by process group (never by name or pattern) and reported as failed. The pull request reference typed for `l` is validated before the dialog by the same grammar as the command (a URL or `host/<full project path>#N`, at most 512 characters, no control or format characters, no leading `-`) and passed after `link KEY`, so an argument can never be read as a flag.

### A-6 Quit while an action runs

A captured child that writes (anything but `d`) is never cut off by a quit: `q`, `ctrl+q` and `ctrl+c` are refused with a status note until it returns (forgectl D-54), while a dialog or a dry run in flight (nothing written) can be abandoned. `d` is read-only and is stopped by process group on quit. A signal (SIGTERM, SIGHUP, SIGINT) always ends the browse (T-2) and stops the running child as it does for a terminal child; the child's own crash-safety (write-ahead records, repair) is what protects the data, as it is for a killed shell.

## Terminal behavior

### T-1 No terminal, no extra

`browse` needs Textual (the extra, see Dependency) and a terminal: stdin and stdout are terminals and `/dev/tty` opens. Without the extra it exits 2 with reason `tui_missing` and the install command; without a terminal it exits 2 with reason `no_terminal`. Both checks run before the store is opened and before anything is written, and the message names the CLI equivalent (`ticket-work list`, `ticket-work show KEY`). `browse` never waits for input without a terminal. With `--json` the error envelope prints as for any command; `browse --json` has no success output and exits 2 `invalid_combination` (the screen has no JSON form, and `list --json` is the scriptable path).

### T-2 Signals and restore

Handlers for SIGINT, SIGHUP and SIGTERM are installed before the first draw. Each ends the app through its normal exit, which restores the terminal (alternate screen, raw mode, cursor, echo) and stops every timer and every child, then exits 130, 129 or 143 and writes nothing, the result file included. An unexpected error restores the terminal first and exits 1 `internal` with one sanitized line. The terminal disappearing (a hangup) ends the app the same way; a read or write on the closed terminal is caught, never an endless loop (a pty test, as gatectl's).

### T-3 Colors and accessibility

The screen uses Textual's ANSI theme so the terminal's own colors show and no fixed background is drawn (design guide §10). Color is never the only carrier: phase and attention are words and symbols (`!`), the selection is a `>` marker plus reverse video, a mark is `*`, stale rows say `[stale]`, a refused action says so in words. `NO_COLOR` set or `TERM=dumb` turns every color off and the screen stays complete (a test renders the screen with colors off and asserts every state is distinguishable in the text). No information is conveyed by position alone: counts are written. Everything is reachable by keyboard; focus is always visible (a marker, not only a color); the help screen lists every key. Screen readers are not a goal of a full-screen terminal application; the CLI (`list`, `show`) is the accessible route and the footer says so in the too-small and no-terminal messages.

### T-4 Text

Every string from the store (titles, attention detail, last report, pending summaries, status names, link references) and every captured child's text passes the output sanitizer (`sanitize.py`: C0, C1, DEL, bidi and invisible characters become `<U+XXXX>` markers, line and body limits), then is drawn as plain text: Textual markup is off for every widget, and the rendering code builds `Text` objects from the sanitized string, never from a string that could hold markup. A title such as `[@click=app.quit]x[/]`, an OSC 52 or CSI sequence, a bidi override, a 100,000-character line and an invalid surrogate are fixtures. Wide characters and combining marks are cut by cell width (Rich's `cell_len`, already a Textual dependency), and a run of more than 3 combining marks becomes one marker as ticket-queue does.

### T-5 macOS and Linux

Both are supported; CI runs Linux only (design guide §14), so macOS is covered by local checks. The design avoids platform code on purpose: terminal handling is Textual plus `termios`, `tty` and `os.tcsetpgrp` (POSIX, same on both), `pty` for tests (POSIX), no `/proc`, no `epoll`, no `signalfd`, no `prctl`. Known differences handled: macOS `/dev/tty` and `TIOCSWINSZ` behave as on Linux in the pty tests but are checked by hand; Terminal.app and iTerm2 differ in alternate-screen restore and in truecolor (the ANSI theme avoids truecolor); the default `TERM` on a bare macOS pty may be `xterm-256color`, tests set `TERM=xterm` explicitly; `SIGWINCH` delivery is the same. A `macos-checklist` section (rows listed in the last stage) is run by a human in Terminal.app and iTerm2: draws, resize, `q`, SIGTERM from another tab restores the terminal (`stty -a` shows `echo`), a suspended child (`sync`) returns cleanly, `TERM=dumb` degrades, `NO_COLOR`. WSL behaves as Linux.

## Read path and refresh

The list is built by the function `list` uses (the work summary objects of `schemas/cli/list.json`, in process, store only), and the detail by `show`'s. The store is opened the way those commands open it (nothing created; an older schema is migrated on the first read, which is those commands' existing write, so a first `browse` after an upgrade behaves as a first `list` and the B-2 test accounts for it; a newer schema is exit 12 `schema_newer`). No lease is taken and nothing is held between reads: each read opens, reads in one transaction and closes, so a long-running `sync` is never blocked by the TUI and the TUI is never blocked (a busy database is retried within the store's busy timeout and then shows as stale).

Refresh is `browse.refresh_interval` (planned config key, default `5s`; `0` turns it off; otherwise 1 second to 1 day, anything else exits 2 `invalid_config`), and `r` forces it. A tick first checks the modification time and size of `state.db` and its `-wal` file (a cheap stat) and reads only when one changed or at least 30 seconds passed, so an idle store costs a stat per tick. Reads run in a worker thread; a read that answers after a newer one is dropped; a failed read leaves the old rows, marks them stale and shows the code; the next successful read clears it. Selection, scroll offset and the open pane survive a refresh, and rows whose data changed are marked `[changed]` until the next key (a text marker, bold as an extra, never color only). Every exit path stops the timer and joins the worker (forgectl #127).

## Dependency

One new optional dependency: Textual, as the extra `tui` (`ticket-work[tui]`): `tui = ["textual>=8.2,<9"]`, and `textual>=8.2,<9` in the dev group for the tests. Reasons: design guide §3 names Textual for TUIs; six sibling tools use it (forgectl, jobsctl, ticket-queue, ticket-create, agent-spawn, pr-watch), so users have it installed and maintainers know it; it provides the input widgets, resize, suspend, and the headless `run_test` driver (Pilot) that the tests below rely on, which a `curses` implementation would have to rebuild. Alternatives considered: stdlib `curses` (ticketctl, gatectl, wtctl): no dependency, but no input widgets, no Pilot, wide-character handling by hand, and a second TUI style across the family; `prompt_toolkit`: no sibling uses it. The core install keeps `pyyaml` and `jsonschema` only; Textual is imported inside the `browse` handler after the argument checks, so every other command pays nothing and works without the extra. Pinning: the lower bound is the highest minimum a sibling declares (8.2) and the upper bound the next major, the same range forgectl uses; `uv.lock` pins the exact version and its transitive packages (Rich, Pygments, markdown-it-py, mdurl, platformdirs, typing-extensions) for the repository's CI. License: Textual and Rich are MIT; the implementing stage records the licenses of the resolved transitive set from the lock file in `docs/design.md` (Dependencies of the tool itself) and fails the stage if any is not permissive (MIT, BSD, Apache-2.0, PSF, ISC). The README install line gains `uv tool install 'ticket-work[tui] @ git+https://github.com/agent-workflow-kit/ticket-work'`. Rich's `cell_len` is used directly for width cutting (a Textual dependency, not a separate one). `types-` stubs are not needed (Textual ships types).

## Testing

Three layers, from cheap and many to real and few. Every test runs offline against fakes; nothing contacts a real tool, host or terminal emulator.

1. **Pure view model, no Textual and no terminal (the bulk).** `src/ticket_work/browse/model.py` holds the state (rows, filters, query text, selection, scroll, pane, marks, dialog, status) and a `handle(key, size) -> list[Effect]` reducer; effects are data (`Read`, `RunAction(argv, mode, stdin)`, `Quit(exit)`, `WriteResult`), and `view(size) -> list[str]` returns the screen as lines. `actions.py` builds the argument vectors and the dry-run dialogs; `source.py` reads the store; `query.py` is the engine; none imports Textual (an import test enforces it, the same way the sibling modules are checked). Tests: the key table (every key in every context yields its effect), the argv per action as golden files (including that a hostile title never appears in any argv), the query engine (conformance vectors, a property test that the parser never raises and never exceeds its bounds on arbitrary text, three-valued truth tables, ordering with unknown values, `list --query` equals the flag-equivalent), the layout at every size from 1x1 to 200x60 (never raises, never exceeds the width in cells, keeps the selection), refresh selection retention and stale marking, and the B-1 closed set of commands.
2. **Pilot tests of the Textual app (a thin layer).** The app is `view` plus key and size events; `App.run_test(size=...)` drives it inside `asyncio.run` (no plugin), with a `FakeSource` (rows and details, with failures injected) and a `FakeRunner` that records the argv and returns scripted outcomes through the gateway seam. Tests cover: first paint, key to effect wiring, the dialog flow (dry run, `y`, run; `n`; an early `y` ignored), markup off with the hostile fixtures, resize through every size including 1x1 (forgectl #107), colors off, the quit refusal while a write runs, the timer stopped on every exit path. Waits are on state (`await pilot.pause()` until a model predicate holds, bounded by a deadline), never on sleeps (forgectl #114), and the test environment is built from scratch: `HOME`, `XDG_*`, `TERM=xterm`, `NO_COLOR` cleared or set per test, no `BROWSER` or `DISPLAY` (forgectl #85), and an empty `PATH` unless a test needs a fake binary found explicitly (project rule).
3. **A few real pty tests.** A small harness over `pty.openpty` (skipped where `pty` is unavailable) runs the real `ticket-work browse` with a scratch `HOME` and state directory built by the process fixtures and with `tests/fakebin/` siblings on an explicit `PATH`: it refuses a pipe on stdin or stdout (exit 2, `no_terminal`, within a bounded wait) and refuses without the extra; draws and quits on `q` with the terminal restored (termios compared before and after); ends with 129, 130 and 143 on the signals with the terminal restored and nothing written; ends when the terminal is closed; follows a `TIOCSWINSZ` resize; and runs one terminal child (`sync`) against the fakebin siblings, checking the child had the terminal and the TUI took it back (typeahead typed during the child is discarded). Every wait is gated on output and bounded; only the exact PID the test started is signaled.

Plus: the B-2 invariant test (a Pilot session presses every key against a populated temp state directory with a fake runner and asserts every file in it is unchanged, with the one migration case separate), the `--json` golden for `browse-result.json`, a docs test that every key in the key table of this document exists in the binding list (the table is generated into the help and checked against this file, so the document cannot drift), and `make verify` unchanged in shape (ruff, pyright, pytest, pymarkdown). The live suite gets no new test: a TUI against real services is a human check (macOS checklist and the 1.0 rows).

## Implementation plan

Seven stages, each one issue and one PR, test first, each leaving `make verify` green and the repository releasable. Stages 1 and 2 are independent; the rest follow in order.

1. **Query engine and `list --query`.** `src/ticket_work/query.py` (Q-1 to Q-4), `list --query` and `--query-file`, the flag equivalence, `docs/interface.md` entries moved from planned to implemented. Acceptance: the conformance vectors and the three-valued tables pass; the parser never raises and respects every bound on fuzzed text (including hostile Unicode, a 10 MB input, deep nesting, a `LIKE` ReDoS shape); `list --query` output validates against `schemas/cli/list.json`; each existing flag equals its query form; a bad query exits 2 `bad_query` with a position and prints nothing else; no Textual import anywhere.
2. **Browse skeleton: extra, preflight, signals, result file.** The `tui` extra and dev pin, `browse` registered, the preflight order of the command surface, `--focus`, `--query`, `--result-file` with `schemas/cli/browse-result.json`, an app that shows the list read-only and quits; the license record in `docs/design.md`. Acceptance: without the extra exit 2 `tui_missing`; without a terminal exit 2 `no_terminal` before the store is touched; `auto:` actor, `--yes` and `--dry-run` refused; real-pty tests for quit, 129/130/143 with the terminal restored and nothing written, hangup, and the result file (atomic, 0600, nothing on other exits); every other command still imports and runs without Textual installed.
3. **View model, list, detail, refresh and states.** `browse/model.py`, `source.py`, the list columns and detail sections, refresh with the stat check, stale and empty states, the too-small screen, resize, sanitization, no color-only meaning. Acceptance: the layout property test over every size 1x1 to 200x60; hostile-text fixtures render as plain sanitized text; selection survives refresh; stale marking and recovery; an idle store costs no read between changes; the B-2 no-write invariant for a read-only session; `NO_COLOR` render test; the timer and worker stop on every exit path.
4. **Query panel, `/` filter and `browse.query`.** The panel, presets, session queries, the `/` filter, the config key in `schemas/config.json` and `config.example.yaml`, the retention toggle `a`. Acceptance: panel applies only valid text and shows the position of an error; counts of matching and undecided rows; presets add and remove their terms; an invalid `browse.query` warns and is ignored; nothing is written to disk by any panel key (checked by the B-2 invariant test).
5. **Captured actions with dry-run dialogs.** `actions.py`, the gateway entry that starts this tool as a child, the dialog flow, `stop`, `reject`, `link` (typed reference), `unlink` (picker), `prune --item`, and `d` (live preview). Acceptance: argv golden files per action; the dry run precedes every write and a refusal shows with no `y`; a hostile title never reaches argv or env; the actor is `human:<me.name>`; no `--yes` anywhere; output and time bounds; quit refused while a write runs; the closed command set test; a refused action (a phase the command refuses) shows the command's own reason.
6. **Terminal children.** `sync`, `S` restart, `u` and `U` resume (answer on stdin), `c` confirm (pending picker); suspend and restore, typeahead flush, signal forwarding, the exit pause line. Acceptance: pty tests with the fakebin siblings: the child has the terminal and its own dialog, the TUI never answers it, SIGTERM and SIGHUP reach the child's group and end the browse with 143 and 129, a SIGINT does not leave an ignored handler in the child, typeahead typed during the child is discarded, the terminal is restored (termios equal); the list is re-read after the child.
7. **Docs, accessibility and macOS.** README section and install line, the macOS checklist rows (run by a human, recorded as pending in the 1.0 list), the help generated from the binding list with its docs test, the interface and plan entries finalized, `docs/design.md` decision. Acceptance: the key table of this document equals the binding list; the checklist rows exist; no step of the plan remains marked planned.

Out of this plan, as later issues if wanted: a query form in the panel, a durable default written by the TUI (interface change first), sort by header, `start` of a new ticket from the list, and the TUI as a `ticket-work dashboard` of the harness (that is `awkit dashboard`, design guide §10 deviation).

## Decisions

| ID | Decision | Rationale |
|---|---|---|
| BT-1 | Actions run as child processes of the public CLI, never in process | the commands own the terminal for their dialogs, hold leases and install signal handlers; a child gives the shell's exact behavior and exit code (ticket-create's pattern; jobsctl's in-process call fits a tool with no dialogs) |
| BT-2 | Commands with no question of their own get a TUI dialog built from their `--dry-run`; commands with their own dialog run in the terminal with no TUI dialog | the human sees what the command checked (forgectl D-54), and no `y` of the TUI can answer a command's own question |
| BT-3 | The TUI never passes `--yes` or an override | design guide §10 allows `--yes` after the TUI's own dialog, but no ticket-work command that needs a dialog lacks one, so the stricter rule costs nothing |
| BT-4 | ticket-queue's query grammar, implemented again, with a conformance table | same user population and object kind; two other dialects already exist and a third would add confusion; no sibling import |
| BT-5 | No history file, saved views or "set default" key; the default is config `browse.query` | the issue's "adds no new state"; forgectl and ticket-queue do write these files, which is the lesson of what not to copy |
| BT-6 | The query panel has a line and presets, no form | the form is the largest part of forgectl's panel and the line is the language; adding a form later is additive |
| BT-7 | Refuse without a terminal (exit 2 `no_terminal`), without the extra (`tui_missing`), before any file is opened | forgectl does not and runs until killed (its checklist 7.7); every other sibling refuses |
| BT-8 | No automatic live read; `d` is the one explicit live preview | offline-safe by default; a periodic poll would add the rate-limit machinery forgectl needed and make the screen cost money |
| BT-9 | Store refresh by stat check with a 30-second backstop | the read is local and cheap, but a stat per tick is cheaper and the backstop covers a missed file event |
| BT-10 | View model, query engine and argv builders have no Textual import; Textual is a thin layer | most behavior is tested without a terminal and fast; the pty layer stays small |
| BT-11 | Textual `>=8.2,<9` as the optional extra `tui` | design guide §3; six siblings; Pilot; the core install is unchanged |
| BT-12 | `--focus`, `--result-file` with intents `back` and `open`, `--query` | design guide §10 (`--focus`, `--result-file`); `--query` is the one flag the language adds |
| BT-13 | Exit codes 129, 130 and 143 for signals, 12 for an unusable store, 2 for usage | ticket-create's table; the store codes are `list`'s |
| BT-14 | No `start` of a new ticket in the TUI | it begins outside the list; restart of a listed item is `S` |
| BT-15 | Keys that cannot apply to an item run the command's own refusal, except where an argument is missing | B-3: the TUI holds no phase rule, so it cannot disagree with the commands |

## Open questions

None. Each point above was decided with the rationale stated; a change to one is an edit to this document first.
