# ticket-work: browse TUI design

Status: designed (2026-12-14, revised after review), implementation under way: stage 1 (the query engine and `list --query`, issue #118) is implemented and its rules live in [`../interface.md`](../interface.md#the-query-language), stages 2 (the skeleton, preflight and terminal contract, issue #119), 3 (the view model, the list pane and the help, issue #120), 4 (the source, the detail pane, the refresh, the stale and empty states, `--focus` and the B-2 test, issue #121), 5 (the query panel, the `/` filter and the retention toggle, issue #122) and 6 (the captured actions with dry-run dialogs, issue #123) are implemented and their rules live in [`../interface.md`](../interface.md#browse), stage 7 is not started. Tracks issue #43 (1.x: work-item browse TUI). This document is the design that issue's first acceptance criterion asks for; the second criterion (every action calls an existing command and adds no new state) is a constraint on it, restated as rules B-1 and B-2 below. When the implementation stages land, the command surface moves into [`../interface.md`](../interface.md) (it carries the planned entries today) and this document keeps the rationale. Every point below is decided, with its rationale; a change to one is an edit to this document first.

Section references (§N) point to `../../../awkit-docs/architecture.md` and design guide references to `../../../awkit-docs/design-guide.md` (§10 TUIs, §14 testing).

## Goal and non-goals

Goal: a terminal interface over the work items in ticket-work's own store, with one query language shared by `list --query` and `browse`, and keys that run existing ticket-work commands on the selected item.

Non-goals, each a deliberate cut:

- No new command logic and no new state. The TUI writes nothing except through the commands (B-1, B-2), and never writes a file of its own except an explicit `--result-file`.
- No query history file, no saved views and no "set as default" key. forgectl and ticket-queue write such files; ticket-work's rule is that the interface adds no state, so the default query is the config key `browse.query` that the user edits, and it is the only thing that key holds (decision Q-5).
- No live read on its own. Nothing contacts ticketctl, ticket-queue, forgectl, agent-spawn, jobsctl or wtctl unless the human presses the key of an action that says it will (decision B-5).
- No start of a new ticket from the TUI (`start` with no item); only the restart of a listed `stopped` or `failed` item. A new start stays `ticket-work start` (decision A-3).
- No mouse support is required, and none is designed in; whatever Textual gives for free is untested and not documented.
- No sort-by-header, no query form and no column configuration in the first version (decision Q-6).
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
- Lessons from its bug history that this design builds in: a very narrow terminal with the pane open crashed (#107, so narrow sizes are a test from the first view stage); a refresh timer outlived a quit (#127, so every exit path stops timers); timing-sensitive TUI tests flaked under load (#114, so tests wait on state, never on sleeps); a test depended on `BROWSER` and `DISPLAY` from the developer's shell (#85, so tests build their own environment); `browse` does not refuse without a terminal (its macOS checklist row 7.7 records that it starts and runs until stopped), and SIGHUP leaves the terminal unrestored (a `TODO(#2)` in `tui/run.py`). ticket-work refuses without a terminal and restores on every signal. A ticket title or comment holding `[@click=...]` is a test case there; the same string is a test case here.

### Other awkit tools

- jobsctl: Textual behind `jobsctl[tui]` (`textual>=8.1,<9`). Preflight order: the extra (exit 2 `tui_missing`), a terminal on stdin and stdout (exit 2), the database read-only, the result-file path, then the screen. Every action builds an argument list and calls `jobsctl.cli.main` in process with `--actor human:<me.name>`; the module that builds the lists knows nothing about Textual. SIGINT, SIGTERM and SIGHUP end the TUI through its normal exit and exit 130. `--focus` and `--result-file` with `{intent: back|open, selected}`.
- ticket-queue: Textual behind `ticket-queue[tui]` (`textual>=8.2`). Its query language is documented in its interface (the grammar ticket-work adopts, decision Q-1), one engine for `list --query`, `next --query`, the panel and `browse.query`. It also writes a history file and saved views (config drop-ins), and calls its writers in process with an `actor_source: tui`. Without the extra it exits 12 (`unavailable` with reason `tui_missing`); jobsctl and ticket-create exit 2.
- ticket-create: Textual behind `ticket-create[tui]` (`textual>=8,<9`). The closest design to this one (a picker over a local store of items with their own commands). Every action is the command of the same name run as a child process with the same flags and exit code; commands that need the human's terminal (`create`, `draft --continue`, `discard`) run with the screen suspended through its gateway, which starts the child in its own process group (`process_group=0`) in the same session as the picker, so `/dev/tty` is the human's terminal and the child can be made the terminal's foreground group; stdio is `/dev/tty`, a termios snapshot is restored with `TCSAFLUSH`, signals are forwarded to the child's group; after the child the status bar shows `<verb> exited N`; captured children get stdin closed and 1 MiB of output. `browse` refuses without a terminal (exit 2 `no_terminal`, before any file is opened). Titles are drawn as plain text, never as markup. The command's own yes is the gate: the picker passes no `--yes`. The existing ticket-work gateway differs: it starts captured children with `start_new_session=True`; the terminal entry of this design is a second, different one (A-4).
- agent-spawn and pr-watch: Textual (`>=8,<9`, `>=8.1,<9`); pr-watch has its own `browse_model.py` separate from `browse_app.py`.
- ticketctl, gatectl and wtctl ship stdlib `curses` browsers with the view state in a plain class that produces lines (testable with a fake window); gatectl has real pty tests (`tests/test_browse_pty.py`: draws, quits on `q`, refuses a pipe, exits 128 plus the signal with the terminal restored, ends when the terminal disappears; every wait is gated on output and bounded).
- Design guide §10 is the contract: `<tool> browse`, `--focus`, `--result-file` (nothing written without it; temp file, sync, rename), keys `q ? / enter r`, header, footer with key hints, status line, explicit empty and error states, terminal colors respected (no hard-coded background), selection kept across refreshes, data age shown, a failed read marked instead of blanking, every external string sanitized, children that need the terminal get SIGTERM and SIGHUP forwarded and typeahead flushed, a dialog waits for an explicit key and shows sanitized text. §3 names Textual as the TUI library. §14 sets the test rules.

### What ticket-work has today and what the issue wants

- Has: `list` (store only; fixed filters `--board`, `--phase`, `--needs-attention`, `--label`, `--pr`, `--all`; one line per item) and `show` (store only), with the sanitizer (`sanitize.py`) and `--json` shapes validated by `schemas/cli/list.json` and `show.json`. Every action the issue wants exists as a command: `start KEY` (restart), `resume`, `sync [KEY]`, `stop`, `confirm`, `reject`, `link`, `unlink`, `prune --item`, `pending`. There is no TUI, no query language and no `--query` flag (D-15 deferred both to this issue).
- Wants: one query language shared with `list`; list and detail panes; actions that call the existing commands; no new state.
- Therefore: nothing is duplicated. The only new code is the query engine, the view model, the thin Textual layer, the argument builders and one new gateway entry.

## Rules

- **B-1 Every action is a command.** A key that changes anything runs one public ticket-work command (`start`, `resume`, `sync`, `stop`, `confirm`, `reject`, `link`, `unlink`, `prune`) through the same CLI entry as a shell would, as a child process (A-1). The set of runnable commands is closed in code and in a test; `_job`, `cron`, `export` and `validate` are not in it.
- **B-2 No state of its own.** The TUI opens the store through the read path of `list` and `show` (Read path), takes no lease, writes no row, no audit record, no log record and no file. The one exception is `--result-file`, which the caller asked for and which follows design guide §10. Any UI state (selection, scroll, query text, history of the session) lives in memory and dies with the process. The invariant is exact: a session that presses every key creates no file in the state directory except the SQLite `-wal` and `-shm` side files, and leaves equal logical content (a dump of every table, the bytes of the audit and log files, the configuration files), not a byte-identical `state.db`. The one write is the migration of an older schema that the read path performs, as `list` does; the test for it is separate and expects exactly that.
- **B-3 Guards stay where they are.** Leases, claims, the confirmation matrix, `--yes` rules, hooks, the human-only rules and the Lookup rule are the commands'. The TUI does not pre-check them, does not retry a refusal and never passes `--yes`, `--override-escalation` or any other override (a stricter rule than design guide §10, which allows `--yes` after the TUI's own dialog: the commands of ticket-work that ask a question ask it themselves, with the terminal).
- **B-4 Untrusted text never reaches argv, env or markup.** The only values the TUI puts in an argument vector are a work id taken from a listed row (checked again against the work id grammar, which may start with `-` as `schemas/defs.json` allows, so it is passed only after `--` or inside `--item=ID`, never as a word that could be read as a flag), a pending id (`pd-` plus 8 characters of `[a-z2-7]`), a pull request reference typed by the human and checked against the PR grammar (A-5), the actor, and fixed words. The answer text of `resume` goes on the child's stdin with `--prompt-file -`. Everything shown passes `sanitize.py` and is rendered as plain text with Textual markup turned off.
- **B-5 Offline by default.** Opening, scrolling, filtering, querying, refreshing and showing the detail read the local store only. An action that contacts another tool says so before it runs: in its dialog (A-2) or, for a terminal child and for `d`, in the notice and the status line, from the same fixed table of tools per command (A-1). The `d` key (live preview) is the one read of live data, explicit and never automatic.
- **B-6 Terminal only.** `browse` refuses without a terminal and never hangs (T-1).

## Command surface (planned)

```text
ticket-work browse [--focus KEY] [--query Q] [--result-file PATH]
ticket-work list ... [--query Q | --query-file F]
```

`browse` is an entry in [`../interface.md`](../interface.md#browse) (implemented through stage 2, the rest marked planned); `list --query` and `--query-file` are implemented there (stage 1). Global flags `--config`, `--actor`, `--decision-id`, `--verbose` and `--quiet` apply; `--yes`, `--dry-run` and `--json` are refused (exit 2 `invalid_combination`: the TUI is never a way around a dialog, and the screen has no JSON form; `list --json` is the scriptable path). `--actor` must be human (an `auto:` actor exits 2 `human_only`; with no `--actor` the default actor needs a terminal on stdin and stderr, per `docs/interface.md`, else exit 2 `human_only`; an explicit human `--actor` has no stderr requirement).

- `--focus KEY`: a ticket key or `site:KEY` resolved against the store only (the Lookup rule without the `sites resolve` fallback, as `show`); selects that item and opens its detail. A key with no item, or an ambiguous one, leaves the selection alone and shows a notice; a value that is not a key exits 2 `invalid_argument`, reason `bad_focus`, before the store is opened.
- `--query Q`: the initial query; wins over `browse.query`. A bad query exits 2 `invalid_argument`, reason `bad_query` (or `unknown_field`, `order_by_not_allowed`, `too_expensive`, Q-4), before the screen opens.
- `--result-file PATH`: on exit 0 writes `{"intent": "back"|"open", "selected": [<work id>...]}` (`schemas/cli/browse-result.json`). `q` gives `back` with no ids; `o` gives `open` with the marked items (the highlighted one when none is marked), meaning the caller should open them in its own view. Atomic (temp file in the same directory, `fsync`, rename), mode 0600, an existing file replaced, never a symbolic link; the path is checked before the screen opens (exit 2 `invalid_argument`, reason `result_file`). Nothing is written on any other exit. Without the flag nothing is written.

### Errors and exit codes

One table, using the codes and reasons of `docs/interface.md` (the error `code` is `invalid_argument` for every exit 2; the `reason` tells which):

| Exit | Code and reason | When |
|---|---|---|
| 0 | | quit with `q`, or `o` with a result file |
| 1 | `internal` | an unexpected error: the terminal is restored first, one sanitized line, no traceback |
| 2 | `invalid_argument` / `tui_missing` | the extra is not installed (the message gives the install command) |
| 2 | `invalid_argument` / `no_terminal` | stdin or stdout is not a terminal, `/dev/tty` does not open, or `TERM` is `dumb` or unset (T-1) |
| 2 | `invalid_argument` / `human_only` | an `auto:` actor, or no `--actor` with stderr not a terminal (the default actor needs stdin and stderr terminals, `docs/interface.md`) |
| 2 | `invalid_argument` / `invalid_combination` | `--yes`, `--dry-run` or `--json` with `browse`; `--query` with `--query-file` on `list` |
| 2 | `invalid_argument` / `invalid_config` | the configuration is invalid |
| 2 | `invalid_argument` / `bad_query`, `unknown_field`, `order_by_not_allowed`, `too_expensive` | the query (Q-4) |
| 2 | `invalid_argument` / `result_file` | the result-file path is unusable |
| 2 | `invalid_argument` / `bad_focus` | `--focus` is not a key |
| 12 | `schema_newer`; `lower_failed` / `unsafe_state_dir` | the store cannot be used at start, exactly as for `list` (browse introduces nothing new here) |
| 1 | `internal` / `state_io`, `state_corrupt`, `state_invalid`, `migration_invalid` | the store fails at start, exactly as for `list` |
| 129, 130, 143 | none | SIGHUP, SIGINT, SIGTERM; nothing is printed (no envelope) and nothing is written, the result file included |

Exit 13, 20, 21 and 22 are never browse's own exit: they belong to the actions, whose result the status line shows (A-5). Exit 129, 130 and 143 are new for the non-job commands of ticket-work (a job already ends on signals): stage 2 extends the exit-code section of `docs/interface.md`, the reason list of `schemas/defs.json` and the error schema, and adds a schema-sync test that fails when a reason documented in `docs/interface.md` is missing in `schemas/defs.json` or the reverse. Exit 2 for `tui_missing` follows ticket-create and jobsctl; ticket-queue exits 12 for it, which fits a tool whose TUI is an `unavailable` capability, but ticket-work's exit 12 means "a lower tool failed", which an absent optional extra is not.

### Preflight order

Resolved once, in this order, each before the next and all before the screen changes or any file is created, with the store opened last:

1. `tui_missing` (the extra is importable).
2. `no_terminal` (stdin and stdout are terminals, `/dev/tty` opens, `TERM` is not `dumb`).
3. `invalid_combination` (`--yes`, `--dry-run`, `--json`).
4. Configuration load and validation (`invalid_config`).
5. The actor: `--actor` if given (no stderr requirement; an `auto:` actor is `human_only`), else `human:<me.name>`, which needs stderr to be a terminal as well (the default-actor rule of `docs/interface.md`), otherwise `human_only`. The resolved actor is the one every child gets (A-1).
6. `--focus` grammar.
7. The query: `--query`, else `browse.query` (an invalid `browse.query` is a status-line warning and is ignored, Q-5); an invalid `--query` is `bad_query` and friends.
8. The result-file path (`result_file`).
9. The store open (read path): exit 12 and exit 1 as in the table.
10. The screen.

`list --query` is specified under Query language. `list` keeps all its flags; a flag and a query are ANDed, so a flag can only narrow the query (the retention rule of `list`, "finished items older than 24 hours are omitted", also applies to a query and only `--all` lifts it, so a query never widens what `list` shows).

## Query language

### Q-1 One language, ticket-queue's grammar

One engine in one UI-free module (`src/ticket_work/query.py`, no Textual, no store access: it takes work summaries) serves `list --query`, `browse`, the browse panel, `browse.query` and `--query`.

The grammar is ticket-queue's documented one (its interface, Query language), implemented again here (no sibling import, repository rule) and held to it by a conformance vector table in `tests/` (see Conformance). In full:

```text
query      := [ expr ] [ ORDER BY key [ASC|DESC] { ',' key [ASC|DESC] } ]      at most 8 keys, no key twice
expr       := term { OR term }
term       := factor { AND factor }
factor     := NOT factor | '(' expr ')' | condition | boolean-field
condition  := field op value
            | field [NOT] IN '(' value { ',' value } ')'
            | field IS [NOT] NULL
            | field [NOT] LIKE string
op         := '=' | '!=' | '<>' | '<' | '<=' | '>' | '>='
value      := string | number | duration | 'true' | 'false'
string     := "'" { any character but "'" | "''" } "'"
number     := '-'? digit+ [ '.' digit+ ]                                         no exponent, no '+'
duration   := '-'? [digit+ 'w'] [digit+ 'd'] [digit+ 'h'] [digit+ 'm']          at least one term, each at most once, in this order
```

Precedence is `NOT`, then `AND`, then `OR`; parentheses override. Keywords and field names are case-insensitive (ASCII only). Whitespace between tokens is one or more spaces. Any control character, including a tab or a newline, anywhere in a query is refused with `bad_query` at its position (a query file is the one exception: one trailing newline is removed before parsing). Format, bidi and surrogate characters are refused too, shown as `U+XXXX`. An unquoted word that is not a keyword, a field, `true` or `false` is `bad_query`; a number compared with a duration field, or a string with a number field, is `bad_query`. `LIKE` uses `%` and `_` with `\` as the escape.

Bounds: 1000 characters, 200 per word or string, nesting 20 (each `NOT` counts), 50 conditions, 50 `IN` entries, a `LIKE` pattern of at most 64 characters with at most 4 `%`; compared text is cut at 512 characters; a per-row evaluation budget of 100,000 character comparisons (summed over the row's `LIKE` conditions), then `too_expensive`. A query inside every documented limit can still be `too_expensive`: the limits bound the text, the budget bounds the work, and the rows that exceed it are the ones with long `title`, `id` or `labels` text under many `LIKE` conditions, so the outcome depends on data. In `list --query` it exits 2 for the whole command; in the TUI it is shown under the query line, nothing is applied and the previous result stays.

Truth values are Kleene's three: true, false, unknown. `NOT unknown` is unknown; `unknown AND false` is false, `unknown AND true` is unknown, `unknown OR true` is true, `unknown OR false` is unknown; a row is kept only when the whole expression is true. Per operator, for a field value that is known (`v`), known absent (`null`: no job, no agent, an empty set) or unknown (`U`):

| Operator | `v` | `null` | `U` |
|---|---|---|---|
| `=`, `<`, `<=`, `>`, `>=`, `IN`, `LIKE` | the comparison | false | unknown |
| `!=`, `<>`, `NOT IN`, `NOT LIKE` | the negated comparison | true | unknown |
| `IS NULL` | false | true | true |
| `IS NOT NULL` | true | false | false |

A set field (`attention`, `labels`, `pr`, `pr_state`) reads like this: `= 'x'` is true when the set contains `x`; `!= 'x'` is true when it does not (so an empty set gives true); `IN (...)` when it contains any; `NOT IN (...)` when it contains none; `LIKE` when any member matches; `NOT LIKE` when none does; `IS NULL` when the set is empty. An unknown set (`pr_state` while any counting link has no read state) makes every condition on it unknown and `IS NULL` true.

Why ticket-queue's and not forgectl's: ticket-work's users already write `ticket-queue list --query` (and ticket-work itself passes `--query` to `ticket-queue next`), the objects are the same kind (tickets, not pull requests), and the grammar is the more recent and stricter one. forgectl's dialect differs from it, so the design lists the differences and does not blend them. A user moving between the three tools will trip on at least these:

| Point | ticket-queue and ticket-work | forgectl |
|---|---|---|
| quoting | `'x'`, `''` for a quote; a bare unquoted value is `bad_query` | `'x'` or `"x"`, backslash escapes; bare values accepted |
| `LIKE` wildcards | `%` and `_`, `\` escape | `*` and `?` |
| text `=` | ASCII case-insensitive only (no Unicode folding) | not the same rule |
| durations | negative accepted (`-2d`); `w d h m` once each, in order | its own duration set |
| `me` | not in ticket-work: a work item has no assignee or reporter, so an unquoted `me` is `bad_query` (ticket-queue matches `assignee` and `reporter`) | the viewer, for `author` only |
| errors | reasons `bad_query`, `unknown_field` (a word that is not a field), `order_by_not_allowed` (a non-scalar sort key), `too_expensive` | its own error set |
| `ORDER BY age` and `updated` | the underlying timestamps (Q-2), not the duration value (ticket-queue sorts by the duration value) | its own |

Safety is the same shape in both siblings and is kept: hand-written total parser that never raises on any input, no `eval`, no regular expression built from the text, errors that name a 0-based character offset (`details.position`) and quote at most a short sanitized snippet.

### Conformance

The table of vectors lives in `tests/sibling_queries/ticket-queue/` (the repository's `tests/sibling_*` convention, files copied from the sibling and pinned): query text, rows and expected keys, extracted from the examples and tests of ticket-queue's interface at one pinned version, whose number is recorded in the test file and checked by a test that names it. Dialect differences (the fields, the missing `me`, the timestamps order) are marked in the table as expected differences, one vector each, so a drift in either direction fails. Named tests: `test_conformance_vectors` (every vector), `test_parser_never_raises_fuzz` (seeded random and mutated texts including hostile Unicode, bounded to 5 seconds of wall time), `test_parser_respects_bounds` (property: no accepted query exceeds a documented bound, and no refused one is accepted), `test_max_size_query` (the largest query inside every limit parses and evaluates, and the budget case reports `too_expensive`), `test_truth_tables` and `test_tie_order`.

### Q-2 Fields

Fields are the columns of `list --json` (the work summary, `schemas/cli/list.json`, `work_summary` in `schemas/defs.json`), so the language adds no read: the TUI evaluates a query over the rows it already holds, and `list --query` over the rows `list` already selects.

| Field | Type | Source in the work summary |
|---|---|---|
| `id`, `key`, `site`, `board`, `phase`, `title`, `repo`, `branch` | text | the member of the same name; `id` is `site:KEY`; `title` is untrusted and only compared |
| `job` | text | `job.status`; null when `job` is null |
| `agent` | text | `agent.status`; null when `agent` is null |
| `merge_wait` | text | `merge_wait` (`agent_unfinished`, `others_open`, `not_landed`); null when none |
| `attention` | set of text | the `attention` array of reason names |
| `labels` | set of text | the `labels` array (`ticket=<KEY>`, `owner=ticket-work`, `repo=...`, `board=...`) |
| `pr` | set of text | `prs[].pr`, the display references of all linked pull requests |
| `pr_state` | set of text | `prs[].pr_state` over the entries with `counts` true; unknown while any such entry has a null `pr_state` (its first read has not happened) |
| `text` | free text | `LIKE` only; over `title`, `id` and `labels` (matches when any matches) |
| `pending` | number | the length of the `pending` array of ids |
| `prs` | number | the length of the `prs` array |
| `age` | duration | now minus `created` |
| `updated` | duration | now minus `updated` |
| `needs_attention` | boolean | `needs_attention`; usable bare |
| `foreground` | boolean | `job.foreground`; false when there is no job; usable bare |

`base` is not a query field: the summary does not carry it (`show` does), so it is shown in the detail pane only. A field that a newer store reports and this version does not know is not an `unknown_field` for stored rows (it is simply not addressable); a query word that is not in this table is `unknown_field`, and a condition on a value the row does not have is unknown, per the truth table.

`ORDER BY` accepts scalar fields only (not `attention`, `labels`, `pr`, `pr_state`, `text`: `order_by_not_allowed`). `ORDER BY age` and `ORDER BY updated` sort on the underlying timestamps `created` and `updated`, and `DESC` is newest first (the order `list` has today is `updated DESC`); a duration compared in a condition (`age > 7d`, `updated < 90m`) compares the age, so `updated < 90m` means "changed in the last 90 minutes". An unknown or absent value sorts last in both directions; ties end on `id` ascending (site as text, key by project then number, so `A-2` before `A-10`). The default order without `ORDER BY` is the one `list` has today (`updated` descending, ties on `id`).

### Q-3 Flags are sugar over the language

`list --phase P --phase Q` is `phase IN ('P','Q')`, `--needs-attention` is `needs_attention`, `--label k=v` is `labels = 'k=v'`, `--pr PR` is a `pr` condition (kept as a flag because it also matches by `pr_id`, which the language does not expose), `--board B` is `board = 'B'`. The implementation builds the flag filter and the parsed query as two predicates and ANDs them; flags are not rewritten into query text (so no text is built from user input). The flags keep their documented behavior, and a golden test per flag asserts `list --flag` and `list --query <the equivalent text>` return the same items.

### Q-4 Errors and exits

A syntax or type error exits 2 `invalid_argument`, reason `bad_query`, `details.position`; a word that is not a field is reason `unknown_field`; a non-scalar sort key is `order_by_not_allowed`; the evaluation budget is `too_expensive`. `--query` and `--query-file` together exit 2 `invalid_combination`; `--query-file` reads a regular file of at most 4 KiB (`-` is stdin; at most one `-` source per command, as everywhere, else `stdin_conflict`; the query itself is still at most 1000 characters) and a query that comes from a file may end in one newline. In the TUI the same errors show in the query panel under the line, with the position marked in a second line, and nothing is applied. Stage 1 added the reason `query_file` for a query file that cannot be used (missing, not a regular file, a symbolic link, over 4 KiB, not UTF-8, no standard input), `--query` or `--query-file` given twice is `invalid_combination` and `--query-file -` twice is `stdin_conflict`; the other choices it made where this section was open are listed at the end of the query language section of `interface.md`.

### Q-5 Default and persistence: config only

`browse.query` (default `null`) is the query browse starts with when `--query` is not given, and the only thing the key holds: no history and no other state. It is validated when used; an invalid one is a warning on the status line and is ignored (it never fails other commands, as ticket-queue's, and `list` does not read it). It is a normal config key (a closed key added to `schemas/config.json`, `config.example.yaml` and the Configuration table of `docs/interface.md`, in stage 2 together with `browse.refresh_interval`). The TUI never writes it. There is no history file and no saved view: the rule is that the interface adds no state, and a file the TUI writes next to the config is state. Within a session the panel keeps the applied queries in memory (up and down step through them); they are gone at exit. Cost accepted: a user who wants a default edits a YAML file, and a user who retypes a long query uses `--query-file` or a shell alias. If a durable need appears it is a later issue that adds the key to the interface first.

### Q-6 Panel and quick keys

`F` opens a modal panel: one query line (a Textual input, plain text), the error line, the match count and the count the query cannot decide (unknown), the list of session queries, and four presets that write a term into the line with `AND` (and remove it when it is already a top-level term): `1` `needs_attention`, `2` `phase IN ('working', 'in_review')`, `3` `pending > 0`, `4` `phase IN ('merged', 'failed', 'stopped')`. `enter` applies, `escape` cancels, `ctrl+u` clears the line. (As implemented in stage 5: the keys `1` to `4` act while the presets have the keys, which `tab` toggles, because in the line a digit is query text; the line is edited at its end only.) There is no form (forgectl's two-view form is the largest piece of its panel and the line is the language; adding a form later is additive). Applying a query never reads anything but the rows in memory. Presets are text, so what is shown is what is applied.

## Screens and states

Layout: header line (tool name, store path age marker), the list, a one-line status bar, a footer with key hints. At 100 columns or more the detail pane sits to the right of the list (list at least 50 columns); below that the pane replaces the list (`enter` opens, `escape` closes). At fewer than 40 columns or 10 rows a single message "terminal too small (need 40x10)" is shown and only `q` and `ctrl+c` act; no widget is laid out. Resize re-lays out on every size event, never raises, and keeps the selection (test: every size from 1x1 to 200x60 for the pure view, a fixed list for the app, see Testing, the forgectl #107 lesson).

### Main list

Columns: selection marker (`>`) and mark (`*` for a marked item), `id` (cut from the left so the key stays visible), `phase`, `attn` (`!` and the count of attention reasons, or `-`), `pr` (the first counting pull request as `#N open|closed|merged|draft`, plus `+k` for more), `age` (since `updated`), `title`. Each cell is cut to its width by terminal cell width with a trailing `…`; below 80 columns `title` and then `pr` are dropped before `id`, `phase` and `attn`. The selection stays on the same work id across a refresh while that item is listed; when it is gone it moves to the nearest row and the status line says so.

### Detail pane

The output of `show` as sections, `1` to `5` toggling while the pane has focus: Facts (id, title, phase, board, repo, branch, base, requested keys, job, agent, claim, cleanup, merge wait, lease age, created, updated), Pull requests (the links with tier, state and counts), Attention (reasons with their detail, sanitized), Pending (the records, with their ids and summaries) and Events (the last report first, status and summary, untrusted and cut to 20 lines, then the last 20 events; the last report is the first lines of this section, not a section of its own). It paints from the list row at once, then fills from one `show` read in a worker thread; an answer for an item the user has left is dropped.

### Dialog, query panel, help

`?` shows the key table generated from the same binding list the app uses (one source, so help cannot drift). A dialog waits for an explicit `y`; `n` and `escape` cancel; no other key does anything; it shows only sanitized text (A-2).

### States

| State | What the user sees | Keys |
|---|---|---|
| Loading | not shown: the first read is made before the screen opens, so there is no frame to put it in (a failure there is the start-up exit, a costly query is the warning line and an empty list) | |
| Empty store (no `state.db`, or no items) | "No work items. Start one with `ticket-work start`." | `q`, `?`, `r` |
| Empty result (query or retention hides everything) | "N items hidden by the query and M by the age rule (`a` shows finished items)"; the query is shown | all list keys |
| Stale (last read failed) | rows stay; the header starts `ticket-work browse  [stale: CODE]` and ends `read failed HH:MM:SSZ, data from HH:MM:SSZ` (UTC), and the status line says the same with `r retries`; the code is the command error code (`state_io`, `unsafe_state_dir`, ...) | `r` retries |
| Fatal store (newer schema, unsafe directory) at start | not entered: exit 12 before the screen | |
| Newer schema or unsafe directory during a session | the rows stay, marked stale as above, with the code | `q` |
| Action running | the status bar names it; during a terminal child the screen is suspended (A-4) | |
| Too small | the single message above | `q` |

Data age: the header always shows the age of the last successful read (`read 3s ago`), so a user can tell a frozen screen from a quiet store.

## Keys

No mouse is needed for anything. `?` generates the table. Keys on the list (the pane has `up`, `down`, `pgup`, `pgdn`, `home`, `end`, `1` to `5`, `escape`). The table lives here until stage 7 moves it into `docs/interface.md` (the docs test reads the table where it lives, Testing):

| Key | Action | Command run (A-1) | Mode |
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
| `s` | sync the item | `sync KEY` | terminal child, contacts tools |
| `S` | restart a `stopped` or `failed` item | `start KEY` | terminal child, contacts tools |
| `u` | resume the item's parked agent | `resume KEY` | terminal child, contacts tools |
| `U` | resume with an answer (a text box; the text goes on stdin) | `resume KEY --prompt-file -` | captured child, answer on stdin, contacts tools |
| `c` | confirm the item's open pending record (a picker when there are several) | `confirm ID` | terminal child, contacts tools |
| `x` | stop the item | `stop KEY` | terminal child, contacts tools |
| `X` | reject a pending record (picker) | `reject ID` | terminal child, contacts tools |
| `l` | link a pull request (a text box checked against the PR grammar) | `link KEY PR` | dry-run dialog, captured child |
| `L` | unlink a pull request (a picker of the item's links) | `unlink KEY PR` | dry-run dialog, captured child |
| `P` | prune the finished item | `prune --item KEY` | dry-run dialog, captured child |
| `d` | preview the item's events from live data | `sync --dry-run KEY` | captured child, contacts tools |
| `?` | help | | |
| `q`, `ctrl+q`, `ctrl+c` | quit (refused while a captured write is running, see A-6) | | |

Design guide §10 keys `q ? / enter r` are all present. Textual's command palette is disabled (its screenshot command writes screen contents, which hold titles, to disk), and the footer shows only the keys valid in the current context. A key whose action does not apply to the selected item's phase is not hidden; it runs the command's own refusal, shown in the status bar (B-3 means the TUI holds no rule about phases). The sole exceptions are keys that need an argument the item lacks (`c` and `X` with no open pending record; `L` with no links), which say so without running anything.

## Actions

### A-1 How a command runs

Every action is a child process: `<python> -P -m ticket_work <forwarded flags> <command> <args>`, started through `gateway.py` (new entries for starting this tool itself, so the fakes of the tests plug in at the same place as every other process). The forwarded flags are the browse invocation's own `--config`, `--decision-id` and `--verbose`/`--quiet` values, and the actor: the preflight resolves it once (Preflight order, step 5), and the same value goes to every child, captured and terminal alike, as `--actor` (the browse's own `--actor` when it got one, else `human:<me.name>` explicitly, so a child never depends on its own terminal detection or on a stdin that is not a terminal). A child uses the CLI entry, so usage checks, the Lookup rule, hooks, leases, audit and refusals are exactly the shell's, and the child's exit code (and, for a captured child, its `--json` error envelope) is the result. In-process calls (jobsctl's choice) were rejected: the commands take the terminal for their own dialogs and read `/dev/tty`, hold leases and install signal handlers, which must not happen inside a process that owns a full-screen terminal.

The model holds a fixed table of the tools each command contacts (for example `sync` and `start`: ticketctl, ticket-queue, agent-spawn, jobsctl, wtctl and forgectl as configured; `resume`: agent-spawn, jobsctl, ticket-queue; `stop`: agent-spawn, jobsctl, ticket-queue, ticketctl; `confirm` and `reject`: the tools of the record's write), and every place that runs a contacting command names the tools from it (B-5).

### A-2 Dialogs: dry run first, then the command

For a command with no question of its own (`link`, `unlink`, `prune --item`) the TUI runs the command with `--dry-run --json` as a captured child first and shows a dialog built from its answer: the exact command line (the fixed words and the id), the item's title and phase (sanitized), the plan fields the dry run returned, the tools the action contacts, and, for a refusal (exit 20 with a `reason`, or any error), the refusal and no `y` (the dialog is informational). On `y` it runs the same command without `--dry-run`, with the actor, captured. This is forgectl's D-54 pattern with ticket-work's `--dry-run` (which `stop`, `link`, `unlink`, `confirm`, `reject`, `resume` and `prune` all support), so the dialog shows what the command checked and not a guess. No `--yes` is passed, and none of these commands has a dialog that needs one. A `y` that arrives within 300 ms of the dialog opening is dropped (typeahead protection; the keys typed before the dialog are flushed).

`U` has no dry-run dialog and cannot choose `--mode`. Its only write is the answer text, delivered once on stdin (`--prompt-file -`), and `resume --dry-run` validates the answer file too (docs/interface.md, Resume as implemented (1)), so a dry run would read the answer from stdin a second time (verified in stage 6 against `src/ticket_work/resume.py`: `cli._resume_command` calls `read_answer` before the `--dry-run` branch, so the premise holds). The decision stands, and the reason is the cost: the TUI would have to deliver the typed text on standard input to two children, and the human would type the whole answer before any refusal is known (a dry run does return checks, a mode and refusals, so this is not because there is nothing to preview). The TUI checks the text itself before running (non-blank, at most 64 KiB, UTF-8, no NUL) and the text box with its own `y` is the confirmation. `u` and `U` pass no `--mode`, so the command's own default applies (the mode of the agent's last non-promotion run); choosing a mode is `ticket-work resume KEY --mode ...` in a shell.

For `sync`, `start` (restart), `confirm`, `stop`, `reject` and `resume` without an answer the command asks its own question or may do so (the sync dialog, the start confirmation matrix, the confirm review, the dismissal and rule confirmation of `stop`, the foreground run of `resume` without jobsctl) with the terminal, so the TUI shows no dialog of its own for them: it shows a one-line notice ("running `ticket-work sync KEY` in the terminal; contacts ticketctl and ticket-queue") for a moment, then runs the terminal child. A command whose decision is on the terminal is never answered by the TUI, which is why `stop` and `reject` are terminal children and not dry-run dialogs.

### A-3 Why no `start` of a new ticket

`start` with no key claims whatever ticket-queue ranks first, and `start KEY` needs a ticket that is not yet an item. Both begin outside the list the TUI shows, and an `--auto` start is cron's. A restart of a listed `stopped` or `failed` item (D-18, D-32) is within the list, so `S` offers that only. Everything else is `ticket-work start` in a shell.

### A-4 Terminal children

A terminal child (`sync`, `start`, `confirm`, `stop`, `reject`, `resume` without an answer) runs with the screen suspended. The terminal entry of the gateway starts it in its own process group in the same session as browse (not a new session: the child must keep the human's controlling terminal, as ticket-create's gateway does with `process_group=0`; the existing captured entry that uses `start_new_session=True` is not used for it), with stdin, stdout and stderr on `/dev/tty`. The sequence:

1. Install the signal handlers (before the suspend, so a signal in the moments around the start is not lost), leave the screen and raw mode (Textual's `suspend`; where Textual raises `SuspendNotSupported` the key is refused with a status message and nothing runs), take a termios snapshot of `/dev/tty`, discard pending input (`tcflush(TCIFLUSH)`).
2. Start the child; browse blocks SIGTTOU and SIGTTIN around `tcsetpgrp`, makes the child's group the terminal's foreground group, and sends SIGCONT to it after the hand-over. A child that stops itself (Ctrl-Z) is continued by browse, which waits for the child, never for the key.
3. While the child runs SIGTERM and SIGHUP are forwarded to its group (SIGKILL after a 5-second grace) and then end the browse with 143 or 129; a SIGINT sent to the browse is a no-op handler (not ignored, so the child does not inherit an ignore), because a real Ctrl-C reaches the child's foreground group. When the child's leader exits, browse kills the rest of the group (SIGTERM, then SIGKILL after 5 seconds).
4. After the child exits: take the terminal's foreground group back (again with SIGTTOU and SIGTTIN blocked), discard typeahead with `tcflush(TCIFLUSH)` immediately and before anything is printed, then print on the terminal `[<command> exited N] press enter to return` and wait for the key (this pause is this design's own addition, not prior art), restore the snapshot with `tcsetattr(TCSAFLUSH)` and redraw. The status bar then shows `<command> exited N` (the reason from `--json` is not available here, which is why captured actions are used wherever the command has no question of its own). The tools the command contacted are named in the status line.
5. After any child that may have changed a work item the list is re-read.

The terminal-handling code (process groups, `tcsetpgrp`, signals, the child) is all behind the gateway (Testing, boundary constraint).

### A-5 Captured children

A captured child gets stdin `/dev/null` (or, for `U`, a pipe holding the answer text, at most 64 KiB, closed after writing), a new session (`start_new_session=True`, no terminal), `--json`, the actor, a 120-second timeout (the command's own `sync.call_timeout` governs what it does inside), and its stdout and stderr read up to 1 MiB each; the shown text is at most 64 KiB, sanitized as a body. The result line is built from the parsed envelope: exit code, `code`, `reason` and the sanitized message, never from raw output. A child that exceeds a bound is stopped by process group (never by name or pattern) and reported as failed; a stopped, cancelled or killed write says that the item may have changed and that the list was re-read. Exit 13 and 20 can occur for the captured commands (`U`, `l`, `L`, `P`, `d`): the status line shows the exit, the `reason` of 20 (for example `live`, `not_active`, `busy`) or, for 13, "waiting for confirmation: `c` on this item"; the dialog flow offers no way to answer a pending record, which is what `c` and `X` are for. `U` resumes with jobsctl present; without jobsctl `resume` runs the job in the foreground and the bound applies, so the status line says "timed out" and the run is ended as a shell would end it (the command's own signal handling): an answer without jobsctl is `ticket-work resume KEY --prompt-file F` in a shell. The pull request reference typed for `l` is validated before the dialog by the same grammar as the command (a URL or `host/<full project path>#N`, at most 512 characters, no control or format characters, no leading `-`) and passed after `link KEY`, so an argument can never be read as a flag.

### A-6 Quit while an action runs

A captured child that writes (anything but `d`) is never cut off by a quit: `q`, `ctrl+q` and `ctrl+c` are refused with a status note until it returns (forgectl D-54), while a dialog or a dry run in flight (nothing written) can be abandoned. `d` is read-only and is stopped by process group on quit. A signal (SIGTERM, SIGHUP, SIGINT) always ends the browse (T-2) and stops the running child as it does for a terminal child; the child's own crash-safety (write-ahead records, repair) is what protects the data, as it is for a killed shell. The SIGKILL of a child's group cannot reach a process that a sibling tool the child started has put in a session or group of its own.

## Terminal behavior

### T-1 No terminal, no extra

`browse` needs Textual (the extra, see Dependency) and a terminal: stdin and stdout are terminals, `/dev/tty` opens and `TERM` is neither unset nor `dumb` (cursor addressing is unavailable on `dumb`, so a full-screen interface cannot run). Without the extra it exits 2 with reason `tui_missing` and the install command; without a terminal, or with `TERM=dumb`, it exits 2 with reason `no_terminal`. Both checks run first of all (Preflight order), before the store is opened and before anything is written, and the message names the CLI equivalent (`ticket-work list`, `ticket-work show KEY`). `browse` never waits for input without a terminal. `browse --json` exits 2 `invalid_combination` (the screen has no JSON form, and `list --json` is the scriptable path).

### T-2 Signals and restore

Handlers for SIGINT, SIGHUP and SIGTERM are installed before the first draw. Each ends the app through its normal exit, which restores the terminal (alternate screen, raw mode, cursor, echo) and stops every timer and every child, then exits 130, 129 or 143 and writes nothing, the result file included. An unexpected error restores the terminal first and exits 1 `internal` with one sanitized line. The terminal disappearing (a hangup) ends the app the same way; a read or write on the closed terminal is caught, never an endless loop (a pty test, as gatectl's).

### T-3 Colors and accessibility

The screen uses Textual's ANSI theme so the terminal's own colors show and no fixed background is drawn (design guide §10). Color is never the only carrier: phase and attention are words and symbols (`!`), the selection is a `>` marker plus reverse video, a mark is `*`, stale rows say `[stale]`, a refused action says so in words. `NO_COLOR` set turns every color off and the screen stays complete (a test renders the screen with colors off and asserts every state is distinguishable in the text); `TERM=dumb` is refused (T-1; the pty tests force `TERM=xterm` and one separate test uses `TERM=dumb`). No information is conveyed by position alone: counts are written. Everything is reachable by keyboard; focus is always visible (a marker, not only a color); the help screen lists every key. Screen readers are not a goal of a full-screen terminal application; the CLI (`list`, `show`) is the accessible route and the footer says so in the too-small and no-terminal messages.

### T-4 Text

Every string from the store (titles, attention detail, last report, pending summaries, status names, link references) and every captured child's text passes the output sanitizer (`sanitize.py`: C0, C1, DEL, bidi and invisible characters become `<U+XXXX>` markers, line and body limits), then is drawn as plain text: Textual markup is off for every widget, and the rendering code builds `Text` objects from the sanitized string, never from a string that could hold markup. A title such as `[@click=app.quit]x[/]`, an OSC 52 or CSI sequence, a bidi override, a 100,000-character line and an invalid surrogate are fixtures. Wide characters and combining marks are cut by cell width (Rich's `cell_len`, already a Textual dependency); the sanitizer has no combining-mark rule and the TUI adds none (the one shared sanitizer is the whole text rule).

### T-5 macOS and Linux

Both are supported; CI runs Linux only (design guide §14), so macOS is covered by local checks. The design avoids platform code on purpose: terminal handling is Textual plus `termios`, `tty`, `signal` and `os.tcsetpgrp` (POSIX, same on both), `pty` for tests (POSIX), no `/proc`, no `epoll`, no `signalfd`, no `prctl`. Known differences handled: macOS `/dev/tty` and `TIOCSWINSZ` behave as on Linux in the pty tests but are checked by hand; Terminal.app and iTerm2 differ in alternate-screen restore and in truecolor (the ANSI theme avoids truecolor); the default `TERM` on a bare macOS pty may be `xterm-256color`, tests set `TERM=xterm` explicitly; `SIGWINCH` delivery is the same. The macOS checklist rows are written in stage 7 (list there) and run by a human in Terminal.app and iTerm2. WSL behaves as Linux.

## Read path and refresh

The list is built by the function `list` uses (the work summary objects of `schemas/cli/list.json`, in process, store only), and the detail by `show`'s. The store is opened the way those commands open it: `Store.open(create=False)`, the store's ordinary connection (not a `mode=ro` URI, which could not run the migration), nothing created. When the schema is older, the first read migrates it, which is those commands' existing write: a first `browse` after an upgrade behaves as a first `list`, and B-2's invariant and its test name that case; a newer schema is exit 12 `schema_newer`. No lease is taken and nothing is held between reads: each read opens, reads in one transaction and closes, so the TUI holds nothing between reads. A read is not free of the write lock, though: `Store.open` runs `BEGIN IMMEDIATE` even with `create=False`, as it does for `list`, so a read can wait behind a writer such as a long `sync` for up to the store's busy timeout (10 seconds) and then fails and shows as stale. The screen itself never waits, since reads run in a worker thread; this is the existing behavior of `list`, which the TUI shares, and it is not changed here.

Refresh is `browse.refresh_interval` (planned config key, default `5s`; `0` turns it off; otherwise 1 second to 1 day, anything else exits 2 `invalid_config`), and `r` forces it. A tick first checks the modification time and size of `state.db` and its `-wal` file (a cheap stat) and reads only when one changed or at least 30 seconds passed, so an idle store costs a stat per tick. Reads run in a worker thread; a read that answers after a newer one is dropped; a failed read leaves the old rows, marks them stale and shows the code; the next successful read clears it. Selection, scroll offset and the open pane survive a refresh, and rows whose data changed are marked `[changed]` until the next key (a text marker, bold as an extra, never color only). Every exit path stops the timer and joins the worker (forgectl #127).

## Dependency

One new optional dependency: Textual, as the extra `tui` (`ticket-work[tui]`): `tui = ["textual>=8.2,<9"]`, and `textual>=8.2,<9` in the dev group for the tests. Reasons: design guide §3 names Textual for TUIs; six sibling tools use it (forgectl, jobsctl, ticket-queue, ticket-create, agent-spawn, pr-watch), so users have it installed and maintainers know it; it provides the input widgets, resize, suspend, and the headless `run_test` driver (Pilot) that the tests below rely on, which a `curses` implementation would have to rebuild. Alternatives considered: stdlib `curses` (ticketctl, gatectl, wtctl): no dependency, but no input widgets, no Pilot, wide-character handling by hand, and a second TUI style across the family; `prompt_toolkit`: no sibling uses it. The core install keeps `pyyaml` and `jsonschema` only; Textual is imported inside the `browse` handler, by the first preflight check, so every other command pays nothing and works without the extra. Pinning: the lower bound is the highest minimum a sibling declares (8.2) and the upper bound the next major, the same range forgectl uses; `uv.lock` pins the exact version and its transitive packages (Rich, Pygments, markdown-it-py, mdurl, mdit-py-plugins, linkify-it-py, uc-micro-py, platformdirs, typing-extensions) for the repository's CI. License: Textual and Rich are MIT; the implementing stage records the licenses of the resolved transitive set in `docs/design.md` (Dependencies of the tool itself) and adds a test, `test_tui_dependency_licenses`, that reads the resolved package names from `uv.lock` and the license metadata of the installed packages (skipped when the extra is not installed) and fails if any license is not permissive (MIT, BSD, Apache-2.0, PSF, ISC). The README install line gains `uv tool install 'ticket-work[tui] @ git+https://github.com/agent-workflow-kit/ticket-work'` next to the existing plain line (which stays literal, `tests/test_readme.py` checks it). Rich's `cell_len` is used directly for width cutting (a Textual dependency, not a separate one). `types-` stubs are not needed (Textual ships types).

## Testing

Three layers, from cheap and many to real and few. Every test runs offline against fakes; nothing contacts a real tool, host or terminal emulator.

1. **Pure view model, no Textual and no terminal (the bulk).** `src/ticket_work/browse/model.py` holds the state (rows, filters, query text, selection, scroll, pane, marks, dialog, status) and a `handle(key, size) -> list[Effect]` reducer; effects are data (`Read`, `RunAction(argv, mode, stdin)`, `Quit(exit)`, `WriteResult`), and `view(size) -> list[str]` returns the screen as lines. `actions.py` builds the argument vectors and the dry-run dialogs; `source.py` reads the store; `query.py` is the engine; none imports Textual (an import test enforces it, the same way the sibling modules are checked). Tests: the key table (every key in every context yields its effect), the argv per action as golden files (including that a hostile title never appears in any argv), the query engine (conformance vectors, a property test that the parser never raises and never exceeds its bounds on arbitrary text, three-valued truth tables, ordering with unknown values, `list --query` equals the flag-equivalent), the layout through the pure `view()` at every size from 1x1 to 200x60 (never raises, never exceeds the width in cells, keeps the selection), refresh selection retention and stale marking, and the B-1 closed set of commands.
2. **Pilot tests of the Textual app (a thin layer).** The app is `view` plus key and size events; `App.run_test(size=...)` drives it inside `asyncio.run` (no plugin), with a `FakeSource` (rows and details, with failures injected) and a `FakeRunner` that records the argv and returns scripted outcomes through the gateway seam. Tests cover: first paint, key to effect wiring, the dialog flow (dry run, `y`, run; `n`; an early `y` ignored), markup off with the hostile fixtures, resize, colors off, the quit refusal while a write runs, the timer stopped on every exit path. The Pilot size list is fixed, not a full sweep: 1x1, 39x9, 40x10, 79x24, 99x24, 100x24 and 200x60, plus a width sweep from 1 to 200 at one height (24). The full 1x1 to 200x60 grid belongs to the pure `view()` layer. Waits are on state (`await pilot.pause()` until a model predicate holds, bounded by a deadline), never on sleeps (forgectl #114), and the test environment is built from scratch: `HOME`, `XDG_*`, `TERM=xterm`, `NO_COLOR` cleared or set per test, no `BROWSER` or `DISPLAY` (forgectl #85), and an empty `PATH` unless a test needs a fake binary found explicitly (project rule).
3. **A few real pty tests.** A small harness over `pty.openpty` (skipped where `pty` is unavailable) runs the real `ticket-work browse` with a scratch `HOME` and state directory built by the process fixtures and with `tests/fakebin/` siblings on an explicit `PATH`: it refuses a pipe on stdin or stdout (exit 2, `no_terminal`, within a bounded wait), refuses `TERM=dumb` (a separate test; the others force `TERM=xterm`) and refuses without the extra; draws and quits on `q` with the terminal restored (termios compared before and after); ends with 129, 130 and 143 on the signals with the terminal restored and nothing written; ends when the terminal is closed; follows a `TIOCSWINSZ` resize; and runs one terminal child (`sync`) against the fakebin siblings. The terminal-child tests are deterministic: the fakebin child prints a marker, reports `signal.getsignal(SIGINT)` and its process group and whether it is the terminal's foreground group, then blocks on a FIFO the test releases; the test waits for the marker, types bytes, releases the child, and asserts the typed bytes never reach the app after the restore (typeahead discarded), the child had the terminal and its own process group in the browse's session, and the termios state equals the snapshot. Every wait is gated on output and bounded; only the exact PID the test started is signaled.

Plus: the B-2 invariant test (a Pilot session presses every key against a populated temp state directory with a fake runner and asserts the invariant of B-2: no new file but WAL and SHM, equal table dumps, audit and log bytes and configuration, with the migration case separate), the `--json` golden for `browse-result.json`, the schema-sync test (Errors and exit codes), a docs test that every key in the key table equals the binding list that generates the help (the test reads the table where it lives: this document until stage 7, `docs/interface.md` after stage 7 moves it, so the document cannot drift), and `make verify` unchanged in shape (ruff, pyright, pytest, pymarkdown). The live suite gets no new test: a TUI against real services is a human check (macOS checklist and the 1.0 rows).

### Tests with and without the extra

Textual is optional, so every stage states what runs in both environments. The suites that must not need it: the query engine, the model, the argv builders, the preflight and the gateway (all of `tests/` except the Pilot files). `tui_missing` is tested without uninstalling anything: a subprocess runs `ticket-work browse` with a meta-path finder that raises `ImportError` for `textual` (or `sys.modules['textual'] = None`), so it passes whether or not the extra is installed. A test imports `query`, `browse.model`, `browse.actions` and `browse.source` in a fresh interpreter with that finder installed and asserts the import succeeds (Textual is never imported by them). Pilot tests use `pytest.importorskip("textual")`, so a run without the extra skips them and everything else passes. No coverage gate exists (neither `Makefile` nor `pyproject.toml` has one), so the skipped Pilot files protect nothing and need no workaround.

### The gateway boundary

`tests/test_boundary.py` forbids `subprocess`, `asyncio`, `pty`, `multiprocessing`, `os.fork` and `os.spawn*`, `eval`, `exec` and `__import__` in every module under `src/ticket_work/` except the top-level `gateway.py`. Textual runs its own event loop inside `App.run()`, so no module of ours imports `asyncio`; the one module that imports Textual (`browse/app.py`) uses only `import textual`, which the test does not forbid, and the Pilot tests, which need `asyncio`, live under `tests/`. All child, process-group, `tcsetpgrp` and tty-restore code lives in new entries of `gateway.py`; the `browse/` modules may use only `termios`, `tty`, `signal` and the gateway. The pty tests live under `tests/` and may use `pty` (the rule is for `src`).

## Implementation plan

Seven stages, each one issue and one PR, test first, each leaving `make verify` green and the repository releasable. Stage 2 follows stage 1; every later stage follows the one before it. Every stage runs its tests with the Textual extra and without it (the previous section): stages 1 and the pure parts of the others must pass without it, the Pilot and pty parts with it.

1. **Query engine and `list --query`.** `src/ticket_work/query.py` (Q-1 to Q-4, the reasons `bad_query`, `unknown_field`, `order_by_not_allowed` and `too_expensive` added to `schemas/defs.json` and the error list of `docs/interface.md`), `list --query` and `--query-file`, the flag equivalence, the conformance vectors with the pinned ticket-queue version, `docs/interface.md` entries for `list` moved from planned to implemented. Acceptance: the conformance vectors and the three-valued tables pass; the parser never raises and respects every bound on fuzzed text (named tests above; hostile Unicode, a 10 MB input, deep nesting, a `LIKE` ReDoS shape); a max-size query evaluates and a `too_expensive` case exits 2 with the reason; `--query-file` is tested for the 4 KiB cap, `-` as stdin, at most one stdin source, and `--query` with `--query-file` giving `invalid_combination`; a query never widens retention without `--all`; a field a newer store adds makes that condition unknown; ties follow the documented order; `list --query` output validates against `schemas/cli/list.json`; each existing flag equals its query form; a bad query exits 2 with a position and prints nothing else; no Textual import anywhere. Runs without the extra only.
2. **Browse skeleton: preflight, signals, result file, config keys.** The `tui` extra and dev pin, `browse` registered, the full preflight order of the command surface, `tui_missing`, `no_terminal` (including `TERM=dumb`), `human_only` (an `auto:` actor, and no `--actor` with stderr not a terminal, while an explicit human `--actor` passes with stderr redirected), `invalid_combination`, signal handling with exits 129, 130 and 143, `q`, an empty screen, and the result file for `back` only (`schemas/cli/browse-result.json`, atomic, 0600). Also: the `README.md` line `ticket-work browse` (so `tests/test_readme.py` finds it among `PUBLIC_COMMANDS`) and the `[tui]` install line next to the literal `uv tool install git+https://github.com/agent-workflow-kit/ticket-work`; `schemas/defs.json` reasons (`tui_missing`, `no_terminal`, `result_file`, `bad_focus`) and the signal exits in `docs/interface.md` with the schema-sync test; both config keys `browse.query` and `browse.refresh_interval` in `schemas/config.json`, `config.example.yaml` and the Configuration table of `docs/interface.md`; the licence test and record in `docs/design.md`. Acceptance: without the extra exit 2 `tui_missing` (meta-path finder test); without a terminal or with `TERM=dumb` exit 2 `no_terminal` before the store is touched; `auto:` actor, `--yes`, `--dry-run` and `--json` refused in the documented order; real-pty tests for `q`, 129/130/143 with the terminal restored and nothing written, hangup, and the result file for `back` (atomic, 0600, nothing on other exits); every other command still imports and runs without Textual installed.
3. **View model, layout and help.** `browse/model.py`, `view()`, the list columns over fake rows, the too-small screen, resize, sanitization, colors and `NO_COLOR`, marks, `o` and the result file with intent `open`, `?` help generated from the binding list with the docs test of the key table (reading it from this document). Acceptance: the layout property test over every size 1x1 to 200x60 on the pure view and the fixed Pilot size list; hostile-text fixtures render as plain sanitized text; the key table equals the binding list; `NO_COLOR` render test; the result file with `open` and marks (atomic, nothing on other exits); the timer and worker stop on every exit path. Pure tests run without the extra, Pilot tests need it.
4. **Source, detail, refresh and states.** `browse/source.py`, the detail pane (`show` read in a worker), refresh with the stat check, stale and empty states, `--focus`, the B-2 invariant test (including the migration case). Acceptance: selection survives refresh; stale marking and recovery; an idle store costs no read between changes; empty-store and empty-result messages; `--focus` selects and opens, ambiguity leaves a notice; B-2 holds for a read-only session of every key; the migration case writes only the migration.
5. **Query panel, `/` filter and the retention toggle.** The panel, presets, session queries, the `/` filter, `a`, `browse.query` applied at start with its warning behavior. Acceptance: panel applies only valid text and shows the position of an error; counts of matching and undecided rows; presets add and remove their terms; an invalid `browse.query` warns and is ignored; nothing is written to disk by any panel key (the B-2 invariant test).
6. **Captured actions with dry-run dialogs.** `actions.py`, the gateway entry that starts this tool as a captured child, the dialog flow, `l`, `L`, `P`, `U` (answer on stdin) and `d` (live preview). Acceptance: argv golden files per action; the dry run precedes the writes of `l`, `L` and `P` and a refusal shows with no `y`; `U` has no dry run (A-2); a hostile title never reaches argv or env; the actor is the resolved one on every child; no `--yes` anywhere; output and time bounds; quit refused while a write runs; the closed command set test; a refused action shows the command's own reason, and exit 13 and 20 results show as stated in A-5; the contacted tools are named.
7. **Terminal children, docs and macOS.** The terminal gateway entry; `s`, `S`, `u`, `c`, `x`, `X`; suspend and restore, process group and foreground hand-over, Ctrl-Z in the child, typeahead flush before the pause line, signal forwarding, `SuspendNotSupported`. Then the finish: the key table moves into `docs/interface.md` (the docs test now reads it there), the `#browse-planned` anchor link in `docs/design.md` D-45 is fixed, `docs/interface.md` and `docs/plan.md` entries leave "planned", README section and the decision in `docs/design.md`, and the macOS checklist rows are written in `docs/` (run by a human, recorded as pending in the 1.0 list): draws; resize; `q`; SIGTERM from another tab restores the terminal (`stty -a` shows `echo`); a suspended child (`sync`) returns cleanly; Ctrl-Z in a child; typeahead during a child is discarded; `TERM=dumb` is refused; `NO_COLOR`; behavior in Terminal.app and iTerm2. Acceptance: the deterministic pty tests of Testing (the child had the terminal and its own group, the TUI never answers its dialog, SIGTERM and SIGHUP reach the child's group and end the browse with 143 and 129, a SIGINT leaves no ignored handler in the child, typeahead is discarded, the terminal is restored with termios equal, the list is re-read after the child); the key table equals the binding list where it lives now; the checklist rows exist; no step of the plan remains marked planned.

Out of this plan, as later issues if wanted: a query form in the panel, a durable default written by the TUI (interface change first), sort by header, `start` of a new ticket from the list, and the TUI as a `ticket-work dashboard` of the harness (that is `awkit dashboard`, design guide §10 deviation).

## Decisions

| ID | Decision | Rationale |
|---|---|---|
| BT-1 | Actions run as child processes of the public CLI, never in process | the commands own the terminal for their dialogs, hold leases and install signal handlers; a child gives the shell's exact behavior and exit code (ticket-create's pattern; jobsctl's in-process call fits a tool with no dialogs) |
| BT-2 | Commands with no question of their own (`link`, `unlink`, `prune --item`) get a TUI dialog built from their `--dry-run`; commands that decide on the terminal (`sync`, `start`, `resume`, `confirm`, `stop`, `reject`) run as terminal children with no TUI dialog | the human sees what the command checked (forgectl D-54), and no `y` of the TUI can answer a command's own question |
| BT-3 | The TUI never passes `--yes` or an override | design guide §10 allows `--yes` after the TUI's own dialog, but no ticket-work command that needs a dialog lacks one, so the stricter rule costs nothing |
| BT-4 | ticket-queue's query grammar, implemented again, with a conformance table pinned to a sibling version | same user population and object kind; two other dialects already exist and a third would add confusion; no sibling import |
| BT-5 | No history file, saved views or "set default" key; `browse.query` is the only default query and holds no state | the issue's "adds no new state"; forgectl and ticket-queue do write these files, which is the lesson of what not to copy |
| BT-6 | The query panel has a line and presets, no form | the form is the largest part of forgectl's panel and the line is the language; adding a form later is additive |
| BT-7 | Refuse without a terminal or with `TERM=dumb` (exit 2 `no_terminal`), without the extra (`tui_missing`), before the store is opened | forgectl does not and runs until killed (its checklist 7.7); jobsctl, ticket-create and gatectl refuse; exit 2 follows ticket-create and jobsctl (ticket-queue's 12 means "a lower tool failed" here) |
| BT-8 | No automatic live read; `d` is the one explicit live preview, and every contacting action names its tools | offline-safe by default; a periodic poll would add the rate-limit machinery forgectl needed and make the screen cost money |
| BT-9 | Store refresh by stat check with a 30-second backstop | the read is local and cheap, but a stat per tick is cheaper and the backstop covers a missed file event |
| BT-10 | View model, query engine and argv builders have no Textual import; Textual is a thin layer; all process and tty code is behind the gateway | most behavior is tested without a terminal and fast; the pty layer stays small; `tests/test_boundary.py` allows no process code elsewhere |
| BT-11 | Textual `>=8.2,<9` as the optional extra `tui` | design guide §3; six siblings; Pilot; the core install is unchanged |
| BT-12 | `--focus`, `--result-file` with intents `back` and `open`, `--query` | design guide §10 (`--focus`, `--result-file`); `--query` is the one flag the language adds |
| BT-13 | Exit codes 129, 130 and 143 for signals, 12 and 1 for an unusable store exactly as `list`, 2 for usage, with one code and reason table | ticket-create's signal table; the store codes are `list`'s; the schema-sync test keeps the table and `defs.json` equal |
| BT-14 | No `start` of a new ticket in the TUI | it begins outside the list; restart of a listed item is `S` |
| BT-15 | Keys that cannot apply to an item run the command's own refusal, except where an argument is missing | B-3: the TUI holds no phase rule, so it cannot disagree with the commands |
| BT-16 | Terminal children run in their own process group in the browse's session with the terminal handed over by `tcsetpgrp`, never a new session; `U` and the dry-run dialogs use captured children | the child must keep the human's controlling terminal (ticket-create's gateway does the same); captured children have no terminal and need none |
| BT-17 | The actor is resolved once in the preflight and forwarded to every child, captured or terminal | a child never depends on its own terminal detection; `human_only` is decided once, before the store is opened; with no `--actor` stderr must be a terminal too (the default-actor rule), with an explicit `--actor` it need not be |
| BT-18 | Order of `ORDER BY age` and `updated` is on the underlying timestamps, newest first on `DESC`; durations in conditions compare the age | it keeps the default order of `list` expressible as a query and keeps `updated < 90m` reading as "recent"; the difference from ticket-queue is in the dialect table and the conformance vectors |
