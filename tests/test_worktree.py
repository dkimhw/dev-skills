"""Runs worktree.py against real, temporary git repos with a fake `gh`."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import fakes

SCRIPT = Path(__file__).resolve().parent.parent / "skills/worktree/scripts/worktree.py"

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
prs = json.loads(os.environ.get("FAKE_PRS", "null"))
if prs is None:
    sys.exit("not logged in")
branch = sys.argv[sys.argv.index("--head") + 1]
print(json.dumps(prs.get(branch, [])))
"""


def _fake_gh(call):
    prs = json.loads(call.env.get("FAKE_PRS", "null"))
    if prs is None:
        call.exit("not logged in")
    branch = call.args[call.args.index("--head") + 1]
    call.stdout(json.dumps(prs.get(branch, [])) + "\n")


def _build_worktree_template(root):
    env = {
        "PATH": os.environ["PATH"], "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    git = lambda *a, cwd=root: subprocess.run(["git", *a], cwd=cwd, env=env, check=True, capture_output=True)
    git("init", "-q", "--bare", "-b", "main", "origin.git")
    git("clone", "-q", "origin.git", "app")
    repo = root / "app"
    git("checkout", "-q", "-B", "main", cwd=repo)
    (repo / "README").write_text("hi")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "add README", cwd=repo)
    git("push", "-q", "-u", "origin", "main", cwd=repo)
    git("remote", "set-head", "origin", "main", cwd=repo)


class Repo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fakes.install(self, bin_dir, "gh", _fake_gh, FAKE_GH)
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        tpl = fakes.template("worktree", _build_worktree_template)
        shutil.copytree(tpl / "origin.git", self.tmp / "origin.git")
        shutil.copytree(tpl / "app", self.tmp / "app")
        cfg = self.tmp / "app/.git/config"
        cfg.write_text(cfg.read_text().replace(str(tpl / "origin.git"), str(self.tmp / "origin.git")))
        self.repo = self.tmp / "app"
        self.root = self.tmp / "app-worktrees"

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, where, name, text):
        (where / name).write_text(text)
        self.git("add", "-A", cwd=where)
        self.git("commit", "-qm", f"add {name}", cwd=where)

    def run_script(self, *args, cwd=None, stdin="", prs=None):
        env = dict(self.env, FAKE_PRS=json.dumps(prs))
        return fakes.run_script(SCRIPT, args, cwd or self.repo, env, stdin=stdin)

    def ok(self, *args, **kw):
        result = self.run_script(*args, **kw)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def status(self, path, **kw):
        rows = json.loads(self.ok("list", "--json", **kw))
        return next(r for r in rows if r["path"] == str(path))

    def configure(self, setup, where=None):
        path = (where or self.repo) / "docs/agents/factory.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"worktree": {"setup": setup}}))


class Create(Repo):
    def test_fresh_ignores_the_year_of_a_release_branch(self):
        self.git("checkout", "-qb", "release/2024")
        self.assertEqual(self.ok("create", "2024", "login", "--fresh"), str(self.root / "2024-login"))

    def test_creates_in_the_standard_place(self):
        path = self.ok("create", "42", "login")
        self.assertEqual(path, str(self.root / "42-login"))
        self.assertEqual(self.git("branch", "--show-current", cwd=path), "42-login")

    def test_same_issue_is_reused_whatever_the_slug(self):
        first = self.ok("create", "42", "login")
        self.assertEqual(self.ok("create", "42", "other"), first)
        self.assertEqual(self.ok("create", "42"), first)

    def test_issue_4_does_not_match_issue_42(self):
        self.ok("create", "42", "login")
        self.assertEqual(self.ok("create", "4", "menu"), str(self.root / "4-menu"))

    def test_works_from_inside_another_worktree(self):
        first = self.ok("create", "1", "a")
        self.assertEqual(self.ok("create", "2", "b", cwd=first), str(self.root / "2-b"))

    def test_reuses_a_worktree_outside_the_standard_place(self):
        elsewhere = self.tmp / "odd"
        self.git("worktree", "add", "-q", "-b", "42-login", str(elsewhere))
        self.assertEqual(self.ok("create", "42", "login"), str(elsewhere))

    def test_existing_branch_is_checked_out_with_its_work(self):
        self.git("checkout", "-q", "-b", "42-login")
        self.commit(self.repo, "work", "x")
        self.git("checkout", "-q", "main")
        self.assertTrue((Path(self.ok("create", "42", "login")) / "work").exists())

    def test_starts_from_the_latest_remote_default_branch(self):
        other = self.tmp / "other"
        self.git("clone", "-q", "origin.git", "other", cwd=self.tmp)
        self.commit(other, "new", "x")
        self.git("push", "-q", cwd=other)
        self.assertTrue((Path(self.ok("create", "42", "login")) / "new").exists())

    def test_base_can_be_chosen(self):
        self.git("checkout", "-q", "-b", "spec")
        self.commit(self.repo, "spec", "x")
        self.assertTrue((Path(self.ok("create", "42", "login", "--base", "spec")) / "spec").exists())

    def test_new_issue_needs_a_slug(self):
        result = self.run_script("create", "42")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("slug", result.stderr)

    def test_names_cannot_escape_the_folder(self):
        for bad in ("../x", "-x", "a/b", ""):
            self.assertNotEqual(self.run_script("create", bad, "s").returncode, 0, bad)

    def test_occupied_folder_is_left_alone(self):
        (self.root / "42-login").mkdir(parents=True)
        (self.root / "42-login/mine").write_text("keep")
        self.assertNotEqual(self.run_script("create", "42", "login").returncode, 0)
        self.assertEqual((self.root / "42-login/mine").read_text(), "keep")

    def test_works_without_a_remote(self):
        self.git("remote", "remove", "origin")
        self.assertEqual(self.ok("create", "42", "login"), str(self.root / "42-login"))


class Setup(Repo):
    def test_hook_runs_in_the_new_worktree_and_can_copy_env_files(self):
        (self.repo / ".env").write_text("A=1")
        self.configure('echo noisy; cp "$DEV_MAIN_WORKTREE/.env" .env')
        path = self.ok("create", "42", "login")
        self.assertEqual(path, str(self.root / "42-login"))  # hook output stays off stdout
        self.assertEqual((Path(path) / ".env").read_text(), "A=1")

    def test_failure_is_reported_and_setup_is_retried(self):
        self.configure("echo boom >&2; exit 3")
        result = self.run_script("create", "42", "login")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("boom", result.stderr)
        self.assertIn(str(self.root / "42-login"), result.stderr)
        self.configure("touch done")
        self.assertTrue((Path(self.ok("create", "42")) / "done").exists())

    def test_setup_runs_once(self):
        self.configure("echo x >> count")
        path = Path(self.ok("create", "42", "login"))
        self.ok("create", "42")
        self.assertEqual((path / "count").read_text(), "x\n")

    def test_broken_config_fails_clearly(self):
        self.configure("true")
        (self.repo / "docs/agents/factory.json").write_text("{")
        result = self.run_script("create", "42", "login")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("factory.json", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class ListAndClean(Repo):
    def make(self, issue="42", work=True):
        path = Path(self.ok("create", issue, "login"))
        if work:
            self.commit(path, f"work{issue}", "x")
        return path

    def merge(self, branch):
        self.git("merge", "-q", "--no-ff", "-m", "merge", branch)
        self.git("push", "-q")

    def test_list_shows_worktrees_everywhere(self):
        self.git("worktree", "add", "-q", "-b", "odd", str(self.tmp / "odd"))
        path = self.make()
        rows = json.loads(self.ok("list", "--json"))
        self.assertEqual({r["path"]: r["standard"] for r in rows},
                         {str(self.repo): False, str(self.tmp / "odd"): False, str(path): True})

    def test_merge_states(self):
        path = self.make(work=False)
        self.assertEqual(self.status(path)["merged"], "unstarted")
        self.commit(path, "work", "x")
        self.assertEqual(self.status(path, prs={})["merged"], "no")
        self.assertEqual(self.status(path)["merged"], "unknown")  # gh cannot answer
        self.merge("42-login")
        self.assertEqual(self.status(path)["merged"], "yes")

    def test_squash_merge_counts_only_if_github_merged_this_exact_commit(self):
        path = self.make()
        tip = self.git("rev-parse", "HEAD", cwd=path)
        pr = {"number": 7, "headRefOid": tip, "baseRefName": "main"}
        self.assertEqual(self.status(path, prs={"42-login": [pr]})["merged"], "yes")
        self.assertEqual(self.status(path, prs={"42-login": [dict(pr, baseRefName="spec")]})["merged"], "unknown")
        self.commit(path, "later", "x")
        self.assertEqual(self.status(path, prs={"42-login": [pr]})["merged"], "unknown")

    def test_clean_only_offers_and_removes_nothing_by_itself(self):
        path = self.make()
        self.merge("42-login")
        (self.git("rev-parse", "HEAD"))
        self.assertIn(str(path), self.ok("clean"))
        self.assertTrue(path.exists())

    def test_clean_removes_what_was_named(self):
        path = self.make()
        self.merge("42-login")
        self.ok("clean", "--remove", str(path))
        self.assertFalse(path.exists())
        self.assertIn("42-login", self.git("branch"))  # the branch is kept

    def test_clean_refuses_everything_else(self):
        dirty = self.make("1")
        self.merge("1-login")
        (dirty / "scratch").write_text("x")
        unmerged = self.make("2")
        unstarted = self.make("3", work=False)
        locked = self.make("4")
        self.merge("4-login")
        self.git("worktree", "lock", str(locked))
        offered = self.ok("clean", prs={})
        for path in (dirty, unmerged, unstarted, locked, self.repo):
            with self.subTest(path.name):
                self.assertNotIn(f"{path}\n", offered + "\n")
                self.assertNotEqual(self.run_script("clean", "--remove", str(path), prs={}).returncode, 0)
                self.assertTrue(path.exists())

    def test_clean_does_not_offer_the_worktree_you_are_in(self):
        path = self.make()
        self.merge("42-login")
        self.assertNotIn(str(path), self.ok("clean", cwd=path))

    def test_clean_names_ignored_files_that_would_be_lost(self):
        self.commit(self.repo, ".gitignore", ".env\n")
        self.git("push", "-q")
        path = self.make()
        self.merge("42-login")
        (path / ".env").write_text("SECRET=hunter2")
        out = self.ok("clean")
        self.assertIn(".env", out)
        self.assertNotIn("hunter2", out)

    def test_missing_folder_is_listed_not_fatal(self):
        path = self.make()
        subprocess.run(["rm", "-r", str(path)], check=True)
        self.assertEqual(self.status(path)["state"], "missing")


class ClaudeHooks(Repo):
    def test_create_and_remove(self):
        out = self.ok("hook-create", stdin=json.dumps({"name": "bold-oak", "cwd": str(self.repo)}), cwd=self.tmp)
        self.assertEqual(out.splitlines()[-1], str(self.root / "bold-oak"))
        self.ok("hook-remove", stdin=json.dumps({"worktree_path": out, "cwd": str(self.repo)}), cwd=self.tmp)
        self.assertFalse(Path(out).exists())

    def test_remove_keeps_uncommitted_work(self):
        out = self.ok("hook-create", stdin=json.dumps({"name": "bold-oak", "cwd": str(self.repo)}))
        (Path(out) / "work").write_text("x")
        result = self.run_script("hook-remove", stdin=json.dumps({"worktree_path": out, "cwd": str(self.repo)}))
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((Path(out) / "work").exists())


if __name__ == "__main__":
    unittest.main()
