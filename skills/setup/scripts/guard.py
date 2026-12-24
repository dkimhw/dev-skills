#!/usr/bin/env python3
"""Run a command, and stop it and everything it started as soon as the program that asked for it is gone.

    guard.py <pipe> <files> <command ...>

Started by `containment.Guarded`, which keeps the other end of the pipe. The system closes that end however the
program ends, `kill -9` included. `files` are open files the command inherits too, separated by commas: a lock among
them stays taken until the last of these processes is gone.
"""
import ctypes
import os
import select
import signal
import subprocess
import sys
from pathlib import Path

DIE_WITH_PARENT, ADOPT = 1, 36  # PR_SET_PDEATHSIG and PR_SET_CHILD_SUBREAPER
LINUX = sys.platform == "linux"


def parent_of(process):
    return int(Path(f"/proc/{process}/stat").read_bytes().rsplit(b")", 1)[1].split()[1])


def descendants():
    """The processes that come from the guard, each with its parent."""
    parents = {}
    for entry in Path("/proc").iterdir() if LINUX else ():
        if entry.name.isdigit():
            try:
                parents[int(entry.name)] = parent_of(entry.name)
            except OSError:
                continue  # it has just ended
    found = {os.getpid()}
    while more := {child for child, parent in parents.items() if parent in found} - found:
        found |= more
    return {process: parents[process] for process in found if process != os.getpid()}


def end(process, parent):
    """Kill it, unless it has ended and its id went to another process since it was found. One whose parent changed is
    found again in the next round."""
    try:
        handle = os.pidfd_open(process)
    except OSError:
        return
    try:
        if parent_of(process) == parent:  # the handle stays with the process that was just looked at
            signal.pidfd_send_signal(handle, signal.SIGKILL)
    except OSError:
        pass  # it has ended, or belongs to someone else
    finally:
        os.close(handle)


def main():
    pipe, files, command = int(sys.argv[1]), [int(f) for f in sys.argv[2].split(",") if f], sys.argv[3:]
    guard, libc = os.getpid(), ctypes.CDLL(None) if LINUX else None

    def tie():
        """If the guard itself is killed, the command goes with it."""
        if LINUX:
            libc.prctl(DIE_WITH_PARENT, signal.SIGKILL)
            if os.getppid() != guard:
                os._exit(1)

    if LINUX:  # what outlives its own parent becomes a child of the guard, also from another session
        libc.prctl(ADOPT, 1)
    try:
        child = subprocess.Popen(command, pass_fds=files, preexec_fn=tie)  # kept, because a dropped one takes its exit code along
    except OSError as error:
        print(error, file=sys.stderr)
        return 127
    code, wait = None, 0.05
    while True:
        gone = bool(select.select([pipe], [], [], wait)[0])
        try:
            while (ended := os.waitpid(-1, os.WNOHANG))[0]:
                if ended[0] == child.pid:
                    code = os.waitstatus_to_exitcode(ended[1])
        except ChildProcessError:  # nothing is left
            break
        if gone or code is not None:
            for process, parent in descendants().items():
                end(process, parent)
            if gone and not LINUX:  # only what stayed in the group can be found
                os.killpg(0, signal.SIGKILL)  # the guard included
            if gone:
                select.select([], [], [], 0.02)  # the closed pipe no longer makes the loop wait
    if not LINUX:  # what the command left behind is not the guard's child there
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.killpg(0, signal.SIGTERM)
    return 1 if code is None else code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
