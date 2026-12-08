#!/usr/bin/env python3
"""Ordered provider rules and resumable watcher handover (Python 3.7+, Unix).

Provider values exist only in memory and switch.py's private settings/backup files.
The engine journal and watcher state contain names, paths and digests only.
"""
import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

SCRIPT_DIR = Path(__file__).resolve().parent
# Provider mode name that the site switcher writes when automatic rules are selected.
AUTO_MODE = os.environ.get("CLAUDE_WAKE_AUTO_MODE", "auto-primary-fallback")
sys.path.insert(0, str(SCRIPT_DIR.parents[1] / "claude-bg/scripts"))
import claude_bg as bg


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def atomic_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".provider-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(value if isinstance(value, str) else json.dumps(value, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def worker_pid(directory):
    try:
        pid = int((directory / "worker_pid").read_text())
        command = Path("/proc/{}/cmdline".format(pid)).read_bytes().split(b"\0")
        if (pid > 0 and directory.name.encode() in command and b"--run-child" in command
                and any(Path(os.fsdecode(item)).name == "start_watch.sh" for item in command if item)):
            return pid
    except (OSError, ValueError):
        pass
    return None


@contextlib.contextmanager
def environment_scope(environment, roots=None):
    previous = dict(os.environ)
    old_provider, old_roots = bg.PROVIDER_ENVIRONMENT, bg.SESSION_CONFIG_DIRS
    try:
        os.environ.clear()
        os.environ.update(environment)
        bg.PROVIDER_ENVIRONMENT = environment
        bg.SESSION_CONFIG_DIRS = roots
        yield
    finally:
        bg.PROVIDER_ENVIRONMENT, bg.SESSION_CONFIG_DIRS = old_provider, old_roots
        os.environ.clear()
        os.environ.update(previous)


class Engine:
    def __init__(self):
        self.config_path = Path(os.environ.get("CLAUDE_WAKE_RULES_CONFIG") or
                                SCRIPT_DIR.parent / "provider_rules.json")
        self.config = read_json(self.config_path, {"enabled": False, "rules": []})
        if isinstance(self.config, list):
            self.config = {"enabled": True, "rules": self.config}
        self.rules = self.config.get("rules", [])
        self.validate()
        self.root = Path(os.environ.get("CLAUDE_WAKE_AUTOSWITCH_STATE_ROOT") or
                         os.environ.get("CLAUDE_WAKE_STATE_ROOT") or SCRIPT_DIR.parents[2] / "wakes")
        self.settings = Path(os.environ.get("CLAUDE_WAKE_MACHINE_SETTINGS") or bg.MACHINE_SETTINGS)
        self.state_path = self.root / "provider-engine.json"
        self.state = {}
        self.switch_module = None

    def validate(self):
        if not isinstance(self.config.get("enabled", True), bool) or not isinstance(self.rules, list):
            raise ValueError("invalid rules configuration")
        for rule in self.rules:
            when = rule["when"]
            if when.get("event") not in ("usage_limit", "provider_unavailable", "reset_passed"):
                raise ValueError("invalid event")
            if when.get("limit_kind", "any") not in ("any", "five_hour", "weekly"):
                raise ValueError("invalid limit kind")
            if when["event"] == "provider_unavailable" and when.get("error_class") not in ("transient", "auth"):
                raise ValueError("invalid provider error class")
            sources = rule["from"] if isinstance(rule["from"], list) else [rule["from"]]
            if not sources or any(not self.valid_name(name) for name in sources + [rule["to"]]):
                raise ValueError("invalid profile name")
            for key in ("enabled", "verify", "restart_background"):
                if key in rule and not isinstance(rule[key], bool):
                    raise ValueError("invalid boolean")
            dwell = rule.get("min_dwell_seconds", 300)
            if isinstance(dwell, bool) or not isinstance(dwell, (int, float)) or not math.isfinite(dwell) or dwell < 0:
                raise ValueError("invalid dwell")
            if "return_when" in rule and (rule["return_when"] != "reset_passed" or rule.get("verify") is not True):
                raise ValueError("return requires reset_passed and verify true")

    @staticmethod
    def valid_name(name):
        return isinstance(name, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", name)

    @property
    def enabled(self):
        if os.environ.get("CLAUDE_WAKE_AUTOSWITCH", "").lower() == "off":
            return False
        settings = read_json(self.settings, {})
        mode = {item['name']: item['value'] for item in settings.get('claudeCode.environmentVariables', [])}
        if 'CLAUDE_PROVIDER_MODE' in mode:
            return mode['CLAUDE_PROVIDER_MODE'] == AUTO_MODE
        return self.config.get("enabled", True)

    @contextlib.contextmanager
    def locked(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.root / "provider-engine.lock").open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.state = read_json(self.state_path, {})
            yield

    def save(self):
        atomic_write(self.state_path, self.state)

    def adapter(self):
        if self.switch_module is None:
            switch_script = os.environ.get("CLAUDE_WAKE_SWITCH_SCRIPT")
            if not switch_script:
                raise RuntimeError("Set CLAUDE_WAKE_SWITCH_SCRIPT to the provider switch.py to enable provider rules")
            source = Path(switch_script)
            spec = importlib.util.spec_from_file_location("wake_provider_switch", str(source))
            self.switch_module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.switch_module)
            self.switch_module.SETTINGS = self.settings
            if os.environ.get("CLAUDE_WAKE_MACHINE_SETTINGS"):
                # An isolated settings path must never fall through to real profiles/backups.
                if not all(os.environ.get(key) for key in ("CLAUDE_WAKE_PROFILES_DIR", "CLAUDE_WAKE_SWITCH_ROOT")):
                    raise ValueError("isolated switch requires profiles and backup root overrides")
            if os.environ.get("CLAUDE_WAKE_PROFILES_DIR"):
                self.switch_module.PROFILES = Path(os.environ["CLAUDE_WAKE_PROFILES_DIR"])
            if os.environ.get("CLAUDE_WAKE_SWITCH_ROOT"):
                self.switch_module.ROOT = Path(os.environ["CLAUDE_WAKE_SWITCH_ROOT"])
        return self.switch_module

    def profile(self, name):
        if not self.valid_name(name):
            raise ValueError("invalid profile")
        module = self.adapter()
        profile = read_json(module.PROFILES / (name + ".json"))
        variables = {item["name"]: item["value"] for item in profile["environment"]}
        if any(key not in module.AUTH_KEYS for key in variables):
            raise ValueError("unsupported profile variable")
        variables.setdefault("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude"))
        return profile, variables

    def snapshot(self):
        original = self.settings.read_bytes()
        settings = json.loads(original)
        module = self.adapter()
        actual = {item["name"]: item["value"] for item in settings.get("claudeCode.environmentVariables", [])
                  if item["name"] in module.AUTH_KEYS}
        matches = []
        for path in sorted(module.PROFILES.glob("*.json")):
            profile, variables = self.profile(path.stem)
            if actual == variables and settings.get("claudeCode.disableLoginPrompt", False) == profile["disableLoginPrompt"]:
                matches.append(path.stem)
        selection = {item['name']: item['value'] for item in settings.get('claudeCode.environmentVariables', [])}
        return dict(fingerprint=hashlib.sha256(original).hexdigest(),
                    profile=matches[0] if len(matches) == 1 else "unknown",
                    mode=selection.get('CLAUDE_PROVIDER_MODE'),
                    selection=selection.get('CLAUDE_PROVIDER_SELECTION'),
                    config_dir=actual.get("CLAUDE_CONFIG_DIR", str(bg.config_dir())))

    def profile_environment(self, name):
        _, variables = self.profile(name)
        environment = bg.ProviderEnvironment((key, value) for key, value in bg.child_environment().items()
                                             if not bg.provider_variable(key))
        environment.update(variables)
        environment.profile_names = list(variables)
        environment["CLAUDE_WAKE_LIMIT_HOOK"] = "off"
        environment["CLAUDE_WAKE_AUTOSWITCH"] = "off"
        return environment

    def wake_root(self, config_dir):
        mapping = self.config.get("state_roots", {})
        if config_dir in mapping:
            return Path(mapping[config_dir])
        if config_dir in self.state.get("roots", {}):
            return Path(self.state["roots"][config_dir])
        if config_dir == str(bg.config_dir()) and os.environ.get("CLAUDE_WAKE_STATE_ROOT"):
            return Path(os.environ["CLAUDE_WAKE_STATE_ROOT"])
        return Path(config_dir) / "wakes"

    def journal(self, reason, **fields):
        record = dict(time=time.time(), reason=reason, **fields)
        roots = {self.root}
        if self.state.get("current"):
            roots.add(self.wake_root(self.state["current"]["config_dir"]))
        for root in roots:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(str(root / "provider-switch.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(descriptor, "a") as stream:
                stream.write(json.dumps(record) + "\n")

    def reconcile(self, snapshot):
        self.state.setdefault("roots", {}).setdefault(snapshot["config_dir"], str(self.wake_root(snapshot["config_dir"])))
        previous = self.state.get("current")
        if (snapshot.get('mode') == AUTO_MODE and snapshot.get('selection')
                and snapshot.get('selection') != (previous or {}).get('selection')):
            self.state.update(blocked=False, windows=[], last_switch_epoch=0)
            self.state.pop('return', None)
            previous = None
            self.state['current'] = snapshot
            self.save()
        if previous and previous["fingerprint"] != snapshot["fingerprint"]:
            self.state.update(blocked=True, current=snapshot, last_switch_epoch=time.time())
            self.state["handover"] = dict(old=previous, new=snapshot, reason="manual-switch", id=uuid.uuid4().hex,
                                          rule_index=None, moved=[], sessions={})
            self.journal("manual-override", **{"from": previous["profile"], "to": snapshot["profile"]})
            self.save()
        elif not previous:
            self.state["current"] = snapshot
            self.save()

    def matching_rule(self, event, snapshot, verify=True):
        now = time.time()
        for index, rule in enumerate(self.rules):
            sources = rule["from"] if isinstance(rule["from"], list) else [rule["from"]]
            when = rule["when"]
            if not rule.get("enabled", True) or snapshot["profile"] not in sources or when["event"] != event["event"]:
                continue
            if when["event"] == "usage_limit" and when.get("limit_kind", "any") not in ("any", event.get("limit_kind")):
                continue
            if when["event"] == "provider_unavailable" and when["error_class"] != event.get("error_class"):
                continue
            if now - self.state.get("last_switch_epoch", 0) < rule.get("min_dwell_seconds", 300):
                continue
            window = "{}:{}".format(index, event.get("reset_epoch") or "unknown")
            if window in self.state.get("windows", []):
                continue
            if event["event"] == "reset_passed":
                returning = self.state.get("return")
                if not returning or returning.get("reset_epoch") is None or now < returning["reset_epoch"]:
                    continue
                if rule["to"] != returning["to"] or (verify and not self.verify(rule["to"])):
                    continue
            return index, window
        return None

    def verify(self, profile):
        environment = self.profile_environment(profile)
        result = subprocess.run([sys.executable, str(SCRIPT_DIR / "limit_probe.py"),
                                 "--provider-env", "inherit", "--error-class", "auth"],
                                env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, universal_newlines=True, timeout=130)
        return result.returncode == 0 and result.stdout.strip() == "AVAILABLE"

    def switch(self, target, reason, index=None, reset_epoch=None, window=None, session_id=None):
        old = self.state["current"]
        if target == old["profile"]:
            return False
        module = self.adapter()
        expected = old["fingerprint"]

        class CheckedSettings:
            parent = self.settings.parent

            def read_bytes(inner):
                content = self.settings.read_bytes()
                if hashlib.sha256(content).hexdigest() != expected:
                    raise ValueError("settings changed before switch")
                return content

            def __fspath__(inner):
                return str(self.settings)

        # switch.py owns profile merging, private backups, fsync, concurrent-change guard and replace.
        previous_argv = sys.argv
        try:
            module.SETTINGS = CheckedSettings()
            sys.argv = [str(module.__file__), target]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                module.main(automatic=True)
        finally:
            sys.argv = previous_argv
            module.SETTINGS = self.settings
        new = self.snapshot()
        if new["profile"] != target:
            raise ValueError("switch did not select requested profile")
        self.state.update(current=new, last_switch_epoch=time.time())
        if window:
            self.state.setdefault("windows", []).append(window)
        rule = self.rules[index] if index is not None else {}
        self.state["handover"] = dict(old=old, new=new, reason=reason, id=uuid.uuid4().hex,
                                      rule_index=index, moved=[], sessions={}, triggering_session=session_id)
        explicit_return = any(candidate.get("enabled", True)
            and candidate["when"]["event"] == "reset_passed" and candidate["to"] == old["profile"]
            and target in (candidate["from"] if isinstance(candidate["from"], list) else [candidate["from"]])
            for candidate in self.rules)
        if (rule.get("return_when") or explicit_return) and reason != "reset_passed":
            self.state["return"] = dict(to=old["profile"], **{"from": target}, reset_epoch=reset_epoch,
                                        rule_index=index, session_id=session_id,
                                        attached=bool(rule.get("return_when")),
                                        min_dwell_seconds=rule.get("min_dwell_seconds", 300))
        elif reason == "reset_passed":
            self.state.pop("return", None)
        self.save()
        self.journal(reason, **{"from": old["profile"], "to": target, "reset_epoch": reset_epoch,
                               "rule_index": index})
        return True

    def process(self, event=None, target=None, dry_run=False, rearm=False, returning=False):
        if not self.enabled and not dry_run:
            return {"result": "disabled"}
        with self.locked():
            snapshot = self.snapshot()
            if dry_run:
                matched = self.matching_rule(event, snapshot, verify=False)
                return {"result": "dry-run", "profile": snapshot["profile"],
                        "rule_index": matched[0] if matched else None,
                        "enabled": self.enabled, "blocked": bool(self.state.get("blocked") or
                        self.state.get("current", snapshot)["fingerprint"] != snapshot["fingerprint"])}
            self.reconcile(snapshot)
            if rearm:
                self.state["blocked"] = False
                self.save()
            switched = False
            if not self.state.get("blocked"):
                if target:
                    switched = self.switch(target, "switch-to")
                elif returning:
                    record = self.state.get("return")
                    if (record and snapshot["profile"] == record["from"] and record["reset_epoch"] is not None
                            and time.time() >= record["reset_epoch"]
                            and time.time() - self.state.get("last_switch_epoch", 0) >= record["min_dwell_seconds"]
                            and self.return_enabled(record)):
                        matched = self.matching_rule(dict(event="reset_passed", reset_epoch=record["reset_epoch"]), snapshot)
                        if matched:
                            index, window = matched
                            switched = self.switch(record["to"], "reset_passed", index=index,
                                                   reset_epoch=record["reset_epoch"], window=window)
                        elif record.get("attached", True) and self.verify(record["to"]):
                            switched = self.switch(record["to"], "reset_passed", index=record["rule_index"],
                                                   reset_epoch=record["reset_epoch"])
                elif event:
                    matched = self.matching_rule(event, snapshot)
                    if matched:
                        index, window = matched
                        switched = self.switch(self.rules[index]["to"], event["event"], index,
                                               event.get("reset_epoch"), window, event.get("session_id"))
            self.handover()
            self.arm_return()
            return {"result": "switched" if switched else "manual-override" if self.state.get("blocked") else "waiting",
                    "profile": self.state["current"]["profile"]}

    def worker_environment(self, config_dir):
        environment = bg.provider_environment()
        environment.update(CLAUDE_CONFIG_DIR=config_dir,
                           CLAUDE_WAKE_STATE_ROOT=str(self.wake_root(config_dir)),
                           CLAUDE_WAKE_AUTOSWITCH_STATE_ROOT=str(self.root),
                           CLAUDE_BG_SKILL_ROOT=str(SCRIPT_DIR.parents[1] / "claude-bg"))
        roots = [config_dir]
        record = self.state.get("handover")
        if record:
            roots.append(record["old"]["config_dir"])
        roots.extend(json.loads(os.environ.get("CLAUDE_WAKE_SESSION_CONFIG_DIRS", "[]")))
        environment["CLAUDE_WAKE_SESSION_CONFIG_DIRS"] = json.dumps(list(dict.fromkeys(roots)))
        return environment

    def arm_control(self, name, command, session_id, config_dir):
        environment = self.worker_environment(config_dir)
        directory = self.wake_root(config_dir) / name
        if worker_pid(directory):
            return
        arguments = [str(SCRIPT_DIR / "start_watch.sh"), "start", "--name", name,
                     "--session-id", session_id or str(uuid.UUID(int=0)), "--probe-key", name,
                     "--probe-command", " ".join(shlex.quote(value) for value in command),
                     "--match", "^PROVIDER_CONTROL_COMPLETE$", "--workdir", str(SCRIPT_DIR),
                     "--prompt", "Provider maintenance; no session continuation is sent by this watcher.",
                     "--min-seconds", "60", "--max-seconds", "60", "--probe-timeout", "600",
                     "--calibration-samples", "1", "--force", "--allow-ready"]
        subprocess.run(arguments, env=environment, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True)

    def arm_return(self):
        record = self.state.get("return")
        if record and not self.state.get("blocked"):
            if not self.return_enabled(record):
                return
            self.arm_control("provider-return", [sys.executable, str(Path(__file__).resolve()), "probe-return"],
                             record.get("session_id"), self.state["current"]["config_dir"])

    def return_enabled(self, record):
        index = record.get("rule_index")
        return index is None or (0 <= index < len(self.rules) and self.rules[index].get("enabled", True))

    def known_session(self, session_id, old_config, new_config):
        if session_id == str(uuid.UUID(int=0)):
            return False
        with environment_scope(dict(os.environ), [Path(new_config)]):
            if bg.live_registry_entries(session_id):
                return True
        old_paths = list((Path(old_config) / "projects").glob("*/" + session_id + ".jsonl"))
        new_paths = list((Path(new_config) / "projects").glob("*/" + session_id + ".jsonl"))
        return len(old_paths) == 1 and len(new_paths) == 1 and os.path.samefile(old_paths[0], new_paths[0])

    def merge_ledger(self, session_id, old_config, new_config):
        if os.environ.get("CLAUDE_BG_STATE_ROOT"):
            return  # An explicit shared handoff root already serializes both workers.
        old_root = Path(old_config) / "handoffs"
        new_root = Path(new_config) / "handoffs"
        # Stable path ordering avoids deadlock with another concurrent migration.
        with contextlib.ExitStack() as stack:
            for root in sorted({old_root, new_root}, key=str):
                environment = dict(os.environ, CLAUDE_BG_STATE_ROOT=str(root))
                stack.enter_context(environment_scope(environment))
                stack.enter_context(bg.SessionLock(session_id))
            source = old_root / "ledger" / (session_id + ".jsonl")
            destination = new_root / "ledger" / (session_id + ".jsonl")
            lines = destination.read_text().splitlines() if destination.exists() else []
            for line in source.read_text().splitlines() if source.exists() else []:
                if line not in lines:
                    lines.append(line)
            atomic_write(destination, "\n".join(lines) + ("\n" if lines else ""))

    def move_watcher(self, source, destination, old_config, new_config):
        pid = worker_pid(source)
        if not pid or not (source / "interval_seconds").exists():
            return False
        control = (source / "probe_key").read_text() in ("provider-watch", "provider-return")
        controller = {"pid": os.getpid(), "start": bg.process_start_time(os.getpid())}
        atomic_write(source / "handover-pause", controller)
        legacy_suspended = False
        protocol = source / "handover_protocol"
        cooperative = protocol.exists() and protocol.read_text() == str(pid)
        if not cooperative and not control:
            # Older workers retain their old script inode. Suspend only an isolated worker
            # process group, and only accept a durable waiting checkpoint after suspension.
            if os.getpgid(pid) != pid or os.getpgrp() == pid:
                (source / "handover-pause").unlink()
                return False
            os.killpg(pid, signal.SIGSTOP)
            legacy_suspended = True
            try:
                status = (source / "status").read_text()
                pending = read_json(source / "pending.json", {})
                safe = re.search(r" (waiting|probe-unknown|offline-pending|relay-rate-limited|target-blocked|provider-unavailable)\b", status)
                event_path = source / "event_nonce"
                event = event_path.read_text() if event_path.exists() else ""
            except (OSError, ValueError):
                os.killpg(pid, signal.SIGCONT)
                (source / "handover-pause").unlink()
                return False
            if not safe or (event and (pending.get("event_nonce") != event or pending.get("state") != "pending")):
                os.killpg(pid, signal.SIGCONT)
                (source / "handover-pause").unlink()
                return False
        deadline = time.monotonic() + 12
        while not control and not legacy_suspended and not (source / "handover-paused").exists():
            if not worker_pid(source) or time.monotonic() >= deadline:
                (source / "handover-pause").unlink()
                return False
            time.sleep(0.1)
        same_root = source == destination
        staging = destination.parent / (".handover-" + destination.name)
        archive = None
        installed = False
        committed = False
        replacement_pid = None
        screen_name = "claude_wake_{}_{}".format(destination.name,
            hashlib.sha256(str(destination.parent).encode()).hexdigest()[:10])
        try:
            if not same_root and destination.exists():
                pending = read_json(destination / "pending.json", {})
                previous_move = read_json(destination / "handover-out.json", {})
                incoming = read_json(source / "pending.json", {})
                returning_event = (previous_move.get("destination") == str(source)
                                   and previous_move.get("nonce") == pending.get("event_nonce")
                                   and incoming.get("event_nonce") == pending.get("event_nonce"))
                aborted = read_json(destination / "handover-aborted.json", {})
                retrying_event = (aborted.get("source") == str(source)
                                  and incoming.get("event_nonce") == pending.get("event_nonce"))
                if worker_pid(destination) or (pending.get("state", "done") not in ("done", "discarded")
                                              and not returning_event and not retrying_event):
                    return False
            if staging.exists():
                shutil.rmtree(str(staging))
            shutil.copytree(str(source), str(staging), ignore=shutil.ignore_patterns(
                "lock", "setup.lock", "limit-hook.lock", "worker_pid", "handover-*"))
            pending = read_json(staging / "pending.json")
            if pending:
                message = Path(pending["message_file"])
                if message.parent == source:
                    pending["message_file"] = str(destination / message.name)
                if pending.get("error_class"):
                    pending["next_attempt_epoch"] = 0  # Changed provider: verify immediately, retain deadline.
                atomic_write(staging / "pending.json", pending)
            probe = (staging / "probe_command").read_text()
            atomic_write(staging / "probe_command", probe.replace(str(source), str(destination)))
            atomic_write(staging / "handover-gate", dict(controller=controller, source=str(source),
                source_pid=pid, source_start=bg.process_start_time(pid), legacy=legacy_suspended))
            self.merge_ledger((source / "session_id").read_text(), old_config, new_config)
            if same_root:
                # Worker has already opened its script. Move state only while it is at the checkpoint.
                for path in staging.iterdir():
                    if path.name not in ("status", "watch.log"):
                        os.replace(str(path), str(destination / path.name))
                shutil.rmtree(str(staging))
            else:
                if destination.exists():
                    archive = destination.with_name(".previous-" + destination.name + "-" + uuid.uuid4().hex[:8])
                    os.replace(str(destination), str(archive))
                os.replace(str(staging), str(destination))
            installed = True
            with (destination / "handover-launch.log").open("a") as log:
                subprocess.run(["screen", "-dmS", screen_name, str(SCRIPT_DIR / "start_watch.sh"),
                                "restore", destination.name, "--run-child"],
                               env=self.worker_environment(new_config), stdin=subprocess.DEVNULL,
                               stdout=log, stderr=log, timeout=10, check=True)
            deadline = time.monotonic() + 5
            while True:
                replacement_pid = worker_pid(destination)
                if replacement_pid and replacement_pid != pid:
                    break
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
            # New worker is alive behind the gate. Old worker is quiescent; no nonce can race.
            if not same_root:
                atomic_write(source / "handover-out.json", {
                    "destination": str(destination), "nonce": (pending or {}).get("event_nonce"),
                    "time": time.time()})
            if control:
                atomic_write(source / "handover-retire", str(pid))
            elif legacy_suspended:
                os.killpg(pid, signal.SIGTERM)
                os.killpg(pid, signal.SIGCONT)
            else:
                os.kill(pid, signal.SIGTERM)
            atomic_write(destination / "handover-source", {"pid": pid, "start": bg.process_start_time(pid)})
            (destination / "handover-gate").unlink()
            committed = True
            return True
        finally:
            if legacy_suspended and not committed:
                try:
                    os.killpg(pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass
            if installed and not committed:
                if replacement_pid and replacement_pid != pid:
                    try:
                        os.kill(replacement_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                if same_root:
                    atomic_write(source / "worker_pid", str(pid))
                    for name in ("handover-gate", "handover-source"):
                        if (source / name).exists():
                            (source / name).unlink()
                else:
                    if destination.exists():
                        shutil.rmtree(str(destination))
                    if archive is not None:
                        os.replace(str(archive), str(destination))
                    if (source / "handover-out.json").exists():
                        (source / "handover-out.json").unlink()
            if (source / "handover-pause").exists():
                (source / "handover-pause").unlink()
            if (source / "handover-paused").exists():
                (source / "handover-paused").unlink()

    def handover(self):
        record = self.state.get("handover")
        if not record:
            return
        old_config, new_config = record["old"]["config_dir"], record["new"]["config_dir"]
        source_root, destination_root = self.wake_root(old_config), self.wake_root(new_config)
        sessions = set(record.get("sessions", {}))
        for source in sorted(source_root.glob("*")):
            if not source.is_dir() or not (source / "session_id").exists():
                continue
            session_id = (source / "session_id").read_text()
            control = source.name in ("provider-watch", "provider-return")
            if not control and not self.known_session(session_id, old_config, new_config):
                if worker_pid(source) and source.name not in record.setdefault("unknown", []):
                    record["unknown"].append(source.name)
                    self.journal("handover-unknown-session", name=source.name, session_id=session_id)
                    self.save()
                continue
            if not control:
                sessions.add(session_id)
            if source.name in record["moved"] or not worker_pid(source):
                continue
            try:
                moved = self.move_watcher(source, destination_root / source.name, old_config, new_config)
            except (OSError, ValueError, subprocess.SubprocessError):
                moved = False
            if moved:
                record["moved"].append(source.name)
                self.journal("watcher-moved", name=source.name, session_id=session_id,
                             old_root=str(source_root), new_root=str(destination_root))
                self.save()
            else:
                self.journal("handover-deferred", name=source.name, session_id=session_id)
        # Include live front/daemon sessions even when they have no watcher.
        for path in (Path(old_config) / "sessions").glob("*.json"):
            entry = read_json(path, {})
            session_id = entry.get("sessionId", "")
            if bg.UUID_PATTERN.fullmatch(session_id) and self.known_session(session_id, old_config, new_config):
                sessions.add(session_id)
        for session_id in sorted(sessions):
            if record["sessions"].get(session_id) in ("notified", "restarted", "skipped"):
                continue
            try:
                result = self.session_continuity(session_id, record)
            except (OSError, ValueError, RuntimeError, SystemExit, subprocess.TimeoutExpired):
                result = "retry"
            record["sessions"][session_id] = result
            self.save()

    def session_continuity(self, session_id, record):
        old_config, new_config = record["old"]["config_dir"], record["new"]["config_dir"]
        environment = self.worker_environment(new_config)
        roots = [Path(new_config), Path(old_config)]
        with environment_scope(environment, roots):
            description = bg.describe_session(session_id)
            # Daemon discovery/stop uses its original config; resume uses the new provider.
            old_environment = dict(environment, CLAUDE_CONFIG_DIR=old_config)
            with environment_scope(old_environment, roots):
                observation = bg.observe_session(session_id, description["workdir"])
            if observation["condition"] == "front-live":
                nonce = "provider-" + record["id"] + "-" + session_id[:8]
                message = self.root / (nonce + ".md")
                atomic_write(message, "当前 provider 已切换为 {}（{}）。重启后下一轮将使用该 provider。\n".format(
                    record["new"]["profile"], record["reason"]))
                with tempfile.TemporaryFile(mode="w+") as stream:
                    json.dump(environment, stream)
                    stream.flush()
                    arguments = argparse.Namespace(session_id=session_id, nonce=nonce, message_file=str(message),
                        source="claude-wake", headline="Provider changed.", offline="pending", attempts=1,
                        verify_seconds=2, permission_mode=None, provider_env_file="/proc/self/fd/{}".format(stream.fileno()))
                    result = bg.deliver(arguments)["result"]
                if result in bg.FINAL_RESULTS:
                    self.journal("front-notice", session_id=session_id, nonce=nonce)
                    return "notified"
                return "retry"
            index = record.get("rule_index")
            rule = self.rules[index] if index is not None else {}
            allowed = rule.get("restart_background", self.config.get("restart_background", True))
            restart = record.setdefault("restarts", {}).get(session_id)
            if allowed and (observation["condition"] == "background-rate-limited" or restart):
                with bg.SessionLock(session_id):
                    with environment_scope(old_environment, roots):
                        fresh = bg.observe_session(session_id, description["workdir"])
                        if fresh["condition"] == "background-rate-limited":
                            record["restarts"][session_id] = {"phase": "stopping"}
                            self.save()
                            bg.stop_background(fresh, description["workdir"])
                        elif restart and fresh["condition"] == "offline":
                            pass  # A prior authorized stop succeeded; resume failed or was interrupted.
                        elif restart and any(entry.get("kind") == "bg" for entry in
                                              self.new_registry(session_id, new_config)):
                            return "restarted"
                        else:
                            return "retry"
                    record["restarts"][session_id] = {"phase": "resuming"}
                    self.save()
                    bg.resume_in_background(session_id,
                        "Provider changed after a usage limit. Summarize current state and continue unfinished work; "
                        "state any required approval and end the turn.", description["workdir"],
                        description["permission_mode"] or "auto", fork=False, previously_backgrounded=True)
                self.journal("background-restarted", session_id=session_id)
                return "restarted"
            return "skipped"

    @staticmethod
    def new_registry(session_id, config_dir):
        with environment_scope(dict(os.environ), [Path(config_dir)]):
            return bg.live_registry_entries(session_id)


def handle_delivery_failure(report, session_id):
    """Consume a sanitized delivery report only after its pending event is durable."""
    recovery_class = report.get("error_class")
    if report.get("result") == "provider-unavailable" and recovery_class in ("auth", "transient"):
        handle_failure({"session_id": session_id,
                        "last_assistant_message": "provider availability failure"},
                       recovery_class, time.time())


def handle_failure(payload, recovery_class, hit_time):
    from limit_hook import limit_text, message_text, parse_reset
    if recovery_class is None:
        return
    engine = Engine()
    if not engine.enabled:
        return
    text = limit_text(payload) + "\n" + message_text(payload.get("error_details"))
    kind = "weekly" if re.search(r"weekly", text, re.I) else "five_hour" if re.search(r"5.hour|five.hour", text, re.I) else "any"
    event = dict(event="usage_limit" if recovery_class == "usage" else "provider_unavailable",
                 limit_kind=kind, error_class=recovery_class, session_id=str(uuid.UUID(payload["session_id"])),
                 reset_epoch=parse_reset(text, hit_time) if recovery_class == "usage" else None)
    command = [sys.executable, str(Path(__file__).resolve()), "handle-event", "--event", event["event"],
               "--limit-kind", kind, "--session-id", event["session_id"]]
    if recovery_class != "usage":
        command.extend(["--error-class", recovery_class])
    if event["reset_epoch"] is not None:
        command.extend(["--reset-epoch", str(event["reset_epoch"])])
    # StopFailure remains prompt: only classified, secret-free fields enter the child argv.
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "list-rules", "dry-run", "switch-to", "rearm",
                                             "probe-return", "probe-watch", "install-watch", "handle-event"))
    parser.add_argument("name", nargs="?")
    parser.add_argument("--event", choices=("usage_limit", "provider_unavailable", "reset_passed"))
    parser.add_argument("--limit-kind", choices=("five_hour", "weekly", "any"), default="any")
    parser.add_argument("--error-class", choices=("transient", "auth"))
    parser.add_argument("--reset-epoch", type=float)
    parser.add_argument("--session-id")
    arguments = parser.parse_args()
    try:
        engine = Engine()
        if arguments.command == "list-rules":
            result = {"enabled": engine.enabled, "rules": engine.rules}
        elif arguments.command == "status":
            result = read_json(engine.state_path, {})
            result = dict(result, enabled=engine.enabled)
        elif arguments.command == "install-watch":
            result = engine.process(rearm=True)
            if engine.enabled:
                engine.arm_control("provider-watch", [sys.executable, str(Path(__file__).resolve()), "probe-watch"],
                                   arguments.session_id, engine.snapshot()["config_dir"])
        else:
            if arguments.command == "switch-to" and not arguments.name:
                parser.error("switch-to requires NAME")
            if arguments.command == "dry-run" and not arguments.event:
                parser.error("dry-run requires --event")
            event = dict(event=arguments.event, limit_kind=arguments.limit_kind,
                         error_class=arguments.error_class, reset_epoch=arguments.reset_epoch,
                         session_id=arguments.session_id) if arguments.event else None
            result = engine.process(event, target=arguments.name if arguments.command == "switch-to" else None,
                                    dry_run=arguments.command == "dry-run", rearm=arguments.command == "rearm",
                                    returning=arguments.command == "probe-return")
        # A completed return retires its maintenance worker without a business delivery.
        if arguments.command == "probe-return" and engine.enabled and not engine.state.get("return"):
            print("PROVIDER_CONTROL_COMPLETE")
        print(json.dumps(result))
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError, SystemExit):
        print("UNKNOWN provider rules operation failed; settings/state require inspection", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
