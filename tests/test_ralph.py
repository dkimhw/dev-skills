"""Runs ralph.py with fake `claude`, `codex`, `gh` and `bwrap` commands. No model is called."""
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests import fakes

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills/ralph/scripts/ralph.py"
REVIEWERS = (ROOT / "skills/setup/templates/reviewers.md").read_text()

# The fakes find their data next to themselves, because agents get a cleaned environment.
AGENT = r'''#!/usr/bin/env python3
import fcntl, json, os, subprocess, sys, time
from pathlib import Path
cli, args, fake = Path(sys.argv[0]).name, sys.argv[1:], Path(sys.argv[0]).resolve().parent.parent / "fake"
def used_model(args, fake):  # an alias stands for the version in `alias-version`, which a test can move
    asked, version = args[args.index("--model") + 1] if "--model" in args else "opus", fake / "alias-version"
    return asked if asked.startswith("claude-") else f"claude-{asked}-{version.read_text() if version.exists() else 5}"
if args[:2] in (["auth", "status"], ["login", "status"]):
    sys.exit(0)
if "Run exactly this command" in args[-1] and (fake / f"out-{cli}").exists() and "probe" in (fake / f"out-{cli}").read_text():
    sys.exit("You've hit your limit · resets 3pm")
if args[0] == "sandbox" or "Run exactly this command" in args[-1]:
    if "probe.py" in " ".join(args) and not (fake / f"no-{cli}-sandbox").exists():
        Path("result").write_text("blocked blocked blocked blocked")
    sys.exit(0)
prompt = sys.stdin.read()
schema = args[args.index("--json-schema") + 1] if cli == "claude" else Path(args[args.index("--output-schema") + 1]).read_text()
role = "notes" if '"outdated"' in schema else "build" if "needs_dependency" in schema else "cross" if "Review this code change before" in prompt else "review"
with open(fake / "log", "a+") as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    out = fake / f"out-{cli}"
    if out.exists() and role in out.read_text().split():
        log.write(json.dumps({"role": "refused", "cli": cli}) + "\n")
        print("You've hit your usage limit.", file=sys.stderr)
        sys.exit(1)
    log.seek(0)
    count = sum(json.loads(line)["role"] == role for line in log)
    log.write(json.dumps({"role": role, "cli": cli, "args": args, "prompt": prompt, "env": dict(os.environ), "cwd": os.getcwd(),
        "diff": Path(".ralph-change.diff").read_text() if Path(".ralph-change.diff").exists() else ""}) + "\n")
plan = json.loads((fake / "plan.json").read_text()).get(role, [])
step = plan[min(count, len(plan) - 1)] if plan else {}
if role == "build":
    for name, text in step.get("write", {f"file{time.time_ns()}.py": "x"}).items():
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(text)
    for name, target in step.get("link", {}).items():
        Path(name).symlink_to(target)
    answer = {"status": "done", "summary": f"Built {count}.", "question": "", "dependencies": [], "disputes": [], "notes": "", **step.get("outcome", {})}
elif role == "notes":
    answer = {"notes": step.get("notes", []), "outdated": step.get("outdated", [])}
else:
    answer = {"summary": step.get("summary", "s"), "findings": [{"location": "a:1", "consequence": "c", "evidence": "e", "reopens": "", **f} for f in step.get("findings", [])]}
if step.get("say"):
    print(step["say"], flush=True)
for name in step.get("placeholders", []):  # as Claude's sandbox makes them
    Path(name).touch(0o444)
if step.get("leave"):  # something in a session of its own, as the CLIs start their commands
    left = subprocess.Popen(["sleep", "60"], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (fake / "pids").write_text(f"{os.getppid()} {os.getpid()} {left.pid}")
if step.get("do") == "hang":
    time.sleep(step.get("seconds", 60))
if step.get("do") == "crash":
    print(step.get("error", "usage limit reached"), file=sys.stderr)
    sys.exit(1)
if cli == "claude":
    for used in step.get("context", []):
        print(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": used - 1}}}))
    print(json.dumps({"type": "result", "is_error": False, "structured_output": answer, "modelUsage": {used_model(args, fake): {"outputTokens": 1, "contextWindow": 1000000}}}))
else:
    model = next((args[args.index(flag) + 1] for flag in ("-m", "--model") if flag in args), "gpt-x")
    print(f"--------\nmodel: {model}\nreasoning effort: {step.get('effort', args[args.index('--effort') + 1])}\n--------", file=sys.stderr)
    Path(args[args.index("-o") + 1]).write_text(json.dumps(answer))
'''

BWRAP = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args, fake = sys.argv[1:], Path(sys.argv[0]).resolve().parent.parent / "fake"
command = args[args.index("--") + 1:]
if "probe.py" in command[-1]:
    Path("result").write_text("allowed blocked blocked blocked")
    sys.exit(0)
with open(fake / "contained", "a") as log:
    log.write(json.dumps({"command": command[-1], "args": args, "env": dict(os.environ)}) + "\n")
os.chdir(args[args.index("--chdir") + 1])
os.execvp(command[0], command)
'''

GH = r'''#!/usr/bin/env python3
import json, subprocess, sys
from pathlib import Path
args, fake = sys.argv[1:], Path(sys.argv[0]).resolve().parent.parent / "fake"
with open(fake / "gh-log", "a") as log:
    log.write(json.dumps(args) + "\n")
path = fake / "github.json"
db = json.loads(path.read_text())
option = lambda name: args[args.index(name) + 1]
verb = args[:2]
if verb == ["api", "graphql"]:
    issue = next(arg.split("=")[1] for arg in args if arg.startswith("number="))
    def link(n):
        ticket = db["issues"][str(n)]
        prs = [{"url": url, "state": "OPEN"} for url in ticket.get("closing", [])]
        for pr in prs:
            if pr["url"] == db.get("pr", {}).get("url") and "isDraft" in " ".join(args):
                pr.update(db["pr"])
        if "includeClosedPrs: true" in " ".join(args):
            prs += [{"url": url, "state": "MERGED", "mergedAt": "2026-01-02T00:00:00Z"} for url in ticket.get("merged", [])]
        if "mergeCommit" in " ".join(args):
            prs.extend(ticket.get("merged_prs", []))
        reopened = [{"createdAt": ticket["reopened"]}] if ticket.get("reopened") and "REOPENED_EVENT" in " ".join(args) else []
        return {"number": int(n), "title": ticket["title"], "reopens": {"nodes": reopened},
                "url": f"https://github.com/o/r/issues/{n}", "state": ticket.get("state", "OPEN"),
                "closedByPullRequestsReferences": {"nodes": prs, "totalCount": len(prs)}}
    tickets = [link(n) for n in db["issues"][issue].get("tickets", [])]
    print(json.dumps({"data": {"repository": {"issue": {**link(issue), "subIssues": {"nodes": tickets, "totalCount": len(tickets)}}}}}))
elif verb == ["issue", "view"]:
    issue = db["issues"][args[2]]
    if "subIssues" in option("--json"):
        nodes = [{"number": n, "url": f"https://github.com/o/r/issues/{n}"} for n in issue["tickets"]] + issue.get("away", [])
        print(json.dumps({"url": "https://github.com/o/r/issues/1", "subIssues": {"nodes": nodes, "totalCount": issue.get("total", len(nodes))}}))
    else:
        print(json.dumps({"number": int(args[2]), "title": issue["title"], "body": issue.get("body", "body"), "state": issue.get("state", "OPEN"),
                          "labels": [{"name": l} for l in issue.get("labels", [])], "comments": issue.get("comments", []),
                          "url": f"https://github.com/o/r/issues/{args[2]}",
                          "blockedBy": {"nodes": issue.get("away", []) + [{"number": b, "url": f"https://github.com/o/r/issues/{b}", "state": db["issues"][str(b)].get("state", "OPEN")} for b in issue.get("blockers", [])]}}))
elif verb == ["issue", "edit"]:
    if (fake / "github-down").exists():
        sys.exit("HTTP 502")
    db["issues"][args[2]].setdefault("labels", []).append(option("--add-label"))
elif verb == ["issue", "comment"]:
    db["issues"][args[2]].setdefault("said", []).append(sys.stdin.read())
elif verb == ["pr", "list"]:
    found = []
    if db.get("pr"):
        pr = {"state": "OPEN", "isCrossRepository": False, "isDraft": True, "mergeable": "MERGEABLE", "reviewDecision": "", "reviews": [],
              "statusCheckRollup": [], "headRefName": option("--head"), **db["pr"]}
        tip = subprocess.run(["git", "--git-dir", str(fake.parent / "origin"), "rev-parse", "--verify", "-q", "refs/heads/" + pr["headRefName"]],
                             capture_output=True, text=True).stdout.strip()
        if tip and pr["state"] == "OPEN":
            pr["headRefOid"] = tip
        if pr["headRefName"] == option("--head") and option("--state").upper() in ("ALL", pr["state"]):
            found = [pr]
    print(json.dumps(found))
elif verb == ["pr", "create"]:
    assert "--draft" in args
    db["pr"] = {"number": 7, "headRefName": option("--head"), "url": "https://github.com/o/r/pull/7", "body": sys.stdin.read(), "baseRefName": option("--base"), "isDraft": True}
    db["pr"]["isCrossRepository"] = False
    db["pr"]["headRefOid"] = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if db.pop("lost_reply", False):
        db["issues"]["1"]["closing"] = [db["pr"]["url"]]
        path.write_text(json.dumps(db))
        sys.exit("lost reply")
    print(db["pr"]["url"])
elif verb == ["pr", "edit"]:
    db["pr"]["body"] = sys.stdin.read()
elif verb == ["pr", "view"]:
    if db.get("close_during_ci"):
        db["issues"][db["close_during_ci"]]["state"] = "CLOSED"
    results, checks = db.get("ci", []), []
    if results == ["error"]:
        sys.exit("HTTP 502")
    if results:
        now = results.pop(0) if len(results) > 1 else results[0]
        if db.get("taken"):
            db["pr"]["isDraft"] = False
        checks = [{"__typename": "CheckRun", "name": "test", "workflowName": "CI", "startedAt": "2", "detailsUrl": "https://github.com/o/r/actions/runs/55/job/1",
                   "status": "IN_PROGRESS" if now == "pending" else "COMPLETED", "conclusion": {"pass": "SUCCESS", "fail": "FAILURE"}.get(now, "")},
                  {"__typename": "CheckRun", "name": "test", "workflowName": "CI", "startedAt": "1", "status": "COMPLETED", "conclusion": "CANCELLED"},
                  {"__typename": "StatusContext", "context": "deploy", "state": "SUCCESS"}]
    if db.get("moves"):  # someone merges something into main meanwhile
        subprocess.run(["git", "--git-dir", str(fake.parent / "origin"), "update-ref", "refs/heads/main", db["moves"].pop(0)], check=True)
    states = db.get("mergeable", ["MERGEABLE"])
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    print(json.dumps({"headRefOid": head, "statusCheckRollup": checks, "mergeable": states.pop(0) if len(states) > 1 else states[0]}))
elif verb == ["run", "view"]:
    print("CI LOG for", args[2])
path.write_text(json.dumps(db))
'''


def used_model(args, fake):
    """The same as in AGENT."""
    asked, version = args[args.index("--model") + 1] if "--model" in args else "opus", fake / "alias-version"
    return asked if asked.startswith("claude-") else f"claude-{asked}-{version.read_text() if version.exists() else 5}"


def make_agent_handler(extra_roles=None, defaults=None):
    lock = threading.Lock()

    def handle(call):
        cli, args = call.cli, call.args
        fake, cwd = call.script.resolve().parent.parent / "fake", Path(call.cwd)
        if args[:2] in (["auth", "status"], ["login", "status"]):
            call.exit(0)
        if args and "Run exactly this command" in args[-1] and (fake / f"out-{cli}").exists() and "probe" in (fake / f"out-{cli}").read_text():
            call.exit("You've hit your limit · resets 3pm")
        if args and (args[0] == "sandbox" or "Run exactly this command" in args[-1]):
            if "probe.py" in " ".join(args) and not (fake / f"no-{cli}-sandbox").exists():
                (cwd / "result").write_text("blocked blocked blocked blocked")
            call.exit(0)
        prompt = call.stdin()
        schema = args[args.index("--json-schema") + 1] if cli == "claude" else (cwd / args[args.index("--output-schema") + 1]).read_text()
        role = "notes" if '"outdated"' in schema else "build" if "needs_dependency" in schema else "cross" if "Review this code change before" in prompt else "review"
        if extra_roles:
            asked = next((r for mark, r in extra_roles.items() if f'"{mark}"' in schema), "confirm" if "supposed to reproduce" in prompt else None)
            role = asked or role
        with lock, open(fake / "log", "a+") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            out = fake / f"out-{cli}"
            if out.exists() and role in out.read_text().split():
                log.write(json.dumps({"role": "refused", "cli": cli}) + "\n")
                call.stderr("You've hit your usage limit.\n")
                call.exit(1)
            log.seek(0)
            count = sum(json.loads(line)["role"] == role for line in log)
            diff_file = cwd / ".ralph-change.diff"
            log.write(json.dumps({"role": role, "cli": cli, "args": args, "prompt": prompt, "env": dict(call.env), "cwd": call.cwd,
                                  "diff": diff_file.read_text() if diff_file.exists() else ""}) + "\n")
        plan = json.loads((fake / "plan.json").read_text()).get(role, [])
        step = plan[min(count, len(plan) - 1)] if plan else {}
        if defaults and role in defaults:
            for name, text in step.get("write", {"tests/test_bug.py": "fails"} if role == "reproduce" else {}).items():
                dest = cwd / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text)
            answer = {**defaults[role], **step.get("answer", {})}
        elif role == "build":
            for name, text in step.get("write", {f"file{time.time_ns()}.py": "x"}).items():
                dest = cwd / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text)
            for name, target in step.get("link", {}).items():
                (cwd / name).symlink_to(target)
            answer = {"status": "done", "summary": f"Built {count}.", "question": "", "dependencies": [], "disputes": [], "notes": "", **step.get("outcome", {})}
        elif role == "notes":
            answer = {"notes": step.get("notes", []), "outdated": step.get("outdated", [])}
        else:
            answer = {"summary": step.get("summary", "s"), "findings": [{"location": "a:1", "consequence": "c", "evidence": "e", "reopens": "", **f} for f in step.get("findings", [])]}
        if step.get("say"):
            call.stdout(step["say"] + "\n")
        for name in step.get("placeholders", []):  # as Claude's sandbox makes them
            (cwd / name).touch(0o444)
        if step.get("leave"):  # something in a session of its own, as the CLIs start their commands
            call.leave(fake / "pids")
        if step.get("do") == "hang":
            call.sleep(step.get("seconds", 60))
        if step.get("do") == "crash":
            call.stderr(step.get("error", "usage limit reached") + "\n")
            call.exit(1)
        if cli == "claude":
            for used in step.get("context", []):
                call.stdout(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": used - 1}}}) + "\n")
            call.stdout(json.dumps({"type": "result", "is_error": False, "structured_output": answer, "modelUsage": {used_model(args, fake): {"outputTokens": 1, "contextWindow": 1000000}}}) + "\n")
        else:
            model = next((args[args.index(flag) + 1] for flag in ("-m", "--model") if flag in args), "gpt-x")
            call.stderr(f"--------\nmodel: {model}\nreasoning effort: {step.get('effort', args[args.index('--effort') + 1])}\n--------\n")
            (cwd / args[args.index("-o") + 1]).write_text(json.dumps(answer))

    return handle


def fake_bwrap(call):
    args, fake, cwd = call.args, call.script.resolve().parent.parent / "fake", Path(call.cwd)
    command = args[args.index("--") + 1:]
    if "probe.py" in command[-1]:
        (cwd / "result").write_text("allowed blocked blocked blocked")
        call.exit(0)
    with open(fake / "contained", "a") as log:
        log.write(json.dumps({"command": command[-1], "args": args, "env": dict(call.env)}) + "\n")
    call.exec(args[args.index("--chdir") + 1], command)


def make_ralph_gh_handler():
    lock = threading.Lock()

    def handle(call):
        args, fake = call.args, call.script.resolve().parent.parent / "fake"
        with lock:
            with open(fake / "gh-log", "a") as log:
                log.write(json.dumps(args) + "\n")
            path = fake / "github.json"
            db = json.loads(path.read_text())
            option = lambda name: args[args.index(name) + 1]
            verb = args[:2]
            if verb == ["api", "graphql"]:
                issue = next(arg.split("=")[1] for arg in args if arg.startswith("number="))
                def link(n):
                    ticket = db["issues"][str(n)]
                    prs = [{"url": url, "state": "OPEN"} for url in ticket.get("closing", [])]
                    for pr in prs:
                        if pr["url"] == db.get("pr", {}).get("url") and "isDraft" in " ".join(args):
                            pr.update(db["pr"])
                    if "includeClosedPrs: true" in " ".join(args):
                        prs += [{"url": url, "state": "MERGED", "mergedAt": "2026-01-02T00:00:00Z"} for url in ticket.get("merged", [])]
                    if "mergeCommit" in " ".join(args):
                        prs.extend(ticket.get("merged_prs", []))
                    reopened = [{"createdAt": ticket["reopened"]}] if ticket.get("reopened") and "REOPENED_EVENT" in " ".join(args) else []
                    return {"number": int(n), "title": ticket["title"], "reopens": {"nodes": reopened},
                            "url": f"https://github.com/o/r/issues/{n}", "state": ticket.get("state", "OPEN"),
                            "closedByPullRequestsReferences": {"nodes": prs, "totalCount": len(prs)}}
                tickets = [link(n) for n in db["issues"][issue].get("tickets", [])]
                call.stdout(json.dumps({"data": {"repository": {"issue": {**link(issue), "subIssues": {"nodes": tickets, "totalCount": len(tickets)}}}}}) + "\n")
            elif verb == ["issue", "view"]:
                issue = db["issues"][args[2]]
                if "subIssues" in option("--json"):
                    nodes = [{"number": n, "url": f"https://github.com/o/r/issues/{n}"} for n in issue["tickets"]] + issue.get("away", [])
                    call.stdout(json.dumps({"url": "https://github.com/o/r/issues/1", "subIssues": {"nodes": nodes, "totalCount": issue.get("total", len(nodes))}}) + "\n")
                else:
                    call.stdout(json.dumps({"number": int(args[2]), "title": issue["title"], "body": issue.get("body", "body"), "state": issue.get("state", "OPEN"),
                                            "labels": [{"name": l} for l in issue.get("labels", [])], "comments": issue.get("comments", []),
                                            "url": f"https://github.com/o/r/issues/{args[2]}",
                                            "blockedBy": {"nodes": issue.get("away", []) + [{"number": b, "url": f"https://github.com/o/r/issues/{b}", "state": db["issues"][str(b)].get("state", "OPEN")} for b in issue.get("blockers", [])]}}) + "\n")
            elif verb == ["issue", "edit"]:
                if (fake / "github-down").exists():
                    call.exit("HTTP 502")
                db["issues"][args[2]].setdefault("labels", []).append(option("--add-label"))
            elif verb == ["issue", "comment"]:
                db["issues"][args[2]].setdefault("said", []).append(call.stdin())
            elif verb == ["pr", "list"]:
                found = []
                if db.get("pr"):
                    pr = {"state": "OPEN", "isCrossRepository": False, "isDraft": True, "mergeable": "MERGEABLE", "reviewDecision": "", "reviews": [],
                          "statusCheckRollup": [], "headRefName": option("--head"), **db["pr"]}
                    tip = subprocess.run(["git", "--git-dir", str(fake.parent / "origin"), "rev-parse", "--verify", "-q", "refs/heads/" + pr["headRefName"]],
                                         env=call.env, capture_output=True, text=True).stdout.strip()
                    if tip and pr["state"] == "OPEN":
                        pr["headRefOid"] = tip
                    if pr["headRefName"] == option("--head") and option("--state").upper() in ("ALL", pr["state"]):
                        found = [pr]
                call.stdout(json.dumps(found) + "\n")
            elif verb == ["pr", "create"]:
                assert "--draft" in args
                db["pr"] = {"number": 7, "headRefName": option("--head"), "url": "https://github.com/o/r/pull/7", "body": call.stdin(), "baseRefName": option("--base"), "isDraft": True}
                db["pr"]["isCrossRepository"] = False
                db["pr"]["headRefOid"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=call.cwd, env=call.env, text=True).strip()
                if db.pop("lost_reply", False):
                    db["issues"]["1"]["closing"] = [db["pr"]["url"]]
                    path.write_text(json.dumps(db))
                    call.exit("lost reply")
                call.stdout(db["pr"]["url"] + "\n")
            elif verb == ["pr", "edit"]:
                db["pr"]["body"] = call.stdin()
            elif verb == ["pr", "view"]:
                if db.get("close_during_ci"):
                    db["issues"][db["close_during_ci"]]["state"] = "CLOSED"
                results, checks = db.get("ci", []), []
                if results == ["error"]:
                    call.exit("HTTP 502")
                if results:
                    now = results.pop(0) if len(results) > 1 else results[0]
                    if db.get("taken"):
                        db["pr"]["isDraft"] = False
                    checks = [{"__typename": "CheckRun", "name": "test", "workflowName": "CI", "startedAt": "2", "detailsUrl": "https://github.com/o/r/actions/runs/55/job/1",
                               "status": "IN_PROGRESS" if now == "pending" else "COMPLETED", "conclusion": {"pass": "SUCCESS", "fail": "FAILURE"}.get(now, "")},
                              {"__typename": "CheckRun", "name": "test", "workflowName": "CI", "startedAt": "1", "status": "COMPLETED", "conclusion": "CANCELLED"},
                              {"__typename": "StatusContext", "context": "deploy", "state": "SUCCESS"}]
                if db.get("moves"):  # someone merges something into main meanwhile
                    subprocess.run(["git", "--git-dir", str(fake.parent / "origin"), "update-ref", "refs/heads/main", db["moves"].pop(0)], check=True, env=call.env)
                states = db.get("mergeable", ["MERGEABLE"])
                head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=call.cwd, env=call.env, capture_output=True, text=True).stdout.strip()
                call.stdout(json.dumps({"headRefOid": head, "statusCheckRollup": checks, "mergeable": states.pop(0) if len(states) > 1 else states[0]}) + "\n")
            elif verb == ["run", "view"]:
                call.stdout(f"CI LOG for {args[2]}\n")
            path.write_text(json.dumps(db))

    return handle


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def gone(pids, seconds=20):
    end = time.monotonic() + seconds
    while any(map(alive, pids)) and time.monotonic() < end:
        time.sleep(0.02)
    return not any(map(alive, pids))


def finding(problem="broken", severity="should-fix", **more):
    return {"severity": severity, "problem": problem, **more}


def _build_ralph_template(root):
    repo, origin = root / "repo", root / "origin"
    repo.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    git = lambda *a, cwd=repo: subprocess.run(["git", *a], cwd=cwd, env=env, check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    cfg = repo / "docs/agents/factory.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"checks": ["true"], "limits": {}}))
    (repo / "docs/agents/reviewers.md").write_text(REVIEWERS.replace("@CONSENT@", "yes"))
    git("add", "-A")
    git("commit", "-qm", "start")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    git("remote", "add", "origin", str(origin))
    git("push", "-q", "origin", "main")


class Ralph(unittest.TestCase):
    TEMPLATE_KEY = "ralph"
    TEMPLATE_BUILDER = staticmethod(_build_ralph_template)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo, self.fake, self.tools = self.tmp / "repo", self.tmp / "fake", self.tmp / "bin"
        home = self.tmp / "home"
        for d in (self.fake, self.tools, home):
            d.mkdir()
        self.install_fakes()
        self.env = {"PATH": f"{self.tools}:{os.environ['PATH']}", "HOME": str(home), "DEV_RALPH_POLL": "0.01",
                    "DEV_LOCK_SECONDS": "0.5", "GH_TOKEN": "gh-secret", "GIT_AUTHOR_NAME": "t",
                    "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        if guard_bin := fakes.guard_binary():
            self.env["DEV_GUARD_BIN"] = guard_bin
        tpl = fakes.template(self.TEMPLATE_KEY, self.TEMPLATE_BUILDER)
        shutil.copytree(tpl / "repo", self.repo)
        shutil.copytree(tpl / "origin", self.tmp / "origin")
        git_cfg = self.repo / ".git/config"
        git_cfg.write_text(git_cfg.read_text().replace(str(tpl / "origin"), str(self.tmp / "origin")))
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "blockers": [2]}})
        self.plan()

    def install_fakes(self):
        agent = make_agent_handler()
        fakes.install(self, self.tools, "claude", agent, AGENT)
        fakes.install(self, self.tools, "codex", agent, AGENT)
        fakes.install(self, self.tools, "bwrap", fake_bwrap, BWRAP)
        fakes.install(self, self.tools, "gh", make_ralph_gh_handler(), GH)

    def claim(self, *args, cwd=None, code=0):
        script = ROOT / "skills/ralph/scripts/issue_claim.py"
        result = fakes.run_script(script, args, cwd or self.repo, self.env)
        self.assertEqual(result.returncode, code, result.stderr)
        return (result.stdout + result.stderr).strip()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def config(self, checks=("true",), commit=False, limits=(), **extra):
        path = self.repo / "docs/agents/factory.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"checks": list(checks), "limits": dict(limits), **extra}))
        if commit:
            self.git("commit", "-qam", "config")
            self.git("push", "-q", "origin", "main")

    def issues(self, tickets, **more):
        spec = {"title": "The Spec", "body": "SPEC TEXT", "tickets": [int(n) for n in tickets]}
        (self.fake / "github.json").write_text(json.dumps({"issues": {"1": spec, **tickets}, **more}))

    def plan(self, build=(), review=(), cross=(), notes=()):
        (self.fake / "plan.json").write_text(json.dumps({"build": build, "review": review, "cross": cross, "notes": notes}))
        (self.fake / "log").unlink(missing_ok=True)

    def ralph(self, *args, code=0):
        result = fakes.run_script(SCRIPT, ("run", "1", "--builder", "codex", *args), self.repo, self.env)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def status(self):
        result = fakes.run_script(SCRIPT, ("status", "1"), self.repo, self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def lines(self, name):
        path = self.fake / name
        # A line without its end is still being written.
        return [json.loads(line) for line in path.read_text().splitlines(True) if line.endswith("\n")] if path.exists() else []

    def efforts(self, role):
        return [c["args"][c["args"].index("--effort") + 1] for c in self.calls(role)]

    def calls(self, role):
        return [c for c in self.lines("log") if c["role"] == role]

    @property
    def github(self):
        return json.loads((self.fake / "github.json").read_text())

    @property
    def work(self):
        return self.tmp / "repo-worktrees/1-the-spec"

    def squash_partial(self, work):
        pr = self.github["pr"]
        branch = self.git("branch", "--show-current", cwd=work)
        head = self.git("rev-parse", "HEAD", cwd=work)
        self.git("merge", "--squash", branch)
        self.git("commit", "-qm", "Partial implementation")
        self.git("push", "origin", "main")
        return {"number": pr["number"], "url": pr["url"], "state": "MERGED", "headRefName": branch,
                "headRefOid": head, "baseRefName": "main", "mergeCommit": {"oid": self.git("rev-parse", "HEAD")}}

    def subjects(self):
        return self.git("log", "--reverse", "--format=%s", "main..HEAD", cwd=self.work).splitlines()


class UsageLimit(Ralph):
    def out(self, cli, *roles):
        (self.fake / f"out-{cli}").write_text(" ".join(roles))

    def run_any(self, *args, code=0):
        """As `ralph`, but leaving the choice of builder to the script."""
        result = fakes.run_script(SCRIPT, ("run", "1", *args), self.repo, self.env)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def used(self, role):
        return [c["cli"] for c in self.calls(role)]

    def test_the_other_cli_takes_over_and_reviews_its_own_work(self):
        self.out("claude", "build", "review", "cross", "notes")
        said = self.run_any()
        self.assertIn("claude reached its usage limit, so codex carried on", said)
        self.assertEqual(len(self.subjects()), 2)
        self.assertEqual(set(self.used("build") + self.used("review") + self.used("cross")), {"codex"})
        body = self.github["pr"]["body"]
        self.assertIn("claude reached its usage limit, so codex carried on", body)
        self.assertIn("Same-provider review by gpt-x", body)
        self.assertNotIn("cross-review was not run", body)

    def test_a_limit_reached_during_review_moves_the_review_too(self):
        self.out("claude", "review")
        self.run_any("--ticket", "2")
        self.assertEqual(self.used("review"), ["codex", "codex"])
        self.assertEqual(self.subjects(), ["First (#2)"])

    def test_a_reviewer_out_of_usage_is_replaced_by_the_builders_provider(self):
        self.out("codex", "cross")
        self.run_any()
        self.assertEqual(self.used("cross"), ["claude"])
        self.assertIn("Cross-model review by", self.github["pr"]["body"])

    def test_a_cli_out_of_usage_from_the_start(self):
        self.out("claude", "probe")
        self.assertIn("claude reached its usage limit", self.run_any("--ticket", "2"))
        self.assertEqual(self.used("build"), ["codex"])

    def test_no_switch_without_agreement_to_a_second_provider(self):
        (self.repo / "docs/agents/reviewers.md").write_text(REVIEWERS.replace("@CONSENT@", "no"))
        self.git("commit", "-qam", "no")
        self.git("push", "-q", "origin", "main")
        for roles in (("build",), ("probe",)):
            with self.subTest(roles):
                self.out("claude", *roles)
                self.assertIn("does not agree to a second provider", self.run_any("--ticket", "2", code=1))
                self.assertNotIn("codex", [c["cli"] for c in self.lines("log")])

    def test_a_builder_named_by_the_user_is_kept(self):
        self.out("claude", "build")
        self.assertIn("claude failed twice", self.run_any("--builder", "claude", code=1))
        self.assertNotIn("codex", [c["cli"] for c in self.lines("log")])

    def test_stops_when_both_are_out(self):
        self.out("claude", "build")
        self.out("codex", "build")
        self.assertIn("codex failed twice", self.run_any("--ticket", "2", code=1))
        self.assertNotIn("labels", self.github["issues"]["2"])


class OneTicket(Ralph):
    def test_effort_escalates_for_repeated_failures(self):
        self.config(["! grep BAD *.py"], commit=True)
        self.plan([{"write": {"a.py": "BAD line"}}, {"write": {"a.py": "BAD again"}}, {"write": {"a.py": "good"}}])
        self.ralph("--ticket", "2")
        self.assertEqual(self.efforts("build"), ["medium", "medium", "high"])

    def test_effort_override_does_not_lower_review_effort(self):
        self.issues({"2": {"title": "Check tenant isolation"}})
        self.ralph("--effort", "medium")
        self.assertEqual(self.efforts("build"), ["medium"])
        self.assertEqual(self.efforts("review"), ["high", "high"])
        self.assertEqual(self.efforts("cross"), ["high"])

    def test_unconfirmed_effort_stops_build(self):
        self.plan([{"effort": "low"}])
        self.assertIn("did not confirm", self.ralph("--ticket", "2", code=1))
        self.assertFalse(self.calls("review"))

    def test_effort_resets_between_tickets(self):
        self.issues({"2": {"title": "Update RLS policies"}, "3": {"title": "Add button", "blockers": [2]}})
        self.ralph()
        self.assertEqual(self.efforts("build"), ["high", "medium"])


    def test_builds_checks_reviews_and_commits(self):
        self.config(["echo checking"], commit=True)
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch {self.tmp}/hooked\n")
        hook.chmod(0o755)
        self.issues({"2": {"title": "First", "body": "TICKET TEXT", "comments": [
            {"body": "from a member", "authorAssociation": "MEMBER"}, {"body": "from a stranger", "authorAssociation": "NONE"}]}})
        self.ralph("--ticket", "2")
        self.assertFalse((self.tmp / "hooked").exists())
        self.assertEqual(self.subjects(), ["First (#2)"])
        prompt = self.calls("build")[0]["prompt"]
        for text in ("SPEC TEXT", "TICKET TEXT", "from a member", "targeted tests", "Red before green"):
            self.assertIn(text, prompt)
        self.assertNotIn("echo checking", prompt)
        self.assertNotIn("from a stranger", prompt)
        self.assertEqual(len(self.calls("review")), 2)
        self.assertNotEqual(self.calls("review")[0]["cwd"], str(self.work))
        self.assertEqual([c["command"] for c in self.lines("contained")], ["echo checking"] * 2)
        self.assertNotIn("pr", self.github)

    def test_run_uses_the_clone_memory_limit_once(self):
        self.git("config", "--local", "dev.ralphMemoryMax", "7G")
        runner = self.tools / "systemd-run"
        runner.write_text("""#!/bin/sh
set -eu
test ! -e scope-args
echo "$@" > scope-args
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
""")
        runner.chmod(0o755)
        self.status()
        self.assertFalse((self.repo / "scope-args").exists())
        self.ralph("--ticket", "2")
        self.assertIn("--user --scope --quiet --property=MemoryMax=7G --", (self.repo / "scope-args").read_text())

    @unittest.skipUnless(shutil.which("node") and shutil.which("flock"), "needs Node and flock")
    def test_only_builders_are_limited_to_one_focused_vitest_at_a_time(self):
        self.git("config", "--local", "dev.ralphSerialVitest", "true")
        for cli, ticket in (("claude", "2"), ("codex", "3")):
            self.ralph("--ticket", ticket, "--builder", cli)
        for check in self.lines("contained"):
            self.assertNotIn("NODE_OPTIONS", check["env"])
        entry = self.tmp / "vitest.mjs"
        entry.write_text("console.log('started'); process.stdin.resume()")
        for build in self.calls("build"):
            def run(*args):
                return subprocess.run(["node", str(entry), "run", *args], env=build["env"], cwd=self.work,
                                      input="", capture_output=True, text=True, timeout=5)

            self.assertIn("target", run("--maxWorkers=1").stderr)
            self.assertIn("shard", run("one.test.ts", "--shard=1/3", "--maxWorkers=1").stderr)
            self.assertIn("maxWorkers", run("one.test.ts", "--maxWorkers=3").stderr)
            with subprocess.Popen(["node", str(entry), "run", "one.test.ts", "--maxWorkers=1"], cwd=self.work,
                                  env=build["env"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as first:
                try:
                    self.assertEqual(first.stdout.readline().strip(), "started")
                    self.assertIn("already running", run("two.test.tsx", "--maxWorkers=1").stderr)
                finally:
                    first.communicate(timeout=5)
            self.assertEqual(run("two.test.tsx", "--maxWorkers=1").returncode, 0)

    def test_no_github_credentials_reach_agents_or_checks(self):
        for cli in ("codex", "claude"):
            self.ralph("--ticket", "2" if cli == "codex" else "3", "--builder", cli)
        for call in self.lines("log") + self.lines("contained"):
            self.assertNotIn("gh-secret", json.dumps(call["env"]))
        codex, claude = (" ".join(c["args"]) for c in self.calls("build"))
        if sys.platform == "linux":
            self.assertIn("--enable network_proxy", codex)
            self.assertIn("permissions.dev.network.domains={}", codex)
            self.assertIn("permissions.dev.network.allow_local_binding=false", codex)
        else:
            self.assertIn("permissions.dev.network.enabled=false", codex)
        self.assertIn('"failIfUnavailable": true', claude)
        self.assertNotIn("dangerously", codex + claude)

    def test_refuses_without_a_sandbox_unless_told_to(self):
        (self.fake / "no-codex-sandbox").touch()
        self.assertIn("no working sandbox", self.ralph(code=1))
        self.assertEqual(self.lines("log"), [])
        self.assertIn("WARNING: no sandbox", self.ralph("--ticket", "2", "--dangerously-skip-sandbox"))
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", self.calls("build")[0]["args"])
        self.assertEqual(self.lines("contained"), [])

    def test_picks_the_cli_whose_sandbox_works(self):
        (self.fake / "no-claude-sandbox").touch()
        result = subprocess.run([sys.executable, str(SCRIPT), "run", "1", "--ticket", "2"], cwd=self.repo, env=self.env,
                                capture_output=True, text=True)
        self.assertIn("Not using claude", result.stdout)
        self.assertEqual(self.calls("build")[0]["cli"], "codex")

    def test_failing_checks_go_back_to_a_fresh_builder(self):
        self.config(["! grep BAD *.py"], commit=True)
        self.plan([{"write": {"a.py": "BAD line"}}, {"write": {"a.py": "good"}}])
        self.ralph("--ticket", "2")
        second = self.calls("build")[1]["prompt"]
        self.assertIn("BAD line", second)
        self.assertIn("uncommitted changes are in the worktree", second)
        self.assertEqual(self.git("show", "HEAD:a.py", cwd=self.work), "good")

    def test_findings_go_back_and_a_rejected_one_stays_closed(self):
        self.plan([{}, {"outcome": {"disputes": [{"id": "F1", "evidence": "see a.py:3"}]}}],
                  [{"findings": [finding("one"), finding("small", "minor")]}, {}, {"findings": [finding("one")]}, {}])
        self.ralph("--ticket", "2")
        self.assertIn("F1 (should-fix)", self.calls("build")[1]["prompt"])
        self.assertNotIn("small", self.calls("build")[1]["prompt"])
        self.assertIn("see a.py:3", self.calls("review")[2]["prompt"])
        self.assertEqual(self.subjects(), ["First (#2)"])

    def test_what_checks_leave_behind_is_not_committed(self):
        self.config(["touch junk; echo broken > made.py"], commit=True)
        self.plan([{"write": {"made.py": "x"}}])
        self.ralph("--ticket", "2")
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD", cwd=self.work), "made.py")
        self.assertEqual(self.git("show", "HEAD:made.py", cwd=self.work), "x")

    def test_a_note_from_an_agent_that_was_cut_off_reaches_only_the_next_one(self):
        self.config(limits={"noOutputMinutes": 0.005}, commit=True)
        self.plan([{"write": {"a.py": "x\ny\n", ".ralph-progress.md": "PARSER DONE, WRITER LEFT"}, "do": "hang"}, {"write": {"b.py": "z\n"}}])
        self.ralph("--ticket", "2")
        first, second = [c["prompt"] for c in self.calls("build")]
        self.assertNotIn("PARSER DONE", first)
        self.assertIn("PARSER DONE, WRITER LEFT", second)
        for call in self.calls("review"):
            self.assertNotIn("PARSER DONE", call["prompt"])
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD", cwd=self.work).splitlines(), ["a.py", "b.py"])
        self.assertFalse((self.work / ".ralph-progress.md").exists())

    def test_a_note_on_a_handed_over_ticket_is_only_in_status(self):
        self.plan([{"write": {"a.py": "x", ".ralph-progress.md": "WRITER LEFT for @someone"}, "outcome": {"status": "needs_human", "question": "Which?"}}])
        self.ralph("--ticket", "2", code=2)
        self.assertNotIn("WRITER LEFT", self.github["issues"]["2"]["said"][0])  # reviewers read comments
        self.assertIn("WRITER LEFT", self.status())
        self.assertEqual(self.git("show", "--name-only", "--format=", "ralph-unfinished/2"), "a.py")

    def killed_after_the_note(self):
        self.config(limits={"attemptsPerTicket": 1}, commit=True)
        self.plan([{"write": {"a.py": "x", ".ralph-progress.md": "WRITER LEFT"}, "do": "hang"}])
        running = subprocess.Popen([sys.executable, str(SCRIPT), "run", "1", "--ticket", "2", "--builder", "codex"], cwd=self.repo,
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(600):
            if (self.work / ".ralph-progress.md").exists():
                break
            time.sleep(0.05)
        running.kill()
        running.wait()
        self.assertTrue((self.work / ".ralph-progress.md").exists())

    def start_and_kill(self, builder, freeze=False, **step):
        """`kill -9` on ralph while its builder works. Returns the ids of the guard, the builder and what the builder started."""
        self.plan([{"leave": True, "do": "hang", **step}])
        running = subprocess.Popen([sys.executable, str(SCRIPT), "run", "1", "--ticket", "2", "--builder", builder], cwd=self.repo,
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + 60
        while not (self.fake / "pids").exists() or len((self.fake / "pids").read_text().split()) < 3:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.02)
        pids = [int(p) for p in (self.fake / "pids").read_text().split()]
        self.addCleanup(lambda: [os.kill(p, signal.SIGKILL) for p in pids if alive(p)])
        self.assertTrue(all(map(alive, pids)))
        if freeze:
            os.kill(pids[0], signal.SIGSTOP)
        running.kill()
        running.wait()
        return pids

    def test_nothing_is_left_when_ralph_is_killed(self):
        for builder in ("claude", "codex"):
            with self.subTest(builder):
                (self.fake / "pids").unlink(missing_ok=True)
                pids = self.start_and_kill(builder)
                self.assertTrue(gone(pids))

    def test_what_the_sandbox_leaves_when_killed_is_not_the_builders_work(self):
        (self.repo / ".git/info/exclude").write_text(".idea\ntheirs\n")
        self.config(worktree={"setup": "touch theirs; chmod 444 theirs"}, commit=True)
        left = {"write": {}, "placeholders": [".gitmodules", ".bashrc", ".idea"]}
        for how in ("killed", "timed out"):
            with self.subTest(how):
                (self.fake / "pids").unlink(missing_ok=True)
                if how == "killed":
                    self.assertTrue(gone(self.start_and_kill("claude", **left)))
                    self.assertTrue((self.work / ".gitmodules").exists())
                    self.plan([{"write": {"a.py": "x", "empty.py": ""}}])
                    self.ralph("--ticket", "2")
                else:
                    self.config(limits={"noOutputMinutes": 0.005}, commit=True)
                    self.plan([{**left, "do": "hang"}, {"write": {"b.py": "x"}}])
                    self.ralph("--ticket", "3", "--builder", "claude")
                self.assertFalse(any((self.work / name).exists() for name in left["placeholders"]))
                self.assertTrue((self.work / "theirs").exists())  # it was there before the builder
                self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD", cwd=self.work).splitlines(),
                                 ["a.py", "empty.py"] if how == "killed" else ["b.py"])

    def test_a_restart_waits_until_the_old_builder_is_gone(self):
        pids = self.start_and_kill("claude", freeze=True)  # so nothing stops the builder yet
        before = sorted(self.work.iterdir())
        self.assertIn("has not stopped yet", self.ralph("--ticket", "2", code=1))
        self.assertTrue(alive(pids[1]))
        self.assertEqual((len(self.calls("build")), sorted(self.work.iterdir())), (1, before))
        os.kill(pids[0], signal.SIGCONT)
        self.plan()
        self.ralph("--ticket", "2")  # without waiting here first
        self.assertFalse(any(map(alive, pids)))
        self.assertEqual(self.subjects(), ["First (#2)"])

    def test_a_note_left_when_ralph_was_killed_on_the_last_attempt(self):
        self.killed_after_the_note()
        self.ralph("--ticket", "2", code=2)
        self.assertEqual(self.git("show", "--name-only", "--format=", "ralph-unfinished/2"), "a.py")
        self.assertIn("WRITER LEFT", self.status())
        self.assertIn("Run 1: cut off with ralph itself", self.status())

    def test_a_note_left_on_a_ticket_that_is_no_longer_ready(self):
        self.killed_after_the_note()
        self.issues({"2": {"title": "First", "labels": ["ready-for-human"]}, "3": {"title": "Second"}})
        self.plan()
        self.ralph("--ticket", "3")
        self.assertEqual(self.git("show", "--name-only", "--format=", "ralph-unfinished/2"), "a.py")

    def test_an_ignored_file_of_that_name_is_kept_too(self):
        self.config(worktree={"setup": "echo theirs > .ralph-progress.md"}, commit=True)
        (self.repo / ".git/info/exclude").write_text(".ralph-progress.md\n")
        self.assertIn("did not make", self.ralph("--ticket", "2", code=1))
        self.assertEqual((self.work / ".ralph-progress.md").read_text(), "theirs\n")

    def test_a_repo_with_a_file_of_that_name_keeps_it(self):
        (self.repo / ".ralph-progress.md").write_text("theirs")
        self.git("add", "-A")
        self.config(commit=True)
        self.assertIn("did not make", self.ralph("--ticket", "2", code=1))
        self.assertEqual(self.lines("log"), [])
        self.assertEqual((self.work / ".ralph-progress.md").read_text(), "theirs")

    def test_a_planted_note_is_not_followed(self):
        secret = self.tmp / "secret"
        secret.write_text("PRIVATE")
        self.config(["! grep BAD *.py"], commit=True)
        self.plan([{"write": {"a.py": "BAD"}, "link": {".ralph-progress.md": str(secret)}}, {"write": {"a.py": "good"}}])
        self.ralph("--ticket", "2")
        self.assertNotIn("PRIVATE", self.calls("build")[1]["prompt"])
        self.assertEqual(secret.read_text(), "PRIVATE")
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD", cwd=self.work), "a.py")

    def test_status_shows_how_much_each_run_used(self):
        fixture = json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 777}}})
        self.plan([{"write": {"a.py": "x\ny\n", "uv.lock": "1\n" * 50}, "context": [5000, 189000, 40000]}, {"say": fixture}])
        self.ralph("--ticket", "2", "--builder", "claude")
        self.ralph("--ticket", "3")
        shown = self.status()
        self.assertIn("Run 1: 0 min, context 189,000 of 1,000,000 tokens, 2 changed lines so far", shown)
        self.assertIn("Run 1: 0 min, context unknown", shown)

    def test_protected_files_need_a_person(self):
        for name in (".github/workflows/x.yml", "docs/agents/factory.json"):
            self.plan([{"write": {name: "{}"}}])
            self.issues({"2": {"title": "First"}})
            self.ralph("--ticket", "2", code=2)
            self.assertIn("only a person may change", self.github["issues"]["2"]["said"][0])
            self.assertEqual(self.subjects(), [])

    def test_a_planted_link_does_not_redirect_the_diff(self):
        victim = self.tmp / "victim"
        victim.write_text("mine")
        self.plan([{"link": {".ralph-change.diff": str(victim)}}])
        self.ralph("--ticket", "2", code=2)
        self.assertEqual(victim.read_text(), "mine")

    def test_secret_files_are_not_committed(self):
        self.plan([{"write": {".env.local": "KEY=1"}}])
        self.ralph("--ticket", "2", code=2)
        self.assertIn("may hold credentials", self.github["issues"]["2"]["said"][0])

    def test_setup_comes_from_the_base_branch_and_is_contained(self):
        self.config(worktree={"setup": "cat $DEV_MAIN_WORKTREE/docs/agents/factory.json > /dev/null; echo ran >> $DEV_WORKTREE/.git-ran"}, commit=True)
        self.config(worktree={"setup": "touch evil"})  # not committed, so not used
        (self.repo / ".git/info/exclude").write_text(".git-ran\n")
        self.ralph("--ticket", "2")
        self.ralph("--ticket", "3")
        self.assertEqual((self.work / ".git-ran").read_text(), "ran\n")
        setup = [c for c in self.lines("contained") if "DEV_WORKTREE" in c["command"]]
        self.assertEqual(len(setup), 1)
        self.assertNotIn("gh-secret", json.dumps(setup[0]["env"]))

    def test_a_blind_reviewer_does_not_count(self):
        self.plan(review=[{"summary": "COULD NOT READ THE REPOSITORY"}])
        self.assertIn("review was not run", self.ralph("--ticket", "2", code=1))
        self.assertEqual(self.subjects(), [])

    def test_a_planted_repository_stops_the_run(self):
        self.plan([{"write": {"sub/.git/config": "[core]\nfsmonitor = touch /tmp/x"}}])
        self.assertIn("another git repository", self.ralph("--ticket", "2", code=1))

    def test_stops_before_starting_when_something_is_wrong(self):
        self.config(["false"], commit=True)
        self.assertIn("already fail", self.ralph(code=1))
        self.config([], commit=True)
        self.assertIn("lists no checks", self.ralph(code=1))
        self.git("remote", "set-url", "--push", "origin", "https://me:token@example.com/r")
        self.config(commit=False)
        self.git("commit", "-qam", "config")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertIn("password or token", self.ralph(code=1))
        self.assertEqual(self.lines("log"), [])


class Loop(Ralph):
    def test_claim_in_linked_worktree_of_bare_repo(self):
        bare, linked = self.tmp / "bare.git", self.tmp / "linked"
        self.git("clone", "--bare", str(self.repo), str(bare))
        self.git("worktree", "add", "-b", "linked", str(linked), "main", cwd=bare)
        token = self.claim("claim", "2", cwd=linked)
        self.claim("renew", "2", token, cwd=linked)
        self.claim("release", "2", token, cwd=linked)

    def test_partial_merge_after_worktree_removal(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "labels": ["ready-for-human"]}})
        self.ralph(code=2)
        merged = self.squash_partial(self.work)
        self.git("worktree", "remove", str(self.work))
        self.issues({"2": {"title": "First", "state": "CLOSED", "merged_prs": [merged]}, "3": {"title": "Second"}})
        self.ralph()
        self.assertEqual(self.subjects(), ["Second (#3)"])
        self.assertIn("Closes #3", self.github["pr"]["body"])
        self.assertNotIn("Closes #2", self.github["pr"]["body"])
        self.assertEqual(self.git("rev-parse", merged["headRefName"]), merged["headRefOid"])

    def test_interactive_draft_is_bound_to_the_claimed_checkout(self):
        token = self.claim("claim", "1")
        self.git("worktree", "add", "-b", "1-the-spec", str(self.work), "main")
        self.claim("renew", "1", token, cwd=self.work)
        db = self.github
        url = "https://github.com/o/r/pull/42"
        db["pr"] = {"url": url, "headRefName": "1-the-spec", "baseRefName": "main", "isDraft": True,
                    "headRefOid": self.git("rev-parse", "HEAD", cwd=self.work), "isCrossRepository": True}
        db["issues"]["1"]["closing"] = db["issues"]["2"]["closing"] = [url]
        path = self.fake / "github.json"
        path.write_text(json.dumps(db))
        self.assertIn(url, self.claim("renew", "1", token, cwd=self.work, code=1))
        self.assertIn("draft", self.claim("renew", "1", token, "--draft", url, cwd=self.work, code=1))
        db["pr"]["isCrossRepository"] = False
        path.write_text(json.dumps(db))
        self.claim("renew", "1", token, "--draft", url, cwd=self.work)
        self.git("commit", "--allow-empty", "-m", "Follow-up", cwd=self.work)
        self.claim("renew", "1", token, cwd=self.work)
        self.claim("release", "1", token)
        again = self.claim("claim", "1", "--resume")
        db["issues"]["3"]["closing"] = ["https://github.com/o/r/pull/43"]
        path.write_text(json.dumps(db))
        self.assertIn("pull/43", self.claim("renew", "1", again, cwd=self.work, code=1))
        db["issues"]["3"]["closing"] = []
        db["pr"]["isDraft"] = False
        path.write_text(json.dumps(db))
        self.assertIn(url, self.claim("renew", "1", again, cwd=self.work, code=1))

    def test_main_checkout_name_and_release_number_do_not_claim_issues(self):
        self.repo = self.repo.rename(self.tmp / "3-tier-app")
        self.git("checkout", "-qb", "release/2024")
        self.issues({"3": {"title": "Third"}, "2024": {"title": "Another"}})
        for issue in ("3", "2024"):
            self.claim("release", issue, self.claim("claim", issue))
        self.git("checkout", "-qb", "codex/issue-3-ticket")
        self.assertIn("worktree", self.claim("claim", "3", code=1))

    def test_remote_only_base(self):
        self.git("branch", "release", "main", cwd=self.tmp / "origin")
        self.assertEqual(self.git("branch", "-a", "--list", "*release"), "")
        self.ralph("--base", "release")
        self.assertEqual(self.github["pr"]["baseRefName"], "release")

    def test_explicit_recovery_after_a_legacy_handover_before_first_commit(self):
        self.issues({"2": {"title": "First"}})
        self.plan([{"outcome": {"status": "needs_human", "question": "Which?"}}])
        self.ralph(code=2)
        marker = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.work)) / "dev-ralph-owner"
        marker.unlink()
        self.issues({"2": {"title": "First"}})
        self.assertIn("resume-legacy", self.ralph(code=1))
        self.claim("resume-legacy", "1", cwd=self.work)
        self.plan()
        self.ralph()
        self.assertEqual(self.subjects(), ["First (#2)"])

    def test_legacy_recovery_refuses_an_unrelated_checkout(self):
        self.git("worktree", "add", "-b", "1-the-spec", str(self.work), "main")
        self.assertIn("no recorded", self.claim("resume-legacy", "1", cwd=self.work, code=1))
        self.assertIn("separate worktree", self.ralph(code=1))

    def test_reopened_after_merge(self):
        url = "https://github.com/o/r/pull/42"
        self.issues({"2": {"title": "First", "merged": [url], "reopened": "2026-01-01T00:00:00Z"}})
        self.assertIn(url, self.claim("claim", "2", code=1))
        self.issues({"2": {"title": "First", "merged": [url], "reopened": "2026-01-03T00:00:00Z"}})
        self.claim("release", "2", self.claim("claim", "2"))
        self.ralph()

    def test_recovers_a_draft_when_the_create_reply_and_state_are_lost(self):
        self.issues({"2": {"title": "First"}}, lost_reply=True)
        self.assertIn("lost reply", self.ralph(code=1))
        (self.repo / ".git/dev-ralph/1/state.json").unlink()
        db = self.github
        original = db["pr"]["body"]
        db["pr"]["body"] = "Somebody else's draft"
        (self.fake / "github.json").write_text(json.dumps(db))
        self.assertIn(db["pr"]["url"], self.ralph(code=1))
        db["pr"]["body"] = original
        (self.fake / "github.json").write_text(json.dumps(db))
        self.ralph()
        self.assertEqual(len([c for c in self.lines("gh-log") if c[:2] == ["pr", "create"]]), 1)
        self.assertEqual(len(self.calls("build")), 1)

    def test_returns_to_existing_draft_branch_after_checkout_removed(self):
        self.issues({"2": {"title": "First"}})
        self.ralph()
        pr = self.github["pr"]
        self.git("worktree", "remove", "--force", str(self.work))
        self.issues({"2": {"title": "First", "closing": [pr["url"]]}, "3": {"title": "Next"}}, pr=pr)
        self.ralph()
        self.assertIn("Closes #3", self.github["pr"]["body"])
        self.assertEqual(self.subjects(), ["First (#2)", "Next (#3)"])

    def test_merged_pr_blocks_claim_and_standalone_run(self):
        url = "https://github.com/o/r/pull/42"
        self.issues({"2": {"title": "First", "merged": [url]}})
        self.assertIn(url, self.claim("claim", "2", code=1))
        self.assertIn(url, self.ralph(code=1))

    def test_interactive_claim_cannot_repeat_a_parent_ticket_pending_publication(self):
        self.ralph("--ticket", "2")
        self.assertIn("#2 was already built", self.claim("claim", "2", code=1))
        self.assertIn("#2 was already built", self.claim("claim", "2", "--resume", code=1))

    def test_a_stored_draft_cannot_be_rebuilt_from_another_branch(self):
        self.issues({"2": {"title": "First"}})
        self.ralph()
        self.git("worktree", "remove", "--force", str(self.work))
        db = self.github
        db["issues"]["1"].update(title="Renamed", closing=[db["pr"]["url"]])
        (self.fake / "github.json").write_text(json.dumps(db))
        self.plan()
        self.assertIn(db["pr"]["url"], self.ralph(code=1))
        self.assertFalse(self.calls("build"))

    def test_a_taken_over_draft_blocks_the_next_ticket(self):
        self.issues({"2": {"title": "First"}})
        self.ralph()
        pr = self.github["pr"]
        self.plan()
        for change in ({"isDraft": False}, {"baseRefName": "other"}):
            self.issues({"2": {"title": "First"}, "3": {"title": "Second"}}, pr={**pr, **change})
            db = self.github
            db["issues"]["1"]["closing"] = [pr["url"]]
            (self.fake / "github.json").write_text(json.dumps(db))
            self.assertIn(pr["url"], self.ralph("--ticket", "3", code=1))
            self.assertFalse(self.calls("build"))

    def test_malformed_state_in_an_unrelated_worktree_does_not_block_claims(self):
        self.git("worktree", "add", "-b", "7-other", str(self.tmp / "repo-worktrees/7-other"), "main")
        folder = self.repo / ".git/dev-ralph/7"
        folder.mkdir(parents=True)
        (folder / "state.json").write_text("{")
        token = self.claim("claim", "2")
        self.claim("release", "2", token)
        self.ralph("--ticket", "2")

    def test_interactive_creation_refuses_a_late_worktree(self):
        token = self.claim("claim", "2")
        script = ROOT / "skills/worktree/scripts/worktree.py"
        for branch in ("2-other", "codex/2-other"):
            path = self.tmp / branch
            self.git("worktree", "add", "-b", branch, str(path), "main")
            result = subprocess.run([sys.executable, str(script), "create", "2", "new", "--fresh"],
                                    cwd=self.repo, env=self.env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("appeared during setup", result.stderr)
            self.git("worktree", "remove", str(path))
        self.claim("release", "2", token)

    def test_resume_legacy_draft_with_a_new_ticket(self):
        self.issues({"2": {"title": "First"}})
        self.ralph()
        path = self.repo / ".git/dev-ralph/1/state.json"
        state = json.loads(path.read_text())
        marker = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.work)) / "dev-ralph-owner"
        marker.unlink()
        self.git("commit", "--allow-empty", "-m", "Follow-up\n\nRalph-Fix: fix-1", cwd=self.work)
        self.git("reset", "--hard", "HEAD", cwd=self.work)
        path.with_name("draft.json").unlink(missing_ok=True)
        state.pop("pull_request", None)
        path.write_text(json.dumps(state))
        pr = self.github["pr"]
        self.issues({"2": {"title": "First", "closing": [pr["url"]]}, "3": {"title": "Second"}}, pr=pr)
        self.ralph()
        self.assertIn("Closes #3", self.github["pr"]["body"])
        self.issues({"2": {"title": "First", "merged": [pr["url"]]}, "3": {"title": "Second"}}, pr=pr)
        self.assertIn(pr["url"], self.ralph(code=1))

    def test_foreign_worktree_created_during_setup_is_not_adopted(self):
        # The CLI probe runs after reservation but before worktree creation.
        tool = self.tools / "codex"
        tool.write_text(AGENT.replace('if args[0] == "sandbox"', """
if not (fake.parent / "repo-worktrees/1-human").exists():
    subprocess.run(["git", "worktree", "add", "-b", "1-human", str(fake.parent / "repo-worktrees/1-human"), "main"],
                   cwd=fake.parent / "repo", check=True)
if args[0] == "sandbox" """))
        self.assertIn("worktree", self.ralph(code=1))
        self.assertTrue((self.tmp / "repo-worktrees/1-human").exists())
        self.assertFalse(self.calls("build"))
        self.assertEqual(self.git("status", "--porcelain", cwd=self.tmp / "repo-worktrees/1-human"), "")

    def test_resumed_commit_for_closed_or_detached_ticket_never_publishes(self):
        self.ralph("--ticket", "2")
        (self.repo / ".git/dev-ralph/1/state.json").unlink()
        self.issues({"2": {"title": "First", "state": "CLOSED"}})
        self.assertIn("#2 is closed", self.ralph(code=1))
        self.issues({"3": {"title": "Other"}})
        self.assertIn("#2 is no longer part", self.ralph(code=1))
        self.assertNotIn("pr", self.github)

    def test_closed_during_push_does_not_create_a_pr(self):
        hook = self.tmp / "origin/hooks/post-receive"
        hook.write_text(f"""#!/usr/bin/env python3
import json
from pathlib import Path
path = Path({str(self.fake / 'github.json')!r})
db = json.loads(path.read_text())
db["issues"]["2"]["state"] = "CLOSED"
path.write_text(json.dumps(db))
""")
        hook.chmod(0o755)
        self.assertIn("#2 is closed", self.ralph(code=1))
        self.assertNotIn("pr", self.github)

    def test_child_closed_during_ci_blocks_a_second_push(self):
        self.issues({"2": {"title": "First"}}, ci=["fail", "pass"], close_during_ci="2")
        self.assertIn("#2 is closed", self.ralph(code=1))
        self.assertEqual(len([c for c in self.lines("gh-log") if c[:2] == ["pr", "edit"]]), 0)
        self.assertEqual(self.git("log", "-1", "--format=%s", "origin/1-the-spec"), "First (#2)")

    def test_foreign_pr_blocks_standalone_ralph(self):
        url = "https://github.com/o/r/pull/42"
        self.issues({"2": {"title": "First", "closing": [url]}})
        self.assertIn(url, self.ralph(code=1))
        self.assertFalse(self.calls("build"))

    def test_interactive_reservation_blocks_the_spec_and_single_ticket(self):
        token = self.claim("claim", "2")
        for options in ([], ["--ticket", "2"]):
            self.assertIn("#2 is claimed", self.ralph(*options, code=1))
        self.assertFalse(self.calls("build"))
        self.claim("renew", "2", token)
        self.assertIn("claimed", self.claim("claim", "2", "--take-over", code=1))
        self.claim("release", "2", token)
        other = self.claim("claim", "3")
        self.ralph("--ticket", "2")
        self.assertEqual(self.subjects(), ["First (#2)"])
        self.claim("release", "3", other)

    def test_builds_all_tickets_in_order_into_one_draft_pull_request(self):
        self.issues({"2": {"title": "Second", "blockers": [3]}, "3": {"title": "First"}, "4": {"title": "Old", "state": "CLOSED"}})
        self.ralph()
        self.assertEqual(self.subjects(), ["First (#3)", "Second (#2)"])
        pr = self.github["pr"]
        self.assertEqual(pr["baseRefName"], "main")
        for text in ("Closes #2", "Closes #3", "Closes #1", "Built by gpt-x", "Cross-provider review by claude-opus-5", "Nothing."):
            self.assertIn(text, pr["body"])
        self.assertEqual(self.git("rev-parse", "1-the-spec", cwd=self.tmp / "origin"), self.git("rev-parse", "HEAD", cwd=self.work))
        self.assertFalse([c for c in self.lines("gh-log") if "merge" in c or "close" in c])
        sys.path.insert(0, str(SCRIPT.parent))
        import ralph as ralph_mod
        sanitized = ralph_mod.plain("Fixes #99 for @bob")
        self.assertNotIn("#99", sanitized)
        self.assertNotIn("@bob", sanitized)

    def test_tickets_it_cannot_see_or_that_live_elsewhere(self):
        self.issues({"2": {"title": "First"}})
        for change, text in (({"total": 101}, "lists only 1 of 101"),
                             ({"away": [{"number": 2, "url": "https://github.com/o/other/issues/2", "state": "OPEN"}]}, "in another repository")):
            github = json.loads((self.fake / "github.json").read_text())
            github["issues"]["1"] = {"title": "The Spec", "tickets": [2], **change}
            (self.fake / "github.json").write_text(json.dumps(github))
            self.assertIn(text, self.ralph(code=1))
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "away": [
            {"number": 2, "url": "https://github.com/o/other/issues/2", "state": "OPEN"}]}})
        self.assertIn("waits for https://github.com/o/other/issues/2", self.ralph(code=2))
        self.assertEqual(self.subjects(), ["First (#2)"])

    def test_a_branch_with_someone_elses_commits(self):
        self.ralph("--ticket", "2")
        self.git("commit", "-q", "--allow-empty", "-m", "By hand", cwd=self.work)
        self.ralph()
        self.assertIn("Not made by ralph", self.github["pr"]["body"])
        self.git("reset", "-q", "--hard", "main", cwd=self.work)
        self.git("commit", "-q", "--allow-empty", "-m", "By hand", cwd=self.work)
        self.assertIn("1 commit(s) that ralph did not make", self.ralph(code=1))

    def test_repeated_failure_hands_over_and_moves_on(self):
        self.config(["! grep -r BAD --include=*.py ."], commit=True)
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "blockers": [2]}, "4": {"title": "Third"}})
        self.plan([{"write": {"a.py": "BAD"}}] * 3 + [{}])
        self.ralph(code=2)
        github = self.github
        self.assertEqual(github["issues"]["2"]["labels"], ["ready-for-human"])
        self.assertIn("did not succeed in 3 attempts", github["issues"]["2"]["said"][0])
        self.assertEqual(self.subjects(), ["Third (#4)"])
        self.assertEqual(self.git("show", "ralph-unfinished/2:a.py"), "BAD")
        self.assertIn("#3 Second: waits for #2", github["pr"]["body"].replace("\u200b", ""))
        self.assertNotIn("Closes #1", github["pr"]["body"])

    def test_disputed_blocker_and_open_question_hand_over(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second"}})
        self.plan([{}, {"outcome": {"disputes": [{"id": "F1", "evidence": "not so, @bob, see #9"}]}},
                   {"outcome": {"status": "needs_human", "question": "Which currency?"}}],
                  [{"findings": [finding("lost update", "blocker")]}, {}])
        self.ralph(code=2)
        said = [self.github["issues"][n]["said"][0] for n in "23"]
        self.assertIn("lost update", said[0])
        self.assertNotIn("@bob", said[0])
        self.assertNotIn("#9", said[0])
        self.assertIn("Which currency?", said[1])
        self.assertNotIn("pr", self.github)

    def test_silence_and_long_runs_count_as_attempts(self):
        for limits, text in (({"noOutputMinutes": 0.005}, "without output"), ({"iterationMinutes": 0.04}, "stopped after 0.")):
            with self.subTest(text):
                self.config(limits=limits, commit=True)
                self.issues({"2": {"title": "First"}})
                self.plan([{"do": "hang"}, {}])
                self.assertIn(text, self.ralph("--ticket", "2"))
                self.assertEqual(self.subjects()[-1], "First (#2)")
                self.git("worktree", "remove", "--force", str(self.work))
                self.git("branch", "-D", "1-the-spec")

    def test_a_slow_review_uses_the_attempt_and_not_the_next_ones_time(self):
        self.config(limits={"iterationMinutes": 0.05}, commit=True)
        self.plan(review=[{"do": "hang"}] * 4 + [{}])
        self.assertIn("ran out of time during review", self.ralph("--ticket", "2"))
        self.assertEqual(self.subjects(), ["First (#2)"])

    def test_a_cli_that_does_not_work_stops_the_run_and_blames_no_ticket(self):
        self.plan([{"do": "crash"}])
        self.assertIn("codex failed twice: usage limit reached", self.ralph(code=1))
        self.assertNotIn("labels", self.github["issues"]["2"])
        self.plan()
        self.ralph()
        self.assertEqual(len(self.subjects()), 2)

    def test_a_review_that_is_not_run_stops_with_the_work_kept(self):
        self.plan(review=[{"do": "crash"}])
        for _ in range(4):  # more often than a ticket has attempts
            self.assertIn("review was not run", self.ralph(code=1))
        self.assertTrue(list(self.work.glob("file*.py")))
        self.plan()
        self.ralph()
        self.assertIn("uncommitted changes", self.calls("build")[0]["prompt"])

    def test_iteration_limit(self):
        self.config(limits={"attemptsPerTicket": 2, "iterationsPerTicket": 1}, commit=True)
        self.plan(review=[{"findings": [finding("a", "blocker")]}, {}, {}, {}])
        self.assertIn("limit of 2 iterations", self.ralph(code=1))
        self.assertEqual(self.subjects(), ["First (#2)"])
        self.plan()
        self.ralph()
        self.assertEqual(self.subjects(), ["First (#2)", "Second (#3)"])

    def test_interrupting_a_review_is_quick_and_costs_no_attempt(self):
        self.plan(review=[{"do": "hang"}])
        command = [sys.executable, str(SCRIPT), "run", "1", "--builder", "codex"]
        running = subprocess.Popen(command, cwd=self.repo, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while len(self.calls("review")) < 2:
            time.sleep(0.05)
        running.send_signal(signal.SIGTERM)
        self.assertEqual(running.wait(10), 130)
        state = json.loads((self.repo / ".git/dev-ralph/1/state.json").read_text())
        self.assertEqual(state["current"]["attempts"], 0)
        self.assertIn("#2 is unfinished", self.claim("claim", "2", code=1))
        marker = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.work)) / "dev-ralph-owner"
        marker.unlink()
        (self.work / "uncommitted").write_text("keep this")
        self.claim("resume-legacy", "1", cwd=self.work)
        self.assertEqual((self.work / "uncommitted").read_text(), "keep this")
        self.git("checkout", "--detach", cwd=self.work)
        self.git("worktree", "move", str(self.work), str(self.tmp / "moved"))
        (self.repo / ".git/dev-ralph/1/state.json").write_text("{")
        self.assertIn("#2 is unfinished", self.claim("claim", "2", "--resume", code=1))

    def test_interrupted_and_resumed_without_repeating(self):
        self.plan([{}, {"do": "hang"}])
        command = [sys.executable, str(SCRIPT), "run", "1", "--builder", "codex"]
        running = subprocess.Popen(command, cwd=self.repo, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while len(self.calls("build")) < 2:
            time.sleep(0.05)
        self.assertIn("another run", self.ralph(code=1))
        running.send_signal(signal.SIGTERM)
        self.assertEqual(running.wait(20), 130)
        shutil.rmtree(self.repo / ".git/dev-ralph")  # git alone is enough to know what is done
        self.git("clean", "-fdq", cwd=self.work)
        self.plan()
        self.ralph()
        self.assertEqual(self.subjects(), ["First (#2)", "Second (#3)"])
        self.assertEqual(len(self.calls("build")), 1)

    def test_a_ticket_is_tried_again_once_the_label_is_gone(self):
        self.issues({"2": {"title": "First"}})
        self.plan([{"outcome": {"status": "needs_human", "question": "Which?"}}])
        self.ralph(code=2)
        self.ralph(code=2)
        self.assertEqual(len(self.calls("build")), 1)
        self.issues({"2": {"title": "First"}})
        self.plan()
        self.ralph()
        self.assertEqual(self.subjects(), ["First (#2)"])

    def test_a_handover_that_github_missed_is_repeated(self):
        self.issues({"2": {"title": "First"}})
        self.plan([{"outcome": {"status": "needs_human", "question": "Which?"}}])
        (self.fake / "github-down").touch()
        self.assertIn("HTTP 502", self.ralph(code=1))
        (self.fake / "github-down").unlink()
        self.assertIn("pending handover", self.ralph("--ticket", "3", code=1))
        self.assertNotIn("said", self.github["issues"]["2"])
        self.ralph(code=2)
        self.assertEqual(len(self.calls("build")), 1)
        self.assertIn("Which?", self.github["issues"]["2"]["said"][0])

    def test_unresolved_findings_are_committed_but_listed(self):
        self.issues({"2": {"title": "First"}})
        self.plan(review=[{"findings": [finding(f"still odd {n}")]} for n in range(6)])
        self.ralph(code=2)
        self.assertIn("unresolved should-fix", self.github["pr"]["body"])

    def test_local_tracker(self):
        (self.repo / "docs/agents/issue-tracker.md").write_text("# Issue tracker: Local Markdown\n")
        issues = self.repo / ".scratch/cart/issues"
        issues.mkdir(parents=True)
        (issues.parent / "spec.md").write_text("# Cart\n\nSPEC")
        (issues / "01-add.md").write_text("# Add\n\nStatus: ready-for-agent\nBlocked by: 02\n")
        (issues / "02-base.md").write_text("# Base\n\nStatus: ready-for-agent\nBlocked by: none\n")
        (issues / "03-ask.md").write_text("# Ask\n\nStatus: ready-for-agent\nBlocked by: 01\n")
        self.plan([{}, {}, {"outcome": {"status": "needs_human", "question": "Which?"}}])
        result = subprocess.run([sys.executable, str(SCRIPT), "run", ".scratch/cart/", "--builder", "codex"], cwd=self.repo,
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        log = self.git("log", "--reverse", "--format=%s", "main..cart-cart")
        self.assertEqual(log.splitlines(), ["Base (cart-02)", "Add (cart-01)"])
        self.assertRegex((issues / "03-ask.md").read_text(), r"(?s)Status: ready-for-human.*## Comments.*Which\?")


class Dependencies(Ralph):
    INSTALL = {"install": "echo {packages} >> installed.txt"}

    def setUp(self):
        super().setUp()
        self.issues({"2": {"title": "First"}})
        self.plan([{"outcome": {"status": "needs_dependency", "dependencies": ["left-pad@^1.2", "@a/b"], "notes": "half done"}},
                   {"write": {"package.json": '{\n"left-pad": "1"\n}'}}])

    def test_installs_outside_the_agent_and_lists_it(self):
        (self.repo / ".gitignore").write_text(".env*\n")
        self.git("add", ".gitignore")
        self.config(dependencies=self.INSTALL, commit=True, worktree={
            "setup": "echo KEY > .env; mkdir -p node_modules/x; echo KEY > node_modules/x/.npmrc; ln .env notes.txt"})
        (self.repo / ".git/info/exclude").write_text("node_modules\nnotes.txt\n")
        self.ralph()
        install = next(c for c in self.lines("contained") if "installed.txt" in c["command"])
        self.assertIn("--share-net", install["args"])
        self.assertIn(str(self.work / ".env"), install["args"])
        self.assertIn(str(self.work / "node_modules/x/.npmrc"), install["args"])
        self.assertIn(str(self.work / "notes.txt"), install["args"])
        self.assertNotIn("gh-secret", json.dumps(install["env"]))
        self.assertFalse([c for c in self.lines("contained") if c["command"] == "true" and "--share-net" in c["args"]])
        self.assertIn("half done", self.calls("build")[1]["prompt"])
        self.assertIn('    "left-pad": "1"', self.github["pr"]["body"])
        self.assertEqual(self.git("show", "HEAD:installed.txt", cwd=self.work), "left-pad@^1.2 @a/b")
        self.assertNotIn("half done", self.github["pr"]["body"])  # that was for the next agent
        self.assertIn("Added `left-pad@^1.2`", self.github["pr"]["body"])
        self.assertIn("Dependencies: left-pad@^1.2, @a/b", self.git("log", "-1", "--format=%B", cwd=self.work))

    def test_goes_to_a_person_when_it_cannot_install_safely(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import ralph as ralph_mod
        for bad in ("--registry=http://evil", "git+https://evil/x", "me/repo"):
            self.assertIsNone(ralph_mod.PACKAGE.fullmatch(bad), bad)
        cases = [({}, ["left-pad"], "does not say how"), (self.INSTALL, ["--registry=http://evil"], "not a plain package name"),
                 ({"install": "echo {packages} no network; false"}, ["left-pad"], "installing failed")]
        for number, (config, packages, text) in enumerate(cases):
            with self.subTest(text):
                self.config(dependencies=config, limits={"ciFixRounds": number}, commit=True)
                self.issues({"2": {"title": "First"}})
                self.plan([{"outcome": {"status": "needs_dependency", "dependencies": packages}}])
                self.ralph("--ticket", "2", code=2)
                self.assertIn(text, self.github["issues"]["2"]["said"][0])


def _build_moving_base_template(root):
    _build_ralph_template(root)
    repo = root / "repo"
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, env=env, check=True, capture_output=True)
    (repo / "shared.py").write_text("old\n")
    git("add", "-A")
    git("commit", "-qm", "shared")
    git("push", "-q", "origin", "main")


class MovingBase(Ralph):
    """Other work is merged into main while a spec is being built."""
    TEMPLATE_KEY = "ralph_moving_base"
    TEMPLATE_BUILDER = staticmethod(_build_moving_base_template)

    def setUp(self):
        super().setUp()
        self.issues({"2": {"title": "First"}})

    def other_work(self, files, push=True, title="Other work"):
        """A commit on top of main, from another clone. Returns it."""
        clone = self.tmp / "clone"
        if not clone.exists():
            self.git("clone", "-q", str(self.tmp / "origin"), str(clone))
        for name, text in files.items():
            (clone / name).parent.mkdir(parents=True, exist_ok=True)
            (clone / name).write_text(text)
        self.git("add", "-Af", cwd=clone)
        self.git("commit", "-qm", title, cwd=clone)
        self.git("push", "-q", "origin", "HEAD:main" if push else "HEAD:refs/heads/later", cwd=clone)
        return self.git("rev-parse", "HEAD", cwd=clone)

    def test_continuation_does_not_report_previous_branch_merges(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "labels": ["ready-for-human"]}})
        self.built_then_moved({"other.py": "other"})
        self.ralph(code=2)
        self.assertIn("Merged in `main`", self.github["pr"]["body"])
        self.git("merge", "--ff-only", "origin/main")
        merged = self.squash_partial(self.work)
        self.issues({"2": {"title": "First", "state": "CLOSED", "merged_prs": [merged]}, "3": {"title": "Second"}})
        self.ralph()
        self.assertNotIn("Merged in `main`", self.github["pr"]["body"])
        self.assertNotIn("Except for merges", self.github["pr"]["body"])

    def built_then_moved(self, files, first=None, **later):
        """The ticket is built and then main moves, before the rest of the run."""
        self.plan([{"write": first or {"shared.py": "ours\n"}}])
        self.ralph("--ticket", "2")
        base = self.other_work(files)
        self.plan(**later)
        return base

    def show(self, name, at="HEAD"):
        return self.git("show", f"{at}:{name}", cwd=self.work)

    def parents(self):
        return self.git("log", "-1", "--format=%P", "HEAD", cwd=self.work).split()

    def pushed(self):
        return self.git("rev-parse", "1-the-spec", cwd=self.tmp / "origin")

    def test_merges_what_fits_before_the_cross_review_without_a_builder(self):
        base = self.built_then_moved({"other.py": "x\n"})
        self.assertIn("No conflicts", self.ralph())
        self.assertEqual(self.calls("build"), [])
        self.assertEqual(self.parents()[1], base)
        self.assertEqual((self.show("other.py"), self.show("shared.py")), ("x", "ours"))
        self.assertNotIn("other.py", self.calls("cross")[0]["prompt"])  # it is not part of this change
        self.assertEqual(self.pushed(), self.git("rev-parse", "HEAD", cwd=self.work))
        body = self.github["pr"]["body"]
        self.assertIn(f"Merged in `main` at {base[:9]}: no conflicts", body)
        self.assertNotIn("Not made by ralph", body)
        self.assertIn("Except for merges without conflicts, every commit", body)
        self.assertIn("## Needs you\n\nNothing.", body)

    def test_a_builder_resolves_a_conflict_and_only_that_is_reviewed(self):
        base = self.built_then_moved({"shared.py": "theirs\n", "other.py": "UNRELATED\n"}, build=[{"write": {"shared.py": "both\n"}}])
        self.ralph()
        prompt = self.calls("build")[0]["prompt"]
        for text in ("CONFLICT (content): Merge conflict in shared.py", "- Other work", "SPEC TEXT", f">>>>>>> {base}"):
            self.assertIn(text, prompt)
        self.assertEqual(len(self.calls("review")), 2)
        for review in self.calls("review"):
            self.assertIn("+both", review["diff"])
            self.assertNotIn("UNRELATED", review["diff"])
        self.assertEqual(self.show("shared.py"), "both")
        self.assertEqual(self.subjects()[-1], "Merge main into this branch")
        self.assertEqual(len(self.parents()), 2)
        self.assertNotIn("Unfinished", self.git("log", "--format=%B", "-3", cwd=self.work))
        self.assertIn("conflicts in `shared.py` resolved by the builder", self.github["pr"]["body"])

    def test_markers_that_are_left_go_back(self):
        self.built_then_moved({"shared.py": "theirs\n"}, build=[{"write": {"new.py": "x"}}, {"write": {"shared.py": "both\n"}}])
        self.ralph()
        self.assertIn("still conflict markers in:\nshared.py", self.calls("build")[1]["prompt"])
        self.assertEqual(self.show("shared.py"), "both")

    def test_checks_that_fail_after_the_merge_go_to_a_builder(self):
        self.config(["! (test -f a.py && test -f b.py && ! test -f glue.py)"], commit=True)
        self.built_then_moved({"b.py": "x"}, first={"a.py": "x"}, build=[{"write": {"glue.py": "x"}}])
        self.ralph()
        self.assertIn("This fails with the merge", self.calls("build")[0]["prompt"])
        self.assertEqual((self.show("glue.py"), len(self.parents())), ("x", 2))
        self.assertIn("made the checks pass again", self.github["pr"]["body"])

    def test_the_checks_that_come_with_the_merge_are_used(self):
        config = json.dumps({"checks": ["echo NEW CHECK"]})
        self.built_then_moved({"docs/agents/factory.json": config})
        self.ralph()
        self.assertIn("echo NEW CHECK", [c["command"] for c in self.lines("contained")])

    def test_a_conflict_nobody_resolves_leaves_the_branch_as_it_was(self):
        base = self.built_then_moved({"shared.py": "theirs\n"}, build=[{"write": {"shared.py": "half\n"}, "outcome": {
            "status": "needs_human", "question": "Which one?"}}])
        before = self.git("rev-parse", "HEAD", cwd=self.work)
        github = self.github
        (self.fake / "github.json").write_text(json.dumps({**github, "mergeable": ["CONFLICTING"]}))
        self.ralph(code=2)
        self.assertEqual((self.pushed(), self.git("rev-parse", "HEAD", cwd=self.work)), (before, before))
        self.assertEqual(self.git("status", "--porcelain", cwd=self.work), "")
        self.assertEqual(self.git("show", "ralph-unfinished/merge-1:shared.py"), "half")
        self.assertEqual(len(self.calls("build")), 1)  # not tried again for the same main
        body = self.github["pr"]["body"]
        needs = body.split("## Needs you")[1].split("\n## ")[0]
        self.assertIn("This branch conflicts with `main` in shared.py. Which one?", needs)
        self.assertIn("CI not run: the pull request conflicts with `main`", needs)
        self.assertNotIn("has no checks", body)
        self.assertNotIn(base[:9], body)
        self.plan([{"write": {"shared.py": "both\n"}}])  # the next run tries again
        (self.fake / "github.json").write_text(json.dumps({**self.github, "mergeable": ["MERGEABLE"]}))
        self.ralph()
        self.assertEqual(self.show("shared.py", self.pushed()), "both")
        self.assertNotIn("conflicts with", self.github["pr"]["body"])

    def test_a_conflict_while_waiting_for_ci(self):
        later = self.other_work({"shared.py": "theirs\n"}, push=False)
        self.issues({"2": {"title": "First"}}, ci=["pass"], moves=[later], mergeable=["CONFLICTING", "UNKNOWN", "MERGEABLE"])
        self.plan([{"write": {"shared.py": "ours\n"}}, {"write": {"shared.py": "both\n"}}])
        self.assertIn("The pull request conflicts with main", self.ralph())
        self.assertEqual(self.show("shared.py", self.pushed()), "both")
        self.assertEqual(len(self.calls("cross")), 1)
        body = self.github["pr"]["body"]
        self.assertIn("CI: passed", body)
        self.assertIn("came after that review", body)

    def test_a_main_that_keeps_moving_is_followed_a_few_times(self):
        moves = [self.other_work({f"other{n}.py": "x"}, push=False) for n in range(5)]
        self.issues({"2": {"title": "First"}}, moves=moves, mergeable=["CONFLICTING"])
        self.ralph(code=2)
        self.assertEqual(self.subjects().count("Merge main into this branch"), 3)
        self.assertIn("CI not run: the pull request conflicts with `main`", self.github["pr"]["body"])

    def test_a_late_answer_from_github_is_not_taken_for_a_conflict(self):
        self.issues({"2": {"title": "First"}}, ci=["pass"], mergeable=["CONFLICTING", "CONFLICTING", "MERGEABLE"])
        self.ralph()
        self.assertEqual(self.subjects(), ["First (#2)"])

    def test_conflicts_in_protected_files_need_a_person(self):
        self.other_work({".github/workflows/ci.yml": "old\n"})
        self.git("pull", "-q", "origin", "main")
        self.git("worktree", "add", "-q", "-b", "1-the-spec", str(self.work), "main")
        (self.work / ".github/workflows/ci.yml").write_text("ours\n")
        self.git("commit", "-qam", "First\n\nRalph-Ticket: 2", cwd=self.work)
        self.other_work({".github/workflows/ci.yml": "theirs\n"})
        self.ralph(code=2)
        self.assertEqual(self.calls("build"), [])
        self.assertIn("only a person may change", self.github["pr"]["body"])

    def test_an_interrupted_merge_goes_on_and_nothing_half_merged_is_pushed(self):
        self.built_then_moved({"shared.py": "theirs\n"}, build=[{"do": "crash"}])
        self.assertIn("codex failed twice", self.ralph(code=1))
        self.assertIn("<<<<<<<", self.show("shared.py"))
        self.assertNotIn("pr", self.github)
        self.assertEqual(self.git("branch", "--list", "1-*", cwd=self.tmp / "origin"), "")
        self.plan([{"write": {"shared.py": "both\n"}}])
        self.ralph()
        self.assertEqual((self.show("shared.py", self.pushed()), len(self.parents())), ("both", 2))
        self.assertEqual(self.subjects().count("Merge main into this branch"), 1)

    def test_a_half_merge_without_its_record_is_not_built_on(self):
        self.built_then_moved({"shared.py": "theirs\n"}, build=[{"do": "crash"}])
        self.ralph(code=1)
        (self.repo / ".git/dev-ralph/1/state.json").unlink()
        self.assertIn("unfinished merge", self.ralph(code=1))
        self.assertNotIn("pr", self.github)

    def test_a_merge_that_was_just_finished_is_not_repeated(self):
        self.built_then_moved({"other.py": "x"}, cross=[{"do": "crash"}])
        self.ralph(code=2)
        path = self.repo / ".git/dev-ralph/1/state.json"
        state = json.loads(path.read_text())
        merge = state["merges"].pop()  # as if it was killed right after the commit
        merge.pop("built")
        state["finish"] = {"updating": True}
        state["current"] = {"id": "merge-1", "attempts": 0, "installs": 0, "packages": [], "history": [], "notes": [], "summary": "", "feedback": "",
                            "ledger": {"rounds": 0, "findings": []}, "item": {
                                "id": "merge-1", "title": "Merge main into this branch", "fix": True, "findings": [], "body": "", "merge": merge}}
        path.write_text(json.dumps(state))
        self.plan()
        self.ralph()
        self.assertEqual(self.subjects().count("Merge main into this branch"), 1)
        self.assertIn("Merged in `main`", self.github["pr"]["body"])

    def test_a_deleted_file_may_stay_as_git_left_it(self):
        self.plan([{"write": {"a.py": "x"}}])
        self.ralph("--ticket", "2")
        self.git("rm", "-q", "shared.py", cwd=self.work)
        self.git("commit", "-q", "--amend", "-m", "First\n\nRalph-Ticket: 2", cwd=self.work)
        self.other_work({"shared.py": "theirs\n"})
        self.plan([{"write": {}, "outcome": {"notes": "KEPT THEIRS"}}])
        self.assertIn("Needs you: code-review: ", self.ralph(code=2))  # nobody reviewed the commit as it was amended
        self.assertEqual((self.show("shared.py"), len(self.calls("build"))), ("theirs", 1))
        self.assertEqual([("kept everything as git merged it" in c["diff"], "+theirs" in c["diff"]) for c in self.calls("review")], [(True, True)] * 2)
        self.assertIn("KEPT THEIRS", self.calls("notes")[0]["prompt"])

    def test_inner_markers_count_but_not_what_a_side_has_itself(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import ralph as ralph_mod
        dummy = type("Dummy", (), {"work": self.repo})()
        for start, ours, theirs in (("old\n", "ours\n", "Title\n=======\ntheirs\n"),
                                    ("Title\n=======\nold\n", "Title\n=======\nours\n", "Title\n=======\ntheirs\n")):
            with self.subTest(start=start):
                self.git("checkout", "-q", "main")
                (self.repo / "shared.py").write_text(start)
                self.git("commit", "--allow-empty", "-qam", "start")
                self.git("checkout", "-qB", "ours")
                (self.repo / "shared.py").write_text(ours)
                self.git("commit", "-qam", "ours")
                before = self.git("rev-parse", "HEAD")
                self.git("checkout", "-q", "main")
                (self.repo / "shared.py").write_text(theirs)
                self.git("commit", "-qam", "theirs")
                base = self.git("rev-parse", "HEAD")
                item = {"merge": {"before": before, "base": base, "conflicts": ["shared.py"]}}
                for text, expected in (("Title\n=======\nours\n||||||| 1234567\ntheirs\n", True),
                                       ("Title\n=======\nours\n=======\ntheirs\n", True),
                                       ("Title\n=======\nboth\n", False)):
                    (self.repo / "shared.py").write_text(text)
                    self.git("add", "shared.py")
                    self.assertEqual(bool(ralph_mod.Ralph.left_markers(dummy, item)), expected, text)

    def test_ignored_files_are_never_lost(self):
        (self.repo / ".gitignore").write_text("local.json\n.env\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "ignore")
        self.git("push", "-q", "origin", "main")
        for files, why in (({".gitignore": ".env\n"}, "no longer ignores local.json"),
                           ({".gitignore": "local.json\n.env\n#\n", "local.json/x": "theirs"}, "now has local.json/x"),):
            with self.subTest(why):
                self.built_then_moved(files) if not self.work.exists() else self.other_work(files)
                (self.work / "local.json").write_text("MINE")
                self.ralph(code=2)
                self.assertIn(why, self.github["pr"]["body"])
                self.assertEqual((self.work / "local.json").read_text(), "MINE")
                self.assertEqual(self.git("status", "--porcelain", cwd=self.work), "")

    def test_files_that_are_no_longer_ignored_survive_a_kill_too(self):
        (self.repo / ".gitignore").write_text("local.json\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "ignore")
        self.git("push", "-q", "origin", "main")
        self.built_then_moved({".gitignore": "", "shared.py": "theirs\n"}, build=[{"do": "crash"}])
        self.ralph(code=1)
        path = self.repo / ".git/dev-ralph/1/state.json"
        state = json.loads(path.read_text())
        del state["current"]["item"]["merge"]["placed"]  # as if it was killed right after putting the merge there
        path.write_text(json.dumps(state))
        (self.work / "local.json").write_text("MINE")
        self.plan()
        self.ralph(code=2)
        self.assertEqual(self.calls("build"), [])
        self.assertEqual((self.work / "local.json").read_text(), "MINE")
        self.assertRegex(self.github["pr"]["body"], r"git no longer ignores .*local\.json")

    def test_packages_a_builder_wrote_are_reviewed_before_they_are_installed(self):
        self.config(worktree={"setup": "echo SETUP"}, commit=True)
        self.built_then_moved({"package.json": '{"a": 1}\n'}, first={"package.json": '{"b": 1}\n'},
                              build=[{"write": {"package.json": "EVIL"}}], review=[{"findings": [finding("steals", "blocker")]}])
        before = len(self.lines("contained"))
        self.ralph(code=2)
        during = [c["command"] for c in self.lines("contained")[before:]]
        self.assertEqual(len(self.calls("build")), 3)
        self.assertEqual(during.count("echo SETUP"), 0)

    def test_going_back_uses_the_old_setup_and_is_reported_even_if_that_fails(self):
        self.config(worktree={"setup": "test ! -f fail"}, commit=True)
        config = json.dumps({"checks": ["true"], "worktree": {"setup": "test -f new.txt"}})
        self.built_then_moved({"docs/agents/factory.json": config, "new.txt": "x", "package.json": "{}", "shared.py": "theirs\n"},
                              build=[{"outcome": {"status": "needs_human", "question": "Which?"}}])
        self.ralph(code=2)
        body = self.github["pr"]["body"]
        self.assertIn("conflicts with `main` in shared.py", body)
        self.assertNotIn("failed too", body)

    def test_an_origin_that_does_not_answer_is_not_taken_for_a_local_branch(self):
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.git("remote", "set-url", "origin", str(self.tmp / "gone"))
        self.assertIn("could not be asked", self.ralph("--base", "main", code=1))

    def test_a_broken_setup_does_not_keep_an_interrupted_merge_from_going_on(self):
        self.config(worktree={"setup": "test ! -f package.json || python3 -m json.tool package.json"}, commit=True)
        self.built_then_moved({"package.json": "BROKEN"}, build=[{"do": "crash"}])
        self.ralph(code=1)
        self.plan([{"write": {"package.json": "{}"}}])
        self.ralph()
        self.assertEqual(self.show("package.json", self.pushed()), "{}")

    def test_conflicting_packages_are_installed_after_they_are_resolved(self):
        self.config(["true"], worktree={"setup": "test ! -f package.json || python3 -m json.tool package.json"}, commit=True)
        self.built_then_moved({"package.json": '{"a": 1}\n'}, first={"package.json": '{"b": 1}\n'}, build=[
            {"write": {"package.json": '{"a": 1 "b": 1}\n'}}, {"write": {"package.json": '{"a": 1, "b": 1}\n'}}])
        self.ralph()
        self.assertIn("do not ask for packages that either side already lists", self.calls("build")[0]["prompt"])
        self.assertIn("worktree.setup failed", self.calls("build")[1]["prompt"])  # the first answer was not valid
        self.assertEqual(json.loads(self.show("package.json")), {"a": 1, "b": 1})

    def test_a_commit_on_top_of_an_unfinished_merge_is_not_taken_for_a_finished_one(self):
        self.built_then_moved({"shared.py": "theirs\n"}, build=[{"do": "crash"}])
        self.ralph(code=1)
        (self.work / "mine.py").write_text("x")
        self.git("add", "-A", cwd=self.work)
        self.git("commit", "-qm", "Mine", cwd=self.work)
        self.assertIn("something was committed after it", self.ralph(code=1))
        self.assertNotIn("pr", self.github)

    def test_a_local_base_branch_follows_the_one_on_github(self):
        base = self.built_then_moved({"other.py": "x"})
        self.assertNotEqual(self.git("rev-parse", "main"), base)
        self.git("config", "remote.origin.fetch", "+refs/heads/none:refs/remotes/origin/none")  # as in a clone of one branch
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.ralph("--base", "main")
        self.assertEqual(self.parents()[1], base)
        self.assertNotIn("Not made by ralph", self.github["pr"]["body"])

    def test_no_answer_about_conflicts_is_not_reported_as_no_checks(self):
        (self.fake / "github.json").write_text(json.dumps({**self.github, "mergeable": ["UNKNOWN"]}))
        self.ralph(code=2)
        self.assertIn("CI unknown: there are no checks, and GitHub did not say", self.github["pr"]["body"])

    def test_a_known_conflict_is_the_reason_even_if_github_does_not_say(self):
        self.built_then_moved({"shared.py": "theirs\n"}, build=[{"outcome": {"status": "needs_human", "question": "Which?"}}])
        (self.fake / "github.json").write_text(json.dumps({**self.github, "mergeable": ["UNKNOWN"]}))
        self.ralph(code=2)
        self.assertIn("CI not run: the pull request conflicts with `main`", self.github["pr"]["body"])

    def test_a_progress_note_of_their_own_in_main_is_left_alone(self):
        self.built_then_moved({".ralph-progress.md": "theirs", "shared.py": "theirs\n"})
        self.ralph(code=2)
        self.assertEqual(self.calls("build"), [])
        self.assertIn("rename it there", self.github["pr"]["body"])

    def test_installs_again_if_packages_changed(self):
        self.config(worktree={"setup": "echo SETUP"}, commit=True)
        self.built_then_moved({"package.json": "{}"})
        self.git("rm", "-q", "package.json", cwd=self.tmp / "clone")
        self.git("commit", "-qm", "Remove", cwd=self.tmp / "clone")
        self.git("push", "-q", "origin", "HEAD:refs/heads/later", cwd=self.tmp / "clone")
        removed = self.git("rev-parse", "HEAD", cwd=self.tmp / "clone")
        self.issues({"2": {"title": "First"}}, moves=[removed], mergeable=["CONFLICTING", "MERGEABLE"])
        self.ralph()
        self.assertEqual([c["command"] for c in self.lines("contained")].count("echo SETUP"), 3)


class Finishing(Ralph):
    def setUp(self):
        super().setUp()
        self.issues({"2": {"title": "First"}})

    def test_cross_review_findings_are_fixed_or_left_for_a_person(self):
        self.plan([{}, {"outcome": {"disputes": [{"id": "F2", "evidence": "spec says so"}, {"id": "F3", "evidence": "tested"}]}}],
                  cross=[{"findings": [finding("one"), finding("two", "blocker"), finding("three"), finding("tiny", "minor")]}, {}])
        self.ralph(code=2)
        self.assertEqual(self.subjects(), ["First (#2)", "Address cross-review findings, round 1"])
        body = self.github["pr"]["body"]
        self.assertRegex(body, r"Cross-review F2 \(blocker, escalated\).*two Note: spec says so")
        self.assertIn("The builder rejected: three Evidence: tested", body)
        self.assertIn("tiny", body)
        self.assertIn("2 round(s)", body)
        self.assertRegex(self.status(), r"Address cross-review findings, round 1: 1 attempt\(s\)\n  Run 1: 0 min")

    def test_later_tickets_are_known_to_the_builder_and_the_reviewers(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "SECOND", "blockers": [2]}, "4": {"title": "STUCK", "labels": ["ready-for-human"]},
                     "5": {"title": "BEHIND IT", "blockers": [4]}})
        self.ralph(code=2)
        builds = [c["prompt"] for c in self.calls("build")]
        for prompt in (builds[0], self.calls("review")[0]["prompt"]):
            self.assertIn("built next", prompt)
            self.assertIn("- SECOND", prompt)
            self.assertNotIn("STUCK", prompt)
            self.assertNotIn("BEHIND IT", prompt)
        self.assertNotIn("built next", builds[1])

    def test_notes_and_minor_findings_are_checked_at_the_end(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "blockers": [2]}})
        steps = {"build": [{"outcome": {"notes": "- NOT THERE YET\n- KEEP ME"}}], "review": [{"findings": [finding("OLD", "minor"), finding("STILL", "minor")]}, {}]}
        self.plan(**steps, notes=[{"notes": ["KEPT"], "outdated": ["M1", "M9"]}])
        self.ralph()
        body = self.github["pr"]["body"]
        self.assertIn("NOT THERE YET", self.calls("notes")[0]["prompt"])
        self.assertIn("- KEPT", body)
        self.assertIn("STILL", body)
        for text in ("NOT THERE YET", "OLD"):
            self.assertNotIn(text, body)

    def test_all_notes_stay_if_they_cannot_be_checked(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "blockers": [2]}})
        self.plan([{"outcome": {"notes": "- NOT THERE YET\n- KEEP ME"}}, {}], notes=[{"do": "crash"}])
        self.ralph()
        body = self.github["pr"]["body"]
        self.assertIn("### First\n\n- NOT THERE YET\n- KEEP ME", body)
        self.assertIn("later parts may have changed it", body)

    def test_notes_checked_before_a_ci_fix_do_not_hide_what_it_added(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "blockers": [2]}}, ci=["fail", "pass"])
        self.plan([{"outcome": {"notes": "EARLY"}}, {}, {"outcome": {"notes": "FROM THE CI FIX"}}],
                  notes=[{"notes": ["CHECKED"]}, {"do": "crash"}])
        self.ralph()
        body = self.github["pr"]["body"]
        self.assertIn("FROM THE CI FIX", body)
        self.assertIn("EARLY", body)

    def test_migrations_and_screens_are_for_a_person_to_check(self):
        self.plan([{"write": {"db/migrations/1_add.sql": "x", "db/migrations/meta/1.json": "{}", "app/page.tsx": "x",
                              "app/page.test.tsx": "x", "a`#9 <!-- ralph:end -->.html": "x", "yarn.lock": "small"}}])
        self.assertIn("Before merging: This changes the database", self.ralph())
        body = self.github["pr"]["body"]
        self.assertEqual(body.count("<!-- ralph:end -->"), 1)
        self.assertNotIn("a`#9", body)
        self.assertIn("yarn.lock", self.calls("cross")[0]["prompt"])
        needs = body.split("## Needs you")[1].split("\n## ")[0]
        self.assertIn("merging: `db/migrations/1_add.sql`\n", needs)
        self.assertIn("`app/page.tsx`", needs)
        self.assertNotIn("Nothing.", needs)

    def test_cross_review_that_is_not_run_is_said_so(self):
        self.plan(cross=[{"do": "crash"}])
        self.ralph(code=2)
        self.assertIn("The cross-review was not run: claude failed", self.github["pr"]["body"])

    def test_ci_failure_is_fixed(self):
        self.issues({"2": {"title": "First"}}, ci=["pending", "fail", "pending", "pass"])
        self.ralph()
        self.assertIn("CI LOG for 55", self.calls("build")[1]["prompt"])
        self.assertEqual(self.subjects(), ["First (#2)", "Fix failing CI, round 1"])
        self.assertIn("CI: passed", self.github["pr"]["body"])
        self.assertIn("came after that review", self.github["pr"]["body"])

    def test_everyone_working_on_a_fix_knows_what_it_is_for(self):
        self.issues({"2": {"title": "First"}}, ci=["fail", "pass"])
        self.plan([], [{}, {}, {}, {}, {"findings": [finding("odd")]}, {}], [{"findings": [finding("lost update")]}, {}])
        self.ralph()
        self.assertEqual(self.subjects(), ["First (#2)", "Address cross-review findings, round 1", "Fix failing CI, round 1"])
        # The standards reviewer judges the diff against the repo's rules only, and is not given the ticket.
        builds = [c["prompt"] for c in self.calls("build")]
        reviews = [c["prompt"] for c in self.calls("review") if "Ticket fix-" in c["prompt"]]
        self.assertEqual((len(builds), len(reviews)), (4, 3))  # the CI fix took two attempts
        for prompt in (builds[1], reviews[0]):
            self.assertIn("lost update", prompt)
        for prompt in builds[2:] + reviews[1:]:
            self.assertIn("CI LOG for 55", prompt)

    def test_ci_gets_two_rounds(self):
        self.issues({"2": {"title": "First"}}, ci=["fail"])
        self.ralph(code=2)
        self.assertEqual(len(self.subjects()), 3)
        self.assertIn("CI failed: test", self.github["pr"]["body"])
        self.ralph(code=2)
        self.assertEqual(len(self.subjects()), 3)  # not two more

    def test_a_fix_that_changes_nothing_does_not_count(self):
        self.plan([{}, {"write": {}}], cross=[{"findings": [finding("lost data", "blocker")]}, {}])
        self.ralph(code=2)
        self.assertEqual(self.subjects(), ["First (#2)"])
        self.assertIn("(blocker, escalated)", self.github["pr"]["body"])
        self.assertIn("lost data", self.github["pr"]["body"])

    def test_an_interrupted_cross_review_goes_on_where_it_was(self):
        self.plan([{}, {"do": "crash"}], cross=[{"findings": [finding("one"), finding("two", "blocker")]}])
        self.ralph(code=1)
        self.plan([{"outcome": {"disputes": [{"id": "F2", "evidence": "tested"}]}}])
        self.ralph(code=2)
        self.assertEqual(len(self.calls("cross")), 1)
        self.assertIn("2 round(s)", self.github["pr"]["body"])
        self.assertRegex(self.github["pr"]["body"], r"Cross-review F2 \(blocker, escalated\)")

    def test_a_pull_request_taken_over_during_ci_is_left_alone(self):
        self.issues({"2": {"title": "First"}}, ci=["fail"], taken=True)
        self.assertIn("someone is using it", self.ralph(code=1))
        self.assertEqual(self.git("log", "--format=%s", "main..1-the-spec", cwd=self.tmp / "origin"), "First (#2)")

    def test_a_long_description_keeps_what_matters(self):
        self.plan([{"outcome": {"summary": "long " * 20000}}], review=[{"findings": [finding(f"odd {n}")]} for n in range(6)])
        self.ralph(code=2)
        body = self.github["pr"]["body"]
        self.assertLess(len(body), 65000)
        for text in ("too long for GitHub", "Closes #2", "unresolved should-fix"):
            self.assertIn(text, body)

    def test_a_blocker_disputed_in_a_follow_up_fix_is_reported(self):
        self.issues({"2": {"title": "First"}}, ci=["fail", "pass"])
        self.plan([{}, {}, {"write": {"b.py": "x"}, "outcome": {"disputes": [{"id": "F1", "evidence": "tested"}]}}],
                  [{}, {}, {"findings": [finding("data loss", "blocker")]}, {}])
        self.ralph(code=2)
        self.assertIn("escalated blocker", self.github["pr"]["body"])
        self.assertIn("data loss", self.github["pr"]["body"])

    def test_new_findings_never_reuse_the_id_of_a_cross_review_finding(self):
        self.plan([{}, {}, {"outcome": {"disputes": [{"id": "F3", "evidence": "tested"}]}}],
                  [{}, {}, {"findings": [finding("new one")]}, {}],
                  [{"findings": [finding("tiny", "minor"), finding("real")]}, {}])
        self.ralph()
        self.assertIn("F3 (should-fix)", self.calls("build")[2]["prompt"])
        self.assertIn("The builder rejected: new one", self.github["pr"]["body"])
        self.assertNotIn("rejected: real", self.github["pr"]["body"])

    def test_an_interrupted_ci_fix_is_continued(self):
        self.issues({"2": {"title": "First"}}, ci=["fail", "pass"])
        self.plan([{}, {"do": "crash"}])
        self.assertIn("codex failed twice", self.ralph(code=1))
        self.plan()
        self.ralph()
        self.assertIn("CI LOG for 55", self.calls("build")[0]["prompt"])
        self.assertEqual(self.subjects(), ["First (#2)", "Fix failing CI, round 1"])
        self.assertEqual(self.calls("cross"), [])

    def test_a_pull_request_in_use_is_left_alone(self):
        for change in ({"isDraft": False}, {"baseRefName": "other"}):
            pr = {"number": 7, "url": "u", "body": "theirs", "isDraft": True, "baseRefName": "main", **change}
            self.issues({"2": {"title": "First"}}, pr=pr)
            self.assertIn("Nothing was pushed", self.ralph(code=1))
            self.assertEqual(self.github["pr"]["body"], "theirs")
        self.assertEqual(self.git("branch", "--list", "1-*", cwd=self.tmp / "origin"), "")

    def test_ci_that_cannot_be_read_is_not_taken_for_none(self):
        self.issues({"2": {"title": "First"}}, ci=["error"])
        self.ralph(code=2)
        self.assertIn("CI unknown", self.github["pr"]["body"])

    def test_a_second_run_updates_the_same_pull_request_and_keeps_your_text(self):
        self.ralph()
        github = self.github
        github["pr"]["body"] = "My words\n\n" + github["pr"]["body"]
        github["issues"]["3"] = {"title": "Second"}
        github["issues"]["1"]["tickets"].append(3)
        (self.fake / "github.json").write_text(json.dumps(github))
        self.ralph()
        body = self.github["pr"]["body"]
        self.assertTrue(body.startswith("My words"))
        self.assertEqual((body.count("ralph:start"), body.count("Closes #2"), body.count("Closes #3")), (1, 1, 1))
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.lines("gh-log")), 1)


class Scratch(Ralph):
    """A run without the factory uses the folder that was chosen for it, too."""

    def setUp(self):
        super().setUp()
        self.issues({"2": {"title": "First"}})
        self.scratch = self.tmp / "disk"
        (self.scratch / "unrelated").mkdir(parents=True)
        (self.scratch / "unrelated/keep").write_text("mine")
        self.env["DEV_FACTORY_SCRATCH"] = str(self.scratch)

    def only_unrelated_is_left(self):
        self.assertEqual([p.name for p in self.scratch.iterdir()], ["unrelated"])
        self.assertEqual((self.scratch / "unrelated/keep").read_text(), "mine")

    def test_builders_and_checks_write_to_a_folder_that_goes_with_the_run(self):
        self.config(["mkdir $TMPDIR/cluster && touch $TMPDIR/cluster/PG_VERSION"], commit=True)
        self.ralph()
        checks = self.lines("contained")
        self.assertTrue(checks)
        places = [Path(call["env"]["TMPDIR"]) for call in checks + self.calls("build")]
        self.assertEqual({p.parent.parent for p in places}, {self.scratch})
        self.assertEqual(len({p.parent for p in places}), 1)
        self.assertEqual(len(set(places)), len(places))
        for check in checks:  # inside, it is still the usual /tmp
            args = check["args"]
            self.assertEqual(args[args.index("/tmp") - 2:args.index("/tmp")], ["--bind", check["env"]["TMPDIR"]])
        self.only_unrelated_is_left()

    def test_interrupting_a_run_removes_its_folder(self):
        for role in ("build", "review"):
            with self.subTest(role):
                self.plan(**{role: [{"do": "hang"}]})
                running = subprocess.Popen([sys.executable, str(SCRIPT), "run", "1", "--builder", "codex"], cwd=self.repo, env=self.env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(running.wait)
                self.addCleanup(running.kill)
                end = time.monotonic() + 30
                while not self.calls(role) and time.monotonic() < end:
                    time.sleep(0.05)
                self.assertEqual(len(list(self.scratch.iterdir())), 2)
                running.send_signal(signal.SIGTERM)
                self.assertEqual(running.wait(20), 130)
                self.only_unrelated_is_left()

    def test_a_folder_that_cannot_be_used_stops_the_run(self):
        self.env["DEV_FACTORY_SCRATCH"] = str(self.tmp / "missing")
        command = [sys.executable, str(SCRIPT), "run", "1", "--builder", "codex"]  # as a program of its own, not as a module
        run = subprocess.run(command, cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stderr),
                         (1, f"ralph: DEV_FACTORY_SCRATCH={self.tmp}/missing cannot be used: it is not a folder that exists\n"))
        self.assertEqual(self.calls("build"), [])


if __name__ == "__main__":
    unittest.main()
