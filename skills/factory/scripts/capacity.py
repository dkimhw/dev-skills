"""Admission budgets for Factory workers, in whole MiB."""
import fcntl
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import scratch
from ralph import Stop, say

SCRATCH = "DEV_FACTORY_SCRATCH_MIB"
MEMORY = "DEV_FACTORY_MEMORY_MIB"


def budget(name, default):
    try:
        value = int(os.environ.get(name, default))
        if value > 0:
            return value
    except ValueError:
        pass
    raise Stop(f"{name} must be a positive number of MiB")


def memory():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise ValueError("missing MemAvailable")


def space():
    root = os.environ.get(scratch.NAME) or tempfile.gettempdir()
    try:
        return shutil.disk_usage(root).free // (1024 ** 2)
    except (FileNotFoundError, NotADirectoryError):
        raise scratch.Invalid(root, "it is not a folder that exists")


def budgets():
    return (("scratch", space, budget(SCRATCH, 1536)), ("memory", memory, budget(MEMORY, 1024)))


def shortage(active=0):
    reasons = []
    for name, read, required in budgets():
        # The repo lock serializes starts. Reserve even for workers that have
        # not yet allocated their memory or created their checkout.
        required *= active + 1
        try:
            available = read()
        except (OSError, ValueError, IndexError):
            amount = "unavailable"
        else:
            if available >= required:
                continue
            amount = f"{available} MiB available"
        reasons.append(f"{name} {amount}, {required} MiB required")
    return ", ".join(reasons)


def pause(initial, changed, refresh):
    """Poll locally between GitHub checks. Always return to dispatch for a fresh decision."""
    end = time.monotonic() + 60
    while time.monotonic() < end:
        time.sleep(2)
        if changed():
            break
        reason = shortage()
        if not reason and initial == scratch.Full.reason:
            # Sufficient bytes do not mean the filesystem can allocate an inode.
            try:
                scratch.check()
            except scratch.Full:
                reason = scratch.Full.reason
        if not reason:
            break
        refresh(reason)


class Waits:
    """Live status for issues without a named queue entry. Only the scheduler writes it."""

    def __init__(self, folder):
        self.path = folder / "capacity.json"
        self.waiting = {}
        self.snapshot = None

    def report(self, delays):
        waiting = {number: (self.waiting[number][0] if number in self.waiting else time.time(), reason)
                   for number, reason in delays.items()}
        if waiting == self.waiting:
            return
        if waiting:
            # Keep the new snapshot locked from publication until superseded.
            # Status can ignore anything left by a dead scheduler.
            stage = self.path.with_suffix(".tmp")
            snapshot = stage.open("w")
            fcntl.flock(snapshot, fcntl.LOCK_EX)
            json.dump(waiting, snapshot)
            snapshot.flush()
            stage.replace(self.path)
        else:
            snapshot = None
            self.path.unlink(missing_ok=True)
        if self.snapshot:
            self.snapshot.close()
        self.snapshot = snapshot
        self.waiting = waiting

    def record(self, number, reason):
        # A later fetch may fail before the scheduler completes its poll.
        if number not in self.waiting or self.waiting[number][1] != reason:
            delays = {n: why for n, (_, why) in self.waiting.items()}
            delays[number] = reason
            self.report(delays)

    def clear(self, numbers):
        if self.waiting.keys() & numbers:
            self.report({n: reason for n, (_, reason) in self.waiting.items() if n not in numbers})

    def defer(self, number, reason, changed):
        self.report({number: reason})
        say(f"#{number} waiting: {reason}")
        pause(reason, changed, lambda reading: self.report({number: reading}))

    def current(self):
        try:
            with self.path.open() as snapshot:
                try:
                    fcntl.flock(snapshot, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return json.load(snapshot)
        except FileNotFoundError:
            pass
        return {}
