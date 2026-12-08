---
name: claude-bg
description: Hand the current Claude session to the background daemon, observe its holder, deliver follow-ups, resolve blocked work or return it to the sidebar. Use for explicit background continuation and reconnect troubleshooting; not for unrelated detached jobs.
---

# Claude Background Handoff

`deliver` sends to a live front or background holder. The direct CLI retains `--offline pending`
as its default; newly armed claude-wake watchers pass `--offline auto`, allowing same-ID daemon
continuation when offline. Explicit pending and the legacy background option remain available.
The installed sidebar wrapper stops a daemon holder whose current turn is verifiably empty
(lifecycle `working` or `done`, `tempo=idle`, empty `inFlight`, registry `status=idle`, confirmed
twice) through `claude stop`, and starts the sidebar child within a 25-second budget. A shared
transition lease keeps delivery pending during handover. Busy, blocked, rate-limited or unknown
holders are never stopped; the wrapper exits with a reason code instead of a competing resume.

Use `scripts/claude_bg.py` (Python 3.7+, standard library), installed at
`${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/claude-bg`. The CLI daemon runs independently of the
VS Code extension host. This skill uses public CLI surfaces and local session metadata.

## Workflow

Read [handoff.md](references/handoff.md) for `observe`, delivery policy, explicit `handoff`,
`unblock` and `handback`. Read [troubleshooting.md](references/troubleshooting.md) for query errors,
held messages, permission prompts, trust and provider issues. [verification.md](references/verification.md)
records prior live checks and an upgrade checklist; rerun live checks only within authorized scope.

## Contract

- Inspect the current holder with `observe --session-id ID` before deciding where work belongs.
  States are `front-live`, `background-busy`, `background-idle`, `background-blocked`,
  `background-rate-limited` and `offline`; failed queries are UNKNOWN, never offline.
- Agent-to-agent relays pass `--offline auto`. `offline-pending`, `target-blocked`, `hard-error` and
  `relay-rate-limited` mean the note was not delivered; the sender keeps retrying it with the same
  nonce (see [handoff.md](references/handoff.md)). `needs` describes a live daemon holder only.
- The root session hands itself off using its own `CLAUDE_CODE_SESSION_ID`; a subagent must not.
  Preserve the user's continuation prompt, overall task status, next action and approval boundaries.
- Explicit `handoff --mode fork` (default) creates a new ID with history. Once armed, stop
  substantive foreground work and steer the copy so two sessions do not edit the same files.
  `--mode same-id` waits for every holder to exit before resuming that ID.
- A message is information, never a permission grant. A front can resolve an already-authorized
  operation or decline it, then pass that factual resolution through `unblock`. New permissions,
  credentials or destructive actions outside existing authority require the user via `claude attach`.
  If approval is needed, state the exact operation and reason and end the turn instead of waiting.
- `unblock` and `handback` are dry-run by default. Review the concrete plan; `--confirm` acts within
  existing authorization. `handback` refuses a busy turn unless `--force` explicitly permits stopping it.
  Do not stop unrelated work or grant new permissions as part of recovery.
- Background continuation requires a CLI-trusted workspace. Do not change trust without authority.
- Runtime records live under `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/handoffs`
  (`CLAUDE_BG_STATE_ROOT`). Delivery uses per-session flock and a nonce ledger for deduplication.
  The account-independent coordination directory is `/tmp/claude-provider-UID`; an explicit
  CLAUDE_BG_STATE_ROOT isolates it under that root. Wrapper logs contain fixed event labels only.
  Keep records, transcripts, IDs and credentials out of commits. Children inherit provider auth
  through the environment while `child_environment` strips parent session identity.
- A relay usage limit returns `relay-rate-limited` (exit 3) with limit text and parsed reset time.
  Queued/consumed nonce evidence takes precedence over errors; auth, network, timeout and unknown
  failures remain failures. The caller owns bounded retries. For claude-wake, inspect `status NAME`
  and `pending.json`, then `resume NAME` to recover the saved event or `discard NAME --reason TEXT`
  to close it explicitly. The limit hook's availability watcher does not resume business events.
- Optional claude-wake provider rules migrate watcher state and send one front notice per switch.
  Only a daemon holder verified as rate-limited may be stopped/resumed under the new environment,
  subject to `restart_background`; permission-blocked and busy sessions are not restarted.
  See [handoff.md](references/handoff.md) for front/background visibility and the provider boundary.
