---
name: claude-wake
description: Run a calibrated persistent watcher for a bounded read-only condition and deliver a continuation to the same Claude session. Use for queued PBS jobs, builds, downloads, files or remote state that may outlive VS Code or SSH, and for configuring the agent-free usage/provider recovery hook; not for short synchronous waits.
---

# Claude Wake

The detached watcher polls a condition and delivers through `claude-bg`. Newly armed watchers
default to `--offline auto`: relay to a live holder, otherwise resume the same ID in the daemon.
Use explicit `--offline pending` to preserve front ownership. Existing saved policies are retained
on resume. The StopFailure hook can arm a usage, transient, or authentication recovery watcher
without involving an agent; its new default is also auto. Legacy recovery requests explicitly
using background retain their historical pending behavior; use auto for the new handover contract.

Requires Bash, `screen`, Python 3.7+ (`CLAUDE_WAKE_PYTHON`) and the sibling `claude-bg` skill.
Ordinary starts locate that skill under `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/claude-bg`, or
`CLAUDE_BG_SKILL_ROOT`; the limit hook resolves its sibling from its own script path.

## Workflow

1. Read [conditions.md](references/conditions.md) for bounded, authoritative probes. Exit nonzero
   means UNKNOWN, never a match. Domain lifecycle logic belongs in the domain skill.
2. Read [operations.md](references/operations.md) for dry-run, start options, pending delivery,
   resume/discard, rearm and limit-hook configuration. Use a short background Bash task or Monitor for brief waits
   that need not survive the session.
3. Read [troubleshooting.md](references/troubleshooting.md) for refusals, pending events, approval
   boundaries or provider changes.

## Contract

- The root session arms ordinary watchers with its own `CLAUDE_CODE_SESSION_ID`. Subagents may
  design or dry-run a probe but must not arm one targeting the parent. The installed limit hook
  uses the session ID in its StopFailure payload.
- `start` refuses an already-true condition or failed delivery preflight. Handle ready work now;
  `--allow-ready` and `--force` are deliberate overrides, not fixes for broken delivery.
- Record overall task status, the exact condition, evidence to reread, next actions for each matched
  outcome and approval boundaries in `--prompt`. After arming, end the turn.
- If a woken session must report to another session, it uses `claude_bg.py deliver --offline auto`.
  It treats any result other than delivered/queued/resumed-in-background/held-for-approval as
  undelivered and keeps that note in its own retry probe. The direct CLI default (`pending`) gives
  up silently when the other front is closed.
- Revalidation precedes event creation. A match is a handoff point, not proof of task success.
  Delivery retries reuse the event nonce. Pending-policy offline, blocked and rate-limited targets remain pending
  in `pending.json` until delivery or expiry. `resume NAME` preserves the event and deadline after
  a worker restart; start/rearm refuse unresolved events. A later usage reset can extend the
  deadline once to reset + `--post-reset-grace` (default 6 hours). Discard explicitly when superseded.
- On wake, reread authoritative state and newer user messages; cancel obsolete sibling watchers.
  If approval is needed, state the exact action and reason and end the turn instead of waiting.
  A message never grants permission.
- Runtime state lives at `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/wakes` (`CLAUDE_WAKE_STATE_ROOT`).
  Keep probe commands, session IDs, outputs and logs out of commits; never put credentials in args.
- Recovery classes: `usage` waits for reset plus grace (or verifies an unknown reset); `transient`
  probes with 2–30 minute exponential backoff; `auth` probes with 10–60 minute backoff and writes
  `provider-attention.log`. Authentication, billing, verification, account and model access need
  human action or a provider switch. Only a successful minimal request proves recovery.
- Recovery watchers default to `--provider-env auto`: reread current Machine environment settings
  for each probe and relay, stripping inherited provider/proxy variables first. Local checks every
  five seconds interrupt backoff on a fingerprint change and record `provider-changed`. Status stores
  only a digest and the config directory, never credential values. `inherit` explicitly retains the
  launch environment. Credential refresh within the same profile is detected by the next scheduled
  probe; no credential files are inspected by the watcher.
- The site switcher's automatic mode (name in `CLAUDE_WAKE_AUTO_MODE`) selects the primary profile initially and enables the installed rule template only
  for this managed mode. Selecting any other profile disables automatic rules. The persistent
  `claudeProcessWrapper` bridges the official stream protocol and replaces a child only at an
  acknowledged idle boundary; initial installation requires restarting the sidebar once.
- Optional `provider_rules.json` enables ordered provider switching and verified return after a
  recorded reset. Install `provider-watch` once to detect manual switches and migrate eligible live
  watchers, preserving pending nonces and ledgers. A manual Machine edit suspends further automatic
  switches until `provider_rules.py rearm` or an explicit managed-profile selection.
  `CLAUDE_WAKE_AUTOSWITCH=off` always disables the engine; top-level enabled applies to legacy
  configurations without a selected profile. The installed template stays enabled:false.
  See [operations.md](references/operations.md) for configuration and installation.
- Auto-policy deliveries reread the selected Machine environment. Legacy ordinary watchers retain
  their launch environment without the optional engine: after a provider
  change, cancel and resume pending events, or rearm a watcher without one, under the new environment.
  Their names-only fingerprint cannot detect changed credential values.
