"""Runs cross_review.py with fake reviewer commands. No model is called."""
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import fakes

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills/cross-review/scripts/cross_review.py"
TEMPLATE = (ROOT / "skills/setup/templates/reviewers.md").read_text()
sys.path[:0] = [str(SCRIPT.parent), str(ROOT / "skills/setup/scripts")]
import containment  # noqa: E402
import cross_review  # noqa: E402
import sandbox_check  # noqa: E402

# Answers with the next entry of $FAKE/<cli>.json, and logs each call.
FAKE = r'''#!/usr/bin/env python3
import fcntl, json, os, sys, time
from pathlib import Path
leaked = "GH_TOKEN" in os.environ
os.environ.update(json.loads(Path(sys.argv[0]).with_name("env.json").read_text()))  # reviewers get a cleaned environment
cli, args, fake = Path(sys.argv[0]).name, sys.argv[1:], Path(os.environ["FAKE"])
if args[:2] in (["auth", "status"], ["login", "status"], ["login", "--status"]):
    sys.exit(0 if cli in os.environ["LOGGED_IN"] else 1)
if args[0] == "sandbox":
    sys.exit(0 if os.environ.get("SANDBOX", "1") == "1" else 1)
prompt = sys.stdin.read()
repo = Path("repo") if cli == "agy" and "--agent" in args else Path(".")
profile = (Path(".agents/agents") / (args[args.index("--agent")+1] + ".md")).read_text() if "--agent" in args else ""
if cli == "agy":
    pos = args.index("--settings") + 1
    if not args[pos].startswith("{"):
        args[pos] = Path(args[pos]).read_text()
with open(fake / "log", "a+") as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    log.seek(0)
    count = len(log.readlines())
    log.write(json.dumps({"cli": cli, "args": args, "prompt": prompt, "leaked": leaked, "cwd": os.getcwd(),
                          "profile": profile, "files": sorted(os.listdir(repo)), "a": (repo / "a.py").read_text()}) + "\n")
answers = json.loads((fake / "answers.json").read_text())
answer = answers[min(count, len(answers) - 1)]
if os.environ.get("SPENT_SPEC") and os.environ["SPENT_SPEC"] in prompt and "gemini-4-neon-high" in args:
    answer = "quota without status"
if answer == "hang":
    time.sleep(60)
if answer == "fail":
    print("login expired", file=sys.stderr)
    sys.exit(1)
if answer == "out of usage":
    print(json.dumps({"type": "result", "is_error": True, "result": "Usage limit reached", "modelUsage": {}, "session_id": "s-1"}))
    sys.exit(1)
if answer == "codex limit":
    print("ERROR: You've hit your usage limit. Try again later.", file=sys.stderr)
    print("Warning: no last agent message; wrote empty content to answer.json", file=sys.stderr)
    sys.exit(1)
if cli == "agy":
    print(json.dumps({"event": "init", "init": {}}))
    if isinstance(answer, str) and answer.startswith("error: "):
        print(json.dumps({"event": "result", "result": {"status": "ERROR", "error": answer[7:]}}))
        sys.exit(1)
    if answer == "null result":
        print(json.dumps({"event": "result", "result": None}))
        sys.exit(1)
    if answer == "quota without status":
        print(json.dumps({"event": "result", "result": {"error": "quota exceeded"}}))
        sys.exit(0)
    result = {"status": "SUCCESS", "structured_output": answer}
    if answer == "canceled":
        result.update(status="CANCELED", structured_output={"summary":"partial", "findings":[]})
    print(json.dumps({"event": "result", "result": result}))
elif cli == "claude":
    model = os.environ.get("CLAUDE_USED") or "claude-" + (args[args.index("--model") + 1] if "--model" in args else "opus") + "-5"
    print(json.dumps({"is_error": False, "structured_output": answer, "modelUsage": {model: {"outputTokens": 5}}}))
else:
    requested = args[args.index("-m") + 1] if "-m" in args else "gpt-x"
    effort = args[args.index("--effort") + 1] if "--effort" in args else "default"
    print(f"--------\nmodel: {os.environ.get('CODEX_USED', requested)}\nreasoning effort: {os.environ.get('EFFORT_USED', effort)}\n--------", file=sys.stderr)
    Path(args[args.index("-o") + 1]).write_text(json.dumps(answer))
'''


def _make_fake_reviewer():
    lock = threading.Lock()

    def handle(call):
        leaked = "GH_TOKEN" in call.env
        env = {**call.env, **json.loads(call.script.with_name("env.json").read_text())}
        cli, args, fake = call.cli, list(call.args), Path(env["FAKE"])
        if args[:2] in (["auth", "status"], ["login", "status"], ["login", "--status"]):
            call.exit(0 if cli in env["LOGGED_IN"] else 1)
        if args and args[0] == "sandbox":
            call.exit(0 if env.get("SANDBOX", "1") == "1" else 1)
        prompt = call.stdin()
        cwd = Path(call.cwd)
        repo = (cwd / "repo") if cli == "agy" and "--agent" in args else cwd
        profile = (cwd / ".agents/agents" / (args[args.index("--agent") + 1] + ".md")).read_text() if "--agent" in args else ""
        if cli == "agy":
            pos = args.index("--settings") + 1
            if not args[pos].startswith("{"):
                args[pos] = (cwd / args[pos]).read_text()
        with lock, open(fake / "log", "a+") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            log.seek(0)
            count = len(log.readlines())
            log.write(json.dumps({"cli": cli, "args": args, "prompt": prompt, "leaked": leaked, "cwd": call.cwd,
                                  "profile": profile, "files": sorted(os.listdir(repo)), "a": (repo / "a.py").read_text()}) + "\n")
        answers = json.loads((fake / "answers.json").read_text())
        answer = answers[min(count, len(answers) - 1)]
        if env.get("SPENT_SPEC") and env["SPENT_SPEC"] in prompt and "gemini-4-neon-high" in args:
            answer = "quota without status"
        if answer == "hang":
            call.sleep(60)
        if answer == "fail":
            call.stderr("login expired\n")
            call.exit(1)
        if answer == "out of usage":
            call.stdout(json.dumps({"type": "result", "is_error": True, "result": "Usage limit reached", "modelUsage": {}, "session_id": "s-1"}) + "\n")
            call.exit(1)
        if answer == "codex limit":
            call.stderr("ERROR: You've hit your usage limit. Try again later.\n"
                        "Warning: no last agent message; wrote empty content to answer.json\n")
            call.exit(1)
        if cli == "agy":
            call.stdout(json.dumps({"event": "init", "init": {}}) + "\n")
            if isinstance(answer, str) and answer.startswith("error: "):
                call.stdout(json.dumps({"event": "result", "result": {"status": "ERROR", "error": answer[7:]}}) + "\n")
                call.exit(1)
            if answer == "null result":
                call.stdout(json.dumps({"event": "result", "result": None}) + "\n")
                call.exit(1)
            if answer == "quota without status":
                call.stdout(json.dumps({"event": "result", "result": {"error": "quota exceeded"}}) + "\n")
                call.exit(0)
            result = {"status": "SUCCESS", "structured_output": answer}
            if answer == "canceled":
                result.update(status="CANCELED", structured_output={"summary": "partial", "findings": []})
            call.stdout(json.dumps({"event": "result", "result": result}) + "\n")
        elif cli == "claude":
            model = env.get("CLAUDE_USED") or "claude-" + (args[args.index("--model") + 1] if "--model" in args else "opus") + "-5"
            call.stdout(json.dumps({"is_error": False, "structured_output": answer, "modelUsage": {model: {"outputTokens": 5}}}) + "\n")
        else:
            requested = args[args.index("-m") + 1] if "-m" in args else "gpt-x"
            effort = args[args.index("--effort") + 1] if "--effort" in args else "default"
            call.stderr(f"--------\nmodel: {env.get('CODEX_USED', requested)}\nreasoning effort: {env.get('EFFORT_USED', effort)}\n--------\n")
            (cwd / args[args.index("-o") + 1]).write_text(json.dumps(answer))

    return handle


def finding(problem="broken", severity="should-fix", reopens=""):
    return {"severity": severity, "location": "a.py:1", "problem": problem, "consequence": "c", "evidence": "e",
            "reopens": reopens}


def answer(*findings):
    return {"summary": "It does a thing.", "findings": list(findings)}


def _build_cross_review_template(root):
    repo = root / "repo"
    repo.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, env=env, check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    (repo / "a.py").write_text("old\n")
    path = repo / "docs/agents/reviewers.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TEMPLATE.replace("@CONSENT@", "yes"))
    git("add", "-A")
    git("commit", "-qm", "start")
    git("checkout", "-qb", "work")
    (repo / "a.py").write_text("new\n")
    git("commit", "-qam", "SECRET REASONING")


class CrossReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo, self.fake, tools = self.tmp / "repo", self.tmp / "fake", self.tmp / "bin"
        for d in (self.fake, tools):
            d.mkdir()
        handler = _make_fake_reviewer()
        for cli in ("claude", "codex", "agy"):
            fakes.install(self, tools, cli, handler, FAKE)
        self.env = {"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(self.tmp), "FAKE": str(self.fake),
                    "LOGGED_IN": "claude codex", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        if guard_bin := fakes.guard_binary():
            self.env["DEV_GUARD_BIN"] = guard_bin
        self.env_file = tools / "env.json"
        self.env_file.write_text(json.dumps(self.env))
        tpl = fakes.template("cross_review", _build_cross_review_template)
        shutil.copytree(tpl / "repo", self.repo)
        self.answers(answer())

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def configure(self, consent):
        path = self.repo / "docs/agents/reviewers.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(TEMPLATE.replace("@CONSENT@", consent))

    def answers(self, *values):
        (self.fake / "answers.json").write_text(json.dumps(values))
        (self.fake / "log").unlink(missing_ok=True)

    def calls(self):
        log = self.fake / "log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def script(self, *args, **env):
        merged = {**self.env, **env}
        self.env_file.write_text(json.dumps(merged))
        return fakes.run_script(SCRIPT, args, self.repo, merged)

    def diff(self, *extra, code=0, author="claude", model="opus", **env):
        result = self.script("diff", "--base", "main", "--author", author, "--author-model", model, *extra, **env)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return json.loads(result.stdout) if result.stdout else result.stderr

    def settle(self, *args, code=0):
        result = self.script("settle", *args)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout) if result.stdout else result.stderr


class UsageLimit(CrossReview):
    def test_another_model_of_the_authors_provider_reviews_instead(self):
        self.answers("out of usage", "out of usage", answer())
        report = self.diff()
        self.assertEqual((report["kind"], report["results"][0]["model"]), ("cross-model", "claude-fable-5"))
        self.assertIn("codex has reached its usage limit", report["why"])
        self.assertIn("cross-provider review is off", " ".join(report["notes"]))

    def test_a_fresh_reviewer_of_the_same_provider_if_no_other_model_is_named(self):
        self.answers("out of usage", "out of usage", answer())
        report = self.diff(author="codex", model="gpt-x")
        self.assertEqual((report["kind"], report["results"][0]["provider"]), ("same-provider", "OpenAI"))
        self.assertEqual([c["cli"] for c in self.calls()], ["claude", "claude", "codex"])

    def test_other_failures_are_not_replaced(self):
        self.answers("fail")
        report = self.diff(code=3)
        self.assertEqual(report["kind"], "cross-provider")
        self.assertEqual({c["cli"] for c in self.calls()}, {"codex"})


class Choosing(CrossReview):
    def test_each_cli_can_ask_the_other(self):
        report = self.diff()
        self.assertEqual((report["kind"], report["results"][0]["provider"], report["results"][0]["model"]),
                         ("cross-provider", "OpenAI", "gpt-x"))
        report = self.diff("--restart", author="codex", model="gpt-x")
        self.assertEqual((report["kind"], report["results"][0]["provider"], report["results"][0]["model"]),
                         ("cross-provider", "Anthropic", "claude-opus-5"))

    def test_without_consent_nothing_goes_to_the_other_provider(self):
        self.configure("no")
        report = self.diff()
        self.assertEqual((report["kind"], report["results"][0]["model"]), ("cross-model", "claude-fable-5"))
        self.assertEqual({c["cli"] for c in self.calls()}, {"claude"})

    def test_no_config_means_no_consent(self):
        (self.repo / "docs/agents/reviewers.md").unlink()
        report = self.diff(code=3)
        self.assertEqual(report["results"][0]["status"], "not run")
        self.assertEqual(self.calls(), [])

    def test_a_branch_cannot_grant_itself_permission(self):
        self.git("checkout", "-q", "main")
        self.configure("no")
        self.git("commit", "-qam", "no")
        self.git("checkout", "-qb", "sneaky")
        self.configure("yes")
        self.git("commit", "-qam", "yes")
        report = self.diff()
        self.assertEqual({c["cli"] for c in self.calls()}, {"claude"})
        self.assertIn("not on the base branch", report["why"])

    def test_spec_consent_needs_a_known_default_branch(self):
        (self.tmp / "spec.md").write_text("Build it.")
        self.assertEqual(self.script("spec", "--spec", "x", "--base", "HEAD", "--author", "claude", "--author-model",
                                     "opus").returncode, 2)  # no choosing where consent comes from
        self.git("branch", "-m", "main", "develop")
        self.script("spec", "--spec", str(self.tmp / "spec.md"), "--author", "claude", "--author-model", "opus")
        self.assertEqual({c["cli"] for c in self.calls()}, {"claude"})

    def test_only_the_setting_itself_is_consent(self):
        yes = "Send this repo's specs and code to a second provider for review: **yes**\n"
        self.assertTrue(cross_review.agreed(yes))
        cases = (f"<!-- {yes} -->\n{yes.replace('yes', 'no')}", f"<!--\n{yes}-->", f"```\n{yes}```\n",
                 f"Example: {yes}", yes + yes.replace("yes", "no"))
        for text in cases:
            with self.subTest(text):
                self.assertFalse(cross_review.agreed(text + TEMPLATE.split("## Another model")[1]))
        (self.repo / "docs/agents/reviewers.md").write_text(cases[0] + TEMPLATE.split("## Another model")[1])
        self.git("commit", "-qam", "x")
        self.git("branch", "-f", "main")
        (self.repo / "a.py").write_text(cases[0])
        self.assertEqual(self.diff("--restart")["kind"], "cross-model")

    def test_cli_that_cannot_start_counts_as_missing(self):
        (self.tmp / "bin/codex").write_text("#!/no/such/interpreter\n")
        self.assertEqual(self.diff()["kind"], "cross-model")

    def test_missing_cli_is_not_run(self):
        self.configure("no")
        (self.tmp / "bin/claude").unlink()
        # git and python must stay reachable, but a real claude must not be.
        for tool in ("git", "python3"):
            (self.tmp / "bin" / tool).symlink_to(shutil.which(tool))
        report = self.diff(code=3, PATH=str(self.tmp / "bin"))
        self.assertIn("could not start claude", report["results"][0]["reason"])

    def test_logged_out_provider_falls_back_to_another_model(self):
        report = self.diff(model="sonnet", LOGGED_IN="claude")
        self.assertEqual((report["kind"], report["results"][0]["model"]), ("cross-model", "claude-opus-5"))
        self.assertIn("codex is not installed or not logged in", report["why"])

    def test_the_authors_own_model_never_counts_as_a_review(self):
        self.configure("no")
        report = self.diff(code=3, CLAUDE_USED="claude-opus-5")
        self.assertIn("is the model that did the work", report["results"][0]["reason"])

    def test_similar_model_names_are_different_models(self):
        config = TEMPLATE.replace("@CONSENT@", "no") + "\n| Any other Codex model | `gpt-x` |\n"
        for author in ("gpt-x-mini", "gpt"):  # one longer than the reviewer's name, one contained in it
            self.assertEqual(cross_review.own_provider("codex", author, config, "why")[:3], ("codex", "gpt-x", "cross-model"))
        with self.assertRaises(cross_review.NotRun):
            cross_review.own_provider("codex", "gpt-x", config, "why")

    def test_full_model_id_picks_the_same_pair(self):
        config = TEMPLATE.replace("@CONSENT@", "no")
        for name in ("claude-opus-5-6", "opus[1m]", "Opus 5.6"):
            with self.subTest(name):
                self.assertEqual(cross_review.own_provider("claude", name, config, "why")[:3], ("claude", "fable", "cross-model"))

    def test_no_pair_for_codex_is_not_run(self):
        self.configure("no")
        report = self.diff(code=3, author="codex", model="gpt-x")
        self.assertIn("names no other codex model", report["results"][0]["reason"])


class Antigravity(CrossReview):
    def setUp(self):
        super().setUp()
        self.git("config", "--local", "dev.antigravityReviewModel", "gemini-test-high")
        self.env["LOGGED_IN"] += " agy"

    def test_codex_diff_uses_read_only_antigravity(self):
        self.answers(answer(finding()))
        report = self.diff(author="codex", model="gpt-x", GH_TOKEN="private")
        result, = report["results"]
        self.assertEqual((report["kind"], result["provider"], result["model"]),
                         ("cross-provider", "Google", "gemini-test-high"))
        self.assertEqual(report["waiting"][0]["problem"], "broken")
        call, = self.calls()
        self.assertEqual(call["cli"], "agy")
        self.assertFalse(call["leaked"])
        args = call["args"]
        self.assertEqual(args[args.index("--model") + 1], "gemini-test-high")
        self.assertIn("--json-schema", args)
        self.assertIn("--disable-slash-commands", args)
        settings = json.loads(args[args.index("--settings") + 1])
        for rule in ("write_file(*)", "command(*)", "mcp(*)", "read_url(*)"):
            self.assertIn(rule, settings["permissions"]["deny"])
        self.assertIn("+new", json.loads(call["prompt"])["message"]["content"])
        self.assertNotIn("+new", " ".join(args))

    def test_spec_and_reverse_direction(self):
        spec = self.tmp / "spec.md"
        spec.write_text("Build it.")
        result = self.script("spec", "--spec", str(spec), "--author", "codex", "--author-model", "gpt-x")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([c["cli"] for c in self.calls()], ["agy"] * 3)
        self.diff("--restart")
        self.assertEqual(self.calls()[-1]["cli"], "codex")

    def test_antigravity_profile_is_independent_of_reviewed_files(self):
        (self.repo / ".agents").symlink_to(self.tmp, target_is_directory=True)
        (self.repo / "outside").symlink_to(self.tmp / "private")
        self.git("add", ".agents", "outside")
        self.diff(author="codex", model="gpt-x")
        call, = self.calls()
        self.assertIn("--agent", call["args"])
        self.assertIn("excludeDefaultComponents: true", call["profile"])
        self.assertIn('tools: ["view_file", "list_dir", "grep_search", "find_by_name", "finish"]', call["profile"])
        self.assertNotIn("outside", call["files"])
        self.assertFalse((self.tmp / "agents").exists())
        settings = json.loads(call["args"][call["args"].index("--settings") + 1])
        self.assertEqual(settings["agentMode"], "")
        self.assertEqual(settings["permissions"]["allow"], [f"read_file({call['cwd']}/repo)"])
        self.assertIn(f"{call['cwd']}/repo", call["prompt"])
        self.assertIn(f"read_file({self.tmp.resolve()})", settings["permissions"]["deny"])
        self.assertIn(f"read_file({Path(call['cwd']).parent / 'permissions.json'})", settings["permissions"]["deny"])

    def test_subdirectory_and_symlinked_temp_root(self):
        scratch = self.tmp / "scratch"
        scratch.mkdir()
        alias = self.tmp / "alias"
        alias.symlink_to(scratch, target_is_directory=True)
        (self.repo / "internal").symlink_to("a.py")
        self.git("add", "internal")
        sub = self.repo / "sub"
        sub.mkdir()
        self.env_file.write_text(json.dumps(self.env))
        result = subprocess.run([sys.executable, str(SCRIPT), "diff", "--base", "main", "--author", "codex",
                                 "--author-model", "gpt-x"], cwd=sub, env={**self.env, "TMPDIR": str(alias)},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        call, = self.calls()
        self.assertIn("internal", call["files"])
        rules = json.loads(call["args"][call["args"].index("--settings") + 1])["permissions"]
        self.assertIn(f"read_file({self.repo.resolve()})", rules["deny"])
        self.assertNotIn(f"read_file({alias})", rules["deny"])
        self.assertEqual(rules["allow"], [f"read_file({call['cwd']}/repo)"])

    def test_quota_error_without_status_still_reaches_codex_fallback(self):
        self.answers("quota without status", "quota without status", answer())
        result = self.diff(author="codex", model="gpt-x")
        self.assertEqual(result["kind"], "same-provider")
        self.assertEqual([c["cli"] for c in self.calls()], ["agy", "agy", "codex"])

    def test_requires_base_and_current_consent(self):
        self.configure("no")
        self.diff(author="codex", code=3)
        self.git("commit", "-qam", "opt out")
        self.configure("yes")
        self.diff("--base", "HEAD", author="codex", code=3)
        self.assertFalse(self.calls())

    def test_logged_out_does_not_send_to_claude(self):
        result = self.diff(author="codex", LOGGED_IN="codex claude", code=3)
        self.assertIn("agy login", result["results"][0]["reason"])
        self.assertFalse(self.calls())

    def test_invalid_model_does_not_fall_back_to_claude(self):
        self.git("config", "--local", "dev.antigravityReviewModel", "claude-opus")
        report = self.diff(author="codex", code=3)
        self.assertIn("agy models", report["results"][0]["reason"])
        self.assertFalse(self.calls())

    def test_incomplete_output_is_not_a_clean_review(self):
        self.answers("canceled", {"unexpected": True})
        report = self.diff(author="codex", code=3)
        self.assertEqual(report["results"][0]["status"], "not run")
        self.assertEqual([c["cli"] for c in self.calls()], ["agy", "agy"])

    def test_failed_null_result_retries_then_reports_not_run(self):
        self.answers("null result")
        report = self.diff(author="codex", code=3)
        self.assertIn("no complete structured result", report["results"][0]["reason"])
        self.assertEqual([c["cli"] for c in self.calls()], ["agy", "agy"])


# A model of how agy finds its login, not taken from its source: a file in a remote session, and otherwise the desktop's
# keyring, which it reaches over the session bus.
AGY_LOGIN = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
env = os.environ
with open(Path(sys.argv[0]).parent.parent / "fake/agy-env", "a") as log:
    log.write(json.dumps(dict(env)) + "\n")
if any(env.get(key) for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")):
    signed_in = Path(env["HOME"], "agy-login").exists()
else:
    signed_in = bool(env.get("DBUS_SESSION_BUS_ADDRESS")) and Path(env.get("XDG_RUNTIME_DIR", "/missing"), "agy-keyring").exists()
if sys.argv[1:] == ["login", "--status"]:
    sys.exit(0 if signed_in else 1)
sys.stdin.read()
if not signed_in:
    sys.exit("not signed in")
answer = {"action": "run", "content": "python3 probe.py"} if "dev-build" in sys.argv else {"summary": "It does a thing.", "findings": []}
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": answer}}))
'''


class AntigravityLogin(CrossReview):
    def setUp(self):
        super().setUp()
        self.git("config", "--local", "dev.antigravityReviewModel", "gemini-test-high")
        agy = self.tmp / "bin/agy"
        agy.write_text(AGY_LOGIN)
        agy.chmod(0o755)
        self.runtime = self.tmp / "runtime"
        self.runtime.mkdir()
        self.headless = {"SSH_CONNECTION": "192.0.2.1 5000 192.0.2.2 22"}
        self.desktop = {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.runtime}/bus", "XDG_RUNTIME_DIR": str(self.runtime)}
        self.private = {"GH_TOKEN": "private", "SSH_AUTH_SOCK": "/private/agent", "AWS_SECRET_ACCESS_KEY": "private"}

    def check_agreement(self, session, signed_in):
        """The reviewer's preflight, the builder's, the review on its own and the whole command see the same login."""
        env = {**self.env, **session, **self.private}
        with mock.patch.dict(os.environ, env, clear=True), tempfile.TemporaryDirectory() as folder:
            copy = Path(folder, "copy")
            copy.mkdir()
            workspace, _ = cross_review.reviewer_workspace("agy", copy)
            self.assertEqual(cross_review.logged_in("agy"), signed_in)
            self.assertEqual(sandbox_check.agy_trouble(), None if signed_in else "not logged in. Run agy login")
            if signed_in:
                reviewed, _ = cross_review.ask_antigravity("p", "gemini-test-high", workspace)
                self.assertEqual(reviewed, answer())
            else:
                with self.assertRaisesRegex(cross_review.NotRun, "not signed in"):
                    cross_review.ask_antigravity("p", "gemini-test-high", workspace)
        result, = self.diff(author="codex", code=0 if signed_in else 3, **session, **self.private)["results"]
        self.assertEqual(result["status"], "reviewed" if signed_in else "not run")
        for line in (self.fake / "agy-env").read_text().splitlines():
            self.assertFalse(set(self.private) & set(json.loads(line)))

    def test_headless_login(self):
        (self.tmp / "agy-login").touch()
        for session in (self.headless, {"SSH_CLIENT": "192.0.2.1 5000 22"}, {"SSH_TTY": "/dev/pts/42"}):
            with self.subTest(session=sorted(session)):
                self.check_agreement(session, True)

    def test_desktop_login(self):
        (self.runtime / "agy-keyring").touch()
        self.check_agreement(self.desktop, True)

    def test_signed_out(self):
        for session in ({}, self.headless, self.desktop):
            with self.subTest(session=sorted(session)):
                self.check_agreement(session, False)

    def scheduled(self, session):
        """The environment of the nightly run after `daily on` in this session: what the unit sets, and what systemd's user
        manager gives every service, on a headless server too."""
        for name, script in (("systemctl", "exit 0"), ("loginctl", "echo yes")):
            (self.tmp / "bin" / name).write_text(f"#!/bin/sh\n{script}\n")
            (self.tmp / "bin" / name).chmod(0o755)
        result = fakes.run_script(ROOT / "skills/factory/scripts/factory.py", ("daily", "on"), self.repo,
                                  {**self.env, **session, **self.private})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        unit, = (self.tmp / ".config/systemd/user").glob("*.service")
        settings = [shlex.split(line.split("=", 1)[1])[0] for line in unit.read_text().splitlines() if line.startswith("Environment=")]
        found = dict(setting.split("=", 1) for setting in settings)
        self.assertFalse(set(self.private) & set(found))
        self.assertFalse({"SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"} & set(found))
        for value in session.values():
            self.assertNotIn(value, unit.read_text())
        return {**self.desktop, **found}

    def test_nightly_run_turned_on_in_a_headless_session(self):
        (self.tmp / "agy-login").touch()
        self.check_agreement(self.scheduled({**self.headless, "SSH_CLIENT": "192.0.2.1 5000 22", "SSH_TTY": "/dev/pts/42"}), True)

    def test_nightly_run_turned_on_in_a_desktop_session(self):
        (self.runtime / "agy-keyring").touch()
        self.check_agreement(self.scheduled(self.desktop), True)

    def test_nightly_run_of_a_signed_out_user(self):
        for session in (self.headless, self.desktop):
            with self.subTest(session=sorted(session)):
                self.check_agreement(self.scheduled(session), False)

    def test_sandboxed_commands_and_other_clis_do_not_get_the_session(self):
        session = {**self.headless, **self.desktop}
        with mock.patch.dict(os.environ, {**self.env, **session}, clear=True):
            for cli in (None, "claude", "codex"):
                with self.subTest(cli=cli):
                    self.assertFalse(set(session) & set(containment.clean_env(cli)))


class Neon(CrossReview):
    def setUp(self):
        super().setUp()
        self.git("config", "--local", "dev.neonReviewModel", "gpt-6.3-astra")

    def neon(self, **kwargs):
        return self.diff(author="agy", model="gemini-4-neon-high", **kwargs)

    def test_pins_neon_reviewer_and_uses_high_for_other_reviews_too(self):
        result, = self.neon()["results"]
        self.assertEqual((result["provider"], result["model"], result["effort"]), ("OpenAI", "gpt-6.3-astra", "high"))
        call, = self.calls()
        self.assertEqual(call["cli"], "codex")
        args = call["args"]
        self.assertEqual(args[args.index("-m") + 1], "gpt-6.3-astra")
        self.assertEqual(args[args.index("--effort") + 1], "high")
        self.assertIn('permissions.dev.extends=":read-only"', args)
        self.diff("--restart", author="claude")
        args = self.calls()[-1]["args"]
        self.assertEqual(args[args.index("--effort") + 1], "high")

    def test_a_review_outside_ralph_may_use_another_codex_model(self):
        self.git("config", "--local", "dev.neonReviewModel", "gpt-other")
        result, = self.neon()["results"]
        self.assertEqual((result["model"], result["effort"]), ("gpt-other", "high"))

    def test_a_required_reviewer_is_checked_against_the_current_config(self):
        required = ("--require-reviewer", "gpt-6.3-astra")
        result, = self.diff(*required, author="agy", model="gemini-4-neon-high")["results"]
        self.assertEqual(result["model"], "gpt-6.3-astra")
        self.git("config", "--local", "dev.neonReviewModel", "gpt-other")
        result, = self.diff(*required, author="agy", model="gemini-4-neon-high", code=3)["results"]
        self.assertEqual(result["status"], "not run")
        self.assertIn("needs gpt-6.3-astra, and gpt-other is selected", result["reason"])
        self.assertEqual(len(self.calls()), 1)

    def test_neon_spec(self):
        spec = self.tmp / "neon.md"
        spec.write_text("Build it.")
        result = self.script("spec", "--spec", str(spec), "--author", "agy", "--author-model", "gemini-4-neon-xhigh")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual([r["effort"] for r in json.loads(result.stdout)["results"]], ["high"] * 3)

    def test_unavailable_or_different_reviewer_is_not_counted(self):
        for env in ({"CODEX_USED": "another-model"}, {"EFFORT_USED": "medium"}, {"LOGGED_IN": "agy claude"}):
            with self.subTest(env=env):
                result, = self.neon(code=3, **env)["results"]
                self.assertEqual(result["status"], "not run")
        self.assertTrue(all(c["cli"] == "codex" for c in self.calls()))

    def test_quota_does_not_send_neon_its_own_work(self):
        self.answers("out of usage", "out of usage", answer())
        self.neon(code=3)
        self.assertEqual([c["cli"] for c in self.calls()], ["codex", "codex"])

    def test_needs_local_opt_in_and_consent(self):
        self.diff(author="agy", model="gemini-4-carbon-high", code=3)
        self.configure("no")
        self.neon(code=3)
        self.git("commit", "-qam", "opt out")
        self.configure("yes")
        self.diff("--base", "HEAD", author="agy", model="neon", code=3)
        self.git("config", "--unset", "dev.neonReviewModel")
        self.neon(code=3)
        self.assertFalse(self.calls())


class OpusFallback(CrossReview):
    opus = "claude-opus-5-5-high"
    neon = "gemini-4-neon-high"

    def setUp(self):
        super().setUp()
        self.env["LOGGED_IN"] += " agy"
        self.git("config", "--local", "dev.antigravityReviewModel", self.neon)
        self.git("config", "--local", "dev.neonReviewModel", "gpt-6.3-astra")
        self.git("config", "--local", "dev.antigravityReviewFallback", self.opus)

    def test_astra_work_gets_neon_high_even_if_medium_is_configured(self):
        self.git("config", "dev.antigravityReviewModel", "gemini-4-neon-medium")
        result, = self.diff(author="codex", model="gpt-6.3-astra")["results"]
        self.assertEqual(result["model"], self.neon)
        self.assertIn(self.neon, self.calls()[0]["args"])

    def test_opus_can_review_directly_without_neon(self):
        self.git("config", "dev.antigravityReviewModel", self.opus)
        result, = self.diff(author="codex")["results"]
        self.assertEqual((result["provider"], result["model"]), ("Anthropic", self.opus))
        call, = self.calls()
        self.assertEqual(call["cli"], "agy")
        self.assertIn(self.opus, call["args"])

    def test_neon_exhaustion_uses_opus_via_agy(self):
        self.answers(*["error: You have exhausted your quota on this model"] * 2, answer(finding()))
        report = self.diff(author="codex", model="gpt-x")
        self.assertEqual(report["kind"], "cross-provider")
        self.assertEqual(report["results"][0]["model"], self.opus)
        self.assertEqual(len(report["waiting"]), 1)
        self.assertEqual(report["round"], 1)
        self.assertEqual({c["cli"] for c in self.calls()}, {"agy"})
        self.assertIn(self.neon, self.calls()[0]["args"])
        self.assertIn(self.opus, self.calls()[-1]["args"])
        self.assertIn(self.opus, " ".join(report["notes"]))
        for call in self.calls():
            args = call["args"]
            self.assertIs(json.loads(args[args.index("--settings") + 1])["useG1Credits"], False)

    def test_astra_exhaustion_uses_opus_via_agy(self):
        self.answers("codex limit", "codex limit", answer())
        report = self.diff("--require-reviewer", "gpt-6.3-astra", author="agy", model=self.neon)
        result, = report["results"]
        self.assertEqual((result["provider"], result["model"]), ("Anthropic", self.opus))
        self.assertEqual([c["cli"] for c in self.calls()], ["codex", "codex", "agy"])
        self.assertIn("gpt-6.3-astra", self.calls()[0]["args"])
        self.assertIn("--agent", self.calls()[-1]["args"])
        self.assertNotIn("--effort", self.calls()[-1]["args"])
        self.assertNotIn("effort", result)
        self.assertIn("gpt-6.3-astra", " ".join(report["notes"]))

    def test_unset_fallback_preserves_primary_settings_and_existing_routes(self):
        self.git("config", "--unset", "dev.antigravityReviewFallback")
        self.answers("quota without status", "quota without status", answer())
        report = self.diff(author="codex", model="gpt-x")
        self.assertEqual(report["kind"], "same-provider")
        first, retry, last = self.calls()
        for call in (first, retry):
            args = call["args"]
            self.assertIn(self.neon, args)
            self.assertNotIn("useG1Credits", json.loads(args[args.index("--settings") + 1]))
        self.assertEqual(last["cli"], "codex")

        self.answers("codex limit")
        self.diff(author="agy", model=self.neon, code=3)
        self.assertEqual([c["cli"] for c in self.calls()], ["codex", "codex"])

    def test_invalid_fallback_stops_before_review(self):
        self.git("config", "dev.antigravityReviewFallback", "claude-opus-5.5-high")
        for author, model in (("codex", "gpt-x"), ("agy", self.neon)):
            result, = self.diff(author=author, model=model, code=3)["results"]
            self.assertIn("dev.antigravityReviewFallback", result["reason"])
            self.assertIn(self.opus, result["reason"])
        self.assertFalse(self.calls())

    def test_neon_and_opus_both_exhausted_preserve_codex_fallback(self):
        self.answers(*["quota without status"] * 4, answer())
        report = self.diff(author="codex", model="gpt-x")
        self.assertEqual(report["kind"], "same-provider")
        self.assertEqual([c["cli"] for c in self.calls()], ["agy"] * 4 + ["codex"])

    def test_astra_and_opus_both_exhausted_do_not_self_review(self):
        self.answers("out of usage", "out of usage", "quota without status")
        report = self.diff(author="agy", model=self.neon, code=3)
        self.assertEqual([c["cli"] for c in self.calls()], ["codex", "codex", "agy", "agy"])
        self.assertIn("quota exceeded", report["results"][0]["reason"])
        self.assertEqual(report["round"], 0)

    def test_no_switch_on_transient_or_authentication_failures(self):
        self.answers("error: 429 rate limit exceeded")
        self.diff(author="codex", code=3)
        self.assertEqual(len(self.calls()), 2)
        self.assertTrue(all(self.neon in c["args"] for c in self.calls()))
        for reason in ("login expired", "429 rate limit exceeded", "temporary capacity issue",
                       "You've hit your rate limit. Retry later.", "Quota exceeded for requests per minute"):
            with self.subTest(reason=reason):
                self.assertEqual(cross_review.quota_failures([{"review": "diff", "status": "not run", "reason": reason}]), [])
        for reason in ("Your model quota is exhausted", "You have exceeded your model quota."):
            with self.subTest(reason=reason):
                self.assertEqual(cross_review.quota_failures([{"review": "diff", "status": "not run", "reason": reason}]), ["diff"])

    def test_fallback_requires_consent_and_login(self):
        self.answers("out of usage")
        self.diff(author="agy", model=self.neon, LOGGED_IN="codex", code=3)
        self.assertEqual([c["cli"] for c in self.calls()], ["codex", "codex"])
        self.configure("no")
        self.answers(answer())
        self.diff(author="agy", model=self.neon, code=3)
        self.diff(author="codex", code=3)
        self.assertFalse(self.calls())

    def test_only_the_failed_spec_review_switches(self):
        spec = self.tmp / "spec.md"
        spec.write_text("Build it.")
        prompt = (SCRIPT.parents[1] / "prompts/readiness.md").read_text().strip()
        run = self.script("spec", "--spec", str(spec), "--author", "codex", "--author-model", "gpt-x",
                          SPENT_SPEC=prompt.splitlines()[0])
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        results = json.loads(run.stdout)["results"]
        self.assertEqual([r["model"] for r in results], [self.neon, self.neon, self.opus])
        self.assertEqual(sum(self.opus in c["args"] for c in self.calls()), 1)


class Running(CrossReview):
    def test_reviewers_cannot_change_files(self):
        self.diff()
        self.diff("--restart", author="codex", model="gpt-x")
        codex, claude = (c["args"] for c in self.calls())
        self.assertIn('permissions.dev.extends=":read-only"', codex)
        if sys.platform == "linux":
            self.assertIn("network_proxy", codex)
            self.assertIn("permissions.dev.network.domains={}", codex)
            self.assertIn("permissions.dev.network.allow_local_binding=false", codex)
        else:
            self.assertIn("permissions.dev.network.enabled=false", codex)
        self.assertEqual(claude[claude.index("--tools") + 1], "Read,Grep,Glob")
        self.assertIn("dontAsk", claude)

    def test_reviewer_sees_the_diff_and_spec_but_not_the_reasoning(self):
        (self.repo / "staged.py").write_text("brand new\n")
        self.git("add", "staged.py")
        (self.tmp / "spec.md").write_text("Must be new.")
        report = self.diff("--spec", str(self.tmp / "spec.md"))
        prompt = self.calls()[0]["prompt"]
        for expected in ("+new", "+brand new", "Must be new."):
            self.assertIn(expected, prompt)
        self.assertNotIn("SECRET REASONING", prompt)
        self.assertEqual(report["notes"], [])

    def test_untracked_files_are_named_but_never_sent(self):
        (self.repo / ".env").write_text("KEY=hunter2\n")
        (self.repo / "sub").mkdir()
        out = subprocess.run([sys.executable, str(SCRIPT), "diff", "--base", "main", "--author", "claude",
                              "--author-model", "opus"], cwd=self.repo / "sub", env=self.env, check=True,
                             capture_output=True, text=True).stdout
        self.assertIn(".env", " ".join(json.loads(out)["notes"]))
        self.assertNotIn("hunter2", self.calls()[0]["prompt"])
        self.assertNotIn(".env", self.calls()[0]["files"])

    def test_reviewer_reads_a_copy_with_uncommitted_changes(self):
        (self.repo / "a.py").write_text("uncommitted\n")
        self.diff()
        call = self.calls()[0]
        self.assertEqual(call["a"], "uncommitted\n")
        self.assertFalse(Path(call["cwd"]).exists())  # removed afterwards
        status = subprocess.run(["git", "status", "--porcelain"], cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(status.stdout, " M a.py\n")  # the user's index is untouched

    def test_without_an_index_the_same_files_are_reviewed(self):
        (self.repo / "a.py").write_text("uncommitted\n")
        (self.repo / ".git/index").unlink()
        self.assertNotIn("not in git", " ".join(self.diff()["notes"]))
        call = self.calls()[0]
        self.assertIn("+uncommitted", call["prompt"])
        self.assertEqual((call["a"], call["files"]), ("uncommitted\n", ["a.py", "docs"]))
        self.assertFalse((self.repo / ".git/index").exists())

    def test_reviewers_get_no_unrelated_credentials(self):
        result = subprocess.run([sys.executable, str(SCRIPT), "diff", "--base", "main", "--author", "claude", "--author-model",
                                 "opus"], cwd=self.repo, env={**self.env, "GH_TOKEN": "x"}, capture_output=True)
        self.assertEqual((result.returncode, self.calls()[0]["leaked"]), (0, False))

    def test_one_failure_is_retried(self):
        for bad in ("fail", {"nonsense": 1}, {**answer(), "model": "forged"}):
            with self.subTest(bad):
                self.answers(bad, answer(finding()))
                result = self.diff("--restart")["results"][0]
                self.assertEqual((result["status"], len(result["findings"]), len(self.calls())), ("reviewed", 1, 2))

    def test_two_failures_are_not_run_and_use_no_round(self):
        self.answers("fail")
        result = self.diff(code=3)["results"][0]
        self.assertEqual(result["status"], "not run")
        self.assertIn("login expired", result["reason"])
        self.assertNotIn("findings", result)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(json.loads(self.script("status").stdout)["round"], 0)

    def test_an_attempt_without_an_answer_is_saved_next_to_the_rounds(self):
        self.diff()
        ledger = lambda: json.loads(next((self.repo / ".git/dev-cross-review").glob("*.json")).read_text())
        before = ledger()
        self.answers("fail")
        for _ in range(2):
            self.diff("--restart", code=3)
        self.diff(code=3, author="agy", model="other")  # no reviewer could even be chosen
        after = ledger()
        attempt, = after.pop("attempts")  # the last one on these files
        self.assertEqual(after, before)
        self.assertEqual({k: attempt[k] for k in ("repository", "from", "tree", "head")},
                         {k: before["covered"][0][k] for k in ("repository", "from", "tree", "head")})
        self.assertIn("Only Neon-authored work", attempt["detail"])
        self.answers(answer())
        self.diff()
        self.assertEqual((ledger()["attempts"], ledger()["rounds"]), ([], 2))

    def test_the_reason_claude_gives_is_reported(self):
        self.answers("out of usage")
        reason = self.diff(code=3, author="codex", model="gpt-x")["results"][0]["reason"]
        self.assertEqual(reason, "claude failed: Usage limit reached (tried twice)")

    def test_timeout_is_not_run(self):
        self.answers("hang")
        self.assertIn("no answer after 0.2 seconds", self.diff(code=3, DEV_REVIEW_TIMEOUT="0.2")["results"][0]["reason"])

    def test_broken_codex_sandbox_is_reported(self):
        report = self.diff(SANDBOX="0")
        self.assertIn("could not read the repository", " ".join(report["notes"]))
        self.assertIn("You cannot run commands", self.calls()[0]["prompt"])

    def test_codebase_fit_is_not_run_without_the_code(self):
        (self.tmp / "spec.md").write_text("Build it.")
        result = self.script("spec", "--spec", str(self.tmp / "spec.md"), "--author", "claude", "--author-model",
                             "opus", SANDBOX="0")
        self.assertEqual(result.returncode, 3)
        self.assertEqual([r["status"] for r in json.loads(result.stdout)["results"]], ["reviewed", "not run", "reviewed"])

    def test_codebase_fit_that_admits_it_was_blind_is_not_run(self):
        (self.tmp / "spec.md").write_text("Build it.")
        self.answers({"summary": "COULD NOT READ THE REPOSITORY.", "findings": []})
        result = self.script("spec", "--spec", str(self.tmp / "spec.md"), "--author", "claude", "--author-model", "opus")
        self.assertEqual([r["status"] for r in json.loads(result.stdout)["results"]], ["reviewed", "not run", "reviewed"])

    def test_unnamed_model_is_not_run(self):
        self.assertIn("which model", self.diff(code=3, CODEX_USED="  ")["results"][0]["reason"])
        report = self.diff(code=3, author="codex", model="gpt-x", CLAUDE_USED="   ")
        self.assertIn("which model", report["results"][0]["reason"])

    def test_oversized_diff_is_refused_unless_generated_files_are_left_out(self):
        (self.repo / "big.lock").write_text("x\n" * 300_000)
        self.git("add", "-A")
        self.assertIn("the limit is", self.diff(code=1))
        self.assertIn("big.lock", " ".join(self.diff("--exclude", "big.lock")["notes"]))
        self.assertNotIn("big.lock", self.calls()[0]["prompt"])

    def test_nothing_to_review_and_bad_reference_stop_early(self):
        self.git("checkout", "-q", "main")
        self.assertIn("nothing tracked has changed", self.diff(code=1))
        self.git("checkout", "-q", "work")
        self.assertEqual(self.script("diff", "--base", "nope", "--author", "claude", "--author-model", "opus").returncode, 1)
        self.assertEqual(self.calls(), [])

    def test_spec_gets_three_separate_reviews(self):
        (self.tmp / "spec.md").write_text("Build it.")
        self.answers(answer(finding()))
        result = self.script("spec", "--spec", str(self.tmp / "spec.md"), "--author", "claude", "--author-model", "opus")
        report = json.loads(result.stdout)
        self.assertEqual([r["review"] for r in report["results"]], ["comprehension", "codebase-fit", "readiness"])
        self.assertEqual([r["findings"][0]["id"] for r in report["results"]], ["F1", "F2", "F3"])
        self.assertEqual(len({c["prompt"] for c in self.calls()}), 3)


class Settling(CrossReview):
    def test_open_findings_block_the_next_round(self):
        self.answers(answer(finding()))
        self.diff()
        self.assertIn("settle these first: F1", self.diff(code=1))
        self.settle("F1", "fixed", "--note", "done")
        self.diff()

    def test_only_the_user_can_reject_a_blocker(self):
        self.answers(answer(finding(severity="blocker")))
        self.diff()
        self.assertIn("only the user", self.settle("F1", "rejected", "--note", "wrong", code=1))
        self.assertEqual(len(self.settle("F1", "escalated", "--note", "disputed")["waiting"]), 1)
        self.assertEqual(self.settle("F1", "rejected", "--note", "user agrees", "--user-decided")["waiting"], [])

    def test_failed_fix_is_reopened_but_rejection_stays_closed(self):
        self.answers(answer(finding("one"), finding("two")))
        self.diff()
        self.settle("F1", "fixed", "--note", "patched")
        self.settle("F2", "rejected", "--note", "tested at b.py:4")
        self.answers(answer(finding("still one", reopens="F1"), finding("two again", reopens="F2"), finding("three")))
        report = self.diff()
        self.assertIn("tested at b.py:4", self.calls()[0]["prompt"])
        self.assertEqual([f["id"] for f in report["results"][0]["findings"]], ["F1", "F3"])
        self.assertEqual([f["id"] for f in json.loads(self.script("status").stdout)["settled"]], ["F2"])

    def test_most_serious_reopening_wins(self):
        (self.tmp / "spec.md").write_text("Build it.")
        spec = ("spec", "--spec", str(self.tmp / "spec.md"), "--author", "claude", "--author-model", "opus")
        name = ("--subject", "s")
        self.answers(answer(finding("one")), answer(), answer())
        self.script(*spec, *name)
        self.settle("F1", "fixed", "--note", "patched", *name)
        self.answers(*[answer(finding("still", s, "F1")) for s in ("minor", "blocker", "minor")])
        report = json.loads(self.script(*spec, *name).stdout)
        self.assertEqual([(f["id"], f["severity"]) for f in report["waiting"]], [("F1", "blocker")])

    def test_repeated_finding_is_recognised_without_its_id(self):
        self.answers(answer(finding("one", "blocker"), finding("two")))
        self.diff()
        self.settle("F1", "escalated", "--note", "disputed")
        self.settle("F2", "fixed", "--note", "patched")
        report = self.diff()
        self.assertEqual([f["id"] for f in report["results"][0]["findings"]], ["F2"])
        self.assertEqual([f["id"] for f in report["waiting"]], ["F1", "F2"])

    def test_a_note_is_required_and_the_decider_is_recorded(self):
        self.answers(answer(finding()))
        self.diff()
        self.assertIn("note is empty", self.settle("F1", "rejected", "--note", " ", code=1))
        self.assertEqual(self.settle("F1", "rejected", "--note", "x", "--user-decided")["settled"][0]["decided_by"], "user")

    def test_settling_in_parallel_loses_nothing(self):
        self.answers(answer(*[finding(str(n)) for n in range(8)]))
        self.diff()
        running = [subprocess.Popen([sys.executable, str(SCRIPT), "settle", f"F{n}", "fixed", "--note", "x"],
                                    cwd=self.repo, env=self.env, stdout=subprocess.DEVNULL) for n in range(1, 9)]
        self.assertEqual([p.wait() for p in running], [0] * 8)
        self.assertEqual(json.loads(self.script("status").stdout)["waiting"], [])

    def test_rounds_are_shared_between_worktrees(self):
        self.diff("--subject", "spec-1")
        self.git("worktree", "add", "-q", str(self.tmp / "other"))
        out = subprocess.run([sys.executable, str(SCRIPT), "status", "--subject", "spec-1"], cwd=self.tmp / "other",
                             env=self.env, capture_output=True, text=True).stdout
        self.assertEqual(json.loads(out)["round"], 1)

    def test_settling_during_a_review_is_kept(self):
        self.answers(answer(finding(severity="blocker")))
        self.diff()
        self.settle("F1", "escalated", "--note", "disputed")
        self.answers("hang", answer(finding("new")))
        running = subprocess.Popen([sys.executable, str(SCRIPT), "diff", "--base", "main", "--author", "claude",
                                    "--author-model", "opus"], cwd=self.repo, stdout=subprocess.DEVNULL,
                                   env={**self.env, "DEV_REVIEW_TIMEOUT": "0.35"})
        while not self.calls():
            time.sleep(0.01)
        self.settle("F1", "rejected", "--note", "user says no", "--user-decided")
        self.assertIn("still running", self.diff(code=1))
        self.assertEqual(running.wait(), 0)
        status = json.loads(self.script("status").stdout)
        self.assertEqual([f["id"] for f in status["settled"]], ["F1"])
        self.assertEqual([f["id"] for f in status["waiting"]], ["F2"])

    def test_stops_after_three_rounds(self):
        self.diff()
        self.diff()
        self.answers(answer(finding()))
        self.assertEqual(self.diff()["rounds_left"], 0)
        self.assertIn("3 rounds are done. Still open: F1.", self.diff(code=1))
        self.answers(answer())
        self.assertEqual(self.diff("--restart")["round"], 1)


if __name__ == "__main__":
    unittest.main()
