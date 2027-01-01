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

DIE_WITH_PARENT, ADOPT = 1, 36  # PR_SET_PDEATHSIG and PR_SET_CHILD_SUBREAPER
LINUX = sys.platform == "linux"


def parent_of(process):
    with open(f"/proc/{process}/stat", "rb") as file:
        return int(file.read().rsplit(b")", 1)[1].split()[1])


def descendants():
    """The processes that come from the guard, each with its parent."""
    parents = {}
    for name in os.listdir("/proc") if LINUX else ():
        if name.isdigit():
            try:
                parents[int(name)] = parent_of(name)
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
    sig_r, sig_w = os.pipe()
    os.set_blocking(sig_r, False)
    os.set_blocking(sig_w, False)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(sig_w, warn_on_full_buffer=False)
    try:
        child = subprocess.Popen(command, pass_fds=files, preexec_fn=tie)  # kept, because a dropped one takes its exit code along
    except OSError as error:
        print(error, file=sys.stderr)
        return 127
    code, gone = None, False
    while True:
        try:
            while (ended := os.waitpid(-1, os.WNOHANG))[0]:
                if ended[0] == child.pid:
                    code = os.waitstatus_to_exitcode(ended[1])
        except ChildProcessError:  # nothing is left
            break
        if not gone:
            gone = bool(select.select([pipe], [], [], 0)[0])
        if gone or code is not None:
            for process, parent in descendants().items():
                end(process, parent)
            if gone and not LINUX:  # only what stayed in the group can be found
                os.killpg(0, signal.SIGKILL)  # the guard included
        ready = select.select([sig_r] if gone else [pipe, sig_r], [], [], 0.02 if gone else 0.05)[0]
        if pipe in ready:
            gone = True
        if sig_r in ready:
            try:
                os.read(sig_r, 4096)
            except BlockingIOError:
                pass
    if not LINUX:  # what the command left behind is not the guard's child there
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.killpg(0, signal.SIGTERM)
    return 1 if code is None else code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
