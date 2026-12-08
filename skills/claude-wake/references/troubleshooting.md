# Troubleshooting

- **Already-true condition:** `start` exits 3. Read the evidence and handle the work now. Use
  `--allow-ready` only when immediate delivery is intentional.
- **Delivery preflight failed:** read `problems` in `check-delivery`. Fix missing transcript, CLI,
  trust or session-query errors before restarting. `--force` only bypasses refusal. It neither
  grants trust nor makes the target reachable; see claude-bg troubleshooting.
- **`offline-pending`:** inspect the saved policy and reason. Explicit pending waits for the front;
  auto also waits during a sidebar transition, unavailable provider configuration, or uncertain
  daemon registry. New watchers default to auto; old saved policies remain unchanged.
- **`target-blocked`:** inspect `claude_bg.py observe --session-id ID`. A configured
  `--notify-session` receives an informational notice. The front decides within existing authority;
  use a factual resolution with `unblock`, or ask the user to act via `claude attach`. Messages are
  never approvals. State any required approval and end the turn instead of waiting on it.
- **`relay-rate-limited`:** this relay hit a usage limit. Inspect `pending.json`, the reset time,
  deadline and `deadline_extended` in status. Known resets wait until reset plus grace; unknown
  resets use bounded exponential backoff. A successful availability probe does not guarantee every
  target/model is unblocked. Old background `needs` may be stale, so a live holder still gets a relay.
- **Preflight or `observe` shows a billing/permission `needs`:** claude-bg reports `needs` only while a
  live daemon holder exists. With an older claude-bg, check `updated_at`: an old snapshot under a
  front-live or offline session is history, not the current account state. Confirm with another
  background turn or the delivery ledger before suspecting billing or auth.
- **A peer's notes never arrived:** check the target's `handoffs/ledger/SESSION_UUID.jsonl` and the
  sender's `deliver` result. `offline-pending` from a direct CLI call is the default `pending`
  policy; resend with `--offline auto` and the same nonce.
- **`pending-expired`:** the delivery deadline elapsed. The saved event is evidence, not proof of
  delivery. Inspect the target, ledger and newer messages. `resume NAME` preserves the deadline and
  cannot revive an expired event; explicitly `discard NAME --reason TEXT` when it is superseded or
  handled. No manual deadline-adjustment option is provided. A later reported reset may extend the
  deadline only once, to reset + `--post-reset-grace` (default 6 hours), before expiry.
- **`held-for-approval`:** the peer message waits in the target inbox; worker stops to avoid
  duplicates. The user can approve it there. This differs from a tool permission block.
- **`wake-failed` or queued delivery:** inspect `wake.log` and `delivery.json`. A queued message may
  drain after a long tool call; do not resend it. Retries for the same event reuse its nonce.
- **`probe-unknown`:** inspect `latest_probe.log`, correct the command/auth/timeout and rearm. A
  failed query is never a match. For PBS use `pbs-gpu job-state JOBID`, not a wrapper that treats
  every `qstat` failure as departure.
- **Provider/login changed:** recovery watchers with `provider_env: auto` detect Machine environment
  changes within five seconds while waiting, record `provider-changed`, and run a minimal probe
  immediately. Only successful `OK` permits recovery; offline behavior follows the saved policy.
  Installed stream bridges adopt the new environment at an idle boundary; unwrapped processes
  still need restarting. Status shows hashes/config paths, never values.
  Missing or malformed Machine settings stay UNKNOWN. With provider rules installed, `provider-watch`
  migrates eligible workers on its next 60-second check. Otherwise ordinary and `inherit` recovery
  workers retain their launch environment. Cancel the affected worker
  and `resume NAME` when it has a pending event; otherwise `rearm NAME`, from the intended shell,
  even if the names-only fingerprint still matches. Resume keeps the saved offline policy.
- **Limit hook did not start:** check `CLAUDE_WAKE_LIMIT_HOOK`, `limit.json`, and `limit-hook.log`.
  The exact matcher in operations covers usage, transient and auth errors; ordinary invalid requests
  and max-output errors are ignored. A live worker, in-progress starter or retained unresolved event
  suppresses repeats. An unknown reset triggers verification immediately; recovery watchers allow
  an already-ready condition. The hook returns before setup finishes, so its exit is not proof of
  an armed watcher. `enabled: false` / env `off` does not cancel existing watchers.
- **Auth attention notice:** `provider-attention.log` means the account, billing, verification,
  organization, cloud credentials or model access needs human action (or a provider switch).
  Auth checks back off from 10 minutes to one hour; transient overload/server/gateway checks from
  2 to 30 minutes. Neither repeatedly submits the failed task or treats a switch as success.
- **Probe UNKNOWN after reset:** authentication, network and timeout failures remain unknown.
  Diagnostics omit raw provider output to avoid credential leakage. Verify provider/login state
  separately; auto recovery detects settings changes, while an unchanged-profile login repair is
  verified at the next scheduled probe. For `inherit`, rearm/resume under the corrected environment.
- **Condition changed:** the worker returns to polling when pre-delivery revalidation fails.
- **Script repair or host restart:** inspect `status NAME` / `list`; liveness requires the PID and
  matching watcher command line. Use `resume NAME` for a stopped pending event (no probing or new
  nonce), or rearm a watcher without one. Start/rearm refuse undelivered `pending.json`; do not delete
  it to bypass the guard. `discard NAME --reason TEXT` explicitly closes and preserves the event.
  Legacy failed watchers lacking `pending.json` need manual evidence review; resume will refuse them.
  Leave unrelated
  watchers and external jobs alone. Replace `start_watch.sh` atomically when editing: live Bash
  workers read it incrementally and must keep their old inode.
- **New user instructions:** reread them on wake and cancel superseded watchers before acting.
- **Quota restored but business work did not resume:** `limit-*` checks availability and delivers
  its own continuation; it does not recover stopped business-event workers. Inspect and resume each
  retained pending event separately. Queued means enqueued, not that the work has run.

- **`manual-override`:** Machine settings differ from the engine's last saved fingerprint. Watcher
  handover still runs; automatic switching and return are suspended. Inspect
  `provider_rules.py status` and run `provider_rules.py rearm` only after accepting the current
  settings as the new baseline. Rearming does not erase known reset-window deduplication.
- **`handover-deferred`:** the source did not reach a safe checkpoint, the destination has a live
  worker/unresolved event, or the replacement failed to start. The old worker keeps responsibility;
  `provider-watch` retries. Older script versions use a short isolated-process-group suspension
  at a durable waiting state; unsafe states resume immediately and retry later. Inspect both roots
  before intervening. A legacy worker without an isolated process group needs explicit cancel/resume
  or rearm. Never delete a pending file to force migration.
- **`handover-unknown-session`:** the destination has neither a live registry entry nor the same
  shared transcript. That watcher is left untouched. Restore the intended shared transcript setup
  or handle that watcher explicitly; provider changes do not authorize unrelated sessions.
- **Return still waiting:** reset must be recorded and passed, minimum dwell elapsed, the original
  rule still enabled, and the original profile's minimal request successful. Unknown resets do
  not infer a return time. Verification errors are redacted and never imply availability.
