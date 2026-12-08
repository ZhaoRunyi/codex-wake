# Troubleshooting

- **Offline target:** direct CLI calls default to pending, while new watchers explicitly select
  auto and resume the same ID in the daemon. A sidebar transition or unknown registry still keeps
  auto delivery pending. Existing saved pending policies do not change on resume.
- **Notes from another session never arrived:** first read the target's delivery ledger,
  `handoffs/ledger/SESSION_UUID.jsonl`, and the sender's transcript for the `deliver` result.
  - An `offline-pending` result with no retry means the sender used the CLI default while the front
    was closed. Resend with `--offline auto` and the same nonce.
  - Do not blame billing or auth while other background turns on the account run normally.
  - Billing or permission text in an old daemon record (`background_state` with an old
    `updated_at`) is history once no background holder is live.
- **Query failed:** `observe --probe` emits UNKNOWN and exits 3. Fix the query before deciding
  ownership; do not interpret connection/auth failures as offline or completion.
- **Background blocked:** inspect `observe` and its `needs`. The front can resolve work within
  existing authority, write a factual resolution and preview `unblock`, then use `--confirm`.
  This stops and resumes the turn with its original permission mode; no approval is granted.
  Hard limits go to the user through `claude attach`. State the operation and reason, then end the
  turn instead of waiting. A message or watcher notice cannot approve a permission dialog.
- **Background rate-limited:** this is a usage wait, not a permission prompt. A working relay can
  still deliver despite stale daemon `needs`; a limited relay returns `relay-rate-limited` / exit 3.
  `unblock` refuses usage limits. Use the limit watcher/probe to check
  availability; a successful model probe is not a guarantee about every target/model limit.
- **Peer `held-for-approval`:** a cross-permission-class message is held in the target inbox (exit 4).
  Approve in the target; do not resend. The relay uses `bypassPermissions` only if the target's last
  recorded mode was that mode, otherwise `dontAsk`. A mode changed since the last user message may
  be stale. `CLAUDE_BG_RELAY_PERMISSION_MODE` is an explicit override within existing authority.
- **Relay blocked in auto mode:** retain the default `dontAsk` with pre-allowed
  `ListAgents,SendMessage`; do not broaden target permissions to repair delivery.
- **`queued` without consumption:** the target may be in a long tool call. Inspect state and allow
  it to drain. The nonce ledger makes an event idempotent; do not create a new nonce to force resend.
- **Returning to sidebar:** preview `handback`, then confirm within authority, and open the session
  from history. Busy turns require explicit `--force`; do not interrupt unrelated work.
- **Workspace not trusted:** background work requires `hasTrustDialogAccepted` in the CLI's project
  metadata for that directory or a parent. `check-delivery` reports the problem. Ask the user to
  accept trust in the CLI or obtain explicit authority before changing trust; do not silently set it.
- **Same-ID resume starts a copy:** another holder may still be running, or flags were passed to
  a previously backgrounded session. Inspect `status --session-id ID` and `claude agents --json --all`.
  Stop unwanted copies only within authorized scope.
- **Ambiguous name:** SendMessage uses names rather than UUIDs. The relay retries using the matching
  `name [ref]`; rename ambiguous sessions with `/rename` if needed.
- **Wrong binary/version:** PATH selects the CLI daemon binary; the sidebar uses an extension binary.
  `CLAUDE_BG_BINARY` pins the helper's binary. Restarting daemon sessions is a separate action that
  must be within scope; do not restart unrelated sessions as a diagnostic.
- **Provider/login switch:** with claude-wake provider rules installed, `provider-watch` migrates
  eligible live watchers and preserves pending nonces. A manual settings edit suspends auto switching
  until `provider_rules.py rearm`. Otherwise children inherit the launching shell. Fix the
  intended environment and `claude-wake rearm NAME` using `start_watch.sh rearm NAME`. Its fingerprint
  records names only, so unchanged output does not prove unchanged auth. Never log credential values.
- **Host restart:** daemon holders and screen waiters die but transcripts and records remain. Observe
  before choosing whether to reopen the front or explicitly hand off again.
