"""What ralph.py, scratch.py and the scripts of other skills share. It imports no entry point."""
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "setup/scripts"))  # for containment


class Stop(Exception):
    """The run cannot go on. Work so far is kept."""


class RemoteError(Stop):
    """A remote git, GitHub or model command failed."""


def say(text):
    print(f"{time.strftime('%H:%M')} {text}", flush=True)


def git(*args, cwd, check=True, raw=False, timeout=None):
    """Agents write in the worktree, so nothing in it may run here: no hooks and no file monitor."""
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args], cwd=cwd, timeout=timeout,
                            capture_output=True, text=True, errors="replace", env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if result.returncode:
        if check:
            failure = RemoteError if args[0] in ("fetch", "push", "ls-remote") else Stop
            raise failure(f"git {args[0]} failed: {result.stderr.strip()}")
        return None
    return result.stdout if raw else result.stdout.strip()
