# codex-wake

A Codex skill for calibrating a low-impact persistent watcher and resuming or steering the exact
same VS Code Codex sidebar thread when a read-only condition becomes true.

This repository is a self-contained distribution with `skills/codex-wake` plus a pinned copy of its
runtime dependency at `skills/codex-bg`. It is **not** a Codex plugin.

## Required companion skill

`codex-wake` deliberately depends on [`codex-bg`](https://github.com/ZhaoRunyi/codex-bg) for the
shared app-server, sidebar bridge, and thread ownership checks. The pinned copy in this repository
makes a fresh `codex-wake` installation independent of the other repository; the top-level
`.codex-bg-version` records the upstream commit.

After a `codex-bg` release, maintainers can run `python tools/sync_codex_bg.py <codex-bg-checkout>`
to refresh the vendored tree and both provenance files. The ordinary CI then validates the pinned
tree; publishing the resulting change remains an explicit reviewed action.

Install in this order:

```text
Use $skill-installer to install ZhaoRunyi/codex-wake from path skills/codex-bg.
Use $skill-installer to install ZhaoRunyi/codex-wake from path skills/codex-wake.
```

Restart Codex, configure and verify `codex-bg`, then run:

```bash
"${CODEX_HOME:-$HOME/.codex}/skills/codex-wake/scripts/bootstrap_runtime.sh"
```

The generic watcher accepts any bounded, read-only probe. Platform-specific lifecycle and health
checks belong in the corresponding domain skill.

The current implementation was synchronized from a working Remote SSH deployment on 2026-10-11
against Codex CLI `0.162.0-alpha.17.2` and the OpenAI VS Code extension
`26.1007.21434-linux-x64`. Same-thread delivery inherits `codex-bg`'s version-sensitive verification
requirement and its client-lease/idle daemon update policy.

## Security and state

Watcher state and calibration evidence live under `${CODEX_HOME:-$HOME/.codex}/wakes` and are not
stored in the skill. Never commit credentials, probe commands, job IDs, raw output, thread IDs, or
wake logs.

## Private Git inbox

Two machines can use a private Git repository for directed notifications. The receiving Codex thread can arm its existing wake service with the optional adapter in [cross-agent](https://github.com/ZhaoRunyi/cross-agent). The adapter watches only the local role's notification ref. The receiving agent reconciles tasks and advances its cursor after processing the captured tip. Confirm delivery in the original thread. A peer using another client needs a session adapter for that client.

## Claude Code adapter (branch `claude`)

`skills/claude-wake` and `skills/claude-bg` are the Claude Code counterparts of `codex-wake` and
`codex-bg`. They deliver a continuation to the exact Claude Code session that armed the watcher.
Codex users can ignore them; the Codex skills above are unchanged.

Install both into `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/` and reopen the session. Requirements:
Bash, `screen`, Python 3.7+ and the `claude` CLI on `PATH`. `claude-wake` finds `claude-bg` beside it,
or at `CLAUDE_BG_SKILL_ROOT`. State lives under `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/wakes`, or at
`CLAUDE_WAKE_STATE_ROOT`. Site-specific inputs are environment variables with no machine defaults:

| Variable | Purpose |
| --- | --- |
| `CLAUDE_BG_MACHINE_SETTINGS` | VS Code Remote machine settings file; default `~/.vscode-server/data/Machine/settings.json` |
| `CLAUDE_WAKE_SWITCH_SCRIPT` | Optional provider `switch.py`; provider rules stay disabled without it |
| `CLAUDE_WAKE_AUTO_MODE` | Mode name that the switcher writes for automatic rules |

Arm from the root session (it defaults to `CLAUDE_CODE_SESSION_ID`), dry-run first, and then start:

```bash
wake=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/claude-wake/scripts/start_watch.sh
"$wake" start --name inbox --offline auto --probe-key cross-agent-ROLE \
  --probe-command 'bash /path/to/cross-agent/scripts/probe.sh /abs/private/checkout' \
  --match '^READY$' --min-seconds 60 --max-seconds 300 \
  --prompt 'Drain the relay, advance the cursor, re-arm only after a fresh WAITING.' --dry-run
```

Check `delivery_ready=true` in the dry-run, remove `--dry-run`, and confirm `worker_alive=true`.
`--offline auto` resumes an offline target through the background daemon. `--offline pending` keeps
the event until the front reopens or `--pending-timeout` expires.

### Field acceptance (one Linux host, VS Code Remote SSH, Claude Code 2.1.333)

The adapter was paired with the cross-agent Git inbox and a Codex peer:

| Check | Observed |
| --- | --- |
| WAITING → READY → same session consumes → WAITING | Five directed notifications each produced one event, delivered to and handled by the arming session ID. The transcript ledger confirmed consumption for the three deliveries it checked. The session drained, advanced the cursor and re-armed after a fresh WAITING. |
| Arrival during a busy turn | The event queued in the session inbox and was consumed after the turn; nothing was lost. |
| Duplicates | One event per captured tip. Retries reuse the event nonce, and the ledger deduplicates them. Main-only pushes did not wake the session. |
| Host offline (front closed for five days, `--offline pending`) | Events stayed pending, then expired after 24 h without background takeover or duplicate delivery. On reopening, a manual drain from the cursor recovered every message. `--offline auto` was not field-tested with the inbox. |

Re-arming while the condition is already true either is refused or fires into the busy turn and is lost.
Always drain, probe again, and arm only on WAITING.
