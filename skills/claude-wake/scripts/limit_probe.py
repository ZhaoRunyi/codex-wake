#!/usr/bin/env python3
"""Bounded usage/provider availability probe; Python 3.7+ standard library only."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from limit_hook import load_config

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "claude-bg" / "scripts"))
from claude_bg import claude_binary, provider_environment, provider_profile


def record_provider(directory, environment, recovery_class):
    profile = provider_profile(environment)
    if directory is None:
        return False
    path = directory / "provider.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    changed = bool(previous and previous.get("fingerprint") != profile["fingerprint"])
    profile.update(armed_fingerprint=previous.get("armed_fingerprint", profile["fingerprint"]),
                   error_class=recovery_class,
                   changes=previous.get("changes", 0) + int(changed))
    if changed or previous.get("event"):
        profile["event"] = "provider-changed"
    if profile != previous:
        descriptor, temporary = tempfile.mkstemp(prefix=".provider-", dir=str(directory))
        with os.fdopen(descriptor, "w") as stream:
            json.dump(profile, stream)
            stream.write("\n")
        os.replace(temporary, str(path))
    return changed


def wait_for_provider(arguments):
    deadline = time.monotonic() + arguments.wait_seconds
    while True:
        if arguments.watch_dir and (arguments.watch_dir / "handover-pause").exists():
            return 10  # Let the worker reach its handover checkpoint promptly.
        try:
            environment = provider_environment(arguments.provider_env)
            if record_provider(arguments.watch_dir, environment, arguments.error_class):
                return 10
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass  # Malformed or partially rewritten settings are never availability evidence.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0
        time.sleep(min(5, remaining))


def deliver_current(arguments, environment):
    command = [sys.executable, str(Path(__file__).resolve().parents[2] / "claude-bg/scripts/claude_bg.py"),
               "deliver"] + arguments.deliver
    # An anonymous file has no directory entry or retained secret-bearing artifact.
    # The child receives a file path, never values in argv.
    with tempfile.TemporaryFile(mode="w+") as stream:
        json.dump(environment, stream)
        stream.flush()
        stream.seek(0)
        command += ["--provider-env-file", "/proc/self/fd/{}".format(stream.fileno())]
        result = subprocess.run(command, pass_fds=(stream.fileno(),), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
    try:
        report = json.loads(result.stdout)
    except ValueError:
        report = {"result": "failed", "reason": "provider delivery failed"}
    print(json.dumps(report, ensure_ascii=False))
    return result.returncode or (1 if report.get("result") == "failed" else 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset-epoch", type=float)
    parser.add_argument("--no-verify", action="store_true")
    parser.add_argument("--provider-env", choices=("auto", "inherit"))
    parser.add_argument("--error-class", choices=("usage", "transient", "auth"), default="usage")
    parser.add_argument("--watch-dir", type=Path)
    parser.add_argument("--wait-seconds", type=float)
    parser.add_argument("--deliver", nargs=argparse.REMAINDER)
    arguments = parser.parse_args()
    try:
        config = load_config()
    except (OSError, ValueError, TypeError):
        print("UNKNOWN invalid configuration")
        return 3
    arguments.provider_env = arguments.provider_env or config["provider_env"]
    if arguments.wait_seconds is not None:
        if not math.isfinite(arguments.wait_seconds) or arguments.wait_seconds < 0:
            return 3
        return wait_for_provider(arguments)
    try:
        environment = provider_environment(arguments.provider_env)
        changed = record_provider(arguments.watch_dir, environment, arguments.error_class)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        if arguments.deliver is not None:
            print(json.dumps({"result": "offline-pending", "reason": "provider configuration unavailable"}))
        else:
            print("UNKNOWN provider configuration unavailable")
        return 3
    if arguments.deliver is not None:
        return deliver_current(arguments, environment)
    if arguments.reset_epoch is not None:
        if not math.isfinite(arguments.reset_epoch):
            print("UNKNOWN invalid reset epoch")
            return 3
        remaining = arguments.reset_epoch + config["grace_seconds"] - time.time()
        switched = changed
        if arguments.watch_dir:
            profile = json.loads((arguments.watch_dir / "provider.json").read_text())
            switched = profile["fingerprint"] != profile["armed_fingerprint"] or profile.get("changes", 0) > 0
        if remaining > 0 and not switched:
            print("WAITING reset_in={}".format(math.ceil(remaining)))
            return 0
    if arguments.no_verify:
        if arguments.reset_epoch is None or arguments.error_class != "usage":
            print("UNKNOWN no reset time; verification disabled")
            return 3
        print("AVAILABLE")
        return 0
    try:
        binary = os.environ.get("CLAUDE_LIMIT_PROBE_BINARY") or claude_binary()
    except SystemExit:
        print("UNKNOWN claude CLI not found")
        return 3
    command = [binary, "-p", "Reply with OK",
               "--model", config["verify_model"], "--no-session-persistence", "--tools", "",
               "--permission-mode", "dontAsk"]
    # A failed verification must not recursively arm a watcher for the probe session.
    environment["CLAUDE_WAKE_LIMIT_HOOK"] = "off"
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, universal_newlines=True, errors="replace",
                                env=environment, timeout=120)
    except subprocess.TimeoutExpired:
        print("UNKNOWN verification timed out")
        return 3
    except OSError:
        print("UNKNOWN verification could not start")
        return 3
    limited = re.search(r"hit your|usage limit|rate limit", result.stdout, re.IGNORECASE)
    if limited:
        # Emit only the recognized phrase: provider errors can echo credentials or URLs.
        print("LIMITED " + limited.group(0).lower())
        return 0
    if result.returncode == 0 and result.stdout.strip() == "OK":
        print("AVAILABLE")
        return 0
    print("UNKNOWN verification failed (exit {})".format(result.returncode))
    return 3


if __name__ == "__main__":
    sys.exit(main())
