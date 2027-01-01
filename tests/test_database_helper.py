"""Runs test_database.py with real PostgreSQL servers in a temporary folder."""
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills/tdd/scripts/test_database.py"
sys.path.insert(0, str(SCRIPT.parent))
import test_database  # noqa: E402

PROGRAMS = test_database.programs()
SQL = f"{shlex.quote(str(PROGRAMS))}/psql -XqAtc" if PROGRAMS else ""


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.scratch, self.notes = self.tmp / "disk", self.tmp / "notes"
        for place in (self.scratch / "unrelated", self.notes, self.tmp / "home"):
            place.mkdir(parents=True)
            (place / "keep").write_text("mine")
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.tmp / "home"), "TMPDIR": str(self.notes), "LANG": "C.UTF-8",
                    "DEV_FACTORY_SCRATCH": str(self.scratch)}

    def start(self, command, *options):
        running = subprocess.Popen([sys.executable, str(SCRIPT), "run", *options, "--", "sh", "-ec", command], cwd=self.notes, env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(running.communicate)
        self.addCleanup(running.terminate)
        return running

    def finish(self, running, code=0):
        out, err = running.communicate(timeout=60)
        self.assertEqual(running.returncode, code, out + err)
        self.assertNotIn("Traceback", err)
        return out, err

    def remove(self, folder, code=0):
        run = subprocess.run([sys.executable, str(SCRIPT), "remove", *(["--stop-timeout", "1"] if code else []), str(folder)],
                             env=self.env, capture_output=True, text=True)
        self.assertEqual(run.returncode, code, run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        return run.stderr

    def until(self, name):
        end = time.monotonic() + 60
        while not (self.notes / name).exists():
            self.assertLess(time.monotonic(), end, f"{name} never came")
            time.sleep(0.05)
        return (self.notes / name).read_text().strip()

    def databases(self):
        self.assertEqual((self.scratch / "unrelated/keep").read_text(), "mine")
        return sorted(p for p in self.scratch.iterdir() if p.name != "unrelated")


@unittest.skipUnless(PROGRAMS and os.getuid(), "no PostgreSQL server programs, or root, which they refuse")
class Databases(Case):
    def test_finishing_one_job_leaves_the_database_of_the_other_usable(self):
        jobs = {}
        for name in ("one", "two"):
            jobs[name] = self.start(
                f"{SQL} 'create table t as select 42 as x' && {SQL} 'show data_directory' > {name}.part && mv {name}.part {name}.data; "
                f"echo $TMPDIR; while ! test -e {name}.go; do sleep 0.05; done; {SQL} 'select x from t'")
        one, two = (Path(self.until(f"{name}.data")) for name in jobs)
        self.assertNotEqual(one.parent, two.parent)
        self.assertEqual(self.databases(), sorted([one.parent, two.parent]))
        self.assertEqual({p.stat().st_mode & 0o777 for p in (one.parent, two.parent)}, {0o700})
        (self.notes / "one.go").touch()
        out, _ = self.finish(jobs["one"])
        # Only the database moved: other temporary files are where they were.
        self.assertEqual(out.split(), [str(self.notes), "42"])
        self.assertEqual(self.databases(), [two.parent])
        (self.notes / "two.go").touch()
        out, _ = self.finish(jobs["two"])
        self.assertEqual(out.split(), [str(self.notes), "42"])
        self.assertEqual(self.databases(), [])

    def kept(self, err):
        """The folder that was kept, which the last line says how to remove."""
        folder, = self.databases()
        self.assertIn(f"kept in {folder}", err)
        *_, script, action, named = shlex.split(err.splitlines()[-1])
        self.assertEqual((script, action, named), (str(SCRIPT), "remove", str(folder)))
        return folder

    def test_the_database_of_a_failed_command_is_stopped_and_kept_until_it_is_removed(self):
        _, err = self.finish(self.start(f"cp $({SQL} 'show data_directory')/postmaster.pid pid; exit 3"), 3)
        folder = self.kept(err)
        self.assertIn("stopped and kept", err)
        self.assertFalse((folder / "data/postmaster.pid").exists())
        pid = self.until("pid").split()[0]
        self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertIn(f"removed {folder}", self.remove(folder))
        self.assertEqual(self.databases(), [])

    def test_an_old_process_number_that_belongs_to_something_else_by_now_is_left_alone(self):
        folder = self.kept(self.finish(self.start("exit 3"), 3)[1])
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        (folder / "data/postmaster.pid").write_text(f"{other.pid}\n{folder}/data\n")
        self.remove(folder)
        self.assertEqual(self.databases(), [])
        self.assertIsNone(other.poll())

    def test_cancelling_stops_the_command_and_the_database_and_says_what_was_kept(self):
        running = self.start("trap '' HUP; sleep 60 & echo $! > sleeping.part; mv sleeping.part sleeping; wait")
        pid = self.until("sleeping")
        self.assertIn("in use by a run", self.remove(self.databases()[0], code=1))
        running.send_signal(signal.SIGTERM)
        _, err = self.finish(running, 128 + signal.SIGTERM)
        folder = self.kept(err)
        self.assertFalse((folder / "data/postmaster.pid").exists())
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_a_hangup_is_ignored_under_nohup(self):
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            running = self.start("touch ready; while ! test -e go; do sleep 0.05; done")
        finally:
            signal.signal(signal.SIGHUP, previous)
        self.until("ready")
        running.send_signal(signal.SIGHUP)
        (self.notes / "go").touch()
        self.finish(running)
        self.assertEqual(self.databases(), [])

    def test_a_database_that_does_not_stop_is_reported_and_left_alone(self):
        stuck = f"pid=$(head -1 $({SQL} 'show data_directory')/postmaster.pid); echo $pid > pid; kill -STOP $pid"
        _, err = self.finish(self.start(stuck, "--stop-timeout", "1"), 1)
        folder, pid = self.kept(err), int(self.until("pid"))
        self.addCleanup(lambda: Path(f"/proc/{pid}").exists() and os.kill(pid, signal.SIGKILL))
        self.assertRegex(err, rf"could not be stopped\. These processes still use it: .*\b{pid}\b")
        self.assertIn("could not be stopped", self.remove(folder, code=1))
        self.assertTrue((folder / "data/PG_VERSION").exists())
        os.kill(pid, signal.SIGCONT)
        self.remove(folder)
        self.assertEqual(self.databases(), [])

    def test_links_are_removed_and_what_they_point_to_is_kept(self):
        self.finish(self.start(f"ln -s {self.tmp}/home $({SQL} 'show data_directory')/linked"))
        self.assertEqual(self.databases(), [])
        self.assertEqual((self.tmp / "home/keep").read_text(), "mine")

    def test_the_users_own_server_is_out_of_reach(self):
        self.env.update(PGHOSTADDR="192.0.2.1", PGSERVICE="production", PGPORT="1", DATABASE_URL="postgresql://production")
        out, _ = self.finish(self.start(f"{SQL} 'select 1'; {SQL.replace('-X', '-d $DATABASE_URL -X')} 'select 2'; env"))
        self.assertEqual(out.split()[:2], ["1", "2"])
        self.assertNotIn("production", out)

    def test_nothing_is_kept_when_the_command_does_not_exist(self):
        run = subprocess.run([sys.executable, str(SCRIPT), "run", "--", "no-such-command"], env=self.env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 127, run.stderr)
        self.assertIn("no-such-command", run.stderr)
        self.assertEqual(self.databases(), [])


class Places(Case):
    def test_a_folder_that_cannot_be_used_is_reported_before_the_command_runs(self):
        bad = {str(self.tmp / "missing"): "it is not a folder that exists", "disk": "it has to be an absolute path",
               str(ROOT / "docs"): "it is inside a Git repository", "": "set DEV_FACTORY_SCRATCH to an existing folder on disk"}
        for value, why in bad.items():
            with self.subTest(value):
                self.env["DEV_FACTORY_SCRATCH"] = value
                out, err = self.finish(self.start("echo ran"), 1)
                self.assertIn(why, err)
                self.assertEqual(out, "")
        self.assertFalse((self.tmp / "missing").exists())

    def test_remove_refuses_what_is_not_a_kept_database(self):
        plain, link = self.scratch / "test-db-plain", self.scratch / "test-db-link"
        plain.mkdir()
        target = self.tmp / "test-db-target"
        target.mkdir()
        (target / "run.lock").touch()
        link.symlink_to(target)
        for folder in (self.scratch, self.scratch / "unrelated", plain, link, self.tmp / "test-db-missing"):
            with self.subTest(folder.name):
                self.assertIn("left alone", self.remove(folder, code=1))
        self.assertTrue(plain.exists() and link.is_symlink() and (target / "run.lock").exists())
        self.databases()


if __name__ == "__main__":
    unittest.main()
