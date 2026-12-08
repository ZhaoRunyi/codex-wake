# Ownership, delivery and handoff

## Front and background visibility

Checked locally against the `2.1.334` extension's bundled CLI (`--help`, `attach --help`,
`remote-control --help`) and its `package.json` on 2026-12-03:

- `claude attach ID` opens the daemon-held session in a terminal TUI. Its help states that returning
  to agent view or using Ctrl+Z leaves the session running. This is access to the existing live
  background session, not a separate sidebar conversation.
- No sidebar command or configuration entry in the extension manifest exposes attaching its native
  UI to a daemon-held session. Direct sidebar attachment is therefore **not verified/supported by
  the inspected public surfaces**; absence from the manifest alone is not proof that no internal
  implementation exists. Use the existing handback path, then open history, for sidebar ownership.
- Remote Control presents local sessions in `claude.ai/code` or the Claude mobile app. Its help
  exposes `--session-id` and `--continue`, and says execution remains on this computer while the
  Remote Control process runs. It requires a subscribed Claude account. It does not document a VS
  Code sidebar attachment path. Reattaching an arbitrary daemon-held session through Remote Control
  was not tested, and is not claimed here.

These are local help/manifest checks, not live provider or UI verification. An optional
provider-switch wrapper now keeps the extension transport alive while replacing an idle child
with the same session ID and replaying acknowledged state controls. Unwrapped fronts retain their
old provider until restart. A notice alone still cannot change a running process environment.

With claude-wake provider rules installed, each eligible live front receives a deduplicated notice
through `deliver` under the new provider environment. A limit-recovery watcher immediately rechecks
the new provider, preserving its event nonce. An offline front stays pending. A daemon holder
observed as `background-rate-limited` may use the official `claude stop` then
`claude --bg --resume ID -- CONTINUATION` path when `restart_background` permits it (default true for
limit-blocked holders). Other holders are left running. A previously backgrounded session omits
resume options that could start a copy. This recovery does not approve tool requests or attach a UI.

## Observe first

```bash
bg=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/claude-bg/scripts/claude_bg.py
python3 "$bg" observe --session-id SESSION_UUID
python3 "$bg" observe --session-id SESSION_UUID --probe
```

JSON includes holder, condition, needs, background ID and live processes. `needs` and `detail` are
reported only while a live daemon holder exists. Without one (front-live or offline), the daemon job
record is history: an old billing or permission prompt there does not describe the session now.
`background_state` and `updated_at` still show that record. Probe form prints:

| JSON condition | Probe token | Meaning |
| --- | --- | --- |
| front-live | FRONT_LIVE | Sidebar or terminal front owns the session |
| background-busy | BACKGROUND_BUSY | Daemon turn is active |
| background-idle | BACKGROUND_IDLE | Daemon holder is idle |
| background-blocked | BACKGROUND_BLOCKED needs=... | Tool/permission decision is required |
| background-rate-limited | BACKGROUND_RATE_LIMITED | Usage limit, not an approval prompt |
| offline | OFFLINE | No live holder |

A failed probe query prints `UNKNOWN` and exits 3; it must never be treated as a known state.
Known states exit 0. Inspect the observation's condition as well as delivery preflight's route.

## Deliver without changing ownership

```bash
python3 "$bg" check-delivery --session-id SESSION_UUID
python3 "$bg" deliver --session-id SESSION_UUID --message-file /abs/message.md \
  --nonce STABLE_EVENT_ID --headline 'Why this arrives.'
```

Direct CLI default `--offline pending` keeps an offline front's event pending. New watchers pass
`--offline auto`; auto and the legacy background option allow same-ID daemon continuation.
Pass that policy to preflight too. `deliver` returns promptly for pending states; the caller (such
as claude-wake) owns retries and expiry. Reuse the same nonce for every retry of one event.

**Agent-to-agent relays.** One session reporting to another (for example a worker notifying its
front) passes `--offline auto`, so a closed sidebar resumes the target under the same ID instead of
leaving the note pending.
- Only `delivered`, `queued`, `resumed-in-background` and `held-for-approval` mean the target will
  see the message.
- Every other result means not delivered. Never record such a note as delivered. Keep the event (and
  its nonce) in the sender's own retry probe until a delivering result is returned.

| Result | Exit | Meaning |
| --- | --- | --- |
| delivered | 0 | Confirmed in target transcript |
| queued | 0 | Enqueued, consumption pending; do not resend |
| resumed-in-background | 0 | Explicit offline policy allowed same-ID continuation |
| offline-pending | 3 | Front offline; retain the event without takeover |
| target-blocked | 3 | Background tool approval blocks messages |
| relay-rate-limited | 3 | The relay hit a usage limit; `rate_limit` contains text and reset_epoch (null if unknown) |
| held-for-approval | 4 | Peer message waits for approval in target inbox; do not resend |
| failed | 1 | Delivery failed; inspect attempts |

Live delivery uses a headless relay with `ListAgents` and `SendMessage` to send a pointer to the
message file, in the target's permission class. Per-session flock serializes writers; a nonce ledger
and transcript checks prevent repeated delivery. Reusing a nonce for a different message is invalid.

The relay requests CLI JSON and prefers structured error fields (`api_error`, error type/subtype),
with a usage-limit text fallback for older output. It reuses claude-wake's reset parser. Authentication,
network, timeout and unknown errors remain failures. A queued or consumed nonce in the ledger or
transcript wins over error output. A background holder's old limit `needs` alone does not suppress
the relay: a working relay can still deliver while that state is stale. Approval blocks stay separate;
neither elapsed time nor recovery grants permission.

For a claude-wake event, use `start_watch.sh status NAME` to inspect the worker, `pending.json` and
delivery evidence. `resume NAME` continues the same event and deadline after a worker restart,
without probing or calibration; start/rearm refuse an unresolved event. `discard NAME --reason TEXT`
stops and records explicit abandonment without deleting its message or claiming delivery. Deadline
expiry preserves the record; resume does not reset the clock. See
[wake operations](../../claude-wake/references/operations.md) for bounded backoff and the one-time
extension to reset + `--post-reset-grace` (default 6 hours).

The limit hook arms a **limit-recovery watcher** to verify availability and send its configured
continuation. It does not recover stopped **business-event watchers**; those use `resume NAME` with
their retained pending records. Restored quota, successful delivery and completed business work are
three separate observations.

## Resolve blocked work

A front reviews `needs` and decides within existing authority: perform an authorized operation
itself, choose an authorized alternative, or decline it. Record what actually happened and the next
action in a resolution file. Do not describe a message as approving a pending permission dialog.

```bash
python3 "$bg" unblock --session-id SESSION_UUID --resolution-file /abs/resolution.md
python3 "$bg" unblock --session-id SESSION_UUID --resolution-file /abs/resolution.md --confirm
```

The first command prints a plan. The confirmed action stops the blocked turn and resumes the same
ID under its original permission mode with the resolution; it never clicks or grants approval.
It applies only to `background-blocked`, not usage limits. Hard limits requiring new permissions,
credentials or destructive actions outside existing authority go to the user. The user can
`claude attach SHORT_ID` to approve directly. The blocked agent should explain what and why, then
end the turn rather than wait indefinitely. A claude-wake `--notify-session` notice is informational.

## Return to the front

```bash
python3 "$bg" handback --session-id SESSION_UUID
python3 "$bg" handback --session-id SESSION_UUID --confirm
```

After reviewing the dry-run plan, confirmation stops the daemon holder and preserves the transcript.
Open that session from sidebar history. Pending-policy watchers wait until it is live.
With the wrapper installed, sidebar startup claims a shared transition lease and inspects every
config root. A daemon row without a live registry entry is history, not a holder. A live holder is
idle only when its current turn is verifiably empty: lifecycle `state` `working` or `done` with the
same job state, `tempo=idle`, `inFlight` tasks/queued/kinds/monitors zero and no self-wake, registry
`status=idle`, and consistent session/job/PID identity. `working` with an empty turn means the task
waits for an external event and may be handed over. A second identical observation under the lease
precedes official `claude stop`; the lease lasts until the sidebar child is registered. Lease, state,
stop and exit waits share a 25-second budget (the extension's initialize limit is 60 seconds).
Busy or unknown holders are waited on within that budget. Every refusal exits 1 with
`handover-refused reason=CODE[:DETAIL]` on stderr, which the extension shows:
`holder-blocked`, `holder-rate-limited`, `handover-in-progress`, `delivery-in-progress`,
`host-closed`, `stop-failed` (official stop exited nonzero); `state-query-failed:exit-status|timeout|
malformed-output|registry-read|exec` only when a query itself failed with budget left; and
`wait-expired:LAST` when the budget ran out, where LAST is `holder-busy:REASON`,
`holder-unknown:REASON`, `idle-unconfirmed`, `stop-running`, `stop-pending` or `not-observed`.
A query or stop cut short by the budget is expiry, never a query or stop failure. No resume is attempted for them. Other startup errors still exec the original
CLI, logging `startup-fallback-exec:ExceptionClass`. Wrapper logs record stage labels, reason codes
and elapsed seconds only. `handback --confirm` uses the same classifier and rechecks under a lease.
A busy holder is refused unless `--force` explicitly allows interrupting that turn. The command does
not open a sidebar or transfer its UI automatically.

## Explicit background handoff

```bash
python3 "$bg" handoff --name my-task --dry-run \
  --prompt 'Overall task status and exact next action; state any approval need and end the turn.'
python3 "$bg" handoff --name my-task \
  --prompt 'Overall task status and exact next action; state any approval need and end the turn.'
```

Session defaults to `CLAUDE_CODE_SESSION_ID`; working directory and permission mode come from the
session unless `--workdir` / `--permission-mode` overrides them within existing authority.

- `--mode fork` (default) starts a history copy now with a new ID. Its appended instruction asks for
  a concise status message to the front on completion or blockage. Stop competing foreground work
  after success and steer the copy.
- `--mode same-id` starts a detached `screen` waiter (`claude_bg_NAME`). It waits for every live
  holder to exit, checking PID and process start time, then resumes that ID. An open sidebar keeps
  it waiting. Cancel a pending waiter with `python3 "$bg" cancel NAME`.

Check the JSON `armed` result and background ID for a fork; a same-ID waiter is pending until the
front exits. Previously backgrounded sessions retain their saved options: passing resume flags can
create a copy, so the helper omits them and refuses to claim a copy is a same-ID continuation.

```bash
python3 "$bg" status --handoff my-task
claude agents --json
claude logs SHORT_ID
claude attach SHORT_ID
```

Use `SendMessage` to steer a named running session at its next tool round. Stop work only within
the user's authorized scope; a stopped session remains available in history.
