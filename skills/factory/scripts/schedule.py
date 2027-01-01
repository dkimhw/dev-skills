"""Turning a repo's daily run on and off, as a systemd user timer, and noticing the nights it missed."""
import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import agenda
import capacity
import scratch
from ralph import Stop, git

# What the CLIs need to be found and to find their logins, and where jobs keep temporary files. Tokens are not copied: the files are readable.
CARRIED = ("PATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GH_CONFIG_DIR", "XDG_CONFIG_HOME",
           scratch.NAME, capacity.SCRATCH, capacity.MEMORY)
MOST_NAMED = 14


class Schedule:
    def __init__(self, factory, base):
        self.factory, self.base = factory, base
        root = factory.root
        self.name = f"dev-factory-{re.sub(r'[^A-Za-z0-9_.-]', '-', root.name)}-{hashlib.sha256(str(root).encode()).hexdigest()[:8]}"
        self.units = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
        self.record = factory.folder / "daily.json"

    # --- the commands ---------------------------------------------------------------

    def on(self):
        args = self.factory.args
        if args.dangerously_skip_sandbox:
            raise Stop("a scheduled run is never started without its sandbox")
        scratch.check()
        capacity.budgets()
        git("fetch", "--quiet", "origin", cwd=self.factory.root, check=False, timeout=self.factory.remote_timeout)
        times = agenda.settings(self.factory.root, self.base())  # refuses a setting that makes no sense
        command = [sys.executable, str(Path(__file__).resolve().parent / "factory.py"), "daily", "run", "--scheduled"]
        for option in ("builder", "model", "base"):
            command += [f"--{option}", value] if (value := getattr(args, option)) else []
        environment = "".join(f"Environment={quoted(f'{name}={os.environ[name]}')}\n" for name in CARRIED if os.environ.get(name))
        # Antigravity needs to know whether the session was remote. Keep addresses, ports and terminal names out of the unit.
        if any(os.environ.get(key) for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")):
            environment += 'Environment="DEV_FACTORY_SSH=1"\n'
        self.units.mkdir(parents=True, exist_ok=True)
        (self.units / f"{self.name}.service").write_text(
            f"[Unit]\nDescription=Factory daily run in {escaped(self.factory.root.name)}\n\n[Service]\nType=oneshot\n"
            f"WorkingDirectory={escaped(str(self.factory.root))}\n{environment}"
            f"ExecStart={' '.join(quoted(part).replace('$', '$$') for part in command)}\n")
        (self.units / f"{self.name}.timer").write_text(
            f"[Unit]\nDescription=Factory daily run in {escaped(self.factory.root.name)}\n\n[Timer]\n"
            f"OnCalendar=*-*-* {times['start']}:00\nPersistent=true\nAccuracySec=1min\n\n[Install]\nWantedBy=timers.target\n")
        self.systemctl("daemon-reload")
        self.systemctl("enable", f"{self.name}.timer")
        self.systemctl("restart", f"{self.name}.timer")  # so that a changed time takes effect
        if not self.read():  # turning it on again, to change a setting, does not start the count over
            now = agenda.now()
            first = now.date() if now < agenda.at(times["start"], now) else now.date() + timedelta(days=1)
            self.write({"since": first.isoformat()})
        print(f"The daily run is on, at {times['start']}. Script: {command[1]}")
        self.status()
        return 0

    def off(self):
        """Only the timer is stopped, so a run that is going goes on."""
        if (self.units / f"{self.name}.timer").exists():
            self.systemctl("disable", "--now", f"{self.name}.timer")
            (self.units / f"{self.name}.timer").unlink()
            (self.units / f"{self.name}.service").unlink(missing_ok=True)
            self.systemctl("daemon-reload")
        self.record.unlink(missing_ok=True)
        print("The daily run is off")
        return 0

    def status(self):
        if not (self.units / f"{self.name}.timer").exists():
            print("The daily run is off")
            return 0
        # systemd gives no next start while the run it started is going.
        if self.systemctl("show", f"{self.name}.service", "--property=ActiveState", "--value").strip() == "activating":
            print("The daily run is on, and a run is going now")
        else:
            when = self.systemctl("show", f"{self.name}.timer", "--property=NextElapseUSecRealtime", "--value").strip()
            print(f"The daily run is on. Next start: {when or 'not known; the timer is not active'}")
        linger = subprocess.run(["loginctl", "show-user", getpass.getuser(), "--property=Linger", "--value"],
                                capture_output=True, text=True)
        if linger.stdout.strip() != "yes":
            print("It runs only while you are logged in. To have it run when you are not: loginctl enable-linger")
        return 0

    def systemctl(self, *args):
        try:
            result = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Stop(f"systemd could not be asked: {error}")
        if result.returncode:
            raise Stop(f"systemctl --user {' '.join(args)}: {result.stderr.strip()}")
        return result.stdout

    # --- missed nights ----------------------------------------------------------------

    def read(self):
        return json.loads(self.record.read_text()) if self.record.exists() else {}

    def write(self, found):
        temporary = self.record.with_suffix(".tmp")
        temporary.write_text(json.dumps(found))
        temporary.replace(self.record)

    def tonight(self):
        """Note that the scheduler's run started today. Returns a sentence on the nights missed since the last, or None."""
        found, today = self.read(), agenda.now().date()
        if not found:
            return None  # not turned on by `daily on`
        day = date.fromisoformat(found["last"]) + timedelta(days=1) if found.get("last") else date.fromisoformat(found["since"])
        missed = [(day + timedelta(days=n)).isoformat() for n in range((today - day).days)]
        self.write({**found, "last": today.isoformat()})
        if not missed:
            return None
        earlier = f" and {len(missed) - MOST_NAMED} before them" if len(missed) > MOST_NAMED else ""
        return f"No run on {', '.join(missed[-MOST_NAMED:])}{earlier}."


def escaped(text):
    """For a unit file, where % starts a specifier."""
    if "\n" in text:
        raise Stop("a path or setting with a line break cannot be put in a unit file")
    return text.replace("%", "%%")


def quoted(text):
    return '"' + escaped(text).replace("\\", "\\\\").replace('"', '\\"') + '"'
