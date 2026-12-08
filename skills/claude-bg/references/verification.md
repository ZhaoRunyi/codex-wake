# Verification

After a Claude Code CLI or VS Code extension upgrade, verify with expendable sessions in a trusted
workspace (outputs under `/tmp`):

1. `claude --bg` starts, and `claude agents --json --all` lists the row with `sessionId`.
2. `--bg --resume` of a stopped plain (non-background) session continues the same ID with flags.
3. `--bg --resume` of a stopped background session continues the same ID without flags; with
   flags it starts a copy and says so.
4. `--bg --resume` of a running session starts a copy (`fork` relies on this, `same-id` avoids it).
5. `deliver` to a live idle background session returns `delivered` on the first attempt, and the
   target answers.
6. `deliver` to a stopped session defaults to `offline-pending` (exit 3). With explicit
   `--offline background`, it returns `resumed-in-background` with the same ID.
7. `handoff --mode fork` of a live sidebar session is armed and the copy's status `SendMessage`
   arrives in the sidebar.
8. `handoff --mode same-id` waits while the session is live and continues the same ID after
   `claude stop`.
9. A `claude-wake` watcher wakes an idle sidebar session (see the claude-wake skill).

Historical baseline (before the pending-by-default delivery change; that change needs new live verification):
reference run on 2026-10-30, a Linux host over VS Code Remote SSH: CLI `2.1.308`, extension
`anthropic.claude-code-2.1.314`, gateway `ANTHROPIC_BASE_URL`, sidebar in `auto` mode. All nine
checks passed. The relay first ran in `auto` and the classifier blocked one send; `dontAsk` with
pre-allowed tools fixed that. Live delivery took about 14 s, the idle-sidebar wake about 23 s from
match to consumption.
