"""Runs ralph.py with fake `claude`, `codex`, `gh` and `bwrap` commands. No model is called."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills/ralph/scripts/ralph.py"
REVIEWERS = (ROOT / "skills/setup/templates/reviewers.md").read_text()

# The fakes find their data next to themselves, because agents get a cleaned environment.
AGENT = r'''#!/usr/bin/env python3
import fcntl, json, os, sys, time
from pathlib import Path
cli, args, fake = Path(sys.argv[0]).name, sys.argv[1:], Path(sys.argv[0]).resolve().parent.parent / "fake"
if args[:2] in (["auth", "status"], ["login", "status"]):
    sys.exit(0)
if args[0] == "sandbox" or "Run exactly this command" in args[-1]:
    if "probe.py" in " ".join(args) and not (fake / f"no-{cli}-sandbox").exists():
        Path("result").write_text("blocked blocked blocked blocked")
    sys.exit(0)
prompt = sys.stdin.read()
schema = args[args.index("--json-schema") + 1] if cli == "claude" else Path(args[args.index("--output-schema") + 1]).read_text()
role = "notes" if '"outdated"' in schema else "build" if "needs_dependency" in schema else "cross" if "Review this code change before" in prompt else "review"
with open(fake / "log", "a+") as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    log.seek(0)
    count = sum(json.loads(line)["role"] == role for line in log)
    log.write(json.dumps({"role": role, "cli": cli, "args": args, "prompt": prompt, "env": dict(os.environ), "cwd": os.getcwd()}) + "\n")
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
if step.get("do") == "hang":
    time.sleep(60)
if step.get("do") == "crash":
    print("usage limit reached", file=sys.stderr)
    sys.exit(1)
if cli == "claude":
    for used in step.get("context", []):
        print(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": used - 1}}}))
    print(json.dumps({"type": "result", "is_error": False, "structured_output": answer, "modelUsage": {"claude-opus-5": {"outputTokens": 1, "contextWindow": 1000000}}}))
else:
    print("model: gpt-x", file=sys.stderr)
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
if verb == ["issue", "view"]:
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
    print(json.dumps([db["pr"]] if db.get("pr") else []))
elif verb == ["pr", "create"]:
    assert "--draft" in args
    db["pr"] = {"number": 7, "url": "https://github.com/o/r/pull/7", "body": sys.stdin.read(), "baseRefName": option("--base"), "isDraft": True}
    print(db["pr"]["url"])
elif verb == ["pr", "edit"]:
    db["pr"]["body"] = sys.stdin.read()
elif verb == ["pr", "view"]:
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
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    print(json.dumps({"headRefOid": head, "statusCheckRollup": checks}))
elif verb == ["run", "view"]:
    print("CI LOG for", args[2])
path.write_text(json.dumps(db))
'''


def finding(problem="broken", severity="should-fix", **more):
    return {"severity": severity, "problem": problem, **more}


class Ralph(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo, self.fake, self.tools = self.tmp / "repo", self.tmp / "fake", self.tmp / "bin"
        home = self.tmp / "home"
        for d in (self.repo, self.fake, self.tools, home):
            d.mkdir()
        for name, body in {"claude": AGENT, "codex": AGENT, "bwrap": BWRAP, "gh": GH}.items():
            (self.tools / name).write_text(body)
            (self.tools / name).chmod(0o755)
        self.env = {"PATH": f"{self.tools}:{os.environ['PATH']}", "HOME": str(home), "DEV_RALPH_POLL": "0.01",
                    "GH_TOKEN": "gh-secret", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        self.git("init", "-q", "-b", "main")
        self.config()
        (self.repo / "docs/agents/reviewers.md").write_text(REVIEWERS.replace("@CONSENT@", "yes"))
        self.git("add", "-A")
        self.git("commit", "-qm", "start")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.tmp / "origin")], check=True)
        self.git("remote", "add", "origin", str(self.tmp / "origin"))
        self.git("push", "-q", "origin", "main")
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "blockers": [2]}})
        self.plan()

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
        result = subprocess.run([sys.executable, str(SCRIPT), "run", "1", "--builder", "codex", *args], cwd=self.repo, env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def status(self):
        return subprocess.run([sys.executable, str(SCRIPT), "status", "1"], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True).stdout

    def lines(self, name):
        path = self.fake / name
        # A line without its end is still being written.
        return [json.loads(line) for line in path.read_text().splitlines(True) if line.endswith("\n")] if path.exists() else []

    def calls(self, role):
        return [c for c in self.lines("log") if c["role"] == role]

    @property
    def github(self):
        return json.loads((self.fake / "github.json").read_text())

    @property
    def work(self):
        return self.tmp / "repo-worktrees/1-the-spec"

    def subjects(self):
        return self.git("log", "--reverse", "--format=%s", "main..HEAD", cwd=self.work).splitlines()


class OneTicket(Ralph):
    def test_builds_checks_reviews_and_commits(self):
        self.config(["echo checking"], commit=True)
        self.issues({"2": {"title": "First", "body": "TICKET TEXT", "comments": [
            {"body": "from a member", "authorAssociation": "MEMBER"}, {"body": "from a stranger", "authorAssociation": "NONE"}]}})
        self.ralph("--ticket", "2")
        self.assertEqual(self.subjects(), ["First (#2)"])
        prompt = self.calls("build")[0]["prompt"]
        for text in ("SPEC TEXT", "TICKET TEXT", "from a member", "echo checking", "Red before green"):
            self.assertIn(text, prompt)
        self.assertNotIn("from a stranger", prompt)
        self.assertEqual(len(self.calls("review")), 2)
        self.assertNotEqual(self.calls("review")[0]["cwd"], str(self.work))
        self.assertEqual([c["command"] for c in self.lines("contained")], ["echo checking"] * 2)
        self.assertNotIn("pr", self.github)

    def test_no_github_credentials_reach_agents_or_checks(self):
        for cli in ("codex", "claude"):
            self.ralph("--ticket", "2" if cli == "codex" else "3", "--builder", cli)
        for call in self.lines("log") + self.lines("contained"):
            self.assertNotIn("gh-secret", json.dumps(call["env"]))
        codex, claude = (" ".join(c["args"]) for c in self.calls("build"))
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
        self.config(limits={"noOutputMinutes": 0.02}, commit=True)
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

    def test_repo_hooks_do_not_run(self):
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch {self.tmp}/hooked\n")
        hook.chmod(0o755)
        self.ralph("--ticket", "2")
        self.assertFalse((self.tmp / "hooked").exists())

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

    def test_titles_cannot_close_other_issues(self):
        self.issues({"2": {"title": "Fixes #99 for @bob"}})
        self.ralph()
        self.assertNotIn("#99", self.github["pr"]["body"] + self.subjects()[0])
        self.assertNotIn("@bob", self.github["pr"]["body"] + self.subjects()[0])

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
        for limits, text in (({"noOutputMinutes": 0.05}, "without output"), ({"iterationMinutes": 0.1}, "stopped after 0.")):
            with self.subTest(text):
                self.config(limits=limits, commit=True)
                self.issues({"2": {"title": "First"}})
                self.plan([{"do": "hang"}, {}])
                self.assertIn(text, self.ralph("--ticket", "2"))
                self.assertEqual(self.subjects()[-1], "First (#2)")
                self.git("worktree", "remove", "--force", str(self.work))
                self.git("branch", "-D", "1-the-spec")

    def test_a_slow_review_uses_the_attempt_and_not_the_next_ones_time(self):
        self.config(limits={"iterationMinutes": 0.1}, commit=True)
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
        cases = [({}, ["left-pad"], "does not say how"), (self.INSTALL, ["--registry=http://evil"], "not a plain package name"),
                 (self.INSTALL, ["git+https://evil/x"], "not a plain package name"), (self.INSTALL, ["me/repo"], "not a plain"),
                 ({"install": "echo {packages} no network; false"}, ["left-pad"], "installing failed")]
        for number, (config, packages, text) in enumerate(cases):
            with self.subTest(text):
                self.config(dependencies=config, limits={"ciFixRounds": number}, commit=True)
                self.issues({"2": {"title": "First"}})
                self.plan([{"outcome": {"status": "needs_dependency", "dependencies": packages}}])
                self.ralph("--ticket", "2", code=2)
                self.assertIn(text, self.github["issues"]["2"]["said"][0])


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

    def test_a_file_name_cannot_break_out_of_the_description(self):
        self.plan([{"write": {"a`#9 <!-- ralph:end -->.html": "x"}}])
        self.ralph()
        body = self.github["pr"]["body"]
        self.assertEqual(body.count("<!-- ralph:end -->"), 1)
        self.assertNotIn("a`#9", body)

    def test_notes_checked_before_a_ci_fix_do_not_hide_what_it_added(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "blockers": [2]}}, ci=["fail", "pass"])
        self.plan([{"outcome": {"notes": "EARLY"}}, {}, {"outcome": {"notes": "FROM THE CI FIX"}}],
                  notes=[{"notes": ["CHECKED"]}, {"do": "crash"}])
        self.ralph()
        body = self.github["pr"]["body"]
        self.assertIn("FROM THE CI FIX", body)
        self.assertIn("EARLY", body)

    def test_migrations_and_screens_are_for_a_person_to_check(self):
        self.plan([{"write": {"db/migrations/1_add.sql": "x", "db/migrations/meta/1.json": "{}", "app/page.tsx": "x", "app/page.test.tsx": "x"}}])
        self.assertIn("Before merging: This changes the database", self.ralph())
        needs = self.github["pr"]["body"].split("## Needs you")[1].split("\n## ")[0]
        self.assertIn("merging: `db/migrations/1_add.sql`\n", needs)
        self.assertIn("merging: `app/page.tsx`\n", needs)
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

    def test_lockfiles_are_reviewed_unless_that_is_too_much(self):
        self.plan([{"write": {"yarn.lock": "small"}}])
        self.ralph()
        self.assertIn("yarn.lock", self.calls("cross")[0]["prompt"])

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


if __name__ == "__main__":
    unittest.main()
