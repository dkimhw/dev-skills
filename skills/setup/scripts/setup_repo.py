#!/usr/bin/env python3
"""Report which tools work, and write the per-repo config the dev skills read.

`check` changes nothing. `write` only adds what is missing; it never overwrites.
"""
import argparse
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
LIMITS = {
    "attemptsPerTicket": 3,
    "ciFixRounds": 2,
    "noOutputMinutes": 10,
    "iterationMinutes": 60,
    "iterationsPerTicket": 2,
}
BLOCK = """## Agent skills

- Issue tracker: {tracker}. See `docs/agents/issue-tracker.md`.
- Labels: see `docs/agents/triage-labels.md`.
- Glossary and decisions: see `docs/agents/domain.md`.
- Reviewers: see `docs/agents/reviewers.md`.
- Check commands, limits and worktree setup: see `docs/agents/factory.json`.
"""


def run(*command):
    """Return (succeeded, last line of error output)."""
    if not shutil.which(command[0]):
        return False, "not installed"
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, "no answer after 20 seconds"
    lines = result.stderr.strip().splitlines()
    return result.returncode == 0, lines[-1] if lines else f"exit code {result.returncode}"


def login(tool, *command):
    if not shutil.which(tool):
        return False, "not installed"
    good, why = run(tool, *command)
    return good, "logged in" if good else f"not logged in ({why})"


def codex_sandbox():
    good, why = run("codex", "sandbox", "--", "/bin/true")
    return good, "works" if good else why


def claude_sandbox():
    if not shutil.which("claude"):
        return False, "claude is not installed"
    if sys.platform == "darwin":
        return None, "uses macOS Seatbelt; not tested"
    missing = [tool for tool in ("bwrap", "socat") if not shutil.which(tool)]
    if missing:
        return False, f"needs {' and '.join(missing)}"
    good, why = run("bwrap", "--ro-bind", "/", "/", "--unshare-net", "/bin/true")
    return (None, "bwrap works here; Claude Code itself not tested") if good else (False, why)


def check():
    probes = {
        "gh": lambda: login("gh", "auth", "status"),
        "claude": lambda: login("claude", "auth", "status"),
        "codex": lambda: login("codex", "login", "status"),
        "claude sandbox": claude_sandbox,
        "codex sandbox": codex_sandbox,
    }
    with ThreadPoolExecutor() as pool:
        results = dict(zip(probes, pool.map(lambda probe: probe(), probes.values())))
    for name, (good, why) in results.items():
        print(f"{ {True: 'ok', False: 'NO', None: '??'}[good]:3}{name}: {why}")


def write(args):
    repo = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True).stdout.strip())
    docs = repo / "docs/agents"

    # Choose where the pointer goes before writing anything.
    guides = [repo / name for name in ("AGENTS.md", "CLAUDE.md")]
    existing = [g for g in guides if g.exists()]
    if any("## Agent skills" in g.read_text() for g in existing):
        guide = None
    elif existing:
        guide = existing[0]
    elif args.guide:
        guide = repo / args.guide
    else:
        sys.exit("setup: this repo has neither AGENTS.md nor CLAUDE.md. Pass --guide with the one to create.")

    config = {"checks": args.check or [], "worktree": {"setup": args.worktree_setup}, "limits": LIMITS}
    template = lambda name: (TEMPLATES / name).read_text()
    files = {
        "issue-tracker.md": template(f"issue-tracker-{args.tracker}.md"),
        "triage-labels.md": template("triage-labels.md"),
        "domain.md": template("domain.md"),
        "reviewers.md": template("reviewers.md").replace("@CONSENT@", args.second_provider),
        "factory.json": json.dumps(config, indent=2) + "\n",
    }
    docs.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        path = docs / name
        if path.exists():
            print(f"kept     docs/agents/{name}")
            if name == "triage-labels.md":
                missing = [l for l in ("ready-for-spec", "needs-approval", "ready-for-agent", "ready-for-human")
                           if l not in path.read_text()]
                if missing:
                    print(f"         it does not mention: {', '.join(missing)}")
        else:
            path.write_text(content)
            print(f"created  docs/agents/{name}")
    if guide:
        before = guide.read_text().rstrip() + "\n\n" if guide.exists() else ""
        tracker = {"github": "GitHub Issues", "local": "Markdown files in `.scratch/`"}[args.tracker]
        guide.write_text(before + BLOCK.format(tracker=tracker))
        print(f"updated  {guide.name}")
    else:
        print("kept     the existing \"Agent skills\" section")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="report which tools and sandboxes work")
    p = commands.add_parser("write", help="create the config files that are missing")
    p.add_argument("--tracker", choices=["github", "local"], required=True)
    p.add_argument("--second-provider", choices=["yes", "no"], required=True,
                   help="has the user agreed to send code to a second provider?")
    p.add_argument("--check", action="append", metavar="COMMAND", help="a check command; repeat in the order to run them")
    p.add_argument("--worktree-setup", metavar="COMMAND", help="runs in each new worktree")
    p.add_argument("--guide", choices=["AGENTS.md", "CLAUDE.md"], help="which to create if neither exists")
    args = parser.parse_args()
    check() if args.command == "check" else write(args)


if __name__ == "__main__":
    main()
