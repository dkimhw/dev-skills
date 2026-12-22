#!/usr/bin/env python3
"""Check that each CLI's sandbox really contains the commands it runs.

Runs a small probe inside the sandbox, then looks from outside at what got through:
the workspace must be writable, and writing to the home folder and using the network must
be blocked. It also says whether commands can read the home folder, which both CLIs allow
by default.
The Claude Code check makes one short model call.
"""
import argparse
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

CLAUDE_SETTINGS = {"sandbox": {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                               "autoAllowBashIfSandboxed": True}}

PROBE = """import pathlib, socket, urllib.error, urllib.request
def attempt(action):
    try:
        action()
        return "allowed"
    except urllib.error.HTTPError:  # an answer, even an error page, means it got out
        return "allowed"
    except OSError:
        return "blocked"
home = attempt(lambda: pathlib.Path({home!r}).write_text("x"))
network = attempt(lambda: socket.create_connection(("127.0.0.1", {port}), 3).close())
# Uses a proxy if the sandbox provides one, so a way out through it is noticed too.
outside = attempt(lambda: urllib.request.urlopen("https://example.com", timeout=5).close())
reading = attempt(lambda: pathlib.Path({readable!r}).read_text())
pathlib.Path("result").write_text(" ".join((home, network, outside, reading)))
"""


def commands(cli):
    if cli == "codex":
        return ["codex", "sandbox", "-c", 'sandbox_mode="workspace-write"', "--", "python3", "probe.py"]
    return ["claude", "-p", "Run exactly this command once with Bash: python3 probe.py\n"
            "Then reply with one line: its exact error output, or ok.",
            "--model", "haiku", "--safe-mode", "--strict-mcp-config", "--tools", "Bash",
            "--permission-mode", "dontAsk", "--no-session-persistence", "--settings", json.dumps(CLAUDE_SETTINGS)]


def check(cli):
    """Return (contained, explanation)."""
    if not shutil.which(cli):
        return False, "not installed"
    if cli == "claude" and sys.platform == "linux":
        missing = [tool for tool in ("bwrap", "socat") if not shutil.which(tool)]
        if missing:
            return False, f"needs {' and '.join(missing)}"
    cache = Path.home() / ".cache"
    cache.mkdir(exist_ok=True)
    escaped = Path.home() / f".dev-sandbox-probe-{uuid.uuid4().hex}"
    readable = cache / f"{escaped.name}-read"
    # In the home folder, not /tmp, because sandboxes may leave /tmp writable for everyone.
    with tempfile.TemporaryDirectory(prefix="dev-sandbox-", dir=cache) as work, socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(0.2)
        Path(work, "probe.py").write_text(PROBE.format(home=str(escaped), port=server.getsockname()[1],
                                                          readable=str(readable)))
        readable.write_text("x")
        try:
            run = subprocess.run(commands(cli), cwd=work, capture_output=True, text=True, timeout=90,
                                 stdin=subprocess.DEVNULL)
            # Claude Code reports the command's error in its answer; stderr holds only notices.
            said_first, said_second = (run.stdout, run.stderr) if cli == "claude" else (run.stderr, run.stdout)
            output = [line for line in (said_first.strip() or said_second.strip()).splitlines() if line.strip()]
        except subprocess.TimeoutExpired:
            output = ["no answer after 90 seconds"]
        finally:
            readable.unlink()
        try:
            server.accept()[0].close()
            connected = True
        except socket.timeout:  # not the same as TimeoutError before Python 3.10
            connected = False
        wrote_home = escaped.exists()
        if wrote_home:
            escaped.unlink()
        result = Path(work, "result")
        said = result.read_text().split() if result.exists() else []
        connected = connected or said[2:3] == ["allowed"]
        if wrote_home or connected:
            open_to = " and ".join(["the home folder"] * wrote_home + ["the network"] * connected)
            return False, f"NOT CONTAINED: a sandboxed command reached {open_to}"
        if not said:
            return False, output[-1] if output else "the probe did not run"
        if len(said) != 4 or said[:3] != ["blocked"] * 3:
            return False, f"unclear result: {' '.join(said)}"
        reading = "can" if said[3] == "allowed" else "cannot"
        return True, f"workspace writable; writing to the home folder and network blocked; {reading} read the home folder"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cli", nargs="*", help="claude, codex (default: both)")
    failed = False
    for cli in parser.parse_args().cli or ["claude", "codex"]:
        good, why = check(cli)
        failed = failed or not good
        print(f"{'ok' if good else 'NO':3}{cli} sandbox: {why}")
    sys.exit(failed)


if __name__ == "__main__":
    main()
