# Operations

## Optional automatic provider rules

`scripts/provider_rules.py` imports the site's provider `switch.py` (path in `CLAUDE_WAKE_SWITCH_SCRIPT`) and calls its
`main()` with overridden module paths when testing. The switcher's profile merge, private backup,
fsync/concurrent-write check and atomic replacement remain authoritative; the switcher is not
modified. The engine also checks its expected fingerprint before the switcher reads settings.
Only configured environment values are read in memory. No credential file is inspected, and
journals/status contain profile names, config paths and digests, never provider values.

The reviewer installs `provider_rules.example.json` as `provider_rules.json` beside `SKILL.md`.
The example has ordered five-hour and weekly `primary -> fallback` rules, each returning to `primary` only
after the recorded reset and successful verification, with 300-second dwell. Missing config disables
the engine. The top-level object has `enabled` and `rules`; a bare ordered rule list is also accepted.

| Rule field | Meaning |
| --- | --- |
| `when.event` | `usage_limit`, `provider_unavailable`, or `reset_passed` |
| `when.limit_kind` | `five_hour`, `weekly`, or `any` (default); applies to usage events |
| `when.error_class` | Required `transient` or `auth` for provider-unavailable rules |
| `from` | Profile name or list of names |
| `to` | Destination profile name |
| `return_when` | Optional `reset_passed`; requires `verify: true` |
| `verify` | Return verification must succeed in the original profile's environment |
| `min_dwell_seconds` | Minimum time since last engine switch, default 300 |
| `enabled` | Per-rule boolean, default true |
| `restart_background` | Default true for a verified limit-blocked daemon holder; false disables restart |

A standalone `reset_passed` rule must match an existing recorded return, its original target and
elapsed reset; it cannot invent a reset window. The attached return action works without a separate
return rule. Unknown reset times leave the return watcher waiting. A rule fires at most once per
recorded reset window. Dwell also applies to return. Top-level `restart_background` supplies the
default for manual switches; busy, idle and approval-blocked holders are never restarted.

```bash
rules=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/claude-wake/scripts/provider_rules.py
python3 "$rules" list-rules
python3 "$rules" dry-run --event usage_limit --limit-kind five_hour --reset-epoch EPOCH
python3 "$rules" status
python3 "$rules" install-watch --session-id SESSION_UUID
python3 "$rules" switch-to fallback
python3 "$rules" rearm
```

`install-watch` is run once after installation; it records the current baseline and idempotently
arms an ordinary `provider-watch` with 60-second polling. `probe-watch` and `probe-return` are
maintenance probes in normal `start_watch.sh` workers. A completed return retires its worker;
neither probe delivers a business event or a second maintenance prompt. The hook classifies each StopFailure, arms ordinary
recovery first, then detaches the rule evaluation with only classified fields in argv. The existing
StopFailure matcher below needs no further change if the previous provider-recovery version is installed.

A site switcher may offer a mode that selects the primary profile and opts into the installed primary/fallback rule template.
The template remains enabled:false; selection metadata in the same atomic Machine write enables
it for this mode only. Any other switch.py selection disables automatic rules. The mode selection
also installs the persistent stream wrapper; its first adoption needs one sidebar restart.

`switch-to` is an explicit engine-managed switch and performs handover. Direct use of `switch.py`
is detected at the next maintenance poll. Any unexpected Machine fingerprint change is journaled as
`manual-override` and suspends automatic changes until `rearm` accepts the new baseline; watcher
handover still proceeds in legacy mode. A new explicit managed selection accepts a fresh baseline.
`CLAUDE_WAKE_AUTOSWITCH=off` always disables the engine. Top-level enabled applies to legacy
configurations without selection metadata; manual profile selection disables the managed engine.
A process environment override only affects that process and its children.

Eligible live watchers are paused at a safe checkpoint. A replacement starts behind a gate under
the new environment, and only after its PID is confirmed alive is the old worker retired. The new
worker waits for the old process to exit before proceeding. Saved condition, prompt, timing,
offline policy, pending message/nonce and deadline survive. Ledger records are merged under session
locks; delivery checks and locks include both config roots during transition. Failed replacement
launches leave the old worker responsible. Conflicting live destinations and unresolved destination
events defer migration. The engine only moves user sessions known to the new live registry or whose
transcript is the same shared file; maintenance workers have no user delivery and migrate separately.

Recovery watchers reverify immediately after a change instead of waiting for the old reset.
Live fronts receive one nonce-deduplicated informational notice through the new provider relay;
an installed wrapper replaces its child at an idle boundary. Pending-policy offline fronts remain pending. Authorized
limit-blocked daemon holders alone use the existing stop/resume path under the new provider.

Engine coordination defaults to the shared skill installation's `.claude/wakes` so hooks from
different account configs use one lock and baseline. Set `CLAUDE_WAKE_AUTOSWITCH_STATE_ROOT` to
override it. With an isolated `CLAUDE_WAKE_STATE_ROOT`, that root is the default coordinator.
`provider-engine.json` stores the baseline, reset windows, return and handover progress;
`provider-switch.jsonl` records switch reasons, resets, rule indexes, moves and notices. The journal
is also written in the current provider's wake root. `provider-return` lives in the new config's
wake root. Keep the shared coordinator when changing shells/providers.

Test overrides: `CLAUDE_WAKE_RULES_CONFIG`, `CLAUDE_WAKE_MACHINE_SETTINGS`,
`CLAUDE_WAKE_PROFILES_DIR`, `CLAUDE_WAKE_SWITCH_SCRIPT`, `CLAUDE_WAKE_SWITCH_ROOT` (backup workspace),
`CLAUDE_WAKE_AUTOSWITCH_STATE_ROOT`, `CLAUDE_WAKE_STATE_ROOT`, `CLAUDE_BG_STATE_ROOT`,
`CLAUDE_BG_BINARY`, and `CLAUDE_LIMIT_PROBE_BINARY`. A Machine override requires fake profile and
switch-root overrides, preventing accidental real-profile reads. Optional config `state_roots` maps
absolute config paths to isolated wake roots. `CLAUDE_WAKE_SESSION_CONFIG_DIRS` is an internal
JSON array carried by migrated workers for registry/transcript lookup and cross-root nonce locks.

Workers started under older script versions keep their original inode. For these workers, the
engine briefly suspends their isolated process group and checks for a durable waiting state plus
consistent pending nonce before copying. An unsafe/in-flight state is immediately resumed and
retried later. A worker sharing a process group with unrelated processes is deferred; use explicit
cancel/resume or rearm for that exceptional case. Never replace the script inode in place.

## Prepare and start

```bash
wake=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/claude-wake/scripts/start_watch.sh
"$wake" start --name job-finished --session-id SESSION_UUID \
  --probe-key pbs-job-state \
  --probe-command '/path/to/pbs-gpu job-state JOBID' \
  --match '^LEFT_QUEUE' --workdir /abs/project \
  --prompt 'Overall task remains incomplete. When PBS no longer lists this job, read its logs, exit status and outputs, then continue or diagnose the failure. State any required approval and end the turn.' \
  --dry-run
```

Replace the placeholders. `--session-id` defaults to `CLAUDE_CODE_SESSION_ID`, `--workdir` to the
current directory. `--name`, `--probe-key`, `--probe-command` and a nonempty `--prompt` are required.
Use an explicit `--match`: without one, any successful probe matches.

Dry-run calibrates and prints delivery preflight without launching a worker; it writes calibration
state. Exit 0 means the condition already holds, not that delivery passed. Inspect `delivery_ready`
and `problems` separately. Handle ready work now. Otherwise remove `--dry-run` to start a detached
`screen` worker named `claude_wake_NAME`, inspect its launch report, and end the turn.

| Option | Meaning / default |
| --- | --- |
| `--probe-timeout N` | Per-call bound, 30 seconds |
| `--calibration-samples N` | Calibration samples, 3 |
| `--min-seconds N`, `--max-seconds N` | Adaptive polling bounds, 15 / 86400 seconds |
| `--offline auto` | Default for newly armed watchers: live relay, otherwise same-ID daemon resume; reread current provider for delivery |
| `--offline pending` | Explicitly keep an event for an offline front without taking it over |
| `--offline background` | Explicit opt-in to same-ID daemon continuation when offline |
| `--pending-timeout N` | Initial deadline is first pending time + N seconds; default 86400 |
| `--post-reset-grace N` | Extend the deadline once to a later usage reset + N seconds; default 21600 (6 hours) |
| `--notify-session ID` | Send a separate front an informational notice when the target needs approval |
| `--allow-ready` | Override the refusal when the initial condition is already true |
| `--force` | Override failed delivery preflight; does not make delivery work |

Timing values must be positive integers. A ready-condition refusal exits 3; failed delivery
preflight exits 2. A probe failure is UNKNOWN and does not count as a ready condition.

## Delivery and pending states

The worker revalidates before creating `wake-NONCE.md`, which contains the prompt, evidence and
continuation guidance. Every retry of that event uses the same nonce, and `claude-bg` serializes
writers per session and records successful delivery in a nonce ledger.

The first pending response atomically creates `pending.json`: `event_nonce`, `message_file`,
`first_pending_epoch`, `deadline_epoch`, `reason`, `attempts`, and `last_result` (the delivery report).
Retries update that record without changing the nonce, message or first pending time. It also records
the last attempt, next eligible attempt and parsed reset epochs. Unknown reset, offline and blocked
responses back off exponentially from the calibrated interval up to `--max-seconds`.
A known relay reset waits until reset + `limit.json`'s `grace_seconds` (default 60), with sleeps no
longer than `--max-seconds` and local deadline checks between chunks. No retry occurs sooner than
the calibrated interval. Elapsed reset time is permission to retry, not evidence of delivery.

If a reported reset is later than the deadline, the worker extends it **once** to reset +
`--post-reset-grace`. `deadline_extended`, `original_deadline_epoch` and `deadline_extension_epoch`
record the change; status shows the reset, deadline and extension flag. Later resets cannot extend
it again. Expiry exits 1 with `pending-expired` and preserves the event and message. Resume never
resets or manually extends a deadline; an expired event remains expired. Review it, then explicitly
discard it if superseded or handled elsewhere. Completed records are kept with `state: done`;
discarded and held-for-approval records are also retained.

| State | Meaning / next action |
| --- | --- |
| `waiting` | Condition has not matched |
| `probe-unknown` | Probe failed; its output is not evidence of a match |
| `offline-pending` | Front is offline; reopen that session to receive the retained event |
| `target-blocked` | Background permission prompt; inspect with `claude_bg.py observe`, resolve within existing authority or ask the user |
| `relay-rate-limited` | This relay hit a usage limit; inspect reset and deadline, wait for availability, not approval |
| `provider-unavailable` | A retained recovery event failed fresh availability verification; keep the nonce and back off |
| `pending-expired` | Pending deadline passed; worker stopped with the event retained locally; inspect state before starting another watcher |
| `held-for-approval` | Peer message is held in the target inbox; worker stops, user approves there; do not resend |
| `completed delivery=delivered` | Transcript confirms consumption |
| `completed delivery=queued` | Enqueued, not yet consumed; do not resend |
| `completed delivery=resumed-in-background` | Offline background policy explicitly allowed daemon continuation |
| `wake-failed` | Delivery failed after retries; inspect `wake.log` |
| `discarded` | Operator explicitly closed the retained event; no delivery is claimed |

A blocked notice never answers a permission prompt. The front can perform an already-authorized
operation itself or decide not to do it, then use `unblock` with a factual resolution. New
permissions, credentials or destructive actions outside existing authority go to the user, who
can use `claude attach`. See claude-bg's handoff reference.

## Inspect, resume, discard and rearm

```bash
"$wake" list
"$wake" status job-finished
"$wake" cancel job-finished
"$wake" resume job-finished
"$wake" discard job-finished --reason 'Handled by the front; old event superseded'
"$wake" rearm job-finished
```

Status includes `pending.json`, delivery policy, environment fingerprint, calibration and recent logs.
Both status and list verify the PID's `/proc` command line identifies this watcher worker; an old
status file or a reused PID alone cannot imply liveness.

`resume NAME` continues a stopped worker's existing pending event, using its saved message, nonce,
delivery policy, first pending time, next attempt and deadline. It skips probe/calibration, checks the
existing ledger and transcript under the session lock, and does not resend queued or consumed events.
It refuses a live worker. `cancel` stops a worker but retains its pending event. `start` and `rearm`
refuse unresolved pending records and direct you to resume or discard. `discard NAME --reason TEXT`
stops the worker, marks the record discarded with a timestamp and reason, and keeps the message.
When a later event needs `pending.json`, the discarded record is preserved as `discarded-NONCE.json`.
It neither retracts an already queued message nor asserts delivery.

Without the optional provider-rules engine below, after a provider/login switch, use `resume NAME` for a pending event, or `rearm NAME` for a watcher
without one, from the intended environment. Rearm cancels the old
worker and relaunches the saved session, condition, prompt, timing and pending policy. It reruns
normal preflight and ready-condition checks; it does not preserve `--force` or `--allow-ready`.
To change a saved watcher to auto, use `start_watch.sh rearm NAME --offline auto`. This requires
no unresolved event. If it has one, resume it with its existing policy until resolved; do not delete
or discard it merely to change policy. Existing pending watchers, including those armed by other
sessions, are not migrated to auto implicitly. Resume and ordinary rearm preserve the saved policy.
Handle an already-ready condition yourself or explicitly start with the appropriate override.
The fingerprint contains config directory and auth variable names only; identical fingerprints do
not prove identical provider credentials. Host restarts require checking state and resuming retained
events before arming new conditions. A legacy failed watcher without `pending.json` is not silently
migrated: inspect its saved messages, nonces, ledger and transcript before any manual recovery.

## Agent-free usage and provider recovery hook

The **limit-recovery watcher** (`limit-*`, armed by the hook) checks model availability and sends its
configured continuation. It does not restart failed business watchers. **Business-event recovery**
uses `resume NAME` to continue the already-triggered event in that watcher's `pending.json`. Recovering
quota alone does not prove a business event was delivered or its requested work was completed.

`scripts/limit_hook.py` reads StopFailure JSON on stdin and selects one of three recovery classes:

| Class | StopFailure errors | Backoff / human action |
| --- | --- | --- |
| `usage` | `rate_limit`; usage text with a parsed reset in `unknown`, `server_error`, `overloaded` or gateway `invalid_request` | Reset + grace, otherwise minimal verification; 300–1800 seconds |
| `transient` | `overloaded`, `server_error`, `unknown`; `invalid_request` only with gateway, upstream, proxy-error, service-unavailable or HTTP 502/503/504 evidence | Exponential 120–1800 seconds; availability must be verified |
| `auth` | `authentication_failed`, `billing_error`, `verification_required`, `oauth_org_not_allowed`, `account_on_hold`, `cloud_credential_error`, `model_not_found` | Exponential 600–3600 seconds; human fixes account/billing/verification/model access or switches provider |

Other errors, including `max_output_tokens` and ordinary invalid requests, do nothing. Auth takes
precedence over incidental usage text. Auth errors append one secret-free line per arming to
`<state_root>/provider-attention.log`; elapsed time and a switch alone never prove availability.

It uses `last_assistant_message`, or the newest assistant `isApiErrorMessage` record in a bounded
1 MiB transcript tail. It parses daily, month/day or weekday reset times, including Asia/Tokyo,
choosing the next occurrence after the hit. Without a timezone it uses local time. Named zones use
Unix `TZ` / `time.tzset` and the host zoneinfo database (no Python `zoneinfo` dependency). Unknown
zones or unparseable times leave the reset unknown and require verification.

The hook asynchronously starts `limit-<first eight session hex digits>` with class-specific bounds,
`--probe-key limit-availability`, `--match '^AVAILABLE'` and a 130-second probe
bound. A live worker or setup lock prevents duplicate launches. Output appends to
`$CLAUDE_WAKE_STATE_ROOT/limit-hook.log` (default state root above). It resolves `claude-bg` beside
its skill regardless of `CLAUDE_CONFIG_DIR`. `CLAUDE_WAKE_START_SCRIPT` overrides only the starter
for isolated tests. Recovery starts allow an already-recovered or offline front and skip ordinary
delivery preflight/calibration requests: one initial minimal probe, then class backoff and the usual
pre-delivery revalidation. New auto-policy recovery may resume an offline target in the daemon.
Explicit pending and saved legacy recovery background policies retain pending behavior.
Ordinary watcher start/preflight behavior is unchanged. The class appears in prompt context,
`provider.json`, status, and any `pending.json` created for that event.

Optional `claude-wake/limit.json` (missing file uses these defaults):

```json
{
  "enabled": true,
  "offline": "auto",
  "message": "现在5hr已经解除，请总结现状，继续完成所有未完成的任务。",
  "transient_message": "服务已恢复，请总结现状，继续完成所有未完成的任务。",
  "auth_message": "服务可用性已恢复（认证/提供方变化），请总结现状，继续完成所有未完成的任务。",
  "transient_backoff": [120, 1800],
  "auth_backoff": [600, 3600],
  "provider_env": "auto",
  "verify_model": "haiku",
  "grace_seconds": 60
}
```

Backoff arrays are `[initial_seconds, maximum_seconds]`, positive integers with initial ≤ maximum.
The prompt appends a safe failure summary, class, hit time, parsed reset (UTC or unknown), and a reminder
to state required approvals and end the turn. `enabled: false` or `CLAUDE_WAKE_LIMIT_HOOK=off`
disables future hook launches; cancel existing watchers separately. Config is reread by each probe.

`limit_probe.py --reset-epoch E` emits `WAITING reset_in=N` until reset plus grace, then makes one
minimal headless verification per invocation, using `CLAUDE_LIMIT_PROBE_BINARY` or `claude` on
PATH with the configured model, no tools, no session persistence and `dontAsk`. Parent session
identity is stripped, its own hook is disabled to prevent recursion, and the request times out after
120 seconds. A recognized limit phrase emits `LIMITED`; exit 0 with an exact `OK` reply emits `AVAILABLE`; other failures emit
`UNKNOWN` and exit 3. Raw provider output is never echoed because it may contain credentials.
`--no-verify` is a usage-only manual option relying on elapsed reset plus grace; without a parsed epoch
or for auth/transient it stays UNKNOWN. The hook
always uses verification. Verification is a minimal model request and may consume usage.

### Provider-switch recovery

`--provider-env auto|inherit` defaults to `limit.json`'s `provider_env` (`auto` when absent).
Auto reads the current `claudeCode.environmentVariables` array in
`~/.vscode-server/data/Machine/settings.json` (override with `CLAUDE_BG_MACHINE_SETTINGS`)
before each probe. `CLAUDE_WAKE_MACHINE_SETTINGS` selects a fake settings path for isolated tests.
The inherited `ANTHROPIC_*`, `CLAUDE_CODE_OAUTH_TOKEN`, proxy variables, provider-selection overrides
and `CLAUDE_CONFIG_DIR` are removed before applying the array. Values remain private to the child
environment; missing/malformed settings fail closed instead of falling back to stale authentication.

`provider.json` saves the arm-time and latest SHA-256 fingerprint (names plus SHA-256 digests of
values), class, config directory and change count. Settings are checked locally every five seconds
during both probe and pending-delivery backoff. A changed fingerprint records `provider-changed`
and probes immediately, bypassing the previous provider's reset/backoff. A failed check never wakes
the target. Login refreshes that do not alter Machine variables are checked on the normal schedule.

For delivery, the current environment is passed to `claude_bg.py deliver --provider-env-file PATH`
through an anonymous private file descriptor (`/proc/self/fd/N`), not values in arguments or a retained
environment file. The relay uses that environment and can locate the front in the new or original
config directory. Delivery reports omit raw provider output. Without rule-driven handover the
original root stays stable; with it, the worker moves to the new root and its ledger is merged.
A pending event keeps its message content, nonce and deadline after switches.
If the target is offline, auto resumes it in the daemon; pending keeps it queued for the sidebar.
Within a 25-second startup budget the wrapper stops only a daemon holder whose current turn is
verifiably empty, using official stop, and retains a shared transition lease until its child owns
the session. Events remain pending during that gap. Busy, blocked or unknown holders are not
stopped; the sidebar shows `handover-refused reason=CODE` (see claude-bg handoff.md).
Installed bridges adopt provider changes at safe idle boundaries. Unwrapped existing processes
still require a restart; unknown control mutations conservatively defer a bridge swap.

`inherit` deliberately uses the worker's launch environment. Provider-rule handover relaunches it
under the new environment; without that engine, cancel/resume a pending event or rearm a nonpending
watcher from the intended environment after switching.

Reviewer installation snippet (merge into the intended settings manually; this task does not install it):

```json
{
  "hooks": {
    "StopFailure": [
      {
        "matcher": "rate_limit|overloaded|server_error|unknown|invalid_request|authentication_failed|billing_error|verification_required|oauth_org_not_allowed|account_on_hold|cloud_credential_error|model_not_found",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/claude-wake/scripts/limit_hook.py"
          }
        ]
      }
    ]
  }
}
```

StopFailure is fire-and-forget: its output and exit code are ignored. Inspect the hook log and watcher
status to verify setup. The reviewer installs the hook and performs live verification.
