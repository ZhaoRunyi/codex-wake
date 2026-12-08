#!/usr/bin/env python3
"""Hand a Claude Code session to the background daemon and deliver follow-ups to it.

Only public Claude Code surfaces are used: the session registry and transcripts under
CLAUDE_CONFIG_DIR, `claude --bg --resume`, `claude agents --json`, and a headless
`claude -p` relay that calls the official SendMessage tool.
"""

import argparse
import contextlib
import datetime
import glob
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

SCRIPT_PATH = pathlib.Path(__file__).resolve()
UUID_PATTERN = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
BACKGROUNDED_PATTERN = re.compile(r"backgrounded\s+\S+\s+([0-9a-f]{8})")

# Identity of the launching sidebar process; a child claude must not inherit it.
INHERITED_SESSION_VARIABLES = (
    "CLAUDECODE",
    "CLAUDE_PID",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_CODE_EMIT_STARTUP_TIMING",
    "CLAUDE_CODE_STARTUP_FAILURE_RESULTS",
    "CLAUDE_CODE_QUESTION_PREVIEW_FORMAT",
    "CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING",
    "AI_AGENT",
)

PROVIDER_ENVIRONMENT = None
SESSION_CONFIG_DIRS = [pathlib.Path(value) for value in json.loads(
    os.environ.get("CLAUDE_WAKE_SESSION_CONFIG_DIRS", "[]"))] or None
MACHINE_SETTINGS = pathlib.Path(os.environ.get(
    'CLAUDE_BG_MACHINE_SETTINGS', str(pathlib.Path.home() / '.vscode-server/data/Machine/settings.json')))


class ProviderEnvironment(dict):
    """A child environment with the names belonging to the provider snapshot."""
    profile_names = ()


def provider_variable(name):
    return (name.startswith("ANTHROPIC_") or name.startswith("CLAUDE_CODE_USE_")
            or name.startswith('CLAUDE_PROVIDER_')
            or name in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")
            or name.lower().endswith("_proxy"))


def provider_environment(mode="auto"):
    """Read only the selected extension environment; never inspect credential files."""
    if mode == "inherit":
        return child_environment()
    if mode != "auto":
        raise ValueError("invalid provider environment mode")
    path = pathlib.Path(os.environ.get("CLAUDE_WAKE_MACHINE_SETTINGS") or MACHINE_SETTINGS)
    settings = json.loads(path.read_text())
    variables = settings.get("claudeCode.environmentVariables", [])
    if not isinstance(variables, list):
        raise ValueError("invalid provider environment")
    environment = ProviderEnvironment(
        (name, value) for name, value in os.environ.items() if not provider_variable(name))
    for item in variables:
        name, value = item["name"], item["value"]
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                or not isinstance(value, str) or "\0" in value):
            raise ValueError("invalid provider variable")
        environment[name] = value
    environment.setdefault("CLAUDE_CONFIG_DIR", str(pathlib.Path.home() / ".claude"))
    for name in INHERITED_SESSION_VARIABLES:
        environment.pop(name, None)
    environment.profile_names = [item["name"] for item in variables if item["name"] in environment]
    return environment


def provider_profile(environment):
    # Hash all configured names/values too, including non-auth model overrides.
    names = {name for name in environment if provider_variable(name)}
    # The caller supplies the snapshot; do not reread settings here (switch race).
    names.update(getattr(environment, "profile_names", ()))
    values = [(name, hashlib.sha256(environment[name].encode()).hexdigest()) for name in sorted(names)]
    digest = hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
    return {"fingerprint": digest, "config_dir": environment["CLAUDE_CONFIG_DIR"]}


@contextlib.contextmanager
def delivery_provider(arguments):
    global PROVIDER_ENVIRONMENT, SESSION_CONFIG_DIRS
    path = getattr(arguments, "provider_env_file", None)
    automatic = arguments.offline == 'auto'
    if not path and not automatic:
        yield True
        return
    previous_environment, previous_roots = PROVIDER_ENVIRONMENT, SESSION_CONFIG_DIRS
    try:
        try:
            environment = json.loads(pathlib.Path(path).read_text()) if path else provider_environment()
        except (OSError, ValueError, KeyError, TypeError):
            yield False
            return
        if not isinstance(environment, dict) or any(
                not isinstance(name, str) or not isinstance(value, str)
                for name, value in environment.items()):
            raise ValueError("invalid provider environment file")
        PROVIDER_ENVIRONMENT = environment
        SESSION_CONFIG_DIRS = list(dict.fromkeys([
            pathlib.Path(environment["CLAUDE_CONFIG_DIR"])] + (previous_roots or [config_dir()])))
        # Retain legacy recovery policy; only the new explicit auto policy opts in.
        if arguments.offline != "auto":
            arguments.offline = "pending"
        yield True
    finally:
        PROVIDER_ENVIRONMENT, SESSION_CONFIG_DIRS = previous_environment, previous_roots


def config_dir():
    return pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude")


def handoff_root():
    return pathlib.Path(os.environ.get("CLAUDE_BG_STATE_ROOT") or config_dir() / "handoffs")


def handoff_roots():
    """During provider handover serialize with writers still using the old config."""
    if os.environ.get("CLAUDE_BG_STATE_ROOT"):
        return [handoff_root().resolve()]
    roots = [handoff_root(), transition_root()] + [
        root / "handoffs" for root in (SESSION_CONFIG_DIRS or [])]
    return list(dict.fromkeys(root.resolve() for root in roots))


def transition_root():
    """One account-independent rendezvous, also used by newly started wrappers."""
    configured = os.environ.get('CLAUDE_BG_STATE_ROOT')
    root = (pathlib.Path(configured) / 'sidebar-transitions' if configured else
            pathlib.Path('/tmp/claude-provider-{}'.format(os.getuid())))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError('handover directory must be private and owned by this user')
    return root


def transition_path(session_id):
    if not UUID_PATTERN.fullmatch(session_id):
        raise ValueError('invalid session ID')
    return transition_root() / ('transition-' + session_id + '.json')


def transition_active(session_id):
    try:
        record = json.loads(transition_path(session_id).read_text())
    except FileNotFoundError:
        return False
    if process_start_time(record['pid']) != record['proc_start']:
        return False
    try:
        command = pathlib.Path('/proc/{}/cmdline'.format(record['pid'])).read_bytes()
    except FileNotFoundError:
        return False
    return hashlib.sha256(command).hexdigest() == record['command_digest']


class SessionTransition:
    """Publish intent under the delivery lock; never race a relay or daemon resume."""

    def __init__(self, session_id, timeout=5):
        self.session_id = session_id
        self.timeout = timeout
        self.path = transition_path(session_id)
        self.token = uuid.uuid4().hex

    def __enter__(self):
        with SessionLock(self.session_id, timeout=self.timeout):
            if transition_active(self.session_id):
                raise RuntimeError('session handover already in progress')
            record = {'pid': os.getpid(), 'proc_start': process_start_time(os.getpid()),
                      'token': self.token, 'command_digest': hashlib.sha256(
                          pathlib.Path('/proc/self/cmdline').read_bytes()).hexdigest()}
            descriptor, temporary = tempfile.mkstemp(dir=str(self.path.parent), prefix='.transition-')
            try:
                with os.fdopen(descriptor, 'w') as stream:
                    json.dump(record, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return self

    def __exit__(self, *exc):
        with SessionLock(self.session_id, timeout=5):
            if self.path.exists() and json.loads(self.path.read_text()).get('token') == self.token:
                self.path.unlink()


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def claude_binary():
    configured = os.environ.get("CLAUDE_BG_BINARY")
    if configured:
        return configured
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    sidebar_binary = os.environ.get("CLAUDE_CODE_EXECPATH")
    if sidebar_binary and os.access(sidebar_binary, os.X_OK):
        return sidebar_binary
    raise SystemExit("claude CLI not found; set CLAUDE_BG_BINARY")


def child_environment():
    environment = dict(PROVIDER_ENVIRONMENT if PROVIDER_ENVIRONMENT is not None else os.environ)
    for variable in INHERITED_SESSION_VARIABLES:
        environment.pop(variable, None)
    environment.setdefault("CLAUDE_CONFIG_DIR", str(config_dir()))
    if PROVIDER_ENVIRONMENT is not None:
        environment["CLAUDE_WAKE_LIMIT_HOOK"] = "off"
    return environment


def run_claude(arguments, workdir, timeout):
    command = [claude_binary()] + arguments
    try:
        result = subprocess.run(
            command,
            cwd=str(workdir),
            env=child_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=timeout,
            check=False,
        )
        return result.returncode, result.stdout
    except subprocess.TimeoutExpired as error:
        output = error.output or ""
        if isinstance(output, bytes):
            output = output.decode(errors="replace")
        return 124, output


def process_start_time(pid):
    try:
        stat = pathlib.Path("/proc/{}/stat".format(pid)).read_text()
    except OSError:
        return None
    return stat.rsplit(")", 1)[1].split()[19]


def live_registry_entries(session_id):
    """Registry rows whose recorded process is still the same running process."""
    entries = []
    paths = [path for root in (SESSION_CONFIG_DIRS or [config_dir()])
             for path in glob.glob(str(root / "sessions" / "*.json"))]
    for path in dict.fromkeys(pathlib.Path(path).resolve() for path in paths):
        try:
            entry = json.loads(pathlib.Path(path).read_text())
        except (OSError, ValueError):
            continue
        if entry.get("sessionId") != session_id:
            continue
        if process_start_time(entry.get("pid")) != str(entry.get("procStart")):
            continue
        entries.append(entry)
    return entries


def transcript_path(session_id):
    for root in SESSION_CONFIG_DIRS or [config_dir()]:
        matches = glob.glob(str(root / "projects" / "*" / (session_id + ".jsonl")))
        if len(matches) == 1:
            return pathlib.Path(matches[0])
    return None


def reverse_lines(path, block_size=64 * 1024):
    """Yield non-empty lines newest-first with bounded reads."""
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        position = stream.tell()
        remainder = b""
        while position:
            size = min(block_size, position)
            position -= size
            stream.seek(position)
            chunk = stream.read(size) + remainder
            lines = chunk.split(b"\n")
            remainder = lines.pop(0)
            for line in reversed(lines):
                if line:
                    yield line
        if remainder:
            yield remainder


def transcript_metadata(path):
    """Newest permission mode and working directory recorded in a transcript."""
    metadata = {}
    if path is None:
        return metadata
    for raw_line in reverse_lines(path):
        if b'"permissionMode"' not in raw_line and b'"cwd"' not in raw_line:
            continue
        try:
            record = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if "permission_mode" not in metadata and record.get("permissionMode"):
            metadata["permission_mode"] = record["permissionMode"]
        if "cwd" not in metadata and record.get("cwd"):
            metadata["cwd"] = record["cwd"]
        if len(metadata) == 2:
            break
    return metadata


def background_agents(workdir):
    status, output = run_claude(["agents", "--json", "--all"], workdir, 60)
    if status != 0:
        raise RuntimeError("claude agents --json failed: " + output.strip()[-500:])
    start = output.find("[")
    if start < 0:
        raise ValueError('daemon query did not return an array')
    rows = json.loads(output[start:])
    if not isinstance(rows, list):
        raise ValueError('invalid daemon query response')
    return rows


def background_row(rows, session_id=None, short_id=None):
    for row in rows:
        if row.get("kind") != "background":
            continue
        if session_id and row.get("sessionId") == session_id:
            return row
        if short_id and row.get("id") == short_id:
            return row
    return None


def describe_session(session_id):
    transcript = transcript_path(session_id)
    metadata = transcript_metadata(transcript)
    live = live_registry_entries(session_id)
    workdir = (live[0].get("cwd") if live else None) or metadata.get("cwd") or os.getcwd()
    return {
        "session_id": session_id,
        "transcript": str(transcript) if transcript else None,
        "workdir": workdir,
        "permission_mode": metadata.get("permission_mode"),
        "live": [
            {
                key: entry.get(key)
                for key in ("pid", "procStart", "kind", "entrypoint", "name", "status", "cwd")
            }
            for entry in live
        ],
    }


def daemon_job_state(short_id):
    """Structured state the daemon keeps for a background session (tempo, needs, detail)."""
    try:
        state = json.loads((config_dir() / "jobs" / short_id / "state.json").read_text())
    except (OSError, ValueError):
        return {}
    return {key: state.get(key)
            for key in ("state", "detail", "tempo", "needs", "updatedAt", "inFlight", "sessionId")}


def rate_limited(job):
    """A usage-limit wait is reported in `needs` like a prompt but cannot be approved."""
    text = " ".join(str(job.get(key) or "") for key in ("needs", "detail")).lower()
    return "rate limited" in text or "hit your" in text and "limit" in text


def current_turn_blocker(row, job, holders):
    """Why the holder's current turn is not verifiably empty; None when it is.

    The CLI's `state` is the task lifecycle derived from the last reply: `working` with
    `tempo=idle` means the turn ended while the task waits for an external event. The current
    turn is described by `tempo`, `inFlight` (background tasks, queued input, monitors, a
    scheduled self-wake) and the live registry `status`. Missing fields are not evidence of
    idleness.
    """
    statuses = [entry.get("status") for entry in holders] + [(row or {}).get("status")]
    if "busy" in statuses:
        return "turn-busy"
    if job.get("tempo") != "idle":
        return "turn-active" if job.get("tempo") == "active" else "tempo-unknown"
    in_flight = job.get("inFlight")
    if not isinstance(in_flight, dict):
        return "in-flight-unknown"
    tasks = in_flight.get("tasks")
    queued = in_flight.get("queued")
    kinds = in_flight.get("kinds")
    if not isinstance(tasks, int) or not isinstance(queued, int) or not isinstance(kinds, list):
        return "in-flight-unknown"
    if tasks or kinds or in_flight.get("drainableMonitors"):
        # 2.1.333 keeps tempo=idle and registry status=shell while a background shell runs.
        return "tasks-running"
    if queued:
        return "input-queued"
    if in_flight.get("wake") is not None:
        return "self-wake-scheduled"
    if not holders or any(entry.get("status") != "idle" for entry in holders):
        return "registry-status-unknown"
    return None


def background_condition(row, job, alive=False, holders=()):
    """Classify a daemon row: blocked, working, idle, finished or unknown.

    Busy/blocked evidence wins over a stale completion snapshot. The lifecycle `state`
    (working/done) may coexist with an empty current turn; only a live holder whose turn,
    tasks and queue are verifiably empty is idle. Unknown schema must never authorize
    stopping a holder or treating it as finished.
    """
    state = (row or {}).get("state")
    tempo = job.get("tempo")
    if state == "blocked" or job.get("state") == "blocked" or tempo == "blocked" or job.get("needs"):
        return "blocked"
    if alive and state in ("working", "done"):
        if job.get("state") == state and current_turn_blocker(row, job, holders) is None:
            return "idle"
        return "working" if state == "working" or tempo == "active" else "unknown"
    if state == "working" or tempo == "active":
        return "working"
    if state not in ("done", "stopped") or tempo not in (None, "idle"):
        return "unknown"
    if job.get("state") not in (None, "done", "stopped"):
        return "unknown"
    return "unknown" if alive else "finished"


def holder_condition(session_id, row, job, entries):
    """One config root's daemon holder, shared by observe, handback and the sidebar wrapper.

    Returns (condition, reason). condition is offline (no live daemon process), idle,
    working, blocked or unknown. A daemon row without a live registry entry is history,
    not a holder; a contradictory identity is unknown and never authorizes a stop.
    """
    holders = [entry for entry in entries if entry.get("kind") == "bg"]
    if not holders:
        if row is not None and row.get("pid"):
            return "unknown", "daemon-pid-without-registry"
        return "offline", "no-live-holder"
    if row is None:
        return "unknown", "registry-without-daemon-row"
    if job.get("sessionId") not in (None, session_id):
        return "unknown", "job-session-mismatch"
    if any(entry.get("jobId") not in (None, row.get("id")) for entry in holders):
        return "unknown", "registry-job-mismatch"
    if row.get("pid") is not None and row.get("pid") not in [entry.get("pid") for entry in holders]:
        return "unknown", "daemon-pid-mismatch"
    condition = background_condition(row, job, alive=True, holders=holders)
    if condition == "blocked":
        return condition, "rate-limited" if rate_limited(job) else "needs-decision"
    if condition == "idle":
        return condition, "turn-empty"
    return condition, current_turn_blocker(row, job, holders) or "state-unknown"


def observe_session(session_id, workdir=None):
    """Who holds the session and whether a background holder is busy, idle or blocked.

    holder: front (a sidebar or terminal process), background (the daemon), none.
    condition: front-live, background-busy, background-idle, background-blocked, offline.
    """
    workdir = workdir or describe_session(session_id)["workdir"]
    live = live_registry_entries(session_id)
    row = background_row(background_agents(workdir), session_id=session_id)
    job = daemon_job_state(row["id"]) if row and row.get("id") else {}
    if any(entry.get("kind") != "bg" for entry in live):
        holder, condition, reason = "front", "front-live", "front-registered"
    else:
        state, reason = holder_condition(session_id, row, job, live)
        holder = "none" if state == "offline" else "background"
        if state == "offline":
            condition = "offline"
        elif rate_limited(job):
            condition = "background-rate-limited"
        elif state == "blocked":
            condition = "background-blocked"
        elif state == "idle":
            condition = "background-idle"
        else:
            # Unknown or finishing live holders are not safe to stop.
            condition = "background-busy"
    # Without a live daemon holder the job record is history; its needs/detail (for example an old
    # billing or permission prompt) do not describe the session now.
    current = job if holder == "background" else {}
    return {
        "session_id": session_id,
        "holder": holder,
        "condition": condition,
        "reason": reason,
        "needs": current.get("needs"),
        "background_id": (row or {}).get("id"),
        "background_state": (row or {}).get("state"),
        "detail": current.get("detail"),
        "updated_at": job.get("updatedAt"),
        "live": [{key: entry.get(key) for key in ("pid", "kind", "entrypoint", "name")} for entry in live],
    }


class SessionLock:
    """One delivering writer per target session, across watchers and manual commands."""

    def __init__(self, session_id, timeout=None):
        self.timeout = timeout
        self.paths = sorted({(root / "locks" / (session_id + ".lock")).resolve()
                             for root in handoff_roots() + [transition_root()]}, key=str)
        for path in self.paths:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.streams = contextlib.ExitStack()

    def __enter__(self):
        import fcntl

        try:
            for path in self.paths:
                stream = self.streams.enter_context(path.open("a"))
                if self.timeout is None:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                else:
                    deadline = time.monotonic() + self.timeout
                    while True:
                        try:
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                raise TimeoutError('session lock busy')
                            time.sleep(0.05)
        except BaseException:
            self.streams.close()
            raise
        return self

    def __exit__(self, *exc):
        self.streams.close()


def ledger_path(session_id):
    directory = handoff_root() / "ledger"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / (session_id + ".jsonl")


def ledger_result(session_id, nonce):
    """Final result previously recorded for this event nonce, if any."""
    for root in handoff_roots():
        path = root / "ledger" / (session_id + ".jsonl")
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("nonce") == nonce:
                return record.get("result")
    return None


def ledger_record(session_id, nonce, result):
    for root in handoff_roots():
        directory = root / "ledger"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / (session_id + ".jsonl")).open("a") as stream:
            stream.write(json.dumps({"time": now_iso(), "nonce": nonce, "result": result}) + "\n")


def wait_until_stopped(session_id, workdir, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not live_registry_entries(session_id):
            return True
        time.sleep(2)
    return False


def resume_in_background(session_id, prompt, workdir, permission_mode, fork, display_name=None,
                         previously_backgrounded=False):
    """Start `claude --bg --resume`; return the launch report or raise RuntimeError."""
    rows = background_agents(workdir)
    previous_background = background_row(rows, session_id=session_id)
    arguments = ["--bg", "--resume", session_id]
    if fork:
        arguments.append("--fork-session")
    if fork or (previous_background is None and not previously_backgrounded):
        # A session that already ran in the background keeps its saved options;
        # passing any option there makes Claude start a copy instead.
        arguments += ["--permission-mode", permission_mode]
        if display_name:
            arguments += ["--name", display_name]
    arguments += ["--", prompt]
    status, output = run_claude(arguments, workdir, 120)
    match = BACKGROUNDED_PATTERN.search(output)
    if status != 0 or not match:
        raise RuntimeError("claude --bg failed (exit {}): {}".format(status, output.strip()[-800:]))
    short_id = match.group(1)
    copied = "started a copy" in output
    if not fork and (copied or short_id != session_id[:8]):
        raise RuntimeError(
            "claude --bg started a copy {} instead of continuing {}; stop it if unwanted: {}".format(
                short_id, session_id, output.strip()[-800:]
            )
        )
    row = None
    for _ in range(30):
        row = background_row(background_agents(workdir), short_id=short_id)
        if row and row.get("sessionId"):
            break
        time.sleep(1)
    if row is None:
        raise RuntimeError("background session {} did not appear in claude agents".format(short_id))
    return {
        "background_id": short_id,
        "background_session_id": row.get("sessionId"),
        "background_name": row.get("name"),
        "state": row.get("state"),
        "attach": "claude attach " + short_id,
        "logs": "claude logs " + short_id,
        "stop": "claude stop " + short_id,
    }


def relay_permission_mode(target_mode):
    if os.environ.get("CLAUDE_BG_RELAY_PERMISSION_MODE"):
        return os.environ["CLAUDE_BG_RELAY_PERMISSION_MODE"]
    # Cross-session messages from a different permission class (bypass versus prompting)
    # are held for approval. dontAsk is a prompting mode that runs only the pre-allowed
    # relay tools, so the auto-mode classifier cannot block the send.
    return "bypassPermissions" if target_mode == "bypassPermissions" else "dontAsk"


def relay_message(target, body, workdir, target_mode):
    started = datetime.datetime.fromtimestamp(target.get("startedAt", 0) / 1000).astimezone()
    instructions = (
        "You are a message relay with no other task. Call SendMessage exactly once with\n"
        "to = {to}\nmessage = {message}\n"
        "Copy both values exactly (they are JSON strings). If the result says the name is "
        "ambiguous or unreachable, call ListAgents once, pick the row whose name equals the "
        "target name and that started closest to {started}, retry SendMessage once using that "
        "row's `name [ref]`, and stop. Finally print every raw SendMessage result on its own line. "
        "If no row matches, print RELAY-NO-TARGET."
    ).format(
        to=json.dumps(target.get("name"), ensure_ascii=False),
        message=json.dumps(body, ensure_ascii=False),
        started=started.isoformat(timespec="seconds"),
    )
    arguments = [
        "-p",
        instructions,
        "--output-format",
        "json",
        "--tools",
        "ListAgents,SendMessage",
        "--allowedTools",
        "ListAgents,SendMessage",
        "--permission-mode",
        relay_permission_mode(target_mode),
        "--no-session-persistence",
        "--effort",
        "low",
    ]
    if os.environ.get("CLAUDE_BG_RELAY_MODEL"):
        arguments += ["--model", os.environ["CLAUDE_BG_RELAY_MODEL"]]
    return run_claude(arguments, workdir, 300)


def relay_outcome(status, output):
    """Read CLI error fields before falling back to older CLI text output."""
    payload = None
    # stderr shares stdout; tolerate diagnostic lines before the JSON result.
    for candidate in [output] + output.splitlines():
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict) and any(key in value for key in (
                "result", "subtype", "is_error", "api_error", "error", "error_type")):
            payload = value
    text = output
    error_kind = None
    failed = status != 0
    if payload is not None:
        text = str(payload.get("result") or payload.get("message") or "")
        error = payload.get("error")
        if isinstance(error, dict):
            text += "\n" + str(error.get("message") or "")
            error = error.get("type") or error.get("code")
        error_kind = payload.get("api_error") or error or payload.get("error_type")
        subtype = str(payload.get("subtype") or "")
        if not error_kind and subtype in ("rate_limit", "usage_limit_reached"):
            error_kind = subtype
        failed = failed or bool(payload.get("is_error")) or bool(error_kind) or subtype.startswith("error")
        if payload.get("errors"):
            text += "\n" + str(payload["errors"])
    limited = False
    if status != 124:
        if error_kind:
            limited = error_kind in ("rate_limit", "usage_limit_reached", "rate_limit_error")
        else:
            limited = bool(re.search(r"hit your [a-z0-9 -]*limit|usage limit", text, re.IGNORECASE))
    rate_limit = None
    if limited:
        # Import lazily: claude-bg can still run on its own for other outcomes.
        sys.path.insert(0, str(SCRIPT_PATH.parents[2] / "claude-wake" / "scripts"))
        from limit_hook import parse_reset

        rate_limit = {"reset_epoch": parse_reset(text, time.time())}
    return text, failed, rate_limit


def relay_failure(output):
    """Return only fixed classifications, never provider output or exception text."""
    sys.path.insert(0, str(SCRIPT_PATH.parents[2] / "claude-wake" / "scripts"))
    from limit_hook import AUTH_ERRORS, provider_error_class

    error_kind = next((kind for kind in AUTH_ERRORS if re.search(
        r"\b" + re.escape(kind) + r"\b", output)), None)
    recovery_class = provider_error_class(output, error_kind)
    # HTTP authorization/billing failures belong to the provider, not tool approval.
    if recovery_class != "auth":
        for reason, pattern in (
                ("invalid-session-id", r"invalid session (?:id|uuid)"),
                ("missing-transcript", r"(?:no|missing) transcript(?: found)?|transcript (?:is )?(?:missing|not found)"),
                ("permission-denied", r"permission[ _-]denied|tool (?:use )?(?:was )?denied|not allowed to use (?:the )?SendMessage")):
            if re.search(pattern, output, re.I):
                return {"result": "hard-error", "reason": reason}
    return {"result": "provider-unavailable", "error_class": recovery_class,
            "reason": "provider availability failure"}


def nonce_state(path, offset, tag):
    """'consumed' once the target conversation contains the message, 'queued' if only enqueued.

    Match the full delivery tag ("[source nonce]"), never the bare nonce, so unrelated text that
    happens to contain the nonce characters cannot count as a delivery.
    """
    if path is None or not path.exists():
        return None
    marker = json.dumps(tag)[1:-1].encode()
    state = None
    with path.open("rb") as stream:
        stream.seek(offset)
        for raw_line in stream:
            if marker not in raw_line:
                continue
            try:
                record = json.loads(raw_line)
            except ValueError:
                continue
            if record.get("type") == "user":
                return "consumed"
            state = "queued"
    return state


FINAL_RESULTS = ("delivered", "queued", "resumed-in-background", "held-for-approval")


def deliver(arguments):
    """Deliver once per event nonce; serialize writers per session; never take over silently."""
    session_id = arguments.session_id
    nonce = arguments.nonce or uuid.uuid4().hex[:12]
    if not UUID_PATTERN.fullmatch(session_id):
        return {"session_id": session_id, "nonce": nonce, "result": "hard-error",
                "reason": "invalid-session-id"}
    if transition_active(session_id):
        return {'session_id': session_id, 'nonce': nonce, 'result': 'offline-pending',
                'reason': 'sidebar handover in progress'}
    with delivery_provider(arguments) as provider_ready, SessionLock(session_id):
        previous = ledger_result(session_id, nonce)
        if previous:
            return {"session_id": session_id, "nonce": nonce, "result": previous, "duplicate": True}
        if not provider_ready:
            return {'session_id': session_id, 'nonce': nonce, 'result': 'offline-pending',
                    'reason': 'provider configuration unavailable'}
        if transition_active(session_id):
            return {'session_id': session_id, 'nonce': nonce, 'result': 'offline-pending',
                    'reason': 'sidebar handover in progress'}
        try:
            report = deliver_once(arguments, session_id, nonce)
        except (Exception, SystemExit) as error:
            # Provider CLIs may echo credentials in diagnostics; never retain that exception.
            failure = ({'result': 'hard-error', 'reason': 'permission-denied'}
                       if isinstance(error, PermissionError) else relay_failure(str(error)))
            report = dict(session_id=session_id, nonce=nonce, **failure)
        observation = report.get("observation")
        if observation:
            observation.pop("detail", None)
            # Daemon diagnostics can contain the same credential-bearing provider text.
            observation["needs"] = ("Target requires permission approval."
                                    if report.get("result") == "target-blocked" else None)
        if getattr(arguments, "provider_env_file", None) or arguments.offline == 'auto':
            # Provider errors (and daemon diagnostics) may echo arbitrary credentials.
            report.pop("observation", None)
            for entry in report.get("attempts", []):
                entry.pop("relay_output", None)
                entry.pop("target_name", None)
            if report.get("rate_limit"):
                report["rate_limit"].pop("text", None)
        if report.get("result") in FINAL_RESULTS:
            ledger_record(session_id, nonce, report["result"])
        return report


def deliver_once(arguments, session_id, nonce):
    body_path = pathlib.Path(arguments.message_file).resolve()
    body = body_path.read_text()
    tag = "[{} {}]".format(arguments.source, nonce)
    pointer = "{} {} Read {} with the Read tool and follow it.".format(tag, arguments.headline, body_path)
    report = {"session_id": session_id, "nonce": nonce, "offline_policy": arguments.offline, "attempts": []}
    # Search the whole transcript: an earlier invocation with this nonce may have landed already.
    first_offset = 0
    for attempt in range(1, arguments.attempts + 1):
        # A slow drain of an earlier attempt must not turn into a duplicate message.
        state = nonce_state(transcript_path(session_id), first_offset, tag)
        if state:
            report["result"] = "delivered" if state == "consumed" else "queued"
            return report
        description = describe_session(session_id)
        if description["transcript"] is None:
            report.update(result="hard-error", reason="missing-transcript")
            return report
        observation = observe_session(session_id, description["workdir"])
        report["observation"] = observation
        live = live_registry_entries(session_id)
        if observation.get('holder') == 'background' and not live:
            report['result'] = 'offline-pending'
            report['reason'] = 'daemon holder has no verified relay registry entry'
            return report
        # A rate-limited holder still gets the relay: the message queues in the session and is
        # read when it can run again; the daemon's `needs` text can outlive the limit itself.
        if observation["condition"] == "background-blocked":
            # A session waiting on a permission prompt does not read messages; relaying would
            # only queue the event behind the prompt. The caller must surface `needs` to a front.
            report["result"] = "target-blocked"
            return report
        if not live:
            if arguments.offline not in ("auto", "background"):
                # The front (sidebar) owns the session by default. A closed or reloading sidebar
                # is not consent for the daemon to take the same ID; the caller keeps the event.
                report["result"] = "offline-pending"
                return report
            launch = resume_in_background(
                session_id,
                "{}\n\n{}".format(tag, body),
                description["workdir"],
                arguments.permission_mode or description["permission_mode"] or "auto",
                fork=False,
            )
            report["attempts"].append(dict(attempt=attempt, route="background-resume", **launch))
            report["result"] = "resumed-in-background"
            return report
        status, output = relay_message(
            live[0], pointer, description["workdir"], description["permission_mode"]
        )
        entry = {
            "attempt": attempt,
            "route": "live-relay",
            "target_pid": live[0].get("pid"),
            "target_name": live[0].get("name"),
            "relay_exit": status,
        }
        report["attempts"].append(entry)
        # A relay can enqueue before reporting an error (or timing out).
        state = nonce_state(transcript_path(session_id), first_offset, tag)
        if state:
            report["result"] = "delivered" if state == "consumed" else "queued"
            entry["verified"] = state
            return report
        relay_text, relay_failed, rate_limit = relay_outcome(status, output)
        if rate_limit is not None:
            # The relay is itself a `claude -p` call: under an account usage limit it cannot run.
            # That is not a delivery failure; keep the event pending until the limit lifts.
            report["result"] = "relay-rate-limited"
            report["rate_limit"] = rate_limit
            return report
        if relay_failed:
            report.update(relay_failure(output))
            return report
        accepted = '"success":true' in relay_text.replace(" ", "")
        entry["relay_accepted"] = accepted
        if not accepted:
            report.update(relay_failure(output))
            return report
        if re.search(r"\b(?:holds|held)\b", relay_text, re.IGNORECASE):
            report["result"] = "held-for-approval"
            return report
        deadline = time.monotonic() + (arguments.verify_seconds if accepted else 10)
        while time.monotonic() < deadline:
            state = nonce_state(transcript_path(session_id), first_offset, tag)
            if state == "consumed" or not live_registry_entries(session_id):
                break
            time.sleep(2)
        entry["verified"] = state
        if state == "consumed":
            report["result"] = "delivered"
            return report
        if state == "queued":
            report["result"] = "queued"
            return report
        time.sleep(min(30, 5 * attempt))
    report.update(relay_failure(""))
    return report


def handoff_prompt(arguments, source):
    live = source["live"][0] if source["live"] else {}
    lines = [arguments.prompt.rstrip(), ""]
    if arguments.mode == "fork":
        lines.append(
            "[claude-bg] You are a background copy of sidebar session {name} ({sid}), forked at {time}. "
            "The sidebar may still be open: it can steer you through cross-session messages, and the user "
            "can attach with `claude attach`. Continue the task above without waiting for confirmation. "
            "When the task finishes or blocks on the user, send a concise status with SendMessage to "
            "{name} if ListAgents shows it; the full record stays in this background session.".format(
                name=json.dumps(live.get("name") or source["session_id"], ensure_ascii=False),
                sid=source["session_id"],
                time=now_iso(),
            )
        )
    else:
        lines.append(
            "[claude-bg] This session was continued by the background daemon at {time} after its "
            "sidebar process closed. Continue the task above; the user may attach with `claude attach` "
            "or reopen the session once it stops.".format(time=now_iso())
        )
    return "\n".join(lines)


def write_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    os.replace(str(temporary), str(path))


def write_status(record_dir, status):
    write_json(record_dir / "status.json", {"time": now_iso(), "status": status})


def handoff(arguments):
    session_id = arguments.session_id or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not UUID_PATTERN.match(session_id):
        raise SystemExit("A UUID session ID is required (--session-id or CLAUDE_CODE_SESSION_ID).")
    name = arguments.name or "handoff-" + session_id[:8]
    if not NAME_PATTERN.match(name):
        raise SystemExit("Handoff name must match [a-z0-9][a-z0-9-]{0,47}.")
    source = describe_session(session_id)
    if source["transcript"] is None:
        raise SystemExit("No transcript found for session " + session_id)
    workdir = arguments.workdir or source["workdir"]
    permission_mode = arguments.permission_mode or source["permission_mode"] or "auto"
    prompt = handoff_prompt(arguments, source)
    plan = {
        "name": name,
        "mode": arguments.mode,
        "session_id": session_id,
        "workdir": workdir,
        "permission_mode": permission_mode,
        "source_live": source["live"],
        "claude": claude_binary(),
    }
    if arguments.dry_run:
        plan["background_agents"] = [
            {key: row.get(key) for key in ("id", "sessionId", "name", "state", "status")}
            for row in background_agents(workdir)
            if row.get("kind") == "background"
        ]
        plan["prompt"] = prompt
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0
    record_dir = handoff_root() / name
    if (record_dir / "record.json").exists() and not arguments.replace:
        raise SystemExit("Handoff {} already exists; inspect it or pass --replace.".format(name))
    record_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(record_dir), 0o700)
    (record_dir / "prompt").write_text(prompt)
    write_json(record_dir / "record.json", {**plan, "created": now_iso()})
    if arguments.mode == "fork":
        if not source["live"]:
            raise SystemExit("Session is not running; use --mode same-id to continue it directly.")
        display_name = arguments.display_name or name
        launch = resume_in_background(
            session_id, prompt, workdir, permission_mode, fork=True, display_name=display_name
        )
        write_json(record_dir / "launch.json", launch)
        write_status(record_dir, "armed background={}".format(launch["background_id"]))
        print(json.dumps({"armed": True, "mode": "fork", **launch}, indent=2, ensure_ascii=False))
        return 0
    screen_name = "claude_bg_" + name
    screen_command = [
        "screen",
        "-dmS",
        screen_name,
        sys.executable,
        str(SCRIPT_PATH),
        "resume-after-exit",
        "--record-dir",
        str(record_dir),
    ]
    subprocess.run(screen_command, check=True)
    for _ in range(50):
        if (record_dir / "worker_pid").exists():
            break
        time.sleep(0.1)
    alive = (record_dir / "worker_pid").exists() and process_start_time(
        (record_dir / "worker_pid").read_text().strip()
    )
    print(
        json.dumps(
            {
                "armed": bool(alive),
                "mode": "same-id",
                "screen": screen_name,
                "waiting_for_pids": [entry.get("pid") for entry in source["live"]],
                "status": str(record_dir / "status.json"),
            },
            indent=2,
        )
    )
    return 0 if alive else 2


def resume_after_exit(arguments):
    record_dir = pathlib.Path(arguments.record_dir)
    record = json.loads((record_dir / "record.json").read_text())
    (record_dir / "worker_pid").write_text(str(os.getpid()))
    session_id = record["session_id"]
    try:
        while True:
            live = live_registry_entries(session_id)
            if not live:
                break
            write_status(
                record_dir,
                "waiting-for-session-exit pids={}".format(",".join(str(entry["pid"]) for entry in live)),
            )
            time.sleep(arguments.poll_seconds)
        write_status(record_dir, "resuming")
        launch = resume_in_background(
            session_id,
            (record_dir / "prompt").read_text(),
            record["workdir"],
            record["permission_mode"],
            fork=False,
        )
        write_json(record_dir / "launch.json", launch)
        write_status(record_dir, "started background={}".format(launch["background_id"]))
        return 0
    except Exception as error:  # Record any failure for `status`; the screen exits afterwards.
        write_status(record_dir, "failed: {}".format(error))
        return 1


def status(arguments):
    session_id = arguments.session_id or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    report = {}
    if session_id:
        description = describe_session(session_id)
        report["session"] = description
        report["background"] = background_row(
            background_agents(description["workdir"]), session_id=session_id
        )
    if arguments.handoff:
        record_dir = handoff_root() / arguments.handoff
        for item in ("record.json", "status.json", "launch.json"):
            if (record_dir / item).exists():
                report[item.split(".")[0]] = json.loads((record_dir / item).read_text())
        worker = record_dir / "worker_pid"
        if worker.exists():
            report["worker_alive"] = bool(process_start_time(worker.read_text().strip()))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def cancel(arguments):
    record_dir = handoff_root() / arguments.handoff
    if not (record_dir / "record.json").exists():
        raise SystemExit("Unknown handoff: " + arguments.handoff)
    subprocess.run(
        ["screen", "-S", "claude_bg_" + arguments.handoff, "-X", "quit"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    launch = record_dir / "launch.json"
    write_status(record_dir, "canceled")
    if launch.exists():
        background_id = json.loads(launch.read_text())["background_id"]
        print(
            "Waiter canceled. Background session {} was already started; stop it only if the user "
            "asks: claude stop {}".format(background_id, shlex.quote(background_id))
        )
    else:
        print("Canceled handoff " + arguments.handoff)
    return 0


def observe(arguments):
    """Report holder/condition; with --probe print one line for claude-wake watchers."""
    try:
        observation = observe_session(arguments.session_id)
    except Exception as error:  # A failed query is UNKNOWN, never a state.
        if arguments.probe:
            print("UNKNOWN {}".format(str(error).splitlines()[0][:200] if str(error) else type(error).__name__))
            return 3
        raise
    if arguments.probe:
        line = observation["condition"].upper().replace("-", "_")
        if observation["needs"]:
            line += " needs=" + " ".join(observation["needs"].split())[:600]
        print(line)
        return 0
    print(json.dumps(observation, indent=2, ensure_ascii=False))
    return 0


def stop_background(observation, workdir):
    status, output = run_claude(["stop", observation["background_id"]], workdir, 60)
    if status != 0:
        raise SystemExit("claude stop failed: " + output.strip()[-500:])
    if not wait_until_stopped(observation["session_id"], workdir):
        raise SystemExit("background session did not stop within 60 s; check `claude agents`")


def unblock(arguments):
    """Resolve a background session blocked on a permission prompt, as decided by a front.

    The pending prompt cannot be answered from outside (only `claude attach` can). This stops
    the blocked turn and resumes the same ID with the front's written resolution. It never
    grants a permission; the resumed session runs under its original permission mode.
    """
    description = describe_session(arguments.session_id)
    observation = observe_session(arguments.session_id, description["workdir"])
    if observation["condition"] != "background-blocked":
        raise SystemExit("Not blocked: condition={}; nothing to unblock.".format(observation["condition"]))
    resolution = pathlib.Path(arguments.resolution_file).read_text().strip()
    prompt = (
        "[claude-bg unblock {time}] Your previous tool call was waiting for approval in the background:\n"
        "{needs}\n\nIt was NOT approved there; the turn was stopped so a front session could decide. "
        "Resolution from the front:\n\n{resolution}\n\n"
        "Do not retry the same blocked operation unless the resolution explicitly says it is allowed "
        "or already done. Continue the task; if another operation needs approval, stop and say "
        "exactly what and why instead of waiting."
    ).format(time=now_iso(), needs=observation["needs"], resolution=resolution)
    plan = {"action": "unblock", "observation": observation, "resume_prompt": prompt}
    if not arguments.confirm:
        plan["dry_run"] = True
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0
    stop_background(observation, description["workdir"])
    launch = resume_in_background(
        arguments.session_id,
        prompt,
        description["workdir"],
        description["permission_mode"] or "auto",
        fork=False,
    )
    print(json.dumps({**plan, "launch": launch}, indent=2, ensure_ascii=False))
    return 0


def handback(arguments):
    """Return a daemon-held session to the sidebar: stop the background holder (kept on disk)."""
    description = describe_session(arguments.session_id)
    observation = observe_session(arguments.session_id, description["workdir"])
    if observation["holder"] != "background":
        raise SystemExit("Not held by the daemon: holder={}.".format(observation["holder"]))
    if observation["condition"] == "background-busy" and not arguments.force:
        raise SystemExit("Background turn is busy; wait until idle, or pass --force to stop it mid-turn.")
    plan = {
        "action": "handback",
        "observation": observation,
        "next": "Open the session from the sidebar's session history. The sidebar wrapper performs "
        "this same idle stop under a transition lease, so opening it there is enough. After a "
        "manual handback, pending-policy watchers wait for the front, while auto-policy watchers "
        "may resume it in the background again before the sidebar opens.",
    }
    if not arguments.confirm:
        plan["dry_run"] = True
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0
    with SessionTransition(arguments.session_id):
        # Deliveries stay pending under the lease; recheck so no turn or input arrived meanwhile.
        fresh = observe_session(arguments.session_id, description["workdir"])
        if fresh["holder"] != "background" or fresh["background_id"] != observation["background_id"]:
            raise SystemExit("Holder changed: holder={} condition={}.".format(fresh["holder"], fresh["condition"]))
        if fresh["condition"] == "background-busy" and not arguments.force:
            raise SystemExit("Background turn is busy ({}); wait until idle, or pass --force.".format(fresh["reason"]))
        stop_background(fresh, description["workdir"])
    print(json.dumps({**plan, "stopped": observation["background_id"]}, indent=2, ensure_ascii=False))
    return 0


def workspace_trusted(workdir):
    """Background sessions refuse workspaces whose CLI trust prompt was never accepted."""
    try:
        projects = json.loads((config_dir() / ".claude.json").read_text()).get("projects", {})
    except (OSError, ValueError):
        return False
    candidate = pathlib.Path(workdir).resolve()
    for directory in [candidate] + list(candidate.parents):
        if projects.get(str(directory), {}).get("hasTrustDialogAccepted"):
            return True
    return False


def check_delivery(arguments):
    """Report whether a later `deliver` can reach the session by either route."""
    description = describe_session(arguments.session_id)
    problems = []
    try:
        binary = claude_binary()
    except SystemExit as error:
        binary = None
        problems.append(str(error))
    if description["transcript"] is None:
        problems.append("no transcript for session")
    if not workspace_trusted(description["workdir"]):
        problems.append(
            "workspace {} is not trusted for background sessions".format(description["workdir"])
        )
    try:
        observation = observe_session(arguments.session_id, description["workdir"])
    except Exception as error:
        observation = {"holder": "unknown", "condition": "unknown", "needs": None}
        problems.append("cannot observe session: {}".format(error))
    if observation["condition"] == "background-blocked":
        route = "target-blocked"
    elif description["live"]:
        route = "live-relay"
    else:
        route = "background-resume" if arguments.offline in ("auto", "background") else "offline-pending"
    report = {
        "delivery_ready": not problems,
        "route_now": route,
        "holder": observation["holder"],
        "condition": observation["condition"],
        "needs": observation["needs"],
        "offline_policy": arguments.offline,
        "claude": binary,
        "workdir": description["workdir"],
        "permission_mode": description["permission_mode"],
        "problems": problems,
    }
    print(json.dumps(report, ensure_ascii=False))
    return 0 if not problems else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command")
    commands.required = True

    status_parser = commands.add_parser("status", help="Session liveness, transcript, background row")
    status_parser.add_argument("--session-id")
    status_parser.add_argument("--handoff", help="Also show a named handoff record")
    status_parser.set_defaults(handler=status)

    handoff_parser = commands.add_parser("handoff", help="Continue a session in the background")
    handoff_parser.add_argument("--session-id", help="Defaults to CLAUDE_CODE_SESSION_ID")
    handoff_parser.add_argument("--prompt", required=True)
    handoff_parser.add_argument("--mode", choices=("fork", "same-id"), default="fork")
    handoff_parser.add_argument("--name", help="Record name, [a-z0-9-]")
    handoff_parser.add_argument("--display-name", help="Background session display name (fork)")
    handoff_parser.add_argument("--workdir")
    handoff_parser.add_argument("--permission-mode", help="Defaults to the session's recorded mode")
    handoff_parser.add_argument("--replace", action="store_true")
    handoff_parser.add_argument("--dry-run", action="store_true")
    handoff_parser.set_defaults(handler=handoff)

    cancel_parser = commands.add_parser("cancel", help="Cancel a pending same-id handoff")
    cancel_parser.add_argument("handoff")
    cancel_parser.set_defaults(handler=cancel)

    deliver_parser = commands.add_parser(
        "deliver", help="Deliver a message to a session: live relay, else background resume"
    )
    deliver_parser.add_argument("--session-id", required=True)
    deliver_parser.add_argument("--message-file", required=True)
    deliver_parser.add_argument("--provider-env-file", help="Private JSON environment file for provider recovery")
    deliver_parser.add_argument("--headline", default="A background watcher needs this session.")
    deliver_parser.add_argument("--nonce")
    deliver_parser.add_argument("--source", default="claude-bg", help="Tag shown to the receiver")
    deliver_parser.add_argument("--permission-mode")
    deliver_parser.add_argument("--attempts", type=int, default=3)
    deliver_parser.add_argument("--verify-seconds", type=int, default=120)
    deliver_parser.add_argument(
        "--offline",
        choices=("auto", "pending", "background"),
        default="pending",
        help="Session not running: keep the event pending for the front (default) or take the "
        "same ID into the daemon (explicit opt-in)",
    )
    deliver_parser.set_defaults(handler=lambda arguments: print_report(deliver(arguments)))

    check_parser = commands.add_parser("check-delivery", help="Preflight for deliver")
    check_parser.add_argument("--session-id", required=True)
    check_parser.add_argument("--offline", choices=("auto", "pending", "background"), default="pending")
    check_parser.set_defaults(handler=check_delivery)

    observe_parser = commands.add_parser("observe", help="Holder and busy/idle/blocked condition")
    observe_parser.add_argument("--session-id", required=True)
    observe_parser.add_argument(
        "--probe", action="store_true", help="One line for claude-wake; exit 3 with UNKNOWN on query failure"
    )
    observe_parser.set_defaults(handler=observe)

    unblock_parser = commands.add_parser(
        "unblock", help="Stop a permission-blocked background turn and resume it with a front's resolution"
    )
    unblock_parser.add_argument("--session-id", required=True)
    unblock_parser.add_argument("--resolution-file", required=True)
    unblock_parser.add_argument("--confirm", action="store_true", help="Act; default prints the plan")
    unblock_parser.set_defaults(handler=unblock)

    handback_parser = commands.add_parser("handback", help="Return a daemon-held session to the sidebar")
    handback_parser.add_argument("--session-id", required=True)
    handback_parser.add_argument("--confirm", action="store_true", help="Act; default prints the plan")
    handback_parser.add_argument("--force", action="store_true", help="Allow stopping a busy turn")
    handback_parser.set_defaults(handler=handback)

    worker_parser = commands.add_parser("resume-after-exit", help=argparse.SUPPRESS)
    worker_parser.add_argument("--record-dir", required=True)
    worker_parser.add_argument("--poll-seconds", type=int, default=5)
    worker_parser.set_defaults(handler=resume_after_exit)

    arguments = parser.parse_args()
    return arguments.handler(arguments)


def print_report(report):
    print(json.dumps(report, indent=2, ensure_ascii=False))
    # 0 delivered; 3 pending (including provider failures); 4 held for approval; 1 hard error.
    result = report.get("result")
    if result in ("delivered", "queued", "resumed-in-background"):
        return 0
    if result in ("offline-pending", "target-blocked", "relay-rate-limited", "provider-unavailable"):
        return 3
    if result == "held-for-approval":
        return 4
    return 1


if __name__ == "__main__":
    sys.exit(main())
