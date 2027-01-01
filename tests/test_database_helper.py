"""Runs test_database.py with real PostgreSQL servers in a temporary folder."""
import os
import shlex
import shutil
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
PID = f"$({SQL} \"select pg_read_file('postmaster.pid')\" | head -1)"  # of the server
DATA = f"$(readlink /proc/{PID}/cwd)"  # its data folder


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
                f"{SQL} 'create table t as select 42 as x' && echo {DATA} > {name}.part && mv {name}.part {name}.data; "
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
        _, err = self.finish(self.start(f"cp {DATA}/postmaster.pid pid; exit 3"), 3)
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
        stuck = f"pid={PID}; echo $pid > pid; kill -STOP $pid"
        _, err = self.finish(self.start(stuck, "--stop-timeout", "1"), 1)
        folder, pid = self.kept(err), int(self.until("pid"))
        self.addCleanup(lambda: Path(f"/proc/{pid}").exists() and os.kill(pid, signal.SIGKILL))
        self.assertRegex(err, rf"could not be stopped\. These processes still use it: .*\b{pid}\b")
        self.assertIn("could not be stopped", self.remove(folder, code=1))
        self.assertTrue((folder / "data/PG_VERSION").exists())
        os.kill(pid, signal.SIGCONT)
        self.remove(folder)
        self.assertEqual(self.databases(), [])

    def test_a_folder_that_was_replaced_by_a_link_does_not_lead_to_the_database_of_another_run(self):
        other = self.start(f"echo {DATA} > other.part; mv other.part other; while ! test -e go; do sleep 0.05; done; {SQL} 'select 42'")
        theirs = Path(self.until("other")).parent
        _, err = self.finish(self.start(f"mine=$(dirname {DATA}); mv $mine $mine-moved; ln -s {theirs} $mine"), 1)
        self.assertTrue((theirs / "data/PG_VERSION").exists())
        self.assertIn("moved or replaced", err)
        *_, moved = shlex.split(err.splitlines()[-1])
        self.assertRegex(moved, "-moved$")
        self.assertFalse((Path(moved) / "data/postmaster.pid").exists())
        self.remove(moved)
        self.assertFalse(Path(moved).exists())
        (self.notes / "go").touch()
        self.assertEqual(self.finish(other)[0].strip(), "42")

    def test_a_folder_that_is_replaced_during_startup_does_not_lead_to_another_cluster(self):
        theirs = self.kept(self.finish(self.start("exit 3"), 3)[1])
        before = {p.relative_to(theirs): p.stat().st_mtime_ns for p in theirs.rglob("*")}
        programs = self.tmp / "programs"
        programs.mkdir()
        (programs / "initdb").write_text(
            f'#!/bin/sh -e\n{shlex.quote(str(PROGRAMS))}/initdb "$@"\ncd {self.scratch}\n'
            f'for mine in test-db-*; do test $mine = {theirs.name} || break; done\nmv $mine moved\nln -s {theirs} $mine\n')
        (programs / "pg_ctl").write_text(f'#!/bin/sh\nexec {shlex.quote(str(PROGRAMS))}/pg_ctl "$@"\n')
        for program in programs.iterdir():
            program.chmod(0o755)
        self.env["PATH"] = f"{programs}:{self.env['PATH']}"
        out, err = self.finish(self.start(f"echo {DATA}"), 1)
        moved = self.scratch / "moved"
        self.assertEqual(out.strip(), str(moved / "data"))
        self.assertIn("moved or replaced", err)
        self.assertEqual({p.relative_to(theirs): p.stat().st_mtime_ns for p in theirs.rglob("*")}, before)
        self.assertFalse((moved / "data/postmaster.pid").exists())
        self.remove(moved)
        self.assertFalse(moved.exists())

    def test_a_running_server_whose_data_folder_was_renamed_is_left_alone(self):
        command = f"pid={PID}; data={DATA}; echo $pid > pid; kill -STOP $pid; mv $data $data.old"
        folder = self.kept(self.finish(self.start(command, "--stop-timeout", "1"), 1)[1])
        pid = int(self.until("pid"))
        self.addCleanup(lambda: Path(f"/proc/{pid}").exists() and os.kill(pid, signal.SIGKILL))
        self.assertIn("data folder was moved", self.remove(folder, code=1))
        self.assertTrue((folder / "data.old/PG_VERSION").exists())
        self.assertTrue(Path(f"/proc/{pid}").exists())
        (folder / "data.old").rename(folder / "data")
        os.kill(pid, signal.SIGCONT)
        self.remove(folder)
        self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertEqual(self.databases(), [])

    def test_a_removal_that_failed_halfway_can_be_repeated(self):
        folder = self.kept(self.finish(self.start("exit 3"), 3)[1])
        stubborn = folder / "stubborn"
        stubborn.mkdir()
        (stubborn / "file").touch()
        stubborn.chmod(0)
        self.addCleanup(lambda: stubborn.exists() and stubborn.chmod(0o700))
        self.assertIn("could not be removed", self.remove(folder, code=1))
        self.assertFalse((folder / "data").exists())
        stubborn.chmod(0o700)
        self.remove(folder)
        self.assertEqual(self.databases(), [])

    def test_a_detached_process_of_the_command_does_not_block_the_removal(self):
        for how, code in (("exit 3", 3), ("touch ready; sleep 60", 128 + signal.SIGTERM)):
            with self.subTest(how):
                running = self.start(f"setsid sh -c 'echo $$ > worker; exec sleep 60' > /dev/null 2>&1 & while ! test -s worker; do sleep 0.05; done; {how}")
                if code != 3:
                    self.until("ready")
                    running.send_signal(signal.SIGTERM)
                folder = self.kept(self.finish(running, code)[1])
                worker = int(self.until("worker"))
                self.addCleanup(os.kill, worker, signal.SIGKILL)
                (self.notes / "worker").unlink()
                self.assertTrue(Path(f"/proc/{worker}").exists())
                self.remove(folder)
                self.assertEqual(self.databases(), [])

    def test_a_copy_of_a_kept_database_is_not_taken_for_one(self):
        folder = self.kept(self.finish(self.start("exit 3"), 3)[1])
        copy = self.tmp / "test-db-copy"
        shutil.copytree(folder, copy)
        self.assertIn("left alone", self.remove(copy, code=1))
        self.assertTrue((copy / "data/PG_VERSION").exists())

    def test_a_server_that_cannot_be_inspected_is_not_taken_for_a_stopped_one(self):
        # Linux denies a look at the working directory of a program whose file the user may not read.
        # Not called `bin`: PostgreSQL would look for its libraries next to it.
        programs, hidden = self.tmp / "programs", self.tmp / "hidden/postgres"
        programs.mkdir()
        hidden.parent.mkdir()
        for name in ("initdb", "pg_ctl"):
            shutil.copy(PROGRAMS / name, programs / name)
        shutil.copy(PROGRAMS / "postgres", hidden)
        hidden.chmod(0o111)
        (programs / "postgres").write_text(f'#!/bin/bash\nexec -a "$0" {shlex.quote(str(hidden))} "$@"\n')
        (programs / "postgres").chmod(0o755)
        self.env["PATH"] = f"{programs}:{self.env['PATH']}"
        _, err = self.finish(self.start(f"echo {PID} > pid", "--stop-timeout", "1"), 1)
        pid = int(self.until("pid"))
        self.addCleanup(lambda: Path(f"/proc/{pid}").exists() and os.kill(pid, signal.SIGKILL))
        with self.assertRaises(PermissionError):
            os.stat(f"/proc/{pid}/cwd")
        folder = self.kept(err)
        self.assertRegex(err, rf"cannot be read: .*\b{pid}\b")
        self.assertIn("cannot be read", self.remove(folder, code=1))
        self.assertTrue((folder / "data/PG_VERSION").exists())
        os.kill(pid, signal.SIGINT)
        self.remove(folder)
        self.assertEqual(self.databases(), [])

    def test_links_are_removed_and_what_they_point_to_is_kept(self):
        self.finish(self.start(f"ln -s {self.tmp}/home {DATA}/linked"))
        self.assertEqual(self.databases(), [])
        self.assertEqual((self.tmp / "home/keep").read_text(), "mine")

    def test_databases_are_removed_on_python_before_3_11(self):
        # There, rmtree has no dir_fd.
        older = self.tmp / "older"
        older.mkdir()
        (older / "sitecustomize.py").write_text(
            "import shutil\nnew = shutil.rmtree\n"
            "def rmtree(path, ignore_errors=False, onerror=None):\n    return new(path, ignore_errors, onerror)\n"
            "rmtree.avoids_symlink_attacks = new.avoids_symlink_attacks\nshutil.rmtree = rmtree\n")
        self.env["PYTHONPATH"] = str(older)
        self.finish(self.start("true"))
        self.assertEqual(self.databases(), [])
        self.remove(self.kept(self.finish(self.start("exit 3"), 3)[1]))
        self.assertEqual(self.databases(), [])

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
        project = self.scratch / "test-db-project"
        (project / "data").mkdir(parents=True)
        (project / "run.lock").touch()
        (project / "data/keep").write_text("mine")
        for folder in (self.scratch, self.scratch / "unrelated", plain, link, target, project, self.tmp / "test-db-missing"):
            with self.subTest(folder.name):
                self.assertIn("left alone", self.remove(folder, code=1))
        self.assertTrue(plain.exists() and link.is_symlink() and (target / "run.lock").exists())
        self.assertEqual((project / "data/keep").read_text(), "mine")
        self.databases()


if __name__ == "__main__":
    unittest.main()
