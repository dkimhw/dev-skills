"""Resumes work with gates.py in fresh processes: fake `gh` data, a real git, and nothing remembered. No model is called."""
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests import test_ralph
from tests.test_ralph import ROOT, finding

SCRIPT = ROOT / "skills/ralph/scripts/gates.py"
sys.path.insert(0, str(SCRIPT.parent))
import gates  # noqa: E402
from gates import cross_review  # noqa: E402
URL = "https://github.com/o/r/pull/7"
WRITES = {("issue", "edit"), ("issue", "comment"), ("pr", "create"), ("pr", "edit"), ("pr", "ready"), ("pr", "merge"), ("pr", "comment")}


class Gates(test_ralph.Ralph):
    """Each call is its own process, so all it can know is what was saved."""

    def gates(self, *args, code=0, cwd=None):
        result = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd or self.work, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def resume(self, code=2, cwd=None):
        """{gate: result}, the next step, and what may not happen yet."""
        self.text = self.gates("resume", "1", code=code, cwd=cwd or self.repo)
        lines = self.text.splitlines()
        found = {name: rest.split(".")[0] for name, _, rest in (x.strip().partition(": ") for x in lines if x.startswith("  ") and x[2] != " ")}
        self.next = next(x for x in lines if x.startswith("Next: "))
        self.kept = next((x for x in lines if x.startswith("Not yet: ")), "")
        return found

    def update(self, **more):
        """Change what GitHub says. `pr` and `issue` are merged into what is there."""
        db = self.github
        db["pr"] = {**db.get("pr", {}), **more.pop("pr", {})}
        db["issues"]["1"].update(more.pop("issue", {}))
        db.update(more)
        (self.fake / "github.json").write_text(json.dumps({k: v for k, v in db.items() if v != {}}))

    def offline(self):
        """Neither `gh` nor origin answers. Returns what undoes it."""
        gh, origin = self.tools / "gh", self.tmp / "origin"
        kept = gh.read_bytes()
        gh.write_text("#!/bin/sh\necho 'error connecting to api.github.com' >&2\nexit 1\n")
        origin.rename(self.tmp / "gone")

        def back():
            gh.write_bytes(kept)
            (self.tmp / "gone").rename(origin)
        return back

    def refuse(self, *verb, error="HTTP 502"):
        """`gh` fails for this, and answers everything else."""
        front = self.tmp / "front"  # before the fake, which has to stay where it is
        front.mkdir(exist_ok=True)
        (front / "gh").write_text(f"""#!/bin/sh
if [ "$1 $2" = "{' '.join(verb)}" ]; then echo "{error}" >&2; exit 1; fi
exec "{self.tools / 'gh'}" "$@"
""")
        (front / "gh").chmod(0o755)
        self.env["PATH"] = f"{front}:{self.env['PATH']}"

    def move_main(self, name="other.py"):
        self.git("checkout", "-q", "main")
        (self.repo / name).write_text("theirs\n")
        self.git("add", name)
        self.git("commit", "-qm", "Other work")
        self.git("push", "-q", "origin", "main")
        return self.git("rev-parse", "HEAD")

    def written(self):
        return [c for c in self.lines("gh-log") if tuple(c[:2]) in WRITES]


class Interactive(Gates):
    """A session of `dev:implement` on an issue without tickets."""

    def setUp(self):
        super().setUp()
        self.issues({})
        self.git("worktree", "add", "-q", "-b", "1-the-spec", str(self.work), "origin/main")

    def write(self, text="one\n", name="a.py"):
        (self.work / name).write_text(text)

    def commit(self):
        self.git("add", "-A", cwd=self.work)
        self.git("commit", "-qm", "The change (#1)", cwd=self.work)

    def publish(self, **pr):
        self.git("push", "-q", "origin", "1-the-spec", cwd=self.work)
        self.update(pr={"number": 7, "url": URL, "headRefName": "1-the-spec", "baseRefName": "main", "isDraft": True, **pr})

    def finished(self):
        """Everything passed, and the draft is open."""
        self.write()
        self.gates("checks", "1")
        self.gates("record", "1", "code-review", "passed")
        self.gates("record", "1", "cross-review", "passed")
        self.commit()
        self.publish()

    def test_a_failed_review_outlives_the_session_and_a_draft(self):
        self.write()
        self.gates("checks", "1")
        self.gates("record", "1", "code-review", "failed", "--finding", "should-fix: a.py:1 loses the last row", "--finding", "minor: a.py:2 odd name")
        for published in (False, True):
            if published:  # as if an agent had gone on regardless
                self.commit()
                self.publish()
            found = self.resume()
            self.assertEqual((found["checks"], found["code-review"]), ("passed", "failed"))
            self.assertIn("R1 (should-fix, open) a.py:1: loses the last row", self.text)
            self.assertIn("Settle R1", self.next)
            self.assertRegex(self.kept, r"merge \(.*code-review")
        self.assertEqual(found["pull request"], "passed")

    def test_committing_what_was_reviewed_keeps_the_results(self):
        self.write()
        self.gates("checks", "1")
        self.gates("record", "1", "code-review", "passed")
        self.assertIn("Commit what was checked", self.resume() and self.next)
        self.assertIn("merge (", self.kept)
        self.assertNotIn("commit (", self.kept)
        self.commit()
        found = self.resume()
        self.assertEqual((found["work"], found["checks"], found["code-review"], found["cross-review"]), ("passed", "passed", "passed", "pending"))
        self.assertIn("dev:cross-review", self.next)

    def test_an_edit_in_the_same_moment_as_the_commit_is_seen(self):
        """Git reads a file again if it is as new as the index, so the age of the index has to be kept."""
        self.finished()
        self.git("config", "core.trustctime", "false", cwd=self.work)  # the only time that a test cannot set
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index", cwd=self.work))
        for path in (self.work / "a.py", index):
            os.utime(path, (10 ** 9, 10 ** 9))
        self.git("update-index", "--refresh", cwd=self.work)
        self.write("two\n")  # as long as what was there
        for path in (self.work / "a.py", index):
            os.utime(path, (10 ** 9, 10 ** 9))
        found = self.resume()
        self.assertEqual((found["work"], found["checks"]), ("pending", "pending"))
        self.assertEqual(cross_review.revision("origin/main", self.work)["tree"], gates.tree_of(self.work))

    def test_everything_passed_leaves_merging_to_the_user(self):
        self.finished()
        found = self.resume(code=0)
        self.assertEqual(found["CI"], "skipped")
        self.assertIn("The user decides about merging", self.next)
        self.assertEqual(self.kept, "")
        before = self.git("rev-parse", "HEAD", cwd=self.work)
        self.assertEqual(self.resume(code=0), found)
        self.assertEqual((self.git("rev-parse", "HEAD", cwd=self.work), self.written()), (before, []))

    def test_a_new_commit_needs_its_own_results(self):
        self.finished()
        self.write("two\n")
        self.commit()
        found = self.resume()
        self.assertEqual({found[g] for g in ("checks", "code-review", "cross-review", "pull request", "CI")}, {"pending"})
        self.assertIn("does not cover what is here now", self.text)
        self.assertIn("checks 1", self.next)
        self.git("reset", "-q", "--hard", "HEAD^", cwd=self.work)
        self.assertEqual(self.resume(code=0)["checks"], "passed")  # the old results are still true of the old files

    def test_a_review_of_later_work_adds_to_the_earlier_one(self):
        self.finished()
        first = self.git("rev-parse", "HEAD", cwd=self.work)
        self.write("two\n", "b.py")
        self.gates("record", "1", "code-review", "passed", "--since", first)
        self.commit()
        found = self.resume()
        self.assertEqual((found["code-review"], found["cross-review"]), ("passed", "pending"))

    def test_a_base_that_moved_needs_the_checks_again_but_not_the_review(self):
        self.finished()
        base = self.move_main()
        found = self.resume()
        self.assertEqual((found["base"], found["checks"], found["code-review"]), ("pending", "pending", "passed"))
        self.assertIn(f"to {base[:9]}", self.text)
        self.assertIn("merge the base branch", self.next)
        self.git("fetch", "-q", "origin", cwd=self.work)
        self.git("merge", "-q", "--no-edit", "origin/main", cwd=self.work)
        self.publish()
        found = self.resume()
        self.assertEqual((found["base"], found["checks"], found["code-review"], found["cross-review"]), ("passed", "pending", "passed", "passed"))
        self.gates("checks", "1")
        self.resume(code=0)

    def test_checks_without_the_new_base_say_nothing_about_it(self):
        self.finished()
        self.move_main()
        self.git("fetch", "-q", "origin", cwd=self.work)
        self.gates("checks", "1")  # of the same files, while origin/main is already further
        found = self.resume()
        self.assertEqual((found["base"], found["checks"], found["code-review"]), ("pending", "pending", "passed"))
        self.assertIn("merge the base branch", self.next)
        self.assertRegex(self.kept, r"merge \(base, checks")

    def test_work_is_committed_before_a_new_base_is_merged_in(self):
        self.write()
        self.move_main()
        self.git("fetch", "-q", "origin", cwd=self.work)
        self.gates("checks", "1")
        self.assertEqual(self.resume()["base"], "pending")
        self.assertIn("dev:code-review", self.next)
        self.gates("record", "1", "code-review", "passed")
        self.resume()
        self.assertIn("Commit what was checked", self.next)
        self.assertNotIn("commit (", self.kept)
        self.commit()
        self.assertEqual(self.resume()["checks"], "pending")
        self.assertIn("merge the base branch", self.next)

    def test_a_resolved_merge_can_be_checked_before_it_is_committed(self):
        self.finished()
        self.move_main("a.py")
        self.update(pr={"mergeable": "CONFLICTING"})
        self.assertEqual(self.resume()["base"], "failed")
        self.git("fetch", "-q", "origin", cwd=self.work)
        subprocess.run(["git", "merge", "-q", "origin/main"], cwd=self.work, env=self.env, capture_output=True)
        self.write("both\n")
        self.gates("checks", "1")
        found = self.resume()
        self.assertEqual((found["base"], found["checks"], found["code-review"]), ("passed", "passed", "pending"))
        self.gates("record", "1", "code-review", "passed")
        self.commit()
        found = self.resume()  # GitHub still tells of the conflict in what was pushed before
        self.assertEqual((found["base"], found["checks"], found["code-review"]), ("passed", "passed", "passed"))

    def test_another_target_branch_is_another_change(self):
        old = self.git("rev-parse", "main")
        self.git("push", "-q", "origin", f"{old}:refs/heads/release")
        self.move_main()
        self.git("fetch", "-q", "origin")
        self.git("reset", "-q", "--hard", "origin/main", cwd=self.work)
        self.finished()
        self.assertEqual(self.resume(code=0)["code-review"], "passed")
        self.update(pr={"baseRefName": "release"})
        self.assertEqual(self.resume()["code-review"], "pending")  # the work on main would now come along

    def test_checks_for_another_target_branch_do_not_count(self):
        self.git("push", "-q", "origin", "main:refs/heads/release")
        self.move_main()
        self.git("fetch", "-q", "origin")
        self.git("reset", "-q", "--hard", "origin/main", cwd=self.work)
        self.finished()
        self.update(pr={"baseRefName": "release"})  # older, so all of it is in the branch already
        found = self.resume()
        self.assertEqual((found["base"], found["checks"]), ("passed", "pending"))
        self.assertIn("they were run for main", self.text)
        self.assertIn("checks 1 --base origin/release`", self.next)
        self.gates("checks", "1", "--base", "origin/release")
        self.assertEqual(self.resume()["checks"], "passed")

    def test_unrelated_pass_does_not_clear_a_failure_without_configured_checks(self):
        self.config([], commit=True)
        self.git("fetch", "-q", "origin", cwd=self.work)
        self.git("merge", "-q", "--no-edit", "origin/main", cwd=self.work)
        self.write()
        flag = self.tmp / "ready"
        required = f"test -f {flag}"
        self.gates("checks", "1", "--run", "true", "--run", required, code=2)
        self.gates("checks", "1", "--run", "true")
        self.assertEqual(self.resume()["checks"], "failed")
        self.assertIn(required, self.text)
        flag.touch()
        self.gates("checks", "1", "--run", required)
        self.assertEqual(self.resume()["checks"], "passed")

    def test_an_open_draft_can_be_found_without_the_local_branch(self):
        self.finished()
        self.resume(code=0)
        self.git("worktree", "remove", str(self.work))
        self.git("branch", "-m", "1-the-spec", "saved-copy")
        for _ in range(2):
            self.assertEqual(self.resume()["work"], "pending")
            self.assertIn(URL, self.text)
            self.assertIn("restore", self.next.lower())
            self.assertIn("1-the-spec", self.next)

    def test_a_merge_without_file_changes_still_needs_a_commit(self):
        self.finished()
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "Nothing")
        self.git("push", "-q", "origin", "main")
        self.git("fetch", "-q", "origin", cwd=self.work)
        self.git("merge", "-q", "--no-commit", "--no-ff", "origin/main", cwd=self.work)
        self.gates("checks", "1")
        self.assertEqual(self.resume()["work"], "pending")
        self.assertIn("commit", self.next.lower())
        self.assertIn("merge (work", self.kept)
        self.git("commit", "-qm", "Merge main", cwd=self.work)
        self.publish()
        self.resume(code=0)

    def test_a_pass_of_other_commands_is_not_one_of_the_checks(self):
        self.write()
        quick = ("checks", "1", "--run", "echo quick")
        self.gates(*quick)
        self.assertEqual(self.resume()["checks"], "pending")
        self.assertIn("without `true`, which main lists", self.text)
        self.gates("checks", "1")
        self.gates(*quick)  # and it takes nothing back
        self.assertEqual(self.resume()["checks"], "passed")
        self.gates("checks", "1", "--run", "false", code=2)
        self.gates(*quick)
        self.assertEqual(self.resume()["checks"], "failed")

    def test_checks_that_could_not_be_repeated_do_not_count_any_more(self):
        flag = self.tmp / "flag"
        self.config([f"test ! -f {flag} || echo more >> a.py"], commit=True)
        self.git("reset", "-q", "--hard", "origin/main", cwd=self.work)
        self.write()
        self.gates("checks", "1")
        flag.touch()
        self.gates("checks", "1", code=2)
        self.write()
        self.assertEqual(self.resume()["checks"], "unavailable")
        flag.unlink()
        self.gates("checks", "1")
        self.assertEqual(self.resume()["checks"], "passed")

    def test_results_of_another_repository_prove_nothing(self):
        self.finished()
        self.cross_review("--issue", "1")
        self.update(issue={"labels": ["ready-for-agent"]})
        self.resume(code=0)
        shutil.copytree(self.tmp / "origin", self.tmp / "other")
        self.git("remote", "set-url", "origin", str(self.tmp / "other"))
        self.update(issue={"labels": []})
        found = self.resume()
        self.assertEqual({found[g] for g in ("checks", "code-review", "cross-review")}, {"pending"})
        self.assertEqual(found["approval"], "skipped")  # it was the other one's that had it
        self.assertIn("the saved file is about another repository", self.text)
        self.gates("checks", "1")
        self.assertEqual(self.resume()["checks"], "passed")

    def test_one_repository_has_several_addresses(self):
        for same in ("https://me:secret@github.com/o/r.git", "git@github.com:o/r.git", "ssh://git@github.com:22/o/r"):
            self.git("remote", "set-url", "origin", same)
            self.assertEqual(cross_review.repository(self.repo), "github.com/o/r")
        for url, expected in (("git@github.com:o/other.git", "github.com/o/other"),
                              ("https://me:p@ss@git.example:443/o/r.git", "git.example/o/r"),
                              ("https://me:secret@git.example:8443/o/r.git", "git.example:8443/o/r"),
                              ("ssh://git@git.example:2222/o/r.git", "git.example:2222/o/r"),
                              ("ssh://git@git.example:443/o/r.git", "git.example:443/o/r"),  # the default of another protocol
                              ("git@git.example:2222/o/r.git", "git.example/2222/o/r"),  # a folder, not a port
                              ("ssh://git@[::1]:2222/o/r", "[::1]:2222/o/r"),
                              *((path, path) for path in ("/srv/a:22/r.git", "../me@here/r.git", "file:///srv/r.git"))):
            self.git("remote", "set-url", "origin", url)
            self.assertEqual(cross_review.repository(self.repo), expected)

    def test_open_findings_stay_with_the_repository_they_were_found_in(self):
        about = {"from": "a", "head": "b", "kind": "cross-provider", "model": "m", "excluded": [], "scope": {}, "at": ""}
        found = (("F1", "blocker"), ("F2", "minor"), ("F3", "blocker"), ("F4", "blocker"))  # F4 is from before rounds named a revision
        covered = (("one", "1", ["F1"]), ("two", "2", ["F3"]), ("two", "3", []), ("one", "4", []))
        ledger = {"rounds": 4, "findings": [{"id": i, "severity": severity, "state": "escalated"} for i, severity in found],
                  "covered": [{**about, "repository": where, "tree": tree, "findings": ids} for where, tree, ids in covered]}
        with mock.patch.object(cross_review, "ledger_path"), mock.patch.object(cross_review, "load", return_value=ledger):
            for name, expected in (("one", {"1": ["F1"], "4": ["F1", "F4"]}), ("two", {"2": ["F3"], "3": ["F3", "F4"]}), ("three", {})):
                self.assertEqual({e["tree"]: [f["id"] for f in e["findings"]] for e in gates.cross_entries(["x"], name)}, expected)

    def test_saved_work_whose_commit_is_gone_can_still_be_named(self):
        self.write()
        self.commit()
        gone = self.git("rev-parse", "HEAD", cwd=self.work)
        self.gates("checks", "1")
        self.gates("record", "1", "code-review", "passed")
        self.git("reset", "-q", "--hard", "HEAD^", cwd=self.work)
        self.git("update-ref", "-d", "ORIG_HEAD", cwd=self.work)
        self.git("reflog", "expire", "--expire=now", "--all")
        self.git("prune", "--expire=now")
        self.assertIsNone(gates.commit_at(gone, self.repo))
        self.write("two\n")
        found = self.resume()
        self.assertEqual((found["checks"], found["code-review"]), ("pending", "pending"))
        self.assertIn(f"at or after {gone[:9]}, which is not here any more", self.text)

    def test_withdrawn_approval(self):
        self.finished()
        self.update(issue={"labels": ["ready-for-agent"]})
        self.assertEqual(self.resume(code=0)["approval"], "passed")
        self.update(issue={"labels": []})
        found = self.resume()
        self.assertEqual((found["approval"], found["checks"]), ("failed", "passed"))
        self.assertIn("Only they can approve it again", self.next)
        self.write("two\n")
        self.resume()
        self.assertRegex(self.kept, r"commit \(approval.*publish \(approval.*merge \(approval")

    def test_a_withdrawal_is_not_forgotten_with_the_record(self):
        self.finished()
        path = self.repo / ".git/dev-gates/1.json"
        for code, lose in ((0, lambda: path.rename(self.tmp / "aside")), (2, lambda: path.write_text("{")),
                           (2, lambda: path.write_text('{"entries": []}')), (2, lambda: shutil.rmtree(path.parent))):
            self.update(issue={"labels": ["ready-for-agent"]})
            self.assertEqual(self.resume(code=code)["approval"], "passed")
            self.update(issue={"labels": []})
            self.assertEqual(self.resume()["approval"], "failed")
            lose()
            for _ in range(2):  # the first one saves something again, and that is no approval
                self.assertEqual(self.resume()["approval"], "pending")
                self.assertIn("authorize 1 --user-decided", self.next)
                self.assertRegex(self.kept, r"merge \(approval")
            self.assertIn("only the user", self.gates("authorize", "1", code=1))
            self.gates("authorize", "1", "--user-decided")
            self.assertEqual(self.resume()["approval"], "skipped")
        self.update(issue={"labels": ["ready-for-agent"]})
        self.resume()
        self.update(issue={"labels": []})
        self.assertIn("only that label", self.gates("authorize", "1", "--user-decided", code=1))
        self.assertEqual(self.resume()["approval"], "failed")

    def test_a_withdrawal_is_not_forgotten_while_origin_was_another_repository(self):
        self.update(issue={"labels": ["ready-for-agent"]})
        self.resume()
        self.update(issue={"labels": []})
        shutil.copytree(self.tmp / "origin", self.tmp / "other")
        for origin, expected in (("other", "skipped"), ("origin", "pending")):
            self.git("remote", "set-url", "origin", str(self.tmp / origin))
            self.assertEqual(self.resume()["approval"], expected)

    def test_a_hold_stops_everything(self):
        self.finished()
        self.update(issue={"labels": ["ready-for-human"]})
        self.assertEqual(self.resume()["hold"], "failed")
        self.assertIn("Stop", self.next)

    def test_a_decision_on_the_issue_counts_although_the_rest_cannot_be_read(self):
        self.update(issue={"labels": ["ready-for-agent"]})
        self.write()
        self.gates("checks", "1")
        self.gates("record", "1", "code-review", "passed")
        self.resume()
        self.update(issue={"labels": ["ready-for-human"]})
        self.refuse("pr", "list")
        found = self.resume()
        self.assertEqual((found["hold"], found["approval"], found["pull request"], found["CI"]), ("failed", "failed", "unavailable", "unavailable"))
        self.assertIn("Stop", self.next)
        self.assertRegex(self.kept, r"commit \(hold, approval")

    def test_a_hold_on_the_issue_counts_although_its_tickets_cannot_be_read(self):
        self.update(issue={"labels": ["ready-for-human"], "total": 9})  # gh lists fewer than there are
        self.assertEqual(self.resume()["hold"], "failed")
        self.update(issue={"labels": []})
        self.assertEqual(self.resume()["hold"], "unavailable")  # one of them may be held

    def test_offline_restart_and_recovery(self):
        self.update(issue={"labels": ["ready-for-agent"]})
        self.finished()
        self.resume(code=0)
        back = self.offline()
        found = self.resume()
        self.assertEqual({found[g] for g in ("hold", "approval", "base", "pull request", "CI", "reviews on GitHub")}, {"unavailable"})
        self.assertEqual((found["checks"], found["code-review"], found["cross-review"]), ("passed", "passed", "passed"))
        self.assertIn(URL, self.text)
        self.assertIn("once it can be reached", self.next)
        back()
        self.assertEqual(self.resume(code=0)["approval"], "passed")
        self.assertEqual(self.written(), [])

    def test_work_that_needs_no_github_goes_on_offline(self):
        self.write()
        self.offline()
        self.assertIn("The issue could not be read", self.gates("checks", "1"))
        self.assertEqual(self.resume()["checks"], "passed")
        self.assertIn("dev:code-review", self.next)
        self.gates("record", "1", "code-review", "passed")
        self.assertEqual(self.resume()["approval"], "unavailable")
        self.assertIn("Commit what was checked", self.next)
        self.assertNotIn("commit (", self.kept)
        self.assertRegex(self.kept, r"publish \(hold, approval.*merge \(hold, approval")

    def test_a_review_saved_offline_belongs_to_the_text_last_seen(self):
        self.write()
        back = self.offline()
        self.gates("record", "1", "code-review", "passed")
        back()
        self.assertEqual(self.resume()["code-review"], "pending")  # nothing tells which text it was held against
        back = self.offline()
        self.gates("record", "1", "code-review", "passed")
        back()
        self.assertEqual(self.resume()["code-review"], "passed")
        self.update(issue={"body": "SOMETHING ELSE"})
        self.assertEqual(self.resume()["code-review"], "pending")

    def test_a_missing_or_damaged_record_proves_nothing(self):
        self.finished()
        path = self.repo / ".git/dev-gates/1.json"
        for damage in (lambda: path.write_text("{"), path.unlink):
            damage()
            found = self.resume()
            self.assertEqual({found[g] for g in ("checks", "code-review", "cross-review")}, {"pending"})
            self.assertEqual(found["pull request"], "passed")
            self.assertIn("no saved result", self.text)

    def test_ci_and_reviews_belong_to_the_commit(self):
        self.finished()
        head = self.git("rev-parse", "HEAD", cwd=self.work)
        check = {"__typename": "CheckRun", "name": "test", "workflowName": "CI", "startedAt": "1", "status": "COMPLETED", "conclusion": "SUCCESS"}
        review = {"author": {"login": "ana"}, "authorAssociation": "MEMBER", "state": "APPROVED", "submittedAt": "1", "commit": {"oid": head}}
        for conclusion, status, expected in (("SUCCESS", "COMPLETED", "passed"), ("FAILURE", "COMPLETED", "failed"), ("", "IN_PROGRESS", "pending"),
                                             ("SKIPPED", "COMPLETED", "skipped")):
            self.update(pr={"statusCheckRollup": [{**check, "conclusion": conclusion, "status": status}]})
            self.assertEqual(self.resume(code=2 if expected in ("failed", "pending") else 0)["CI"], expected)
        for change, decision, expected in (({}, "APPROVED", "passed"), ({"commit": {"oid": "0" * 40}}, "APPROVED", "pending"),
                                           ({"state": "CHANGES_REQUESTED"}, "", "failed"), ({"state": "DISMISSED"}, "REVIEW_REQUIRED", "pending")):
            self.update(pr={"statusCheckRollup": [check], "reviews": [{**review, **change}], "reviewDecision": decision})
            self.assertEqual(self.resume(code=0 if expected == "passed" else 2)["reviews on GitHub"], expected)

    def test_an_approval_of_an_unknown_commit_has_to_be_checked(self):
        self.finished()
        head = self.git("rev-parse", "HEAD", cwd=self.work)
        review = {"author": {"login": "ana"}, "authorAssociation": "MEMBER", "state": "APPROVED", "submittedAt": "1", "commit": None}
        self.update(pr={"reviews": [review], "reviewDecision": "APPROVED"})
        self.assertEqual(self.resume()["reviews on GitHub"], "pending")
        self.assertIn(f"does not say which commit ana approved. Check whether it was {head[:9]}", self.text)
        self.update(pr={"reviews": [review, {**review, "author": {"login": "bo"}, "commit": {"oid": head}}]})
        self.assertEqual(self.resume(code=0)["reviews on GitHub"], "passed")

    def test_whether_it_was_merged_does_not_depend_on_the_wording(self):
        for state, text, expected in (("MERGED", "reworded", True), (None, "it was merged", False)):
            self.assertEqual(gates.Resume.merged(None, [gates.Gate(gates.PR, "passed", text, state=state)]), expected)

    def test_a_fix_for_ci_is_checked_reviewed_and_committed_first(self):
        self.finished()
        self.update(pr={"statusCheckRollup": [{"__typename": "CheckRun", "name": "test", "workflowName": "CI", "startedAt": "1",
                                               "status": "COMPLETED", "conclusion": "FAILURE"}]})
        self.assertEqual(self.resume()["CI"], "failed")
        self.assertIn("Read the log", self.next)
        for step, then in ((lambda: self.write("two\n"), "checks 1"),
                           (lambda: self.gates("checks", "1"), "dev:code-review"),
                           (lambda: self.gates("record", "1", "code-review", "passed"), "Commit what")):
            step()
            self.assertEqual(self.resume()["CI"], "pending")
            self.assertIn(then, self.next)
            self.assertRegex(self.kept, r"merge \(.*CI")

    def test_requested_changes_that_were_made_are_not_asked_for_again(self):
        self.finished()
        asked = self.git("rev-parse", "HEAD", cwd=self.work)
        self.update(pr={"reviewDecision": "CHANGES_REQUESTED", "reviews": [{
            "author": {"login": "ana"}, "authorAssociation": "MEMBER", "state": "CHANGES_REQUESTED", "submittedAt": "1", "commit": {"oid": asked}}]})
        self.assertEqual(self.resume()["reviews on GitHub"], "failed")
        self.assertIn("make the changes", self.next)
        for step, then in ((lambda: self.write("two\n"), "checks 1"),
                           (lambda: self.gates("checks", "1"), "dev:code-review"),
                           (lambda: self.gates("record", "1", "code-review", "passed"), "Commit what"),
                           (self.commit, "dev:cross-review"),
                           (lambda: self.gates("record", "1", "cross-review", "passed"), "Push the branch"),
                           (self.publish, "Ask the user for the review")):
            step()
            self.assertEqual(self.resume()["reviews on GitHub"], "pending")
            self.assertIn(f"ana asked for changes at {asked[:9]}", self.text)
            self.assertIn(then, self.next)
            self.assertIn("reviews on GitHub", self.kept)

    def test_a_closed_or_merged_pull_request_is_a_decision(self):
        self.finished()
        head = self.git("rev-parse", "HEAD", cwd=self.work)
        self.update(pr={"state": "CLOSED", "headRefOid": head})
        self.assertEqual(self.resume()["pull request"], "failed")
        self.assertIn("Do not open another", self.next)
        self.update(pr={"state": "MERGED"})
        self.resume(code=0)
        self.assertIn("was merged", self.next)

    def test_an_issue_that_was_reworded_needs_another_review(self):
        self.finished()
        self.update(issue={"body": "SOMETHING ELSE"})
        found = self.resume()
        self.assertEqual((found["checks"], found["code-review"]), ("passed", "pending"))
        self.assertIn("the text of #1 has changed", self.text)

    def test_a_ticket_added_after_the_reviews_needs_another_one(self):
        self.finished()
        self.resume(code=0)
        db = self.github
        db["issues"]["1"]["tickets"] = [2]
        db["issues"]["2"] = {"title": "One more thing"}
        (self.fake / "github.json").write_text(json.dumps(db))
        found = self.resume()
        self.assertEqual((found["checks"], found["code-review"], found["cross-review"]), ("passed", "pending", "pending"))
        self.assertIn("#2 was added since", self.text)
        self.assertRegex(self.kept, "merge .*code-review, cross-review")
        back = self.offline()  # what was seen then still counts
        self.assertEqual(self.resume()["code-review"], "pending")
        back()
        self.gates("record", "1", "code-review", "passed", "--since", "origin/main")
        self.gates("record", "1", "cross-review", "passed", "--since", "origin/main")
        self.resume(code=0)

    def test_a_review_of_only_the_latest_work_does_not_hold_the_rest_against_a_new_ticket(self):
        self.finished()
        first = self.git("rev-parse", "HEAD", cwd=self.work)
        db = self.github
        db["issues"]["1"]["tickets"] = [2]
        db["issues"]["2"] = {"title": "One more thing"}
        (self.fake / "github.json").write_text(json.dumps(db))
        self.write("two\n", "b.py")
        for since, expected in ((first, "pending"), ("origin/main", "passed")):
            for gate in ("code-review", "cross-review"):
                self.gates("record", "1", gate, "passed", "--since", since)
            found = self.resume()
            self.assertEqual((found["code-review"], found["cross-review"]), (expected, expected))
            self.assertEqual("#2 was added since" in self.text, expected == "pending")

    def test_going_offline_does_not_pass_a_review_that_was_pending(self):
        self.write()
        self.commit()
        self.cross_review()
        back = self.offline()
        self.assertEqual(self.resume()["cross-review"], "pending")  # the issue was never read here
        self.assertIn("it was not saved what #1 said then", self.text)
        back()
        self.gates("record", "1", "code-review", "passed")
        self.update(issue={"body": "SOMETHING ELSE"})
        self.assertEqual(self.resume()["code-review"], "pending")
        self.offline()
        found = self.resume()
        self.assertEqual((found["code-review"], found["cross-review"]), ("pending", "pending"))

    def test_a_ticket_that_was_removed_still_counts_offline(self):
        self.issues({"2": {"title": "One more thing"}})
        self.finished()
        self.resume(code=0)
        back = self.offline()  # nothing is known to have changed
        found = self.resume()
        self.assertEqual((found["code-review"], found["cross-review"]), ("passed", "passed"))
        back()
        db = self.github
        db["issues"]["1"]["tickets"] = []
        (self.fake / "github.json").write_text(json.dumps(db))
        for away in (False, True):
            if away:
                self.offline()
            found = self.resume()
            self.assertEqual((found["code-review"], found["cross-review"]), ("pending", "pending"))
            self.assertIn("#2 is not part of this any more", self.text)
            self.assertRegex(self.kept, "merge .*code-review, cross-review")

    def test_closing_or_answering_a_local_ticket_does_not_reword_it(self):
        (self.repo / "docs/agents/issue-tracker.md").write_text("# Issue tracker: Local Markdown\n")
        issues = self.repo / ".scratch/cart/issues"
        issues.mkdir(parents=True)
        (issues.parent / "spec.md").write_text("# Cart\n\nSPEC\n")
        ticket = issues / "01-add.md"
        text = "# Add\n\nStatus: ready-for-agent\nBlocked by: none\n\n## What to build\n\nStatus: 200 for each.\n"
        ticket.write_text(text)
        self.write()
        self.gates("record", ".scratch/cart", "code-review", "passed")
        done = text.replace("ready-for-agent", "done")
        for now, expected in ((done, "passed"), (f"{done}\n## Comments", "passed"), (f"{done}\n## Comments\n\nANSWER\n", "passed"), (text.replace("200", "404"), "pending"),
                              (text.replace("# Add", "# Remove"), "pending")):
            ticket.write_text(now)
            self.assertIn(f"  code-review: {expected}", self.gates("resume", ".scratch/cart", code=2, cwd=self.repo))

    def test_a_review_of_uncommitted_work_says_nothing_about_earlier_commits(self):
        self.write()
        self.gates("record", "1", "code-review", "failed", "--finding", "blocker: a.py:1 loses rows")
        self.commit()
        self.write("two\n", "b.py")
        self.gates("record", "1", "code-review", "passed")
        self.assertEqual(self.resume()["code-review"], "failed")
        self.assertIn("R1 (blocker, open)", self.text)

    def test_a_full_review_does_not_drop_a_finding_on_an_earlier_commit(self):
        self.write()
        self.gates("record", "1", "code-review", "failed", "--finding", "blocker: a.py:1 loses rows")
        self.commit()
        self.write("two\n", "b.py")
        self.gates("record", "1", "code-review", "passed", "--since", "origin/main")
        for step in (lambda: None, self.commit):
            step()
            self.assertEqual(self.resume()["code-review"], "failed")
            self.assertIn("R1 (blocker, open) a.py:1", self.text)
            self.assertIn("Settle R1.", self.next)
        self.gates("settle", "1", "R1", "fixed", "--note", "b.py keeps them")
        self.assertEqual(self.resume()["code-review"], "passed")

    def test_a_finding_that_was_fixed_before_the_commit_needs_no_more(self):
        self.write()
        self.gates("record", "1", "code-review", "failed", "--finding", "blocker: a.py:1 loses rows")
        self.write("two\n")
        self.gates("record", "1", "code-review", "passed")
        self.commit()
        self.assertEqual(self.resume()["code-review"], "passed")

    def test_the_review_copy_uses_the_recorded_tree_if_the_checkout_changes(self):
        self.write()
        self.commit()
        self.write("review this\n")
        tree, _ = cross_review.snapshot(self.work)
        self.write("later edit\n")
        (self.tmp / "copy").mkdir()
        copy = cross_review.copy_tracked(self.work, self.tmp / "copy", tree)
        self.assertEqual((copy / "a.py").read_text(), "review this\n")
        self.assertEqual((self.work / "a.py").read_text(), "later edit\n")

    def test_both_reviews_and_gates_see_the_same_files(self):
        self.write()
        self.commit()
        self.write("two\n")
        self.git("add", "-A", cwd=self.work)
        expected = self.git("write-tree", cwd=self.work)
        self.git("reset", "-q", cwd=self.work)
        ran, monitor = self.tmp / "ran", self.tmp / "monitor"
        monitor.write_text(f"#!/bin/sh\ntouch {ran}\n")
        monitor.chmod(0o755)
        folder = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.work))
        self.git("config", "core.fsmonitor", str(monitor))

        def trees():
            with mock.patch.object(gates.cross_review.tempfile, "tempdir", "/nonexistent"):  # neither may need it
                return cross_review.revision("origin/main", self.work)["tree"], gates.tree_of(self.work)
        for missing in (False, True):
            if missing:
                (folder / "index").unlink()
            self.assertEqual(trees(), (expected, expected))
            self.write("new\n", "b.py")  # only the gates count what git does not know, and the review names it
            tracked, everything = trees()
            self.assertEqual(tracked, expected)
            self.assertNotEqual(everything, expected)
            self.assertEqual(cross_review.snapshot(self.work), (expected, ["b.py"]))
            (self.work / "b.py").unlink()
            self.assertEqual((folder / "index").exists(), not missing)
        self.assertFalse(ran.exists())
        self.assertEqual(list(folder.glob("dev-index-*")), [])

    def test_since_is_read_in_the_worktree(self):
        self.move_main()  # so that HEAD~1 of the main checkout is where the branch began
        for name in ("a.py", "b.py"):
            self.write(name=name)
            self.commit()
        for since, expected in (("HEAD~1", "pending"), ("HEAD~2", "passed")):
            self.gates("record", "1", "code-review", "passed", "--since", since)
            self.assertEqual(self.resume()["code-review"], expected)

    def test_commits_that_were_never_reviewed_are_named(self):
        fork = self.git("rev-parse", "HEAD", cwd=self.work)
        self.write()
        self.commit()
        self.write("two\n", "b.py")
        self.gates("checks", "1")
        self.gates("record", "1", "code-review", "passed")
        self.assertEqual(self.resume()["code-review"], "pending")
        self.assertIn(f"--since {fork[:9]}", self.next)
        self.gates("record", "1", "code-review", "passed", "--since", fork[:9])
        self.assertEqual(self.resume()["code-review"], "passed")
        self.commit()
        head = self.git("rev-parse", "HEAD", cwd=self.work)
        self.write("three\n", "c.py")
        self.gates("checks", "1")
        self.resume()
        self.assertIn(f"--since {head[:9]}", self.next)  # what came before is reviewed

    def test_a_cross_review_belongs_to_the_text_of_the_issue(self):
        self.write()
        self.gates("checks", "1")
        self.gates("record", "1", "code-review", "passed")
        self.commit()
        self.publish()
        for more, expected in (([], "pending"), (["--issue", "1"], "passed")):
            self.cross_review(*more)
            self.assertEqual(self.resume(code=0 if more else 2)["cross-review"], expected)
        self.update(issue={"body": "SOMETHING ELSE"})
        self.gates("record", "1", "code-review", "passed")
        self.assertEqual(self.resume()["cross-review"], "pending")
        self.assertIn("--issue 1", self.next)

    def cross_review(self, *more, code=0):
        command = [sys.executable, str(ROOT / "skills/cross-review/scripts/cross_review.py"), "diff", "--base", "origin/main", "--author", "claude",
                   "--author-model", "opus", "--restart", *more]
        result = subprocess.run(command, cwd=self.work, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)

    def test_an_unanswered_retry_does_not_silently_reuse_a_pass_on_the_same_revision(self):
        self.write()
        self.commit()
        self.cross_review("--issue", "1")
        self.assertEqual(self.resume()["cross-review"], "passed")
        self.plan(cross=[{"do": "crash"}])
        self.cross_review("--issue", "1", code=3)
        self.assertEqual(self.resume()["cross-review"], "unavailable")
        self.assertIn("usage limit reached", self.text)
        self.assertIn("passed", self.text)
        self.plan()
        self.cross_review("--issue", "1")
        self.assertEqual(self.resume()["cross-review"], "passed")

    def test_a_cross_review_that_nobody_answered_is_told_from_none(self):
        self.write()
        self.commit()
        self.assertEqual(self.resume()["cross-review"], "pending")
        self.assertIn("cross-review: pending. There is no saved result", self.text)
        self.plan(cross=[{"do": "crash"}])
        self.cross_review("--issue", "1", code=3)
        self.assertEqual(self.resume()["cross-review"], "unavailable")
        self.assertIn("usage limit reached", self.text)
        self.plan()
        self.cross_review("--issue", "1")
        self.assertEqual(self.resume()["cross-review"], "passed")
        first = self.git("rev-parse", "HEAD", cwd=self.work)
        self.write("two\n")
        self.commit()
        self.plan(cross=[{"do": "crash"}])
        self.cross_review("--issue", "1", code=3)  # with --restart, which may not take the earlier round back
        self.assertEqual(self.resume()["cross-review"], "unavailable")
        self.assertIn(f"The last result that there is, passed, is at {first[:9]}", self.text)
        self.write("three\n")
        self.commit()
        self.assertEqual(self.resume()["cross-review"], "pending")
        self.assertRegex(self.text, rf"passed, is at {first[:9]} and does not cover .*The last attempt, at \w+, could not be run")

    def test_a_cross_review_for_an_issue_is_given_its_text(self):
        self.write()
        self.commit()
        spec = self.tmp / "spec.md"
        for text, times in ((None, 1), ("NOTES", 1), ("# The Spec\n\nSPEC  TEXT\n\nNOTES", 0)):
            spec.write_text(text or "")
            self.cross_review("--issue", "1", *(["--spec", str(spec)] if text else []))
            prompt = self.calls("cross")[-1]["prompt"]
            self.assertEqual(prompt.count("SPEC TEXT"), times)  # not once more if it is there already
            self.assertIn(text or "The Spec", prompt)
        db = self.github
        db["issues"]["1"]["tickets"] = [2]
        db["issues"]["2"] = {"title": "First", "body": "TICKET TEXT"}
        (self.fake / "github.json").write_text(json.dumps(db))
        self.cross_review("--issue", "1")
        self.assertIn("TICKET TEXT", self.calls("cross")[-1]["prompt"])

    def test_a_cross_review_does_not_claim_an_issue_that_cannot_be_read(self):
        self.write()
        self.commit()
        self.resume()
        self.refuse("issue", "view")
        command = [sys.executable, str(ROOT / "skills/cross-review/scripts/cross_review.py"), "diff", "--base", "origin/main", "--author", "claude",
                   "--author-model", "opus", "--issue", "1"]
        result = subprocess.run(command, cwd=self.work, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not be read", result.stderr)
        self.assertEqual(self.calls("cross"), [])

    def test_a_cross_review_for_another_issue_proves_nothing_about_this_one(self):
        self.write()
        self.commit()
        db = self.github
        db["issues"]["2"] = {"title": "Something else", "tickets": []}
        (self.fake / "github.json").write_text(json.dumps(db))
        self.cross_review("--issue", "2")
        self.assertEqual(self.resume()["cross-review"], "pending")
        self.assertIn("held against #2, not against #1", self.text)
        self.offline()
        self.assertEqual(self.resume()["cross-review"], "pending")

    def test_checks_that_change_the_files_prove_nothing_about_them(self):
        for commands in (["echo fixed > a.py"], ["echo fixed > a.py", "echo one > a.py"]):  # also if they are put back after that
            self.write()
            self.assertIn("files changed", self.gates("checks", "1", *(part for c in [*commands, "true"] for part in ("--run", c)), code=2))
            self.write()
            self.assertEqual(self.resume()["checks"], "unavailable")
        self.gates("checks", "1", "--run", "true")
        self.assertEqual(self.resume()["checks"], "passed")

    def test_a_new_base_without_new_files_still_needs_the_checks_again(self):
        self.finished()
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "Nothing")
        self.git("push", "-q", "origin", "main")
        self.git("fetch", "-q", "origin", cwd=self.work)
        self.gates("checks", "1")  # of the same files, but without that commit
        self.git("merge", "-q", "--no-edit", "origin/main", cwd=self.work)
        self.publish()
        found = self.resume()
        self.assertEqual((found["base"], found["checks"], found["code-review"]), ("passed", "pending", "passed"))
        self.assertIn("checks 1", self.next)
        self.gates("checks", "1")
        self.resume(code=0)

    def test_a_second_review_of_the_same_code_keeps_the_first_ones_findings(self):
        self.write()
        self.commit()
        self.write("two\n", "b.py")
        whole = ("--since", "origin/main")
        self.gates("record", "1", "code-review", "failed", *whole, "--finding", "blocker: a.py:1 loses rows")
        self.gates("record", "1", "code-review", "failed", *whole, "--finding", "should-fix: a.py:2 odd")
        for number in ("R2", "R3"):
            if number == "R3":  # and one of only the newest part
                self.gates("record", "1", "code-review", "failed", "--since", "1-the-spec", "--finding", "should-fix: b.py:1 odd too")
            self.gates("settle", "1", number, "rejected", "--note", "the spec asks for it")
            self.assertEqual(self.resume()["code-review"], "failed")
            self.assertIn("R1 (blocker, open) a.py:1", self.text)
            self.assertIn("Settle R1.", self.next)
            for claim in (["passed"], ["skipped", "--note", "small", "--user-decided"]):
                self.assertIn("left R1 open", self.gates("record", "1", "code-review", *claim, code=1))
        self.gates("settle", "1", "R1", "rejected", "--note", "the user said so", "--user-decided")
        self.assertEqual(self.resume()["code-review"], "passed")

    def test_failed_checks_come_before_the_review(self):
        self.write()
        self.assertIn("failed", self.gates("checks", "1", "--run", "true", "--run", "false", code=2))
        self.assertEqual(self.resume()["checks"], "failed")
        self.assertIn("Fix what fails", self.next)

    def test_what_cannot_be_claimed(self):
        self.write()
        self.assertIn("runs them", self.gates("record", "1", "checks", "passed", code=1))
        self.assertIn("only the user", self.gates("record", "1", "code-review", "skipped", "--note", "small", code=1))
        self.assertIn("--finding", self.gates("record", "1", "code-review", "failed", code=1))
        self.gates("record", "1", "code-review", "failed", "--finding", "blocker: a.py:1 wrong", "--finding", "should-fix: a.py:2 odd")
        self.assertIn("left R1, R2 open", self.gates("record", "1", "code-review", "passed", code=1))
        self.assertIn("only the user can reject", self.gates("settle", "1", "R1", "rejected", "--note", "it is right", code=1))
        self.gates("settle", "1", "R1", "fixed", "--note", "done")
        self.gates("settle", "1", "R2", "rejected", "--note", "the spec asks for it")
        self.assertEqual(self.resume()["code-review"], "failed")  # the same code, so nothing was fixed
        self.write("two\n")
        self.assertEqual(self.resume()["code-review"], "pending")
        self.assertIn("branch of its own", self.gates("checks", "1", code=1, cwd=self.repo))

    def test_what_was_not_run_is_told_apart(self):
        self.write()
        self.gates("record", "1", "code-review", "unavailable", "--note", "the reviewer timed out")
        self.assertEqual(self.resume()["code-review"], "unavailable")
        self.assertIn("the reviewer timed out", self.text)
        self.gates("record", "1", "code-review", "skipped", "--note", "a typo", "--user-decided")
        self.assertEqual(self.resume()["code-review"], "skipped")


class Unattended(Gates):
    """The same questions about work that Ralph did."""

    def setUp(self):
        super().setUp()
        self.issues({"2": {"title": "First"}})

    def test_interrupted_after_a_failed_review(self):
        self.plan([{}, {"do": "crash", "write": {}}], review=[{"findings": [finding("drops a row")]}, {}])
        self.ralph(code=1)
        found = self.resume()
        self.assertEqual((found["checks"], found["code-review"], found["work"]), ("passed", "failed", "pending"))
        self.assertIn("drops a row", self.text)
        self.assertRegex(self.next, r"Go on with .*ralph.py run 1.*starts at R1")
        self.assertIn("commit (code-review)", self.kept)
        self.plan()
        self.assertRegex(self.ralph(), r"(?s)Saved code-review: failed.*drops a row")
        self.assertEqual(self.resume(code=0)["code-review"], "passed")

    def relabel(self, *labels):
        self.update(issue={"labels": list(labels)})

    def test_a_run_stops_once_its_approval_is_withdrawn_or_it_is_put_on_hold(self):
        self.relabel("ready-for-agent")
        self.plan([{"do": "crash", "write": {}}])
        self.ralph(code=1)
        for labels, why in (((), "no longer is"), (("ready-for-agent", "ready-for-human"), "waits for a person")):
            self.plan()
            self.relabel(*labels)
            self.assertIn(why, self.ralph(code=1))
            self.assertEqual((self.calls("build"), self.written()), ([], []))
        self.relabel("ready-for-agent")
        self.ralph()

    def test_a_run_does_not_take_a_lost_record_for_a_request(self):
        self.relabel("ready-for-agent")
        self.plan([{"do": "crash", "write": {}}])
        self.ralph(code=1)
        self.relabel()
        (self.repo / ".git/dev-gates/1.json").unlink()
        self.plan()
        for _ in range(2):
            self.assertIn("lost or damaged", self.ralph(code=1))
        self.assertEqual((self.calls("build"), self.written()), ([], []))
        self.gates("authorize", "1", "--user-decided")
        self.ralph()

    def test_an_approval_seen_together_with_a_hold_is_remembered(self):
        self.relabel("ready-for-agent", "ready-for-human")
        self.assertIn("waits for a person", self.ralph(code=1))
        self.relabel()
        self.assertIn("no longer is", self.ralph(code=1))
        self.assertEqual((self.calls("build"), self.written()), ([], []))

    def test_an_approval_that_goes_during_the_run_stops_it_before_the_next_step(self):
        self.issues({"2": {"title": "First"}, "3": {"title": "Second"}})
        self.relabel("ready-for-agent")
        labels = self.fake / "github.json"
        drop = f"import json; p = {str(labels)!r}; db = json.load(open(p)); db['issues']['1']['labels'] = []; json.dump(db, open(p, 'w'))"
        script = self.tmp / "drop.py"
        script.write_text(drop)
        self.config(checks=[f"test -z \"$(ls file*.py 2>/dev/null)\" || {sys.executable} {script}"], commit=True)
        self.assertIn("no longer is", self.ralph(code=1))
        self.assertEqual(len(self.calls("build")), 1)
        self.assertEqual(self.written(), [])

    def test_what_one_check_repairs_does_not_help_the_next_one(self):
        self.config(["test ! -f a.py || sed -i s/BAD/good/ a.py", "! grep BAD a.py"], commit=True)
        self.plan([{"write": {"a.py": "BAD line"}}, {"write": {"a.py": "good line"}}])
        self.ralph()
        self.assertEqual(len(self.calls("build")), 2)
        self.assertRegex(self.calls("build")[1]["prompt"], r"(?s)BAD line.*files changed while `test ! -f a.py")
        self.assertEqual(self.git("show", "HEAD:a.py", cwd=self.work), "good line")
        self.assertEqual(self.resume(code=0)["checks"], "passed")

    def test_checks_of_a_run_that_change_the_files_need_you(self):
        self.config(["test ! -f a.py || echo more >> a.py", "true"], commit=True)
        self.plan([{"write": {"a.py": "x"}}])
        self.assertRegex(self.ralph(code=2), r"Needs you: checks: .*the files changed while `test ! -f a.py")
        self.assertEqual(self.git("show", "HEAD:a.py", cwd=self.work), "x")
        self.assertEqual(self.resume()["checks"], "unavailable")

    def test_a_review_by_a_session_keeps_a_run_from_finishing_well(self):
        self.ralph()
        self.gates("record", "1", "code-review", "failed", "--since", "origin/main", "--finding", "blocker: a.py:1 loses rows")
        self.plan()
        out = self.ralph(code=2)
        self.assertRegex(out, r"Needs you: code-review R\d+ \(blocker, open\) at a.py:1: loses rows")
        self.assertIn("loses rows", self.github["pr"]["body"].split("## Review")[0])
        self.assertEqual(self.ralph(code=2).count("Needs you: code-review"), 1)

    def test_a_ticket_that_was_reworded_after_its_review_needs_you(self):
        self.ralph()
        self.change_ticket("2", body="SOMETHING ELSE")
        self.plan()
        out = self.ralph(code=2)
        self.assertRegex(out, r"Needs you: code-review: .*the text of #\W?2 has changed")
        self.assertRegex(out, r"Needs you: cross-review: .*the text of #\W?2 has changed")
        self.change_ticket("2", body="body")
        self.ralph()

    def test_a_draft_does_not_hide_a_failed_cross_review(self):
        self.plan([{}, {"outcome": {"disputes": [{"id": "F1", "evidence": "spec says so"}]}}], cross=[{"findings": [finding("two", "blocker")]}, {}])
        self.ralph(code=2)
        for _ in range(2):
            found = self.resume()
            self.assertEqual((found["checks"], found["code-review"], found["cross-review"], found["pull request"]), ("passed", "passed", "failed", "passed"))
            self.assertIn("F1 (blocker, escalated)", self.text)
            self.assertIn("Settle F1", self.next)
        self.assertIn("cross-review: failed", self.status())
        self.ralph(code=2)
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.lines("gh-log")), 1)
        self.assertEqual(len(self.calls("build")), 2)

    def test_a_finished_run_is_proven_until_something_changes(self):
        self.ralph()
        self.resume(code=0)
        self.move_main()
        self.assertEqual(self.resume()["base"], "pending")
        self.assertRegex(self.next, r"ralph.py run 1.*merges the base")
        self.plan()
        self.ralph()
        found = self.resume(code=0)
        self.assertEqual((found["base"], found["checks"], found["cross-review"]), ("passed", "passed", "passed"))
        self.assertEqual(self.calls("build") + self.calls("cross"), [])

    def test_a_cross_review_belongs_to_the_text_it_was_held_against(self):
        self.ralph()
        self.resume(code=0)
        before = self.github
        for issue in ("1", "2"):
            db = self.github
            db["issues"][issue]["body"] = "SOMETHING ELSE"
            (self.fake / "github.json").write_text(json.dumps(db))
            self.assertEqual(self.resume()["cross-review"], "pending")
            self.assertIn(f"the text of #{issue} has changed", self.text.split("cross-review: ")[1])
            (self.fake / "github.json").write_text(json.dumps(before))
        self.resume(code=0)

    def test_a_cross_review_that_did_not_run(self):
        self.plan(cross=[{"do": "crash"}])
        out = self.ralph(code=2)
        self.assertEqual((out.count("Needs you: The cross-review was not run"), out.count("Needs you: cross-review")), (1, 0))  # said once
        self.assertEqual(self.resume()["cross-review"], "unavailable")

    def local_spec(self):
        (self.repo / "docs/agents/issue-tracker.md").write_text("# Issue tracker: Local Markdown\n")
        issues = self.repo / ".scratch/cart/issues"
        issues.mkdir(parents=True)
        (issues.parent / "spec.md").write_text("# Cart\n\nSPEC")
        (issues / "01-add.md").write_text("# Add\n\nStatus: ready-for-agent\n")
        return issues

    def local_run(self, *more, code=0):
        run = [sys.executable, str(test_ralph.SCRIPT), "run", ".scratch/cart", "--builder", "codex", *more]
        result = subprocess.run(run, cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_a_spec_in_local_files_needs_no_github(self):
        self.local_spec()
        self.local_run("--ticket", "cart-01")
        self.refuse("repo", "view")
        self.assertIn("  pull request: unavailable", self.gates("resume", ".scratch/cart", code=2, cwd=self.repo))
        self.refuse("repo", "view", error="none of the git remotes configured for this repository point to a known GitHub host")
        text = self.gates("resume", ".scratch/cart", code=2, cwd=self.repo)
        for gate in ("work: passed", "checks: passed", "code-review: passed", "cross-review: pending", "pull request: skipped", "approval: skipped"):
            self.assertIn(f"  {gate}", text)

    def test_the_draft_of_a_spec_in_local_files_is_looked_at_too(self):
        self.local_spec()
        self.local_run()
        self.gates("resume", ".scratch/cart", cwd=self.repo)
        check = {"__typename": "CheckRun", "name": "test", "workflowName": "CI", "startedAt": "1", "status": "COMPLETED", "conclusion": "FAILURE"}
        for change, gate in (({"statusCheckRollup": [check]}, "CI"), ({"statusCheckRollup": [], "reviewDecision": "CHANGES_REQUESTED"}, "reviews on GitHub"),
                             ({"state": "CLOSED"}, "pull request")):
            self.update(pr=change)
            self.assertIn(f"  {gate}: failed", self.gates("resume", ".scratch/cart", code=2, cwd=self.repo))

    def test_a_closed_draft_of_a_spec_in_local_files_is_not_opened_again(self):
        self.local_spec()
        self.local_run()
        self.update(pr={"state": "CLOSED"})
        self.move_main()  # so that there is something new to push
        pushed = self.git("ls-remote", "origin")
        for lost in (False, True):
            if lost:
                (self.repo / ".git/dev-ralph/cart/state.json").unlink()
            self.assertIn(f"{self.github['pr']['url']} was closed without merging", self.local_run(code=1))
        self.assertEqual(self.git("ls-remote", "origin"), pushed)
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.lines("gh-log")), 1)

    def test_a_handover_in_local_files_is_not_repeated(self):
        ticket = self.local_spec() / "01-add.md"
        self.plan([{"outcome": {"status": "needs_human", "question": "Which?"}}])
        self.local_run(code=2)
        written = ticket.read_text()
        path = self.repo / ".git/dev-ralph/cart/state.json"
        state = json.loads(path.read_text())
        state["handover"] = {"ticket": "cart-01", "text": written.split("## Comments\n\n")[1].strip(), "tried": True}  # as it is if killed right after
        path.write_text(json.dumps(state))
        self.local_run(code=2)
        self.assertEqual(ticket.read_text(), written)

    def test_tickets_that_are_left(self):
        self.ralph()
        db = self.github
        db["issues"]["3"] = {"title": "Second"}
        db["issues"]["1"]["tickets"].append(3)
        (self.fake / "github.json").write_text(json.dumps(db))
        self.assertEqual(self.resume()["work"], "pending")
        self.assertIn("Not built yet: #3", self.text)

    def add_ticket(self):
        db = self.github
        db["issues"]["3"] = {"title": "Second"}
        db["issues"]["1"]["tickets"].append(3)
        (self.fake / "github.json").write_text(json.dumps(db))

    def test_a_session_on_ralphs_branch_does_not_hide_a_new_ticket(self):
        self.ralph()

        def session(since, name):
            (self.work / name).write_text("more\n")
            for gate in ("code-review", "cross-review"):
                self.gates("record", "1", gate, "passed", "--since", since)
            self.git("add", name, cwd=self.work)
            self.git("commit", "-qm", "By hand", cwd=self.work)

        def reviews(expected):
            found = self.resume()
            self.assertEqual((found["code-review"], found["cross-review"]), (expected, expected), self.text)
            self.assertEqual("#3 was added since" in self.text, expected == "pending")
        session("HEAD", "b.py")
        reviews("passed")  # every ticket was known
        self.git("reset", "-q", "--hard", "HEAD^", cwd=self.work)
        self.add_ticket()
        reviews("passed")  # Ralph's own reviews of the part it built, and `work` names the rest
        self.assertIn("Not built yet: #3", self.text)
        session("HEAD", "c.py")
        reviews("pending")
        session("origin/main", "d.py")
        reviews("passed")

    def test_a_ticket_that_ralph_builds_after_a_session_is_reviewed(self):
        self.ralph()
        self.gates("record", "1", "code-review", "passed", "--since", "origin/main")
        self.add_ticket()
        self.assertEqual(self.resume()["code-review"], "pending")
        self.plan()
        self.ralph()
        self.assertEqual(self.resume(code=0)["code-review"], "passed")

    def partly_merged(self, labels=()):
        """#2 was built and its draft merged, while #3 waited for a person."""
        self.issues({"2": {"title": "First"}, "3": {"title": "Second", "labels": ["ready-for-human"]}})
        self.ralph(code=2)
        merged = self.squash_partial(self.work)
        pr = {**self.github["pr"], **merged}
        self.issues({"2": {"title": "First", "state": "CLOSED", "merged_prs": [merged]}, "3": {"title": "Second", "labels": list(labels)}})
        self.update(pr=pr)

    def change_ticket(self, number, **change):
        db = self.github
        db["issues"][number].update(change)
        (self.fake / "github.json").write_text(json.dumps(db))

    def test_merging_a_part_does_not_finish_the_spec(self):
        self.partly_merged(labels=["ready-for-human"])
        self.assertEqual(self.resume()["hold"], "failed")
        self.assertIn("Stop", self.next)
        self.change_ticket("3", labels=[])
        found = self.resume()
        self.assertEqual((found["work"], found["pull request"]), ("pending", "passed"))
        self.assertIn("Not built yet: #3\n", self.text)
        self.assertRegex(self.next, r"Go on with .*ralph.py run 1")
        self.assertRegex(self.kept, r"merge \(.*work")
        self.change_ticket("3", state="CLOSED")
        self.resume(code=0)
        self.assertIn("Nothing", self.next)

    def test_merging_everything_finishes_the_spec_however_it_was_merged(self):
        self.ralph()
        branch = self.git("branch", "--show-current", cwd=self.work)
        head = self.git("rev-parse", branch)
        self.git("merge", "-q", "--no-ff", "--no-edit", branch)
        self.git("push", "-q", "origin", "main")
        self.update(pr={"state": "MERGED", "headRefOid": head})
        self.assertEqual(self.resume(code=0)["work"], "passed")  # the ticket stays open if the base is not the default branch
        self.assertIn("Nothing", self.next)

    def test_the_merged_part_is_not_the_pull_request_of_the_rest(self):
        self.partly_merged()
        self.plan([{"do": "crash", "write": {}}])
        self.ralph(code=1)
        found = self.resume()
        self.assertEqual((found["work"], found["pull request"]), ("pending", "pending"))
        self.assertRegex(self.next, r"Go on with .*ralph.py run 1")
        back = self.offline()
        self.assertEqual(self.resume()["pull request"], "unavailable")
        self.assertNotIn(URL, self.text)
        back()
        self.plan()
        self.ralph()
        self.assertEqual(self.resume(code=0)["pull request"], "passed")

    def test_a_ticket_without_any_record_is_not_called_reviewed(self):
        self.ralph()
        (self.repo / ".git/dev-gates/1.json").unlink()
        (self.repo / ".git/dev-ralph/1/state.json").unlink()
        self.gates("authorize", "1", "--user-decided")
        self.ralph(code=2)
        self.assertIn("#2: there is no record of its review", self.github["pr"]["body"])

    def test_lost_evidence_keeps_a_finished_run_from_finishing_well(self):
        self.ralph()
        (self.repo / ".git/dev-gates/1.json").unlink()
        self.gates("authorize", "1", "--user-decided")
        self.plan()
        for _ in range(2):
            out = self.ralph(code=2)
            self.assertIn("Needs you: code-review: ", out)
            self.assertNotIn("Needs you: checks", out)  # they can be run again
            self.assertIn("- code-review: ", self.github["pr"]["body"].split("## Review")[0])
        found = self.resume()
        self.assertEqual((found["checks"], found["code-review"], found["cross-review"]), ("passed", "pending", "passed"))
        self.gates("record", "1", "code-review", "passed", "--since", "origin/main")
        self.ralph()
        self.resume(code=0)
        self.assertEqual(self.calls("build"), [])

    def test_a_lost_record_of_the_cross_review_needs_you(self):
        self.ralph()
        ledgers = list((self.repo / ".git/dev-cross-review").glob("*.json"))
        self.assertTrue(ledgers)
        for path in ledgers:
            path.unlink()
        self.plan()
        self.assertIn("Needs you: cross-review: There is no saved result", self.ralph(code=2))

    def test_a_review_that_could_not_be_repeated_needs_you(self):
        self.ralph()
        (self.repo / ".git/dev-gates/1.json").unlink()
        for path in (self.repo / ".git/dev-cross-review").glob("*.json"):
            path.unlink()
        self.gates("authorize", "1", "--user-decided")
        for gate in ("code-review", "cross-review"):
            self.gates("record", "1", gate, "unavailable", "--note", f"no {gate}er")
        self.plan()
        for _ in range(2):
            out = self.ralph(code=2)
            for gate in ("code-review", "cross-review"):
                self.assertIn(f"Needs you: {gate}: It could not be run: no {gate}er", out)
                self.assertIn(f"- {gate}: It could not be run", self.github["pr"]["body"].split("## Review")[0])

    def test_unresolved_findings_survive_a_lost_state(self):
        self.plan(review=[{"findings": [finding(f"still odd {n}")]} for n in range(6)])
        self.ralph(code=2)
        (self.repo / ".git/dev-ralph/1/state.json").unlink()
        self.ralph(code=2)
        self.assertIn("still odd 5", self.github["pr"]["body"].split("## Review")[0])

    def test_a_draft_the_user_closed_is_not_opened_again(self):
        self.ralph()
        self.update(pr={"state": "CLOSED"})
        self.assertIn("was closed without merging", self.ralph(code=1))
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.lines("gh-log")), 1)

    def test_a_closed_draft_whose_reply_was_lost_is_not_opened_again(self):
        self.issues({"2": {"title": "First"}}, lost_reply=True)
        self.assertIn("lost reply", self.ralph(code=1))
        self.update(pr={"state": "CLOSED"})
        for lost in (False, True):
            if lost:
                for name in ("state.json", "draft.json"):
                    (self.repo / ".git/dev-ralph/1" / name).unlink()
            self.assertIn("was closed without merging", self.ralph(code=1))
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.lines("gh-log")), 1)
        self.update(pr={"isCrossRepository": True})  # a fork's branch of the same name says nothing about this one
        self.ralph()

    def test_a_handover_comment_whose_reply_was_lost_is_not_repeated(self):
        self.plan([{"outcome": {"status": "needs_human", "question": "Which?"}}])
        self.ralph(code=2)
        db = self.github
        said = db["issues"]["2"]["said"][0]
        db["issues"]["2"].update(labels=[], comments=[{"body": said}])
        (self.fake / "github.json").write_text(json.dumps(db))
        path = self.repo / ".git/dev-ralph/1/state.json"
        state = json.loads(path.read_text())
        state["handover"] = {"ticket": "2", "text": said.strip(), "tried": True}  # as it is on disk until the reply comes
        path.write_text(json.dumps(state))
        self.ralph(code=2)
        self.assertEqual(len(self.github["issues"]["2"]["said"]), 1)
        self.assertIn("ready-for-human", self.github["issues"]["2"]["labels"])


if __name__ == "__main__":
    unittest.main()
