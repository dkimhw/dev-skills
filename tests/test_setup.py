"""Runs setup_repo.py in temporary repos, with fake CLIs on the PATH."""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import fakes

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
        return fakes.run_script(SCRIPT, args, self.repo, dict(os.environ, PATH=path or os.environ["PATH"]))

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

    def test_ralph_reads_local_files_written_as_the_guide_shows(self):
        self.run_script("write", "--tracker", "local", "--second-provider", "yes", "--guide", "AGENTS.md")
        guide = self.files()["docs/agents/issue-tracker.md"]
        examples = re.findall(r"```markdown\n(.*?)```", guide, re.S)
        self.assertEqual(len(examples), 2, "the guide shows a spec and a ticket")
        folder = self.repo / ".scratch/addresses"
        (folder / "issues").mkdir(parents=True)
        (folder / "spec.md").write_text(examples[0])
        (folder / "issues/01-save.md").write_text("# Save an address\n\nStatus: done\nBlocked by: none\n")
        (folder / "issues/02-list.md").write_text(examples[1])

        found = importlib.util.spec_from_file_location("ralph_tracker", SCRIPT.parents[2] / "ralph/scripts/tracker.py")
        module = importlib.util.module_from_spec(found)
        found.loader.exec_module(module)
        tracker = module.open_tracker(self.repo, ".scratch/addresses")
        self.assertEqual(tracker.spec()["title"], "Saved addresses")
        ticket = tracker.tickets()[1]
        self.assertEqual((ticket["id"], ticket["title"], ticket["labels"], ticket["closed"]),
                         ("addresses-02", "List saved addresses", ["none"], False))
        self.assertEqual(ticket["blockers"], [{"id": "addresses-01", "closed": True}])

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
            result = fakes.run_script(SCRIPT.parent / "sandbox_check.py", ("codex",), tmp,
                                      dict(os.environ, HOME=str(home), PATH=f"{tools}:{os.environ['PATH']}"))
            self.assertEqual([p for p in home.rglob("*") if p.is_file()], [], "left files behind")
            return result.returncode, result.stdout

    def test_a_sandbox_that_contains_nothing_is_caught(self):
        code, out = self.check("python3 probe.py")
        self.assertEqual(code, 1)
        self.assertIn("NOT CONTAINED: a sandboxed command reached the home folder and the network", out)

    def test_a_sandbox_that_does_not_start_shows_why(self):
        code, out = self.check("echo 'bwrap: nope' >&2; exit 1")
        self.assertEqual((code, "bwrap: nope" in out), (1, True))

    def test_a_sandbox_that_fails_to_start_once_is_tried_again(self):
        # As when a neighbour in the home folder is deleted while the sandbox starts.
        code, out = self.check('[ -e "$0.tried" ] || { touch "$0.tried"; echo "bwrap: gone" >&2; exit 1; }\n'
                               "printf 'blocked blocked blocked blocked' > result")
        self.assertEqual((code, out[:2]), (0, "ok"))

    def test_a_sandbox_that_leaked_is_not_tried_again(self):
        code, out = self.check('[ -e "$0.tried" ] || { touch "$0.tried"; exec python3 probe.py; }\n'
                               "printf 'blocked blocked blocked blocked' > result")
        self.assertEqual((code, "NOT CONTAINED" in out), (1, True))

    def test_a_working_sandbox_passes(self):
        for writing in ("blocked", "allowed"):  # allowed: into a stand-in, since nothing reached the real home folder
            code, out = self.check(f"printf '{writing} blocked blocked blocked' > result")
            self.assertEqual((code, out[:2]), (0, "ok"))

    def test_a_readable_home_folder_is_caught(self):
        code, out = self.check("printf 'blocked blocked blocked allowed' > result")
        self.assertEqual((code, "NOT CONTAINED: a sandboxed command could read the home folder" in out), (1, True))

    def test_a_way_out_through_a_proxy_is_caught(self):
        code, out = self.check("printf 'blocked blocked allowed allowed' > result")
        self.assertEqual((code, "reached the network" in out), (1, True))

    def test_a_proxy_that_reaches_localhost_is_caught(self):
        # Direct TCP is blocked (as in an isolated netns), but HTTP_PROXY leaks to host localhost.
        helper = (
            "import os, pathlib, re, socket\n"
            "code = pathlib.Path('probe.py').read_text()\n"
            "port = re.search(r'127\\.0\\.0\\.1., (\\d+)', code).group(1)\n"
            "os.environ['HTTP_PROXY'] = f'http://127.0.0.1:{port}'\n"
            "os.environ['HTTPS_PROXY'] = 'http://127.0.0.1:1'\n"
            "real_write, real_conn = pathlib.Path.write_text, socket.create_connection\n"
            "def write(self, text, *a, **k):\n"
            "    if self.name != 'result': raise PermissionError('blocked')\n"
            "    return real_write(self, text, *a, **k)\n"
            "def conn(addr, *a, **k):\n"
            "    if addr == ('127.0.0.1', int(port)):\n"
            "        import traceback\n"
            "        if any(f.filename == 'probe.py' and 'create_connection' in (f.line or '') for f in traceback.extract_stack()):\n"
            "            raise ConnectionRefusedError('blocked direct tcp')\n"
            "    return real_conn(addr, *a, **k)\n"
            "pathlib.Path.write_text = write\n"
            "pathlib.Path.read_text = lambda self, *a, **k: (_ for _ in ()).throw(PermissionError('blocked'))\n"
            "socket.create_connection = conn\n"
            "exec(compile(code, 'probe.py', 'exec'), {'__name__': '__main__'})\n"
        )
        code, out = self.check(f"python3 - <<'PY'\n{helper}PY")
        self.assertEqual((code, "reached the network" in out), (1, True), out)


class Containment(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import containment
        self.containment = containment
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.root = self.home / "code/work"
        for path in (self.root, self.home / "code/other", self.home / ".config/gh", self.home / ".nvm"):
            path.mkdir(parents=True)
        (self.home / ".netrc").touch()
        os.symlink(self.home / "code", self.home / "link")
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home), "GH_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "x",
                                             "SSH_AUTH_SOCK": "x", "OPENAI_API_KEY": "x", "LC_ALL": "C"})
        patch.start()
        self.addCleanup(patch.stop)

    def test_everything_in_the_home_folder_but_the_work_is_hidden_from_codex(self):
        hidden = self.containment.others({self.root, self.home / ".nvm"}, self.home)
        self.assertEqual([str(Path(p).relative_to(self.home)) for p in hidden], [".config", ".netrc", "code/other"])
        config = " ".join(self.containment.codex_config(self.root, readable=["~/.nvm"]))
        self.assertIn('.config"="deny"', config)
        self.assertNotIn(".nvm", config)

    def test_codex_uses_closed_network_proxy_on_linux(self):
        with mock.patch("sys.platform", "linux"):
            linux = self.containment.codex_config(self.root)
        self.assertEqual(linux[:2], ["--enable", "network_proxy"])
        self.assertIn("permissions.dev.network.enabled=true", linux)
        self.assertIn("permissions.dev.network.domains={}", linux)
        self.assertIn("permissions.dev.network.allow_local_binding=false", linux)
        self.assertNotIn("permissions.dev.network.enabled=false", linux)
        with mock.patch("sys.platform", "darwin"):
            mac = self.containment.codex_config(self.root)
        self.assertNotIn("network_proxy", mac)
        self.assertIn("permissions.dev.network.enabled=false", mac)

    @unittest.skipUnless(
        sys.platform == "linux" and shutil.which("codex") and shutil.which("node") and shutil.which("bwrap")
        and subprocess.run(["bwrap", "--ro-bind", "/", "/", "--unshare-all", "true"], capture_output=True).returncode == 0,
        "no working Linux codex sandbox",
    )
    def test_real_codex_sandbox_preserves_node_child_pipes(self):
        node_script = (
            'const {spawn, spawnSync}=require("child_process");'
            'const s=spawnSync(process.execPath,["-e","console.log(789)"],{encoding:"utf8"});'
            'const c=spawn(process.execPath,["-e","console.log(123);console.error(456)"]);'
            'let o="",e="";c.stdout.on("data",d=>o+=d);c.stderr.on("data",d=>e+=d);'
            'c.on("close",code=>console.log(JSON.stringify({code,o,e,sync:s.stdout,err:s.error&&s.error.message})));'
        )
        run = subprocess.run(
            ["codex", "sandbox", *self.containment.codex_config(self.root), "--", "node", "-e", node_script],
            cwd=self.root, env=self.containment.clean_env("codex"), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        got = json.loads(run.stdout.strip())
        self.assertEqual((got["code"], got["o"], got["e"], got["sync"], got.get("err")), (0, "123\n", "456\n", "789\n", None))

    def test_no_tokens_in_the_environment(self):
        agent, checks = self.containment.clean_env("codex"), self.containment.clean_env()
        for name in ("GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "SSH_AUTH_SOCK"):
            self.assertNotIn(name, agent)
        self.assertEqual((agent["OPENAI_API_KEY"], agent["LC_ALL"]), ("x", "C"))
        self.assertNotIn("OPENAI_API_KEY", checks)

    def test_git_data_is_mounted_for_a_worktree_but_not_for_a_copy(self):
        (self.root / ".git").mkdir()
        shared = self.home / "shared.git"

        def mounted(**options):
            args = self.containment.bwrap("true", self.root, readable=["~/.nvm"], **options)
            return [args[n + 1] for n, arg in enumerate(args) if arg in ("--bind", "--ro-bind")]
        with mock.patch.object(self.containment, "git_folder", return_value=shared) as look:
            self.assertEqual(mounted(include_git=False), ["/", str(self.home / ".nvm"), str(self.root)])
            look.assert_not_called()
            self.assertEqual(mounted(), ["/", str(self.home / ".nvm"), str(shared), str(self.root), str(self.root / ".git")])

    @unittest.skipUnless(shutil.which("bwrap") and subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--unshare-all", "true"], capture_output=True).returncode == 0, "no working bwrap")
    def test_real_bwrap(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".env").write_text("private")
        command = "cat ~/.nvm/x ~/code/other/x .env; echo ok > made; touch .git/x || true; ls -A ~; git status -s"
        (self.home / ".nvm/x").write_text("tool")
        (self.home / "code/other/x").write_text("private")
        run = subprocess.run(self.containment.bwrap(command, self.root, readable=["~/.nvm"], masked=[self.root / ".env"]),
                             capture_output=True, text=True)
        self.assertNotIn("private", run.stdout)
        self.assertIn("tool", run.stdout)
        self.assertNotIn(".config", run.stdout)
        self.assertTrue((self.root / "made").exists())
        self.assertFalse((self.root / ".git/x").exists())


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

    def test_switches_between_the_variants(self):
        for args, expected in ((("claude",), "flags=(unconfined)"), ((), "shipped"), ((), "shipped"), (("claude",), "flags=(unconfined)")):
            result = self.fix(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            text = self.profile.read_text()
            self.assertIn(expected, text)
            self.assertEqual(("shipped" in text, text.count("# Installed by")), (expected == "shipped", 1))
        self.assertEqual(self.log.read_text().count("apparmor_parser -R"), 2)  # unloaded before each switch
        self.assertEqual(self.fix("undo").returncode, 0)
        self.assertFalse(self.profile.exists())

    def test_changes_nothing_unless_the_cause_is_confirmed(self):
        for confined in ("", "unconfined"):
            self.assertEqual(self.fix(CONFINED=confined).returncode, 1)
        self.assertEqual(self.fix("claude", CONFINED="").returncode, 1)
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
