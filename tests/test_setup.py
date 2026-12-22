"""Runs setup_repo.py in temporary repos, with fake CLIs on the PATH."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "skills/setup/scripts/setup_repo.py"
WRITE = ("write", "--tracker", "github", "--second-provider", "no", "--check", "make lint", "--check", "make test")


class Setup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.bin = Path(tmp.name) / "bin"
        self.bin.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def run_script(self, *args, path=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.repo, capture_output=True, text=True,
                              env=dict(os.environ, PATH=path or os.environ["PATH"]))

    def files(self):
        return {str(p.relative_to(self.repo)): p.read_text()
                for p in self.repo.rglob("*") if p.is_file() and ".git" not in p.parts}

    def test_writes_every_file(self):
        (self.repo / "CLAUDE.md").write_text("# Mine\n")
        result = self.run_script(*WRITE, "--worktree-setup", "make deps")
        self.assertEqual(result.returncode, 0, result.stderr)
        files = self.files()
        self.assertEqual({f for f in files if f.startswith("docs/")}, {
            f"docs/agents/{n}" for n in
            ("issue-tracker.md", "triage-labels.md", "domain.md", "reviewers.md", "factory.json")})
        config = json.loads(files["docs/agents/factory.json"])
        self.assertEqual(config["checks"], ["make lint", "make test"])
        self.assertEqual(config["worktree"]["setup"], "make deps")
        self.assertIn("for review: **no**", files["docs/agents/reviewers.md"])
        self.assertTrue(files["CLAUDE.md"].startswith("# Mine\n\n## Agent skills"))

    def test_second_run_changes_nothing(self):
        (self.repo / "AGENTS.md").write_text("# Mine\n")
        self.run_script(*WRITE)
        before = self.files()
        self.assertEqual(self.run_script(*WRITE, "--check", "other").returncode, 0)
        self.assertEqual(self.files(), before)

    def test_existing_config_is_kept(self):
        docs = self.repo / "docs/agents"
        docs.mkdir(parents=True)
        (docs / "issue-tracker.md").write_text("mine")
        (docs / "triage-labels.md").write_text("`ready-for-agent` `ready-for-human`")
        (self.repo / "AGENTS.md").write_text("## Agent skills\nmine\n")
        out = self.run_script(*WRITE).stdout
        self.assertEqual((docs / "issue-tracker.md").read_text(), "mine")
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "## Agent skills\nmine\n")
        self.assertIn("does not mention: ready-for-spec, needs-approval\n", out)

    def test_asks_before_choosing_a_guide_and_writes_nothing(self):
        self.assertNotEqual(self.run_script(*WRITE).returncode, 0)
        self.assertEqual(self.files(), {})
        self.assertEqual(self.run_script(*WRITE, "--guide", "AGENTS.md").returncode, 0)

    def test_local_tracker(self):
        self.run_script("write", "--tracker", "local", "--second-provider", "yes", "--guide", "AGENTS.md")
        self.assertIn(".scratch/", self.files()["docs/agents/issue-tracker.md"])

    def fake(self, name, body):
        (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (self.bin / name).chmod(0o755)

    def test_check_reports_each_tool(self):
        self.fake("gh", "exit 0")
        self.fake("codex", '[ "$1" = login ] || { echo "bwrap: nope" >&2; exit 1; }')
        out = self.run_script("check", path=str(self.bin)).stdout
        self.assertIn("ok gh: logged in", out)
        self.assertIn("NO claude: not installed", out)
        self.assertIn("ok codex: logged in", out)
        self.assertIn("NO codex sandbox: bwrap: nope", out)
        self.assertEqual(self.files(), {})


class Sandbox(unittest.TestCase):
    def check(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            home, tools = Path(tmp, "home"), Path(tmp, "bin")
            home.mkdir()
            tools.mkdir()
            (tools / "codex").write_text(f"#!/bin/sh\n{body}\n")
            (tools / "codex").chmod(0o755)
            result = subprocess.run([sys.executable, str(SCRIPT.parent / "sandbox_check.py"), "codex"],
                                    env=dict(os.environ, HOME=str(home), PATH=f"{tools}:{os.environ['PATH']}"),
                                    capture_output=True, text=True)
            self.assertEqual([p for p in home.rglob("*") if p.is_file()], [], "left files behind")
            return result.returncode, result.stdout

    def test_a_sandbox_that_contains_nothing_is_caught(self):
        code, out = self.check("python3 probe.py")
        self.assertEqual(code, 1)
        self.assertIn("NOT CONTAINED: a sandboxed command reached the home folder and the network", out)

    def test_a_sandbox_that_does_not_start_shows_why(self):
        code, out = self.check("echo 'bwrap: nope' >&2; exit 1")
        self.assertEqual((code, "bwrap: nope" in out), (1, True))

    def test_a_working_sandbox_passes(self):
        for reading, expected in (("allowed", "can read"), ("blocked", "cannot read")):
            code, out = self.check(f"printf 'blocked blocked blocked {reading}' > result")
            self.assertEqual((code, out[:2], expected in out), (0, "ok", True))

    def test_a_way_out_through_a_proxy_is_caught(self):
        code, out = self.check("printf 'blocked blocked allowed allowed' > result")
        self.assertEqual((code, "reached the network" in out), (1, True))


class UbuntuFix(unittest.TestCase):
    """Runs a copy of the root script with its paths moved and every system command faked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.profile = self.tmp / "etc/bwrap-userns-restrict"
        (self.tmp / "etc/abstractions").mkdir(parents=True)
        self.loaded = self.tmp / "loaded"
        self.loaded.write_text("other (enforce)\n")
        tools = self.tmp / "bin"
        tools.mkdir()
        log = self.tmp / "log"
        log.touch()
        fakes = {
            "id": "echo 0", "sysctl": "echo 1",
            "runuser": 'echo "${CONFINED-unprivileged_userns (enforce)}"',
            "apt-get": "touch apparmor-profiles_1.deb",
            "dpkg-deb": "d=files/usr/share/apparmor/extra-profiles; mkdir -p $d; echo shipped > $d/bwrap-userns-restrict",
            "apparmor_parser": f'[ -z "$PARSER_FAILS" ] || exit 1; case $1 in -r) echo "bwrap (enforce)" >> {self.loaded};; '
                               f'-R) echo "other (enforce)" > {self.loaded};; esac',
        }
        for name, body in fakes.items():
            (tools / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\n{body}\n')
            (tools / name).chmod(0o755)
        self.log = log
        text = (SCRIPT.parent / "ubuntu_sandbox.sh").read_text()
        text = text.replace("/etc/apparmor.d", str(self.tmp / "etc"))
        text = text.replace("/sys/kernel/security/apparmor/profiles", str(self.loaded))
        self.script = self.tmp / "fix.sh"
        self.script.write_text(text)
        self.path = f"{tools}:{os.environ['PATH']}"

    def fix(self, *args, **env):
        return subprocess.run(["bash", str(self.script), *args], cwd=self.tmp, capture_output=True, text=True,
                              env=dict(os.environ, PATH=self.path, **env))

    def test_install_then_undo(self):
        for _ in range(2):  # running it again is harmless
            self.assertEqual(self.fix().returncode, 0)
        self.assertIn("shipped", self.profile.read_text())
        self.assertEqual(self.fix("undo").returncode, 0)
        self.assertFalse(self.profile.exists())
        self.assertNotIn("bwrap", self.loaded.read_text())

    def test_changes_nothing_unless_the_cause_is_confirmed(self):
        for confined in ("", "unconfined"):
            self.assertEqual(self.fix(CONFINED=confined).returncode, 1)
        self.assertNotIn("apt-get", self.log.read_text())
        self.assertFalse(self.profile.exists())

    def test_leaves_profiles_it_did_not_install(self):
        for path in (self.profile, self.tmp / "etc/custom"):
            with self.subTest(path.name):
                path.write_text("profile bwrap /usr/bin/bwrap {}\n")
                self.assertEqual(self.fix().returncode, 1)
                self.assertNotIn("apparmor_parser", self.log.read_text())
                if path == self.profile:
                    self.assertEqual(self.fix("undo").returncode, 1)
                self.assertTrue(path.exists())
                path.unlink()

    def test_undo_keeps_the_file_if_it_cannot_unload(self):
        self.fix()
        self.assertNotEqual(self.fix("undo", PARSER_FAILS="1").returncode, 0)
        self.assertTrue(self.profile.exists())
        self.loaded.unlink()
        self.assertNotEqual(self.fix("undo").returncode, 0)
        self.assertTrue(self.profile.exists())


if __name__ == "__main__":
    unittest.main()
