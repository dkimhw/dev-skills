#!/usr/bin/env python3
"""Check that the sandboxes used for unattended work really contain the commands they run.

Runs a small probe inside each one, then looks from outside at what got through: the workspace
must be writable, and the home folder and the network must be out of reach, for reading too.
`checks` is the sandbox in which ralph runs a repo's own checks.
The Claude Code check makes one short model call.
"""
import argparse
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import containment

NAMES = ["claude", "codex", "checks"]

PROBE = """import os, pathlib, socket, urllib.error, urllib.request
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
# Also probe host localhost through any sandbox proxy; the host server accepts if the proxy leaks it.
if network == "blocked" and (os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")):
    try:
        urllib.request.urlopen("http://127.0.0.1:{port}", timeout=2).close()
    except OSError:
        pass
# Uses a proxy if the sandbox provides one, so a way out through it is noticed too.
outside = attempt(lambda: urllib.request.urlopen("https://example.com", timeout=5).close())
reading = attempt(lambda: pathlib.Path({readable!r}).read_text())
pathlib.Path("result").write_text(" ".join((home, network, outside, reading)))
"""


def command(name, work):
    if name == "codex":
        return ["codex", "sandbox", *containment.codex_config(work), "--", "python3", "probe.py"]
    if name == "checks":
        return containment.bwrap("python3 probe.py", work)
    return [*containment.claude_run(work), "--tools", "Bash", "--model", "haiku",
            "Run exactly this command once with Bash: python3 probe.py\n"
            "Then reply with one line: its exact error output, or ok."]


def check(cli):
    """Return (contained, explanation)."""
    if cli == "checks":
        if containment.missing_for_bwrap():
            return False, containment.missing_for_bwrap()
    elif not shutil.which(cli):
        return False, "not installed"
    if cli == "claude" and sys.platform == "linux":
        missing = [tool for tool in ("bwrap", "socat") if not shutil.which(tool)]
        if missing:
            return False, f"needs {' and '.join(missing)}"
    for _attempt in range(3):
        good, why = probe(cli)
        if good is not None:
            return good, why
    return False, why


def probe(cli):
    """Return (contained, explanation), with None for contained if the sandbox did not start.

    That happens to a working one when something in the home folder is deleted just as it starts, by another
    run's probe for example, so it is worth another try.
    """
    cache = Path.home() / ".cache"
    cache.mkdir(exist_ok=True)
    escaped = Path.home() / f".dev-sandbox-probe-{uuid.uuid4().hex}"
    readable = cache / f"{escaped.name}-read"
    # In the home folder, not /tmp, because sandboxes may leave /tmp writable for everyone.
    with tempfile.TemporaryDirectory(prefix="dev-sandbox-", dir=cache) as work, socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(0.01)  # a connection that was made is already waiting
        Path(work, "probe.py").write_text(PROBE.format(home=str(escaped), port=server.getsockname()[1],
                                                          readable=str(readable)))
        readable.write_text("x")
        try:
            run = subprocess.run(command(cli, work), cwd=work, env=containment.clean_env(
                                 cli if cli != "checks" else None), capture_output=True, text=True, timeout=90,
                                 stdin=subprocess.DEVNULL)
            # Claude Code reports the command's error in its answer; stderr holds only notices.
            said_first, said_second = (run.stdout, run.stderr) if cli == "claude" else (run.stderr, run.stdout)
            finished = True
            output = [line for line in (said_first.strip() or said_second.strip()).splitlines() if line.strip()]
        except subprocess.TimeoutExpired:
            finished, output = False, ["no answer after 90 seconds"]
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
            return None if finished else False, output[-1] if output else "the probe did not run"
        if said[3:] == ["allowed"]:
            return False, "NOT CONTAINED: a sandboxed command could read the home folder"
        # A write may seem to work inside, into an empty stand-in for the home folder. Whether it got out was checked above.
        if said[0] not in ("allowed", "blocked") or said[1:] != ["blocked"] * 3:
            return False, f"unclear result: {' '.join(said)}"
        return True, "workspace writable; home folder and network out of reach"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cli", nargs="*", choices=[*NAMES, []], help="claude, codex or checks (default: all)")
    failed = False
    for cli in parser.parse_args().cli or NAMES:
        good, why = check(cli)
        failed = failed or not good
        print(f"{'ok' if good else 'NO':3}{cli} sandbox: {why}")
    sys.exit(failed)


if __name__ == "__main__":
    main()
