#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
claude_config_dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
python_binary="${CLAUDE_WAKE_PYTHON:-$(command -v python3 || true)}"
state_root="${CLAUDE_WAKE_STATE_ROOT:-$claude_config_dir/wakes}"
calibration_script="$script_dir/calibrate_poll.py"
claude_bg_root="${CLAUDE_BG_SKILL_ROOT:-$claude_config_dir/skills/claude-bg}"
claude_bg_script="$claude_bg_root/scripts/claude_bg.py"

usage() {
    cat <<'EOF'
Usage:
  start_watch.sh start [options]
  start_watch.sh status NAME
  start_watch.sh cancel NAME
  start_watch.sh rearm NAME      (relaunch with the saved condition under the current environment)
  start_watch.sh resume NAME     (continue the saved pending event without probing)
  start_watch.sh discard NAME [--reason TEXT]
  start_watch.sh list

Start options:
  --name NAME
  --session-id ID            (default: $CLAUDE_CODE_SESSION_ID)
  --probe-key KEY
  --probe-command SHELL_COMMAND
  --match REGEX
  --workdir PATH
  --prompt TEXT
  --probe-timeout N
  --calibration-samples N
  --min-seconds N
  --max-seconds N
  --error-class usage|transient|auth   provider-recovery watcher (hook use)
  --provider-env auto|inherit         current Machine settings or frozen environment
  --offline auto|pending|background   target not running: resume in daemon (auto, default), or
                                 retain pending explicitly; background is the legacy opt-in
  --pending-timeout N        give up a pending wake after N seconds (default 86400)
  --post-reset-grace N       one-time deadline extension beyond a later reset (default 21600)
  --notify-session ID        front session told about approval blocks, hard errors or expiry
  --allow-ready              arm even if the condition is already true now
  --force                    arm even if delivery preflight reports problems
  --dry-run
EOF
}

write_status() {
    local context=""
    if [[ -s "$watch_dir/provider.json" ]]; then
        context="$("$python_binary" -c 'import json,sys
p=json.load(open(sys.argv[1]))
print("class={} fingerprint={} config_dir={} event={}".format(p["error_class"], p["fingerprint"], json.dumps(p["config_dir"]), p.get("event", "armed")))' "$watch_dir/provider.json")"
    fi
    printf '%s %s %s\n' "$(date --iso-8601=seconds)" "$1" "$context" \
        >"$watch_dir/status.$$"
    mv "$watch_dir/status.$$" "$watch_dir/status"
}

worker_alive() {
    "$python_binary" - "$1" <<'PY'
import os
from pathlib import Path
import sys

directory = Path(sys.argv[1])
try:
    pid = int((directory / "worker_pid").read_text())
    arguments = Path("/proc/{}/cmdline".format(pid)).read_bytes().split(b"\0")
    alive = (pid > 0 and directory.name.encode() in arguments
             and b"--run-child" in arguments
             and any(Path(os.fsdecode(item)).name == "start_watch.sh" for item in arguments if item))
except (OSError, ValueError):
    alive = False
sys.exit(0 if alive else 1)
PY
}

# The event is a durable record, separate from the probe and from delivery evidence.
# Writers hold the worker or setup lock. Replace records atomically on the same filesystem.
pending_state() {
    "$python_binary" - "$watch_dir" "$claude_bg_script" "$1" \
        "${event_nonce:-}" "${event_message:-}" "${pending_timeout:-86400}" \
        "${post_reset_grace:-21600}" "${interval_seconds:-15}" "${max_seconds:-86400}" \
        "${discard_reason:-}" <<'PY'
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time

directory = Path(sys.argv[1])
action = sys.argv[3]
path = directory / "pending.json"
pending = json.loads(path.read_text()) if path.exists() else None
now = time.time()
final_results = ("delivered", "queued", "resumed-in-background")


def atomic_write(destination, value):
    descriptor, temporary = tempfile.mkstemp(prefix=".pending-", dir=str(directory))
    with os.fdopen(descriptor, "w") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, str(destination))


if action == "guard":
    if pending and pending.get("state") not in ("done", "discarded"):
        sys.exit("Undelivered pending event exists; use resume or discard before start/rearm.")
    sys.exit(0)
if action in ("recover", "discard", "require"):
    if not pending or pending.get("state") in ("done", "discarded"):
        sys.exit("No pending event to {}.".format(action))
if action == "require":
    sys.exit(0)
if action == "recover":
    sys.path.insert(0, str(Path(sys.argv[2]).parent))
    from claude_bg import SessionLock, ledger_result, ledger_record, nonce_state, transcript_path

    session_id = (directory / "session_id").read_text()
    with SessionLock(session_id):
        result = ledger_result(session_id, pending["event_nonce"])
        if not result:
            evidence = nonce_state(transcript_path(session_id), 0,
                                   "[claude-wake {}]".format(pending["event_nonce"]))
            if evidence:
                result = "delivered" if evidence == "consumed" else "queued"
                ledger_record(session_id, pending["event_nonce"], result)
    if result:
        pending["state"] = "done" if result in final_results else result
        pending["reason"] = result
        pending["last_result"] = {"result": result, "duplicate": True}
    elif not Path(pending["message_file"]).is_file():
        sys.exit("Pending message file is missing; inspect or discard the event.")
elif action == "discard":
    pending.update(state="discarded", discarded_epoch=now, discard_reason=sys.argv[10])
elif action == "update":
    try:
        report = json.loads((directory / "delivery.json").read_text())
    except (OSError, ValueError):
        report = {"result": "unknown"}
    result = report.get("result", "unknown")
    if pending is None or pending.get("state") in ("done", "discarded"):
        if result in final_results:
            sys.exit(0)
        if pending and pending.get("state") == "discarded":
            archive = directory / ("discarded-" + Path(pending["event_nonce"]).name + ".json")
            atomic_write(archive, pending)
        pending = dict(event_nonce=sys.argv[4], message_file=sys.argv[5],
                       first_pending_epoch=now, deadline_epoch=now + int(sys.argv[6]),
                       attempts=0, state="pending")
        if (directory / "provider.json").exists():
            pending["error_class"] = json.loads((directory / "provider.json").read_text())["error_class"]
    if pending["event_nonce"] != sys.argv[4]:
        sys.exit("Pending nonce mismatch; refusing to replace the event.")
    pending.update(attempts=pending["attempts"] + 1, reason=result, last_result=report,
                   last_attempt_epoch=now)
    if result in final_results:
        pending.update(state="done", completed_epoch=now)
    elif result in ("held-for-approval", "hard-error"):
        pending["state"] = result
    else:
        pending["state"] = "pending"
    if report.get("error_class") in ("auth", "transient"):
        pending["error_class"] = report["error_class"]
    interval = int(sys.argv[8])
    maximum = int(sys.argv[9])
    reset = (report.get("rate_limit") or {}).get("reset_epoch") if result == "relay-rate-limited" else None
    if not isinstance(reset, (int, float)) or not math.isfinite(reset):
        reset = None
    pending["reset_epoch"] = reset
    if reset is not None and reset > pending["deadline_epoch"] and not pending.get("deadline_extended"):
        pending.update(deadline_extended=True, original_deadline_epoch=pending["deadline_epoch"],
                       deadline_extension_epoch=now, deadline_epoch=reset + int(sys.argv[7]))
    delay = min(maximum, interval * 2 ** min(pending["attempts"] - 1, 30))
    if reset is not None:
        sys.path.insert(0, str(Path(sys.argv[2]).resolve().parents[2] / "claude-wake" / "scripts"))
        from limit_hook import load_config

        try:
            reset_grace = load_config()["grace_seconds"]
        except (OSError, ValueError, TypeError):
            reset_grace = 60
        delay = max(interval, reset + reset_grace - now)
    pending["next_attempt_epoch"] = now + delay
elif action == "expire":
    pending.update(state="expired", expired_epoch=pending.get("expired_epoch", now))
elif action == "schedule":
    if not pending:
        sys.exit("Missing pending event")
    remaining = pending["deadline_epoch"] - now
    wait = max(0, min(float(sys.argv[9]), remaining, pending.get("next_attempt_epoch", now) - now))
    print("{} {} {} {} {}".format(
        "expired" if remaining <= 0 else "ready" if wait <= 0 else "wait",
        wait, pending["deadline_epoch"], pending.get("reset_epoch") or "unknown",
        str(bool(pending.get("deadline_extended"))).lower()))
    sys.exit(0)
if action not in ("recover", "discard", "update", "expire"):
    sys.exit("Unknown pending action")
atomic_write(path, pending)
if action == "recover":
    print(pending.get("state", "pending"))
PY
}

saved_start_args() {
    for item in session_id prompt probe_command match probe_key workdir timing; do
        [[ -f "$watch_dir/$item" ]] || { echo "Watcher lacks saved $item." >&2; return 2; }
    done
    read -r saved_timeout saved_samples saved_min saved_max <"$watch_dir/timing" || true
    saved_args=(
        --name "$watch_name" --session-id "$(<"$watch_dir/session_id")"
        --probe-key "$(<"$watch_dir/probe_key")" --probe-command "$(<"$watch_dir/probe_command")"
        --match "$(<"$watch_dir/match")" --workdir "$(<"$watch_dir/workdir")"
        --prompt "$(<"$watch_dir/prompt")"
        --probe-timeout "$saved_timeout" --calibration-samples "$saved_samples"
        --min-seconds "$saved_min" --max-seconds "$saved_max"
        --offline "$(cat "$watch_dir/offline_policy" 2>/dev/null || echo pending)"
        --pending-timeout "$(cat "$watch_dir/pending_timeout" 2>/dev/null || echo 86400)"
        --post-reset-grace "$(cat "$watch_dir/post_reset_grace" 2>/dev/null || echo 21600)"
    )
    [[ ! -s "$watch_dir/notify_session" ]] || saved_args+=(--notify-session "$(<"$watch_dir/notify_session")")
    [[ ! -s "$watch_dir/error_class" ]] || saved_args+=(--error-class "$(<"$watch_dir/error_class")")
    [[ ! -s "$watch_dir/provider_env" ]] || saved_args+=(--provider-env "$(<"$watch_dir/provider_env")")
}

# Cooperative safe points: no in-flight event is copied between creation and delivery.
handover_checkpoint() {
    if [[ -f "$watch_dir/handover-retire" && "$(<"$watch_dir/handover-retire")" == "$$" ]]; then
        trap - EXIT
        exit 0
    fi
    if [[ -f "$watch_dir/handover-pause" ]]; then
        printf '%s' "$$" >"$watch_dir/handover-paused"
        "$python_binary" - "$watch_dir/handover-pause" <<'PY'
import json
from pathlib import Path
import sys
import time
path = Path(sys.argv[1])
while path.exists():
    try:
        controller = json.loads(path.read_text())
        fields = Path("/proc/{}/stat".format(controller["pid"])).read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z" or fields[19] != controller["start"]:
            path.unlink()
            break
    except (OSError, ValueError, KeyError):
        if path.exists():
            path.unlink()
        break
    time.sleep(0.1)
PY
        rm -f "$watch_dir/handover-paused"
    fi
}

# Local settings checks interrupt long backoff without making model requests.
provider_wait() {
    provider_changed=false
    handover_checkpoint
    if [[ -z "$error_class" ]]; then
        # One sleeper per wait, with bounded checkpoint latency and no model requests.
        "$python_binary" - "$watch_dir" "$1" <<'PY'
from pathlib import Path
import sys
import time
directory = Path(sys.argv[1])
deadline = time.monotonic() + float(sys.argv[2])
while time.monotonic() < deadline:
    if (directory / "handover-pause").exists() or (directory / "handover-retire").exists():
        break
    time.sleep(min(5, max(0, deadline - time.monotonic())))
PY
        handover_checkpoint
        return
    fi
    local wait_status=0
    "$python_binary" "$script_dir/limit_probe.py" --provider-env "$provider_env" \
        --error-class "$error_class" --watch-dir "$watch_dir" --wait-seconds "$1" || wait_status=$?
    if ((wait_status == 10)); then
        provider_changed=true
        write_status "provider-changed; probing immediately"
    elif ((wait_status != 0)); then
        # Invalid configuration must not turn a long backoff into a busy loop.
        sleep "$1"
    fi
}

# Names only (never values) of variables that select a provider or credential.
env_fingerprint() {
    local names
    names="$(env | sed -n 's/^\(ANTHROPIC_[A-Z_]*\|CLAUDE_CODE_USE_[A-Z_]*\|AWS_PROFILE\|AWS_REGION\|CLOUD_ML_REGION\|GOOGLE_APPLICATION_CREDENTIALS\)=.*/\1/p' | sort | tr '\n' ',')"
    printf 'config_dir=%s auth_env=%s' "$claude_config_dir" "${names:-none}"
}

fingerprint_report() {
    local saved current
    [[ -f "$1/env_fingerprint" ]] || return 0
    saved="$(<"$1/env_fingerprint")"
    current="$(env_fingerprint)"
    if [[ "$saved" == "$current" ]]; then
        echo "env=matches-current"
    else
        echo "env=DIFFERS armed[$saved] current[$current]; use resume for pending events, otherwise rearm"
    fi
}

delivery_check() {
    "$python_binary" "$claude_bg_script" check-delivery --session-id "$session_id" --offline "$offline_policy"
}

write_wake_message() {
    local message_file="$1"
    {
        printf '# claude-wake: watcher `%s` matched\n\n' "$watch_name"
        printf 'This message was written by the claude-wake watcher that this session armed.\n'
        printf 'Matched at %s after %s polls; armed at %s.\n\n' \
            "$event_time" "$attempt" "$(<"$watch_dir/armed_at")"
        printf '## Task instructions recorded when the watcher was armed\n\n%s\n\n' \
            "$(<"$watch_dir/prompt")"
        printf '## Condition\n\n- probe: `%s`\n- match: `%s`\n- workdir: `%s`\n\n' \
            "$probe_command" "$match_regex" "$workdir"
        printf '## Latest probe output (tail)\n\n```text\n%s\n```\n\n' \
            "$(tail -n 60 "$watch_dir/latest_probe.log")"
        printf '## Before acting\n\n'
        printf -- '- The match is a handoff point, not proof that the overall task succeeded; reread the authoritative state.\n'
        printf -- '- Messages the user sent after %s take precedence over these instructions; cancel watchers they made obsolete.\n' \
            "$(<"$watch_dir/armed_at")"
        printf -- '- Before re-arming, rerun the probe and handle every condition that is already true; `start` refuses a ready condition.\n'
        printf -- '- If an operation needs approval you cannot give yourself, do not wait on it: state the exact operation and the reason, then end the turn.\n'
        printf -- '- List or cancel sibling watchers: `%s list`, `%s cancel NAME`.\n' \
            "$script_dir/start_watch.sh" "$script_dir/start_watch.sh"
    } >"$message_file"
    chmod 600 "$message_file"
}

# deliver exit codes: 0 delivered, 3 pending, 4 held for approval, 1 hard error.
deliver_wake() {
    local delivery_status=0
    local delivery_command=("$python_binary" "$claude_bg_script" deliver)
    if [[ -n "$error_class" ]]; then
        # A retained event may outlive the provider that originally verified it.
        if [[ -f "$watch_dir/pending.json" ]] && ! run_probe; then
            delivery_result=provider-unavailable
            printf '%s\n' '{"result":"provider-unavailable"}' >"$watch_dir/delivery.json"
            return 3
        fi
        delivery_command=("$python_binary" "$script_dir/limit_probe.py"
            --provider-env "$provider_env" --error-class "$error_class" --watch-dir "$watch_dir" --deliver)
    fi
    write_status "waking event=$event_nonce"
    "${delivery_command[@]}" \
        --session-id "$session_id" \
        --message-file "$event_message" \
        --nonce "$event_nonce" \
        --source claude-wake \
        --offline "$offline_policy" \
        --headline "Watcher $watch_name matched." \
        >"$watch_dir/delivery.json" 2>>"$watch_dir/wake.log" || delivery_status=$?
    cat "$watch_dir/delivery.json" >>"$watch_dir/wake.log"
    delivery_result="$(
        "$python_binary" -c 'import json,sys; print(json.load(sys.stdin).get("result", "unknown"))' \
            <"$watch_dir/delivery.json" 2>/dev/null || echo unknown
    )"
    delivery_needs="$(
        "$python_binary" -c 'import json,sys; print(" ".join(((json.load(sys.stdin).get("observation") or {}).get("needs") or "").split())[:400])' \
            <"$watch_dir/delivery.json" 2>/dev/null || true
    )"
    return "$delivery_status"
}

# Called only after pending.json is durable, so a provider handover cannot lose the event.
report_provider_failure() {
    "$python_binary" - "$script_dir" "$watch_dir/delivery.json" "$session_id" <<'PY'
import json
import sys
sys.path.insert(0, sys.argv[1])
try:
    from provider_rules import handle_delivery_failure
    report = json.load(open(sys.argv[2]))
    handle_delivery_failure(report, sys.argv[3])
except (Exception, SystemExit):
    print("provider rules: operation deferred; pending event retained", file=sys.stderr)
PY
}

# Tell the front about a block or terminal delivery state; never an approval.
notify_blocked() {
    local notice_kind="${1:-blocked}"
    local notice_session="${notify_session:-$session_id}"
    [[ "$notice_kind" != blocked || -n "$notify_session" ]] || return 0
    local digest notice
    digest="$(printf '%s' "$event_nonce-$notice_kind-${delivery_needs:-}" | sha1sum | cut -c1-10)"
    [[ -f "$watch_dir/notified-$digest" ]] && return 0
    notice="$watch_dir/notice-$digest.md"
    {
        if [[ "$notice_kind" != blocked ]]; then
        printf '# claude-wake notice: %s\n\n' "$notice_kind"
        printf 'Watcher `%s`, session `%s`, event `%s`: %s.\n\n' \
            "$watch_name" "$session_id" "$event_nonce" "$delivery_result"
        printf 'Delivery stopped; the event and message remain in `%s/pending.json`. Inspect before resuming or discarding.\n' "$watch_dir"
        else
        printf '# claude-wake notice: session %s is blocked on a permission prompt\n\n' "$session_id"
        printf 'Watcher `%s` has an event for that session, but its background turn is waiting for approval:\n\n```text\n%s\n```\n\n' \
            "$watch_name" "$delivery_needs"
        printf 'This notice is information, not an approval. Decide whether the operation is within existing authority.\n'
        printf -- '- Inspect: `python3 %s observe --session-id %s`\n' "$claude_bg_script" "$session_id"
        printf -- '- If you do the operation yourself, or decide it must not be done, write the resolution to a file and run `python3 %s unblock --session-id %s --resolution-file FILE` (dry run first, then --confirm).\n' \
            "$claude_bg_script" "$session_id"
        printf -- '- Hard limits (new permissions, credentials, destructive actions) need the user; the user can approve directly with `claude attach`.\n'
        printf -- '- The event stays pending in watcher `%s` and is delivered once the session is unblocked.\n' "$watch_name"
        fi
    } >"$notice"
    chmod 600 "$notice"
    if "$python_binary" "$claude_bg_script" deliver --session-id "$notice_session" \
        --message-file "$notice" --nonce "$watch_name-blocked-$digest" --source claude-wake \
        --headline "Watcher $watch_name: $notice_kind." --attempts 1 --verify-seconds 0 \
        >"$watch_dir/notice-$digest.json" 2>>"$watch_dir/wake.log"; then
        : >"$watch_dir/notified-$digest"
    fi
}

command_name="${1:-}"
resume_pending=false
restore_state=false
if [[ "$command_name" == status || "$command_name" == cancel || "$command_name" == rearm || "$command_name" == resume || "$command_name" == discard || "$command_name" == restore ]]; then
    [[ "${2:-}" =~ ^[a-z0-9][a-z0-9-]{0,47}$ ]] || { echo "Invalid watcher name." >&2; exit 2; }
fi
case "$command_name" in
    status)
        [[ $# == 2 ]] || { usage >&2; exit 2; }
        watch_dir="$state_root/$2"
        [[ -f "$watch_dir/status" ]] || { echo "Unknown watcher: $2" >&2; exit 2; }
        cat "$watch_dir/status"
        if worker_alive "$watch_dir"; then
            echo "worker_alive=true pid=$(<"$watch_dir/worker_pid")"
        else
            echo "worker_alive=false"
        fi
        [[ -f "$watch_dir/session_id" ]] && echo "session_id=$(<"$watch_dir/session_id")"
        [[ -f "$watch_dir/offline_policy" ]] && echo "offline_policy=$(<"$watch_dir/offline_policy")"
        fingerprint_report "$watch_dir"
        [[ ! -f "$watch_dir/pending.json" ]] || cat "$watch_dir/pending.json"
        [[ -f "$watch_dir/calibration.json" ]] && cat "$watch_dir/calibration.json"
        [[ -f "$watch_dir/latest_probe.log" ]] && tail -n 20 "$watch_dir/latest_probe.log"
        [[ -f "$watch_dir/wake.log" ]] && tail -n 40 "$watch_dir/wake.log"
        exit 0
        ;;
    cancel)
        [[ $# == 2 ]] || { usage >&2; exit 2; }
        watch_dir="$state_root/$2"
        [[ -d "$watch_dir" ]] || { echo "Unknown watcher: $2" >&2; exit 2; }
        if worker_alive "$watch_dir"; then
            kill "$(<"$watch_dir/worker_pid")" 2>/dev/null || true
        fi
        write_status "canceled"
        exit 0
        ;;
    list)
        [[ $# == 1 ]] || { usage >&2; exit 2; }
        for watch_dir in "$state_root"/*/; do
            [[ -f "$watch_dir/status" ]] || continue
            worker_state=dead
            if worker_alive "$watch_dir"; then
                worker_state=alive
            fi
            env_state=""
            if [[ $worker_state == alive ]]; then
                env_state="$(fingerprint_report "$watch_dir" | cut -c1-24)"
            fi
            printf '%s\tsession=%s\tworker=%s\t%s\t%s\n' \
                "$(basename "$watch_dir")" "$(cat "$watch_dir/session_id" 2>/dev/null)" \
                "$worker_state" "$env_state" "$(<"$watch_dir/status")"
        done
        exit 0
        ;;
    rearm)
        [[ $# == 2 || ( $# == 4 && "$3" == --offline && "$4" =~ ^(auto|pending|background)$ ) ]] || { usage >&2; exit 2; }
        watch_dir="$state_root/$2"
        pending_state guard
        watch_name="$2"
        saved_start_args
        [[ $# != 4 ]] || saved_args+=(--offline "$4")
        "$0" cancel "$2"
        for _ in {1..20}; do
            screen -ls | grep -Fq ".claude_wake_$2" || break
            sleep 0.2
        done
        exec "$0" start "${saved_args[@]}"
        ;;
    resume|restore)
        [[ $# == 2 || ( $# == 3 && "$3" == --run-child ) ]] || { usage >&2; exit 2; }
        watch_name="$2"
        watch_dir="$state_root/$watch_name"
        saved_start_args
        [[ $# != 3 ]] || saved_args+=(--run-child)
        set -- "${saved_args[@]}"
        if [[ "$command_name" == restore ]]; then
            [[ -f "$watch_dir/handover-gate" && $# -gt 0 ]] || exit 2
            restore_state=true
            if [[ -f "$watch_dir/pending.json" ]] && ! pending_state guard 2>/dev/null; then
                resume_pending=true
            fi
        else
            resume_pending=true
        fi
        ;;
    discard)
        [[ $# == 2 || ( $# == 4 && "$3" == --reason ) ]] || { usage >&2; exit 2; }
        watch_dir="$state_root/$2"
        [[ -f "$watch_dir/pending.json" ]] || { echo "No pending event." >&2; exit 2; }
        exec 8>"$watch_dir/setup.lock"
        flock -n 8 || { echo "Another setup owns this watcher." >&2; exit 2; }
        pending_state require
        "$0" cancel "$2"
        exec 9>"$watch_dir/lock"
        flock -w 5 9 || { echo "Worker is still stopping; event preserved." >&2; exit 2; }
        discard_reason="${4:-discarded by operator}"
        pending_state discard
        write_status "discarded reason=$discard_reason"
        exit 0
        ;;
    start)
        shift
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

watch_name=""
session_id="${CLAUDE_CODE_SESSION_ID:-}"
probe_key=""
probe_command=""
match_regex=""
workdir="$PWD"
prompt=""
probe_timeout=30
calibration_samples=3
min_seconds=15
max_seconds=86400
offline_policy=auto
pending_timeout=86400
post_reset_grace=21600
notify_session=""
error_class=""
provider_env=auto
allow_ready=false
force=false
dry_run=false
run_child=false

while (($#)); do
    case "$1" in
        --name) watch_name="$2"; shift 2 ;;
        --session-id) session_id="$2"; shift 2 ;;
        --probe-key) probe_key="$2"; shift 2 ;;
        --probe-command) probe_command="$2"; shift 2 ;;
        --match) match_regex="$2"; shift 2 ;;
        --workdir) workdir="$2"; shift 2 ;;
        --prompt) prompt="$2"; shift 2 ;;
        --probe-timeout) probe_timeout="$2"; shift 2 ;;
        --calibration-samples) calibration_samples="$2"; shift 2 ;;
        --min-seconds) min_seconds="$2"; shift 2 ;;
        --max-seconds) max_seconds="$2"; shift 2 ;;
        --error-class) error_class="$2"; shift 2 ;;
        --provider-env) provider_env="$2"; shift 2 ;;
        --offline) offline_policy="$2"; shift 2 ;;
        --pending-timeout) pending_timeout="$2"; shift 2 ;;
        --post-reset-grace) post_reset_grace="$2"; shift 2 ;;
        --notify-session) notify_session="$2"; shift 2 ;;
        --allow-ready) allow_ready=true; shift ;;
        --force) force=true; shift ;;
        --dry-run) dry_run=true; shift ;;
        --run-child) run_child=true; shift ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

[[ -z "$error_class" || "$error_class" == usage || "$error_class" == transient || "$error_class" == auth ]] || exit 2
[[ "$provider_env" == auto || "$provider_env" == inherit ]] || exit 2
if [[ -n "$error_class" ]]; then
    # Recovery must also work for an offline or already-recovered front. Do not make
    # a burst of calibration requests to an account requiring human attention.
    # Old explicitly background recovery watchers keep their historical pending semantics.
    [[ "$offline_policy" != background ]] || offline_policy=pending
    allow_ready=true
    force=true
fi

if [[ -z "$prompt" ]]; then
    echo "start requires --prompt with the condition-specific task for the resumed agent" >&2
    exit 2
fi

[[ "$watch_name" =~ ^[a-z0-9][a-z0-9-]{0,47}$ ]] || {
    echo "Watcher name must match [a-z0-9][a-z0-9-]{0,47}." >&2
    exit 2
}
[[ "$session_id" =~ ^[0-9a-fA-F-]{36}$ ]] || {
    echo "A UUID-shaped Claude session ID is required (--session-id or CLAUDE_CODE_SESSION_ID)." >&2
    exit 2
}
[[ -z "$notify_session" || "$notify_session" =~ ^[0-9a-fA-F-]{36}$ ]] || {
    echo "--notify-session must be a UUID session ID." >&2
    exit 2
}
[[ "$offline_policy" == auto || "$offline_policy" == pending || "$offline_policy" == background ]] || {
    echo "--offline must be auto, pending or background." >&2
    exit 2
}
[[ "$probe_key" =~ ^[a-z0-9][a-z0-9._-]{0,63}$ ]] || {
    echo "A stable lowercase --probe-key is required." >&2
    exit 2
}
[[ -n "$probe_command" ]] || { echo "--probe-command is required." >&2; exit 2; }
for numeric_value in \
    "$probe_timeout" "$calibration_samples" "$min_seconds" "$max_seconds" "$pending_timeout" "$post_reset_grace"; do
    [[ "$numeric_value" =~ ^[1-9][0-9]*$ ]] || {
        echo "Probe timing options must be positive integers." >&2
        exit 2
    }
done
((min_seconds <= max_seconds)) || {
    echo "--min-seconds cannot exceed --max-seconds." >&2
    exit 2
}
[[ -d "$workdir" ]] || { echo "Workdir not found: $workdir" >&2; exit 2; }
"$python_binary" -c 'import sys; raise SystemExit(sys.version_info < (3, 7))' 2>/dev/null || {
    echo "Python 3.7+ is required; set CLAUDE_WAKE_PYTHON." >&2
    exit 2
}
[[ -f "$claude_bg_script" ]] || {
    echo "claude-bg is required; install the skill or set CLAUDE_BG_SKILL_ROOT." >&2
    exit 2
}

watch_dir="$state_root/$watch_name"
watch_screen="claude_wake_$watch_name"
if ! $resume_pending; then
    pending_state guard
fi

# 0 matched; 1 ran but did not match; 2 probe failed or timed out (UNKNOWN, never a match).
run_probe() {
    handover_checkpoint
    local probe_status=0
    (cd "$workdir" && timeout "$probe_timeout" bash -lc "$probe_command") \
        </dev/null >"$watch_dir/latest_probe.tmp" 2>&1 || probe_status=$?
    mv "$watch_dir/latest_probe.tmp" "$watch_dir/latest_probe.log"
    ((probe_status == 0)) || return 2
    [[ -z "$match_regex" ]] || grep -Eq "$match_regex" "$watch_dir/latest_probe.log"
}

mkdir -p "$watch_dir"
chmod 700 "$watch_dir"
calibration_args=(
    --probe-key "$probe_key"
    --command "$probe_command"
    --match "$match_regex"
    --samples "$calibration_samples"
    --timeout "$probe_timeout"
    --min-seconds "$min_seconds"
    --max-seconds "$max_seconds"
    --latest-output "$watch_dir/latest_probe.log"
    --reference-dir "$state_root/calibration"
)

if ! $run_child; then
    if $dry_run; then
        (cd "$workdir" && "$python_binary" "$calibration_script" "${calibration_args[@]}") \
            >"$watch_dir/calibration.json"
        condition_ready="$(
            "$python_binary" -c 'import json,sys; print(str(json.load(sys.stdin)["ready"]).lower())' \
                <"$watch_dir/calibration.json"
        )"
        cat "$watch_dir/calibration.json"
        printf 'condition=%s\n' "$($condition_ready && echo ready || echo waiting)"
        delivery_check || true
        $condition_ready
        exit $?
    fi
    nspid_count="$(awk '/^NSpid:/ {print NF - 1}' /proc/self/status)"
    ((nspid_count == 1)) || {
        echo "Launch the real watcher in the host process namespace." >&2
        exit 2
    }
    exec 8>"$watch_dir/setup.lock"
    flock -n 8 || {
        echo "Another setup owns watcher $watch_name." >&2
        exit 2
    }
    if worker_alive "$watch_dir"; then
        echo "Watcher worker already exists: $watch_name" >&2
        exit 2
    fi
    screen -ls | grep -Fq ".$watch_screen" && {
        echo "Watcher screen already exists: $watch_screen" >&2
        exit 2
    }
    if $resume_pending; then
        # Evidence reconciliation is local and cannot send a message or start a session.
        recovery_state="$(pending_state recover)"
        if [[ "$recovery_state" == done || "$recovery_state" == held-for-approval ]]; then
            recovered_result="$("$python_binary" -c 'import json
import sys
print(json.load(open(sys.argv[1]))["reason"])' "$watch_dir/pending.json")"
            if [[ "$recovery_state" == done ]]; then
                write_status "completed delivery=$recovered_result (recovered evidence)"
            else
                write_status "held-for-approval; message remains in the target inbox"
            fi
            cat "$watch_dir/status"
            exit 0
        fi
        screen -dmS "$watch_screen" "$script_dir/start_watch.sh" resume "$watch_name" --run-child 8>&-
        for _ in {1..20}; do
            worker_alive "$watch_dir" && break
            sleep 0.1
        done
        cat "$watch_dir/status"
        if worker_alive "$watch_dir" || grep -Eq ' (completed delivery=|held-for-approval)' "$watch_dir/status"; then
            exit 0
        fi
        exit 1
    fi
    pending_state guard
    # Preflight: an unreachable target or an already-true condition would wake into nothing
    # or into the arming turn itself; both must be handled by the caller first.
    delivery_report="provider recovery; front ownership preserved"
    if [[ -z "$error_class" && "$probe_key" != provider-watch && "$probe_key" != provider-return ]] && ! delivery_report="$(delivery_check)" && ! $force; then
        echo "Delivery preflight failed; fix it or pass --force: $delivery_report" >&2
        exit 2
    fi
    if ! $allow_ready; then
        preflight_status=0
        run_probe || preflight_status=$?
        if ((preflight_status == 0)); then
            echo "Condition is already true; handle it now (probe output in $watch_dir/latest_probe.log) or pass --allow-ready." >&2
            exit 3
        fi
    fi
    rm -f "$watch_dir/worker_pid" "$watch_dir/delivery.json" "$watch_dir/event_nonce"
    printf '%s' "$session_id" >"$watch_dir/session_id"
    printf '%s' "$prompt" >"$watch_dir/prompt"
    printf '%s' "$probe_command" >"$watch_dir/probe_command"
    printf '%s' "$match_regex" >"$watch_dir/match"
    printf '%s' "$probe_key" >"$watch_dir/probe_key"
    printf '%s' "$workdir" >"$watch_dir/workdir"
    printf '%s %s %s %s' "$probe_timeout" "$calibration_samples" "$min_seconds" "$max_seconds" >"$watch_dir/timing"
    printf '%s' "$offline_policy" >"$watch_dir/offline_policy"
    printf '%s' "$pending_timeout" >"$watch_dir/pending_timeout"
    printf '%s' "$post_reset_grace" >"$watch_dir/post_reset_grace"
    printf '%s' "$notify_session" >"$watch_dir/notify_session"
    printf '%s' "$error_class" >"$watch_dir/error_class"
    printf '%s' "$provider_env" >"$watch_dir/provider_env"
    env_fingerprint >"$watch_dir/env_fingerprint"
    date --iso-8601=seconds >"$watch_dir/armed_at"
    chmod 600 "$watch_dir"/{session_id,prompt,probe_command,match,probe_key,workdir,timing,offline_policy,pending_timeout,post_reset_grace,notify_session,env_fingerprint,armed_at}
    write_status "launched calibration=pending"
    child_args=(
        start
        --run-child
        --name "$watch_name"
        --session-id "$session_id"
        --probe-key "$probe_key"
        --probe-command "$probe_command"
        --match "$match_regex"
        --workdir "$workdir"
        --prompt "$prompt"
        --probe-timeout "$probe_timeout"
        --calibration-samples "$calibration_samples"
        --min-seconds "$min_seconds"
        --max-seconds "$max_seconds"
        --offline "$offline_policy"
        --pending-timeout "$pending_timeout"
        --post-reset-grace "$post_reset_grace"
        --provider-env "$provider_env"
    )
    [[ -z "$error_class" ]] || child_args+=(--error-class "$error_class")
    [[ -n "$notify_session" ]] && child_args+=(--notify-session "$notify_session")
    screen -dmS "$watch_screen" "$script_dir/start_watch.sh" "${child_args[@]}" 8>&-
    screen -ls | grep -Fq ".$watch_screen" || {
        write_status "launch-failed"
        echo "Watcher did not enter detached screen: $watch_screen" >&2
        exit 2
    }
    for _ in {1..20}; do
        [[ -r "$watch_dir/worker_pid" ]] && break
        sleep 0.1
    done
    worker_alive=false
    worker_alive "$watch_dir" && worker_alive=true
    printf 'Started watcher %s; worker_alive=%s; offline=%s; %s; status=%s\n' \
        "$watch_name" "$worker_alive" "$offline_policy" "$delivery_report" "$watch_dir/status"
    $worker_alive
    exit $?
fi

{
    worker_exit() {
        local worker_status=$?
        if ((worker_status != 0)); then
            write_status "wake-failed exit=$worker_status"
        fi
    }
    trap worker_exit EXIT
    if $restore_state; then
        printf '%s' "$$" >"$watch_dir/worker_pid"
        "$python_binary" - "$watch_dir" <<'PY'
import json
import os
from pathlib import Path
import signal
import sys
import time
directory = Path(sys.argv[1])
gate = directory / "handover-gate"

def alive(pid, start):
    try:
        fields = Path("/proc/{}/stat".format(pid)).read_text().rsplit(")", 1)[1].split()
        return fields[0] != "Z" and fields[19] == start
    except OSError:
        return False

while gate.exists():
    try:
        record = json.loads(gate.read_text())
    except FileNotFoundError:
        break
    controller = record["controller"]
    if not alive(controller["pid"], controller["start"]):
        source = Path(record["source"])
        if alive(record["source_pid"], record["source_start"]):
            if record["legacy"]:
                os.killpg(record["source_pid"], signal.SIGCONT)
            if source == directory:
                (source / "worker_pid").write_text(str(record["source_pid"]))
            for name in ("handover-pause", "handover-retire"):
                try:
                    (source / name).unlink()
                except FileNotFoundError:
                    pass
            (directory / "handover-aborted.json").write_text(json.dumps({"source": str(source)}))
            sys.exit(1)
        (directory / "handover-source").write_text(json.dumps(
            {"pid": record["source_pid"], "start": record["source_start"]}))
        gate.unlink()
        break
    time.sleep(0.1)
PY
        "$python_binary" - "$watch_dir/handover-source" <<'PY'
import json
from pathlib import Path
import sys
import time
record = json.loads(Path(sys.argv[1]).read_text())
while record.get("start"):
    try:
        fields = Path("/proc/{}/stat".format(record["pid"])).read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z" or fields[19] != record["start"]:
            break
    except OSError:
        break
    time.sleep(0.1)
PY
    fi
    exec 9>"$watch_dir/lock"
    flock -n 9 || { trap - EXIT; echo "Another watcher owns $watch_name"; exit 2; }
    printf '%s' "$$" >"$watch_dir/worker_pid"
    printf '%s' "$$" >"$watch_dir/handover_protocol"
    if $restore_state; then
        rm -f "$watch_dir/handover-retire"
        env_fingerprint >"$watch_dir/env_fingerprint"
    fi
    if $resume_pending; then
        recovery_state="$(pending_state recover)"
        if [[ "$recovery_state" == done || "$recovery_state" == held-for-approval ]]; then
            recovered_result="$("$python_binary" -c 'import json
import sys
print(json.load(open(sys.argv[1]))["reason"])' "$watch_dir/pending.json")"
            if [[ "$recovery_state" == done ]]; then
                write_status "completed delivery=$recovered_result (recovered evidence)"
            else
                write_status "held-for-approval; message remains in the target inbox"
            fi
            trap - EXIT
            exit 0
        fi
        interval_seconds="$(<"$watch_dir/interval_seconds")"
        event_nonce="$("$python_binary" -c 'import json
import sys
print(json.load(open(sys.argv[1]))["event_nonce"])' "$watch_dir/pending.json")"
        event_message="$("$python_binary" -c 'import json
import sys
print(json.load(open(sys.argv[1]))["message_file"])' "$watch_dir/pending.json")"
        delivery_result="$("$python_binary" -c 'import json
import sys
print(json.load(open(sys.argv[1]))["reason"])' "$watch_dir/pending.json")"
        condition_ready=true
    elif $restore_state; then
        interval_seconds="$(<"$watch_dir/interval_seconds")"
        condition_ready=false
        if [[ -n "$error_class" ]] && run_probe; then
            condition_ready=true
        fi
        write_status "restored interval=${interval_seconds}s ready=$condition_ready"
    elif [[ -n "$error_class" || "$probe_key" == provider-watch || "$probe_key" == provider-return ]]; then
        pending_state guard
        interval_seconds="$min_seconds"
        printf '%s' "$interval_seconds" >"$watch_dir/interval_seconds"
        condition_ready=false
        if run_probe; then
            condition_ready=true
        fi
        write_status "provider-check interval=${interval_seconds}s ready=$condition_ready"
    else
        pending_state guard
        write_status "calibrating"
        (cd "$workdir" && "$python_binary" "$calibration_script" "${calibration_args[@]}") \
            >"$watch_dir/calibration.json"
        interval_seconds="$(
            "$python_binary" -c 'import json,sys; print(json.load(sys.stdin)["interval_seconds"])' \
                <"$watch_dir/calibration.json"
        )"
        printf '%s' "$interval_seconds" >"$watch_dir/interval_seconds"
        condition_ready="$(
            "$python_binary" -c 'import json,sys; print(str(json.load(sys.stdin)["ready"]).lower())' \
                <"$watch_dir/calibration.json"
        )"
        write_status "calibrated interval=${interval_seconds}s ready=$condition_ready"
    fi
    attempt=0
    probe_unknown=0
    poll_seconds="$interval_seconds"
    while true; do
        handover_checkpoint
        if ! $resume_pending; then
        while ! $condition_ready; do
            if ((probe_unknown > 0)); then
                write_status "probe-unknown interval=${poll_seconds}s attempt=$attempt probe_unknown=$probe_unknown (probe failed; not a match)"
            else
                write_status "waiting interval=${poll_seconds}s attempt=$attempt"
            fi
            provider_wait "$poll_seconds"
            attempt=$((attempt + 1))
            probe_status=0
            run_probe || probe_status=$?
            if ((probe_status == 0)); then
                condition_ready=true
                probe_unknown=0
            elif ((probe_status == 2)); then
                probe_unknown=$((probe_unknown + 1))
                poll_seconds=$((poll_seconds * 2))
                ((poll_seconds > max_seconds)) && poll_seconds="$max_seconds"
            else
                probe_unknown=0
                if [[ -n "$error_class" ]]; then
                    poll_seconds=$((poll_seconds * 2))
                    ((poll_seconds > max_seconds)) && poll_seconds="$max_seconds"
                else
                    poll_seconds="$interval_seconds"
                fi
            fi
        done
        write_status "ready attempt=$attempt"
        # Revalidate immediately before waking so stale evidence never wakes the session.
        if ! run_probe; then
            condition_ready=false
            poll_seconds="$interval_seconds"
            write_status "condition-changed rearming"
            continue
        fi
        if [[ "$probe_key" == provider-watch || "$probe_key" == provider-return ]]; then
            write_status "completed maintenance; no session event"
            trap - EXIT
            exit 0
        fi
        # One nonce per event: every retry of this event is deduplicated by claude-bg.
        event_nonce="$(date +%Y%m%d%H%M%S)-$$-$attempt"
        event_time="$(date --iso-8601=seconds)"
        event_message="$watch_dir/wake-$event_nonce.md"
        printf '%s' "$event_nonce" >"$watch_dir/event_nonce"
        write_wake_message "$event_message"
        fi
        has_pending=false
        $resume_pending && has_pending=true
        while true; do
            if $has_pending; then
                handover_checkpoint
                schedule="$(pending_state schedule)"
                read -r pending_action pending_wait pending_deadline pending_reset pending_extended <<<"$schedule"
                if [[ "$pending_action" == expired ]]; then
                    # A timed-out relay may have landed after its last transcript check.
                    recovery_state="$(pending_state recover)"
                    if [[ "$recovery_state" == done || "$recovery_state" == held-for-approval ]]; then
                        write_status "completed delivery=$recovery_state event=$event_nonce (recovered evidence)"
                        trap - EXIT
                        exit 0
                    fi
                    pending_state expire
                    notify_blocked expired
                    write_status "pending-expired delivery=$delivery_result event=$event_nonce deadline=$pending_deadline; event retained"
                    trap - EXIT
                    exit 1
                fi
                write_status "$delivery_result event=$event_nonce reset=$pending_reset deadline=$pending_deadline deadline_extended=$pending_extended"
                if [[ "$pending_action" == wait ]]; then
                    provider_wait "$pending_wait"
                    if ! $provider_changed; then
                        continue
                    fi
                    # Keep this event/nonce. A new provider is only usable after verification.
                    if ! run_probe; then
                        continue
                    fi
                fi
            fi
            delivery_result=unknown
            delivery_needs=""
            delivery_status=0
            deliver_wake || delivery_status=$?
            pending_state update
            report_provider_failure
            if ((delivery_status == 0)); then
                write_status "completed delivery=$delivery_result event=$event_nonce"
                trap - EXIT
                exit 0
            fi
            if ((delivery_status == 4)); then
                # The message waits in the target's inbox; resending would only duplicate it.
                write_status "held-for-approval event=$event_nonce; message retained in the target inbox"
                trap - EXIT
                exit 0
            fi
            if ((delivery_status == 3)); then
                has_pending=true
                if [[ "$delivery_result" == target-blocked ]]; then
                    notify_blocked
                fi
                continue
            fi
            if [[ "$delivery_result" == hard-error ]]; then
                notify_blocked hard-error
                write_status "wake-failed delivery=hard-error event=$event_nonce; event retained"
                trap - EXIT
                exit 1
            fi
            # Unknown child failures are recoverable too; no three-attempt loss budget.
            has_pending=true
        done
    done
} >>"$watch_dir/watch.log" 2>&1
