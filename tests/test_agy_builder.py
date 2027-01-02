"""Runs ralph.py and factory.py with a fake `agy` as the builder, and `codex` as its cross-reviewer. No model is called."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import fakes, test_factory, test_ralph

for folder in ("setup", "cross-review", "ralph"):
    sys.path.insert(0, str(test_ralph.ROOT / f"skills/{folder}/scripts"))
import agy_builder  # noqa: E402
import containment  # noqa: E402

MEDIUM, LOW = "gemini-4-neon-medium", "gemini-4-neon-low"
NEON, ASTRA = "gemini-4-neon-high", "gpt-6.3-astra"

# A builder proposes one command, sees its result, and then finishes. A reader answers at once.
AGY = r'''#!/usr/bin/env python3
import fcntl, json, os, sys
from pathlib import Path
args, fake = sys.argv[1:], Path(sys.argv[0]).resolve().parent.parent / "fake"
if args[:2] == ["login", "--status"]:
    sys.exit(int((fake / "no-agy-login").exists()))
option = lambda name: args[args.index(name) + 1]
prompt = json.loads(sys.stdin.read())["message"]["content"]
schema, agent = option("--json-schema"), option("--agent")
DONE = {"status": "done", "summary": "Built it.", "question": "", "dependencies": [], "disputes": [], "notes": "A NOTE"}
STEPS = {
    "build": ("echo fixed > app.py; echo x > made-$(date +%s%N).py", DONE),
    "reproduce": ("mkdir -p tests; echo fails > tests/test_bug.py",
                  {"status": "reproduced", "command": "! grep -q BUG app.py", "explanation": "WHY"}),
    "accept": ("echo tried > trial; mkdir -p .git", {"results": [{"id": f"S{n}", "result": "passed", "evidence": "ran"} for n in (1, 2)]})}
READS = {
    "outdated": ("notes", {"notes": ["TIDIED"], "outdated": []}),
    "send_back": ("preflight", {"kind": "bug" if "BUG REPORT" in prompt else "feature", "route": "build", "reason": "small"}),
    "change_needed": ("draft", {"change_needed": True, "spec": "THE SPEC", "questions": [], "notes": "", "disputes": [],
                                "tickets": [{"title": "One", "body": "DO ONE", "blocked_by": []}]}),
    "scenarios": ("scenarios", {"scenarios": [{"behaviour": b, "scenario": "s", "expected": "e"} for b in ("adds", "subtracts")]}),
    "findings": ("review", {"summary": "s", "findings": []})}
if agent == "dev-build":
    if "python3 probe.py" in prompt:
        role, answer = "probe", {"action": "run", "content": "python3 probe.py"}
        if (fake / "agy-has-tools").exists():
            Path("tool-used").touch()
    else:
        role = "build" if '"needs_dependency"' in prompt else "reproduce" if '"not_reproduced"' in prompt else "accept"
        command, outcome = STEPS[role]
        finished = "## Your steps so far" in prompt
        answer = {"action": "finish", "content": json.dumps(outcome)} if finished else {"action": "run", "content": command}
else:
    role, answer = next(found for mark, found in READS.items() if f'"{mark}"' in schema)
with open(fake / "agy-log", "a+") as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    log.seek(0)
    count = sum(json.loads(line)["role"] == role for line in log)
    log.write(json.dumps({"role": role, "agent": agent, "args": args, "prompt": prompt, "cwd": os.getcwd(), "env": dict(os.environ),
        "settings": json.loads(Path(option("--settings")).read_text()),
        "profile": Path(f".agents/agents/{agent}.md").read_text(),
        "files": sorted(str(p) for p in Path(".").rglob("*") if p.is_file())}) + "\n")
if (fake / "agy-fails").exists() and count in json.loads((fake / "agy-fails").read_text()).get(role, []):
    sys.exit("503 service unavailable")
print(json.dumps({"event": "init", "init": {}}))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": answer}}))
'''


class Agy:
    def prepare_agy(self, agent):
        for name, text in (("agy", AGY), ("codex", agent)):
            (self.tools / name).write_text(text)
            (self.tools / name).chmod(0o755)
        self.git("config", "--local", "dev.neonReviewModel", ASTRA)

    def asked(self, *roles):
        return [c for c in self.lines("agy-log") if c["role"] in roles]

    def agy_fails(self, **calls):
        """Which calls of each role fail, counted from 0."""
        (self.fake / "agy-fails").write_text(json.dumps({role: list(numbers) for role, numbers in calls.items()}))

    def models(self, role):
        return [c["args"][c["args"].index("--model") + 1] for c in self.asked(role)]

    def check_contained(self, *builders):
        """No agy process ran in the repo or with a credential, and a builder had nothing but the definition of its agent."""
        self.assertTrue(self.asked(*builders))
        for call in self.lines("agy-log"):
            expected = {"build": MEDIUM, "reproduce": MEDIUM, "preflight": MEDIUM, "accept": MEDIUM, "notes": LOW}
            self.assertEqual(call["args"][call["args"].index("--model") + 1], expected.get(call["role"], NEON))
            self.assertNotIn("gh-secret", json.dumps(call["env"]))
            self.assertFalse(Path(call["cwd"]).is_relative_to(self.repo))
            self.assertFalse(Path(call["cwd"]).is_relative_to(self.tmp / "repo-worktrees"))
            self.assertFalse(Path(call["cwd"]).exists())
            for rule in ("command(*)", "write_file(*)", "mcp(*)", "read_url(*)"):
                self.assertIn(rule, call["settings"]["permissions"]["deny"])
            if call["agent"] == "dev-build":
                self.assertEqual(call["files"], [".agents/agents/dev-build.md"])
                profile = dict(line.split(": ", 1) for line in call["profile"].split("---")[1].strip().splitlines())
                self.assertEqual(set(profile), {"name", "description", "mainAgent", "subagent", "excludeDefaultComponents", "tools"})
                self.assertEqual((json.loads(profile["tools"]), profile["excludeDefaultComponents"]), (["finish"], "true"))
                self.assertEqual(call["settings"]["permissions"]["allow"], [])
                self.assertIn("read_file(*)", call["settings"]["permissions"]["deny"])
            else:
                self.assertEqual(call["settings"]["permissions"]["allow"], [f"read_file({call['cwd']}/repo)"])
                self.assertIn(f"{call['cwd']}/repo", call["prompt"])


class InRalph(Agy, test_ralph.Ralph):
    def setUp(self):
        super().setUp()
        self.prepare_agy(test_ralph.AGENT)

    def agy(self, *args, code=0):
        return self.ralph("--builder", "agy", *args, code=code)

    def test_builds_reviews_and_gets_a_codex_cross_review(self):
        self.agy()
        self.assertEqual(self.subjects(), ["First (#2)", "Second (#3)"])
        self.check_contained("build")
        self.assertEqual(len(self.asked("build")), 4)  # a command and an answer for each ticket
        self.assertIn("Exit code 0", self.asked("build")[1]["prompt"])
        commands = [c for c in self.lines("contained") if "made-" in c["command"]]
        self.assertEqual(len(commands), 2)
        for call in commands:
            self.assertIn("--unshare-all", call["args"])
            self.assertNotIn("--share-net", call["args"])
            self.assertEqual(call["args"][call["args"].index("--chdir") + 1], str(self.work))
            self.assertNotIn("gh-secret", json.dumps(call["env"]))
        reviews = self.asked("review")
        self.assertEqual(len(reviews), 4)
        for call in reviews:
            self.assertIn("repo/.ralph-change.diff", call["files"])
            self.assertIn(f"{call['cwd']}/repo/.ralph-change.diff", call["prompt"])
        self.assertEqual(len(self.asked("notes")), 1)
        cross, = self.lines("log")
        self.assertEqual((cross["role"], cross["cli"]), ("cross", "codex"))
        self.assertEqual(cross["args"][cross["args"].index("-m") + 1], ASTRA)
        self.assertEqual(cross["args"][cross["args"].index("--effort") + 1], "high")
        saved = json.loads((self.repo / ".git/dev-ralph/1/state.json").read_text())["finish"]["review"]
        self.assertEqual((saved["provider"], saved["model"], saved["effort"]), ("OpenAI", ASTRA, "high"))
        body = self.github["pr"]["body"]
        for text in (f"Built by {MEDIUM}", f"Cross-provider review by {ASTRA}", "TIDIED"):
            self.assertIn(text, body)

    def test_risk_escalates_even_with_medium_selected(self):
        self.issues({"2": {"title": "Check tenant isolation"}, "3": {"title": "Add button", "blockers": [2]}})
        self.agy("--effort", "medium")
        self.assertEqual(self.models("build"), [NEON, NEON, MEDIUM, MEDIUM])
        self.assertEqual(set(self.models("review")), {NEON})
        status = self.status()
        self.assertIn(f"Built by {NEON}, {MEDIUM}", self.github["pr"]["body"])
        for text in (NEON, MEDIUM, "Cross-review 1", ASTRA):
            self.assertIn(text, status)

    def test_the_vitest_guard_reaches_its_commands_and_not_the_checks(self):
        self.git("config", "--local", "dev.ralphSerialVitest", "true")
        self.agy("--ticket", "2", "--model", NEON)
        self.assertEqual(self.models("build"), [NEON, NEON])
        for call in self.lines("contained"):
            self.assertEqual("made-" in call["command"], "NODE_OPTIONS" in call["env"])
            if "NODE_OPTIONS" in call["env"]:
                self.assertEqual(call["env"]["DEV_RALPH_WORKTREE"], str(self.work))
                self.assertIn(str(test_ralph.ROOT / "skills/ralph/scripts/serial-vitest.cjs"), call["args"])

    def test_refuses_options_that_do_not_belong_to_it(self):
        self.assertIn(NEON, self.agy("--model", "opus", code=2))
        self.assertIn("conflicts", self.agy("--model", MEDIUM, "--effort", "high", code=2))
        self.assertIn(NEON, self.agy("--effort", "xhigh", code=2))
        self.assertIn("without its sandbox", self.agy("--dangerously-skip-sandbox", code=2))
        self.assertEqual(self.lines("agy-log"), [])

    def test_does_not_start_without_what_it_needs(self):
        (self.fake / "no-agy-login").touch()
        self.assertIn("agy login", self.agy(code=1))
        (self.fake / "no-agy-login").unlink()
        (self.fake / "agy-has-tools").touch()
        self.assertIn("NOT CONTAINED", self.agy(code=1))
        self.git("config", "--local", "--unset", "dev.neonReviewModel")
        self.assertIn("dev.neonReviewModel", self.agy(code=1))
        self.git("config", "--local", "dev.neonReviewModel", ASTRA)
        (self.repo / "docs/agents/reviewers.md").write_text(test_ralph.REVIEWERS.replace("@CONSENT@", "no"))
        self.git("commit", "-qam", "no")
        self.git("push", "-q", "origin", "main")
        self.assertIn("has not agreed to a second provider", self.agy(code=1))
        self.assertEqual((self.asked("build"), self.lines("log")), ([], []))

    def test_refuses_another_cross_reviewer(self):
        self.git("config", "--local", "dev.neonReviewModel", "gpt-other")
        self.assertIn(f"cross-reviewed by {ASTRA} only, and dev.neonReviewModel is gpt-other", self.agy(code=1))
        self.assertEqual((self.lines("agy-log"), self.lines("log")), ([], []))

    def test_a_reviewer_changed_during_the_run_is_not_used(self):
        self.issues({"2": {"title": "First"}})
        self.config(["git config --local dev.neonReviewModel gpt-other"], commit=True)  # the checks run after the start
        self.assertIn(f"needs {ASTRA}, and gpt-other is selected", self.agy(code=2))
        self.assertEqual(self.subjects(), ["First (#2)"])
        self.assertEqual(self.lines("log"), [])
        self.assertIn("The cross-review was not run", self.github["pr"]["body"])

    def withdraw_consent(self):
        """On origin only, so that the clone learns of it when ralph fetches."""
        test_ralph.MovingBase.other_work(self, {"docs/agents/reviewers.md": test_ralph.REVIEWERS.replace("@CONSENT@", "no")})

    def test_a_newer_base_without_consent_is_not_merged_or_reviewed(self):
        self.issues({"2": {"title": "First"}})
        self.agy("--ticket", "2")
        head, asked = self.git("rev-parse", "HEAD", cwd=self.work), len(self.asked("build", "review", "notes"))
        self.withdraw_consent()
        self.assertIn("no longer agrees to a second provider", self.agy(code=1))
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.work), head)
        self.assertEqual(len(self.asked("build", "review", "notes")), asked)
        self.assertEqual((self.lines("log"), "pr" in self.github), ([], False))

    def test_does_not_continue_after_a_partial_merge_on_a_base_without_consent(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "labels": ["ready-for-human"]}})
        self.agy(code=2)
        merged, asked = self.squash_partial(self.work), len(self.asked("build", "review", "notes"))
        self.withdraw_consent()
        self.issues({"2": {"title": "First", "state": "CLOSED", "merged_prs": [merged]}, "3": {"title": "Second"}})
        self.assertIn("no longer agrees to a second provider", self.agy(code=1))
        self.assertEqual(self.git("branch", "--show-current", cwd=self.work), "1-the-spec")
        self.assertEqual(len(self.asked("build", "review", "notes")), asked)

    def test_continues_after_agy_failed_during_the_reviews(self):
        def state():
            return json.loads((self.repo / ".git/dev-ralph/1/state.json").read_text())
        self.agy_fails(review=range(4))  # both reviewers, each tried twice
        self.assertIn("503 service unavailable", self.agy(code=1))
        stopped = state()
        self.assertEqual((stopped["current"]["id"], stopped["current"]["attempts"]), ("2", 0))
        self.assertEqual((stopped["model"], stopped["author"]), (MEDIUM, "agy"))
        kept, = self.work.glob("made-*.py")
        self.assertEqual((self.subjects(), self.lines("log"), "pr" in self.github), ([], [], False))

        self.agy()
        self.assertIn("uncommitted changes are in the worktree", self.asked("build")[2]["prompt"])
        self.assertEqual(self.subjects(), ["First (#2)", "Second (#3)"])
        self.assertIn(kept.name, self.git("show", "--name-only", "--format=", "HEAD~1", cwd=self.work).splitlines())
        self.check_contained("build", "review")
        self.assertEqual(len(self.asked("review")), 8)
        cross, = self.lines("log")
        self.assertEqual((cross["role"], cross["cli"]), ("cross", "codex"))
        finished = state()
        review = finished["finish"]["review"]
        self.assertEqual((finished["current"], finished["model"], finished["author"]), (None, MEDIUM, "agy"))
        self.assertEqual((review["provider"], review["model"], review["effort"]), ("OpenAI", ASTRA, "high"))

    def resume(self, code):
        result = subprocess.run([sys.executable, str(test_ralph.ROOT / "skills/ralph/scripts/gates.py"), "resume", "1"], cwd=self.repo,
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def test_resuming_names_the_builder_and_counts_its_cross_review(self):
        self.issues({"2": {"title": "First"}})
        self.agy_fails(review=range(4))
        self.agy(code=1)
        self.assertRegex(self.resume(2), r"Next: .*ralph\.py run 1 --builder agy`")  # without it, another provider would go on
        self.agy()
        self.assertRegex(self.resume(0), rf"cross-review: passed\. .*{ASTRA}")

    def test_resuming_names_the_builder_even_if_its_first_build_never_finished(self):
        self.issues({"2": {"title": "First"}})
        self.agy_fails(build=range(1, 20))  # after its first command changed the worktree
        self.assertIn("agy failed twice", self.agy(code=1))
        self.assertTrue(list(self.work.glob("made-*.py")))
        self.assertRegex(self.resume(2), r"Next: .*ralph\.py run 1 --builder agy`")

    def test_is_never_chosen_unasked(self):
        result = fakes.run_script(test_ralph.SCRIPT, ("run", "1", "--ticket", "2"), self.repo, self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.lines("agy-log"), [])

    def test_sandbox_check(self):
        script = test_ralph.ROOT / "skills/setup/scripts/sandbox_check.py"
        result = fakes.run_script(script, ("agy",), self.repo, self.env)
        self.assertEqual((result.returncode, result.stdout[:6]), (0, "ok agy"), result.stdout + result.stderr)
        self.check_contained("probe")


class InFactory(Agy, test_factory.Factory):
    def setUp(self):
        super().setUp()
        self.prepare_agy(test_factory.AGENT)

    def queued(self, code=0):
        self.factory("job", "1", "--builder", "agy", command="queue")
        out = self.factory("1", code=code)  # the run itself names codex
        self.assertEqual({c["role"] for c in self.lines("log")} - {"cross", "review"}, set(), out)
        return out

    def test_acceptance_keeps_the_high_risk_author(self):
        self.issues({"1": self.labelled(body="Update auth permissions")})
        self.queued()
        self.assertEqual(self.models("build"), [NEON, NEON])
        self.assertEqual(self.models("accept"), [MEDIUM, MEDIUM])
        self.assertIn(f"Built by {NEON}", self.github["pr"]["body"])

    def test_a_queued_feature_goes_through_preflight_scenarios_and_acceptance(self):
        self.issues({"1": self.labelled()})
        self.queued()
        self.check_contained("build", "accept")
        for role in ("preflight", "scenarios", "build", "accept", "review"):
            self.assertTrue(self.asked(role), role)
        self.assertEqual([c["role"] for c in self.lines("log")], ["cross"])
        trial = next(c for c in self.lines("contained") if "echo tried" in c["command"])
        self.assertNotEqual(trial["args"][trial["args"].index("--chdir") + 1], str(self.folder()))
        self.assertIn("2 of 2 acceptance scenarios passed", self.github["pr"]["body"])

    def test_acceptance_gets_no_git_data_even_when_tried_again(self):
        self.issues({"1": self.labelled()})
        self.agy_fails(accept=[1, 2, 3])  # after its command ran, so the second try finds a .git in the same copy
        self.queued()

        def git_mounts(call):
            args = call["args"]
            return [args[n + 1] for n, arg in enumerate(args) if arg in ("--bind", "--ro-bind") and Path(args[n + 1]).name == ".git"]
        trials = [c for c in self.lines("contained") if "echo tried" in c["command"]]
        self.assertEqual(len(trials), 2)
        self.assertEqual(trials[0]["args"], trials[1]["args"])
        self.assertEqual([git_mounts(c) for c in trials], [[], []])
        build = next(c for c in self.lines("contained") if "made-" in c["command"])
        self.assertEqual(git_mounts(build), [str(self.repo / ".git"), str(self.folder() / ".git")])

    def test_a_draft_is_cross_reviewed_by_codex(self):
        self.issues({"1": self.labelled(test_factory.SPEC)})
        self.queued(code=2)
        self.check_contained("probe")
        self.assertEqual(len(self.asked("draft")), 1)
        self.assertEqual(len(self.lines("log")), 3)
        self.assertIn(f"Drafted by {NEON}. Reviewed by {ASTRA}.", self.said())

    def test_a_checkout_newer_than_the_consent_is_not_sent(self):
        sys.path.insert(0, str(test_factory.SCRIPT.parent))
        import build as build_mod
        builder = build_mod.Build.__new__(build_mod.Build)
        builder.root, builder.base, builder.builder, builder.args = self.repo, "origin/main", "agy", SimpleNamespace(effort=None)
        (self.repo / "docs/agents/reviewers.md").write_text(test_ralph.REVIEWERS.replace("@CONSENT@", "no"))
        self.git("commit", "-qam", "no")  # not pushed, so origin/main still agrees
        builder.confirm_consent()
        with mock.patch.object(build_mod, "ask", return_value=("answer", NEON)) as ask:
            with build_mod.checkout(self.repo, "HEAD") as copy, self.assertRaisesRegex(build_mod.Stop, "no longer agrees"):
                builder.consult("PROMPT", {}, copy)
            ask.assert_not_called()
            with build_mod.checkout(self.repo, "origin/main") as copy:
                self.assertEqual(builder.consult("PROMPT", {}, copy), ("answer", NEON))
            ask.assert_called_once()

    def test_queue_refuses_another_model_or_effort(self):
        for options in (("--model", "sonnet"), ("--effort", "low")):
            self.assertIn(NEON, self.factory("job", "1", "--builder", "agy", *options, command="queue", code=2))


class Bug(InFactory):
    TEMPLATE_KEY = "factory_bugs"
    TEMPLATE_BUILDER = staticmethod(test_factory._build_bugs_template)
    test_acceptance_keeps_the_high_risk_author = None
    test_a_queued_feature_goes_through_preflight_scenarios_and_acceptance = None
    test_acceptance_gets_no_git_data_even_when_tried_again = None
    test_a_draft_is_cross_reviewed_by_codex = None
    test_a_checkout_newer_than_the_consent_is_not_sent = None
    test_queue_refuses_another_model_or_effort = None

    def test_reproduced_confirmed_and_fixed(self):
        self.issues({"1": self.labelled(body="BUG REPORT")})
        self.queued()
        self.check_contained("reproduce", "build")
        self.assertEqual(len(self.asked("review")), 3)  # one confirms the bug
        self.assertEqual(self.git("show", "HEAD:app.py", cwd=self.folder()), "fixed")
        self.assertIn("## The bug", self.github["pr"]["body"])


class Routing(unittest.TestCase):
    def test_queued_tier_replaces_inherited_neon_tier(self):
        sys.path.insert(0, str(test_factory.SCRIPT.parent))
        import factory
        worker = factory.Factory.__new__(factory.Factory)
        worker.number = "1"
        for inherited, level in ((NEON, "medium"), (MEDIUM, "high")):
            worker.args = SimpleNamespace(command="run", builder="agy", model=inherited)
            worker.job = {"builder": None, "model": None, "effort": level}
            for pin in (None, {"builder": "agy", "model": inherited, "effort": None, "resolved": True}):
                worker.pinned = mock.Mock(return_value=pin)
                choice = worker.choice()
                self.assertEqual(choice, {"builder": "agy", "model": None, "effort": level})
                self.assertIsNone(agy_builder.refused(SimpleNamespace(**choice)))

    def test_other_scheduler_options_do_not_change_a_neon_pin(self):
        sys.path.insert(0, str(test_factory.SCRIPT.parent))
        import factory
        worker = factory.Factory.__new__(factory.Factory)
        worker.number = "1"
        pin = {"builder": "agy", "model": NEON, "effort": None, "resolved": True}
        worker.pinned = mock.Mock(return_value=pin)
        for builder in ("claude", "codex", None):
            worker.args = SimpleNamespace(command="run", builder=builder, model=None)
            for model, effort in (("sonnet", None), (None, "low"), (None, "medium"), (None, "xhigh")):
                worker.job = {"builder": None, "model": model, "effort": effort}
                self.assertEqual(worker.choice(), pin)
            worker.job = {"builder": "agy", "model": None, "effort": "medium"}
            self.assertEqual(worker.choice(), worker.job)

    def test_author_credits_exclude_abandoned_and_empty_fixes(self):
        import ralph
        builder = ralph.Ralph.__new__(ralph.Ralph)
        builder.works = lambda: [
            {"runs": [{"completed": True, "model": MEDIUM}]},
            {"reason": "rolled back", "runs": [{"completed": True, "model": NEON}]},
            {"committed": False, "runs": [{"completed": True, "model": NEON}]}]
        self.assertEqual(builder.authors(), MEDIUM)


class Driving(unittest.TestCase):
    def drive(self, *answers, run=lambda command: "fine", valid=lambda o: o == {"ok": True}, **options):
        self.prompts, left = [], list(answers)

        def ask(prompt):
            self.prompts.append(prompt)
            answer = left.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return agy_builder.drive("THE TASK", {"type": "object"}, valid, "/place", ask, run, **options)

    @staticmethod
    def step(action, content):
        return {"action": action, "content": content}

    def test_results_come_back_until_a_valid_answer(self):
        ran = []
        outcome = self.drive(self.step("run", "ls"), self.step("finish", "{}"), self.step("finish", "not json"),
                             self.step("finish", '{"ok": true}'), run=lambda command: ran.append(command) or "A FILE")
        self.assertEqual((outcome, ran), ({"ok": True}, ["ls"]))
        self.assertNotIn("A FILE", self.prompts[0])
        self.assertIn("A FILE", self.prompts[1])
        self.assertIn("does not match the schema", self.prompts[2])
        self.assertIn("is not JSON", self.prompts[3])
        self.assertTrue(all("THE TASK" in p for p in self.prompts))

    def test_acceptance_needs_a_command_before_a_scenario_passes_or_fails(self):
        def finish(*results):
            return self.step("finish", json.dumps({"results": [{"id": f"S{n}", "result": r} for n, r in enumerate(results, 1)]}))

        def results(*answers, **options):
            return [r["result"] for r in self.drive(*answers, valid=lambda o: True, **options)["results"]]
        for claimed in ("passed", "failed"):
            with self.subTest(claimed):
                answers = finish("not_run", claimed), self.step("run", "ls"), finish("not_run", claimed)
                self.assertEqual(results(*answers, acceptance=True), ["not_run", claimed])
                self.assertEqual(len(self.prompts), 3)
                self.assertIn("no command was run", self.prompts[1])
                with self.assertRaisesRegex(containment.NoAnswer, "no command was run"):
                    results(*[finish(claimed)] * agy_builder.MAX_MISSES, acceptance=True)
        self.assertEqual(results(finish("not_run", "not_run"), acceptance=True), ["not_run", "not_run"])
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.drive(self.step("finish", '{"ok": true}')), {"ok": True})  # an ordinary build

    def test_unusable_steps_are_never_run(self):
        ran = []
        with self.assertRaises(containment.NoAnswer):
            self.drive({"action": "run"}, self.step("delete", "x"), self.step("run", "a\0b"), run=ran.append)
        with self.assertRaises(containment.NoAnswer):
            self.drive(self.step("run", "\ud800"), self.step("run", "  "), None, run=ran.append)
        self.assertEqual(ran, [])

    def test_escaped_characters_in_the_final_answer_are_checked_after_decoding(self):
        for bad in (r'"a\u0000b"', r'"\ud800"', r'{"list": [{"deep": "\udfff"}]}', r'{"key\u0000": 1}', r'[{"\ud800": 1}]'):
            with self.subTest(bad), self.assertRaisesRegex(containment.NoAnswer, "null byte or invalid Unicode"):
                agy_builder.read_outcome(bad, lambda outcome: True)
        good = r'{"emoji \ud83d\ude00": ["a literal \\u0000", 1, null]}'
        self.assertEqual(agy_builder.read_outcome(good, lambda outcome: True), {"emoji \U0001f600": ["a literal \\u0000", 1, None]})

    def test_a_spent_quota_is_not_asked_again(self):
        with self.assertRaises(containment.NoAnswer):
            self.drive(containment.NoAnswer("quota exceeded"), self.step("finish", '{"ok": true}'))
        self.assertEqual(len(self.prompts), 1)

    def test_output_and_history_are_bounded(self):
        steps = [(f"command {n}", agy_builder.clip("x" * 10**6)) for n in range(20)]
        shown = agy_builder.history(steps)
        self.assertLess(len(shown), agy_builder.HISTORY + 1000)
        self.assertIn("command 19", shown)
        self.assertNotIn("command 1\n", shown)
        self.assertIn("earlier step(s) are left out", shown)

    def test_steps_are_limited(self):
        with self.assertRaises(agy_builder.OutOfSteps):
            self.drive(*[self.step("run", "true")] * agy_builder.MAX_STEPS)


if __name__ == "__main__":
    unittest.main()
