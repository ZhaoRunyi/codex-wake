#!/usr/bin/env python3
"""Agent-free StopFailure hook for usage and provider recovery (Python 3.7+, Unix)."""
import contextlib
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import uuid

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_MESSAGE = "现在5hr已经解除，请总结现状，继续完成所有未完成的任务。"
TRANSIENT_MESSAGE = "服务已恢复，请总结现状，继续完成所有未完成的任务。"
AUTH_MESSAGE = "服务可用性已恢复（认证/提供方变化），请总结现状，继续完成所有未完成的任务。"
AUTH_ERRORS = {"authentication_failed", "billing_error", "verification_required",
               "oauth_org_not_allowed", "account_on_hold", "cloud_credential_error", "model_not_found"}
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
WEEKDAYS = "mon tue wed thu fri sat sun".split()


def provider_error_class(text, error_kind=None):
    """Classify in memory using fixed patterns; never retain provider diagnostics."""
    if isinstance(error_kind, str) and error_kind in AUTH_ERRORS:
        return "auth"
    if re.search(r"\b(?:401|402|403)\b|authentication[ _-]*(?:failed|error|required)|"
                 r"invalid[ _-]*(?:api[ _-]*)?(?:key|token)|unauthorized|"
                 r"insufficient[ _-](?:account[ _-])?balance|billing[ _-]*error|payment required|"
                 r"credit balance|account[ _-]*(?:on[ _-]*hold|suspended)", text, re.I):
        return "auth"
    # Includes 5xx/524, upstream_*, overload, timeout/connection errors and unknowns.
    # Unknown failures must be retried just like known transient failures.
    return "transient"


def load_config():
    config = dict(enabled=True, offline="auto", message=DEFAULT_MESSAGE,
                  verify_model="haiku", grace_seconds=60,
                  transient_message=TRANSIENT_MESSAGE, auth_message=AUTH_MESSAGE,
                  transient_backoff=[120, 1800], auth_backoff=[600, 3600], provider_env="auto")
    path = SCRIPT_DIR.parent / "limit.json"
    if path.exists():
        configured = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(configured, dict):
            raise ValueError("configuration must be an object")
        config.update(configured)
    if not isinstance(config["enabled"], bool):
        raise ValueError("enabled must be boolean")
    if config["offline"] not in ("auto", "pending", "background"):
        raise ValueError("invalid offline policy")
    for key in ("message", "verify_model", "transient_message", "auth_message"):
        if not isinstance(config[key], str) or not config[key].strip():
            raise ValueError("invalid " + key)
    grace = config["grace_seconds"]
    if isinstance(grace, bool) or not isinstance(grace, (int, float)) or not 0 <= grace < float("inf"):
        raise ValueError("invalid grace_seconds")
    if config["provider_env"] not in ("auto", "inherit"):
        raise ValueError("invalid provider_env")
    for key in ("transient_backoff", "auth_backoff"):
        bounds = config[key]
        if (not isinstance(bounds, list) or len(bounds) != 2
                or any(type(value) is not int or value <= 0 for value in bounds)
                or bounds[0] > bounds[1]):
            raise ValueError("invalid " + key)
    return config


def error_class(payload, hit_time):
    error = payload.get("error")
    if error in AUTH_ERRORS:
        return "auth"
    if error == "rate_limit":
        return "usage"
    if error not in ("overloaded", "server_error", "unknown", "invalid_request"):
        return None
    text = limit_text(payload) + "\n" + message_text(payload.get("error_details"))
    if re.search(r"usage limit|hit your .*limit|rate.limit", text, re.IGNORECASE) and parse_reset(text, hit_time):
        return "usage"
    if error != "invalid_request" or re.search(
            r"gateway|\b50[234]\b|upstream|proxy error|service unavailable", text, re.IGNORECASE):
        return "transient"
    return None


@contextlib.contextmanager
def local_timezone(timezone):
    """Use the host's zoneinfo database through libc, including on Python 3.7."""
    previous = os.environ.get("TZ")
    try:
        if timezone:
            os.environ["TZ"] = timezone
            time.tzset()
        yield
    finally:
        if timezone:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()


def parse_reset(text, hit_time):
    pattern = (r"\bresets\s+(?:(?P<date>[A-Za-z]{3}\s+\d{1,2}|[A-Za-z]{3})"
               r"(?:\s*,\s*|\s+(?:at\s+)?))?"
               r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<period>am|pm)"
               r"\b(?:\s*\((?P<zone>[^)]+)\))?")
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        return None
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    if not 1 <= hour <= 12 or not 0 <= minute <= 59:
        return None
    hour = hour % 12 + (12 if match.group("period").lower() == "pm" else 0)
    zone = match.group("zone")
    # Reject unknown zone names instead of silently treating them as UTC in libc.
    if zone and (not re.fullmatch(r"[A-Za-z0-9_+/-]+", zone)
                 or ".." in zone or zone.startswith("/")
                 or not any((Path(root) / zone).is_file()
                            for root in ("/usr/share/zoneinfo", "/usr/lib/zoneinfo"))):
        return None
    try:
        with local_timezone(zone):
            today = datetime.date(*time.localtime(hit_time)[:3])
            date_text = (match.group("date") or "").lower().split()
            candidates = []
            if len(date_text) == 2 and date_text[0] in MONTHS:
                for year in range(today.year, today.year + 9):
                    try:
                        candidates.append(datetime.date(year, MONTHS.index(date_text[0]) + 1,
                                                        int(date_text[1])))
                    except ValueError:
                        continue
            elif len(date_text) == 1 and date_text[0] in WEEKDAYS:
                offset = (WEEKDAYS.index(date_text[0]) - today.weekday()) % 7
                candidates = [today + datetime.timedelta(days=offset + extra) for extra in (0, 7)]
            elif not date_text:
                candidates = [today, today + datetime.timedelta(days=1)]
            for day in candidates:
                epoch = time.mktime((day.year, day.month, day.day, hour, minute, 0, -1, -1, -1))
                if epoch > hit_time:
                    return epoch
    except (ValueError, OverflowError, OSError, AttributeError):
        return None
    return None


def message_text(message):
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, list):
        return "\n".join(part.get("text", "") for part in message
                         if isinstance(part, dict) and isinstance(part.get("text"), str)).strip()
    return ""


def limit_text(payload):
    text = message_text(payload.get("last_assistant_message"))
    if text:
        return text
    try:
        with open(payload.get("transcript_path", ""), "rb") as stream:
            stream.seek(0, os.SEEK_END)
            start = max(0, stream.tell() - 1024 * 1024)
            stream.seek(start)
            lines = stream.read(1024 * 1024).splitlines()
            if start:
                lines = lines[1:]
        for line in reversed(lines):
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(record, dict) and record.get("type") == "assistant" and record.get("isApiErrorMessage"):
                message = record.get("message")
                if isinstance(message, dict):
                    return message_text(message.get("content"))
    except (OSError, TypeError):
        pass
    return "Usage limit reported; reset time unavailable."


def worker_alive(watch_dir):
    try:
        pid = int((watch_dir / "worker_pid").read_text().strip())
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False


def held_by_daemon(config_dir, session_id):
    """True when the process that hit the limit is a daemon background session (registry kind bg).

    Such a session may exit while limited; its wake must resume it in the background instead of
    waiting for a sidebar that never held it.
    """
    pid = os.getppid()
    for _ in range(6):
        if pid <= 1:
            return False
        try:
            entry = json.loads((config_dir / "sessions" / "{}.json".format(pid)).read_text())
            if entry.get("sessionId") == session_id:
                return entry.get("kind") == "bg"
        except (OSError, ValueError):
            pass
        try:
            pid = int(Path("/proc/{}/stat".format(pid)).read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
    return False


def arm(payload, config, hit_time):
    recovery_class = error_class(payload, hit_time)
    if recovery_class is None:
        return
    session_id = str(uuid.UUID(payload["session_id"]))
    watch_name = "limit-" + session_id.replace("-", "")[:8]
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    state_root = Path(os.environ.get("CLAUDE_WAKE_STATE_ROOT") or config_dir / "wakes")
    watch_dir = state_root / watch_name
    watch_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (watch_dir / "limit-hook.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if worker_alive(watch_dir):
            return
        pending_path = watch_dir / "pending.json"
        if pending_path.exists():
            pending = json.loads(pending_path.read_text())
            if pending.get("state") not in ("done", "discarded"):
                return
        offline = config['offline']
        if offline != 'auto' and held_by_daemon(config_dir, session_id):
            offline = 'background'
        text = limit_text(payload) + "\n" + message_text(payload.get("error_details"))
        reset_epoch = parse_reset(text, hit_time) if recovery_class == "usage" else None
        probe = ["python3", str(SCRIPT_DIR / "limit_probe.py")]
        if reset_epoch is not None:
            probe.extend(["--reset-epoch", str(reset_epoch)])
        probe.extend(["--error-class", recovery_class, "--provider-env", config["provider_env"],
                      "--watch-dir", str(watch_dir)])
        reset_description = (datetime.datetime.fromtimestamp(reset_epoch, datetime.timezone.utc).isoformat()
                             if reset_epoch is not None else "unknown; probe verification required")
        # Never persist raw provider text; it can contain echoed credentials.
        summary = "usage limit; reset unknown" if reset_epoch is None else "usage limit; reset parsed"
        if recovery_class != "usage":
            summary = "provider availability failure"
        message = config["message"] if recovery_class == "usage" else config[recovery_class + "_message"]
        prompt = (message + "\n\nLimit context:\nClass: " + recovery_class + "\nLimit text: " + summary
                  + "\nHit time: " + datetime.datetime.fromtimestamp(hit_time, datetime.timezone.utc).isoformat()
                  + "\nParsed reset time: " + reset_description
                  + "\nIf anything needs approval, state the exact operation and reason and end the turn instead of waiting.")
        bounds = [300, 1800] if recovery_class == "usage" else config[recovery_class + "_backoff"]
        # Capture arm-time identity without saving authentication values.
        sys.path.insert(0, str(SCRIPT_DIR.parent.parent / "claude-bg" / "scripts"))
        from claude_bg import provider_environment, provider_profile
        try:
            profile = provider_profile(provider_environment(config["provider_env"]))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            profile = {"fingerprint": "unavailable", "config_dir": str(config_dir)}
        profile.update(armed_fingerprint=profile["fingerprint"], error_class=recovery_class)
        (watch_dir / "provider.json").write_text(json.dumps(profile) + "\n")
        (watch_dir / "provider.json").chmod(0o600)
        if recovery_class == "auth":
            notice = os.open(str(state_root / "provider-attention.log"),
                             os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(notice, "a") as stream:
                stream.write("{} session={} class=auth; fix account, billing/model access, or switch provider\n".format(
                    datetime.datetime.fromtimestamp(hit_time, datetime.timezone.utc).isoformat(), session_id))
        command = [os.environ.get("CLAUDE_WAKE_START_SCRIPT") or str(SCRIPT_DIR / "start_watch.sh"),
                   "start", "--name", watch_name, "--session-id", session_id,
                   "--workdir", payload.get("cwd") or str(Path.home()),
                   "--probe-key", "limit-availability", "--probe-command",
                   " ".join(shlex.quote(argument) for argument in probe),
                   "--match", "^AVAILABLE", "--min-seconds", str(bounds[0]), "--max-seconds", str(bounds[1]),
                   "--probe-timeout", "130", "--offline", offline, "--prompt", prompt,
                   "--error-class", recovery_class, "--provider-env", config["provider_env"]]
        environment = dict(os.environ)
        environment["CLAUDE_BG_SKILL_ROOT"] = str(SCRIPT_DIR.parent.parent / "claude-bg")
        log_fd = os.open(str(state_root / "limit-hook.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(log_fd, "a") as log:
            # The starter inherits the lock until setup finishes, closing the launch race.
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             env=environment, start_new_session=True, pass_fds=(lock.fileno(),))


def main():
    if os.environ.get("CLAUDE_WAKE_LIMIT_HOOK", "").lower() == "off":
        return 0
    try:
        payload = json.load(sys.stdin)
        hit_time = time.time()
        recovery_class = error_class(payload, hit_time)
        if recovery_class is None:
            return 0
        config = load_config()
        if config["enabled"]:
            arm(payload, config, hit_time)
        # Recovery is armed first so a switch can move it without losing the old fingerprint.
        # Autoswitch failures must never suppress ordinary limit/provider recovery.
        try:
            from provider_rules import handle_failure
            handle_failure(payload, recovery_class, hit_time)
        except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                subprocess.SubprocessError, SystemExit):
            print("provider rules: operation deferred; recovery watcher retained", file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # Hook output is ignored. Do not leak payloads, environment or exception contents.
        print("limit hook: invalid input/configuration or launch failure", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
