# macOS checklist

Steps a human runs on macOS before 1.0. CI runs Linux only, so nothing here has been run by the tool's authors and no row below is a result: every row is pending until a person fills in the date, the tool versions and the outcome. The other platform checks of the 1.0 requirements (opener, crontab, `PATH` in cron, file locking, sandbox and tmux behavior; issue #42) will be added as further sections of this file.

How to record a run: copy the table of a section, fill the columns `Date`, `Terminal`, `Versions` (macOS, Python, Textual, `ticket-work --version`) and `Result` (pass, fail with a short note), and commit the filled copy or link it from the issue.

## browse (issue #124)

The checks of the work-item terminal interface `ticket-work browse` (`docs/interface.md`, browse, and `docs/design/browse-tui.md`, T-5). Run each row twice, once in Terminal.app and once in iTerm2, on a store with at least two work items (a scratch `XDG_STATE_HOME` and `TICKET_WORK_INSTANCE`, and siblings that are installed or not: a row that needs one says so), with `TERM` as the terminal sets it (`xterm-256color`) unless the row says otherwise. `stty -a` is the check that the terminal is as it was.

| # | Step | Expected | Terminal.app | iTerm2 |
|---|---|---|---|---|
| B1 | `ticket-work browse` | the list draws (header, rows, status line, footer) and the terminal's own colors show; no fixed background | pending | pending |
| B2 | Resize the window, larger and smaller, down below 40 columns or 10 rows and back | the screen is laid out again at every size, the selection stays, `terminal too small (need 40x10)` shows below the limit and only `q` acts there | pending | pending |
| B3 | Press `q` | the screen is left, the shell prompt is back with the normal screen contents, `stty -a` shows `echo` and `icanon` as before, exit status 0 | pending | pending |
| B4 | From another tab: `kill -TERM <pid of browse>`, then again with `kill -HUP` and `kill -INT` | the terminal is restored (`stty -a` shows `echo`), nothing is printed, exit status 143, 129 and 130 | pending | pending |
| B5 | Press `s` on an item, answer the command's own question (`n`), then Enter at `press enter to return` | the screen is left, the one-line notice shows, the dialog of `sync` works on the terminal, the pause line names the exit, Enter brings the list back whole and the status line says `sync ... exited N` | pending | pending |
| B6 | In a child (`s`), press Ctrl-Z while it waits for its answer | the child is continued at once and asks again; browse does not wait for a key, the terminal is not left stopped or without echo | pending | pending |
| B7 | In a child (`s`), press Ctrl-C | the child ends by its own handling (the question is declined); browse shows the pause line and comes back, and does not exit | pending | pending |
| B8 | Type `qqq`, Enter and other keys while a child runs, then finish the child and press Enter at the pause line | the typed keys are discarded: the list is back, `browse` is still running and acted on none of them | pending | pending |
| B9 | While a child runs, send `kill -TERM <pid of browse>` from another tab; then again with a child that has ended and the `press enter to return` line showing (the signal must be noticed there too, with no key pressed) | the child's process group is stopped, the terminal is restored (`stty -a` shows `echo`), browse exits 143 and prints nothing, also at the pause line | pending | pending |
| B10 | Paste several lines into the `/` filter, the query panel (`F`) and the `l` text box | the paste is plain text on one line with control characters dropped; nothing is run | pending | pending |
| B11 | `TERM=dumb ticket-work browse` | exit 2, `no_terminal`, nothing drawn | pending | pending |
| B12 | `NO_COLOR=1 ticket-work browse` | the screen is complete without color: selection `>`, marks `*`, attention `!N`, states as words | pending | pending |
| B13 | The `tcsetpgrp` hand-over: in a child (`s`) with `ps -o pid,pgid,tpgid,stat -p <child pid>` from another tab | the child's `pgid` equals the `tpgid` of the terminal while it runs, its session is browse's, and after it ends the terminal's foreground group is browse's again | pending | pending |
| B14 | After any child, the screen's alternate-screen contents | no residue of the child's output is left on the redrawn screen, the scrollback holds the child's output | pending | pending |
