"""Runs test_database.py with real PostgreSQL servers in a temporary folder."""
import contextlib
import errno
import fcntl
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
from unittest import mock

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

    def handle(self, pid):
        """Of a running process, which is killed at the end. Unlike its number, it never leads to another process."""
        process = os.pidfd_open(pid)
        self.addCleanup(os.close, process)

        def kill():
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(process, signal.SIGKILL)
        self.addCleanup(kill)
        return process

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

    def test_a_process_number_that_cannot_exist_is_not_taken_for_a_server(self):
        folder = self.kept(self.finish(self.start("exit 3"), 3)[1])
        data = os.open(folder / "data", test_database.FOLDER)
        self.addCleanup(os.close, data)
        for number in ("", "none", "0", "-1", "9" * 5000, "9" * 30):
            with self.subTest(number[:40]):
                (folder / "data/postmaster.pid").write_text(f"{number}\n")
                with mock.patch("signal.pidfd_send_signal") as send:
                    self.assertEqual(test_database.stop_server(data, 0), ([], []))
                send.assert_not_called()
        self.remove(folder)
        self.assertEqual(self.databases(), [])

    def test_a_server_whose_process_number_was_overwritten_is_reported_and_kept(self):
        running = self.start(f"pid={PID}; data={DATA}; echo $pid > pid.part; mv pid.part pid; "
                             f"while ! test -e go; do sleep 0.05; done; echo {'9' * 30} > $data/postmaster.pid", "--stop-timeout", "1")
        pid = int(self.until("pid"))
        server = self.handle(pid)  # while the run waits, so the number is still the server's
        (self.notes / "go").touch()
        _, err = self.finish(running, 1)
        folder = self.kept(err)
        self.assertRegex(err, rf"could not be stopped\. These processes still use it: .*\b{pid}\b")
        signal.pidfd_send_signal(server, signal.SIGINT)
        self.remove(folder)
        self.assertEqual(self.databases(), [])

    def test_a_run_does_not_start_inside_the_folder_of_another(self):
        folder = self.kept(self.finish(self.start("exit 3"), 3)[1])
        before = sorted(folder.rglob("*"))
        for place in (folder, folder / "data", folder / "data/base"):
            with self.subTest(place.name):
                self.env["DEV_FACTORY_SCRATCH"] = str(place)
                out, err = self.finish(self.start("echo ran"), 1)
                self.assertIn("inside the folder of another test database", err)
                self.assertEqual(out, "")
        self.assertEqual(sorted(folder.rglob("*")), before)

    def test_another_run_inside_the_folder_is_kept(self):
        for place, name in ((".", "renamed"), ("data", "renamed"), ("data/base", "test-db-other")):
            with self.subTest(place):
                other = self.kept(self.finish(self.start("exit 3"), 3)[1]).rename(self.tmp / name)
                before = sorted(p.relative_to(other) for p in other.rglob("*"))
                _, err = self.finish(self.start(f"mv {other} $(dirname {DATA})/{place}/"), 1)
                folder = self.kept(err)
                inside = folder / place / name
                self.assertIn("could not be removed", err)
                self.assertIn(name, self.remove(folder, code=1))
                self.assertEqual(sorted(p.relative_to(inside) for p in inside.rglob("*")), before)
                self.assertTrue((folder / "data/PG_VERSION").exists())
                self.remove(inside)
                self.remove(folder)
                self.assertEqual(self.databases(), [])

    def test_a_file_that_the_run_did_not_make_is_kept(self):
        _, err = self.finish(self.start(f"echo mine > $(dirname {DATA})/notes"), 1)
        folder = self.kept(err)
        self.assertEqual((folder / "notes").read_text(), "mine\n")
        (folder / "notes").unlink()
        self.remove(folder)
        self.assertEqual(self.databases(), [])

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
        stubborn = folder / "password"  # goes after the data folder, and a folder in its place cannot be unlinked
        stubborn.unlink()
        stubborn.mkdir()
        self.assertIn("could not be removed", self.remove(folder, code=1))
        self.assertFalse((folder / "data").exists())
        stubborn.rmdir()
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

    def test_what_takes_the_place_of_a_new_folder_before_it_is_opened_is_left_alone(self):
        make = tempfile.mkdtemp

        def files(folder):
            return {p.relative_to(folder): p.read_text() for p in folder.rglob("*") if p.is_file()}
        for name, file in (("run", "run.lock"), ("project", "notes"), ("link", "notes"), ("gone", "notes")):
            with self.subTest(name):
                theirs, moved, made = self.tmp / name, self.tmp / f"{name}-moved", []
                (theirs / "data").mkdir(parents=True)
                (theirs / "data/keep").write_text("mine")
                (theirs / file).write_text("mine")
                before = files(theirs)

                def replaced(**options):
                    new = Path(make(**options))
                    made.append(new)
                    new.rename(moved)
                    if name == "link":
                        new.symlink_to(theirs)
                    elif name != "gone":
                        theirs.rename(new)
                    return str(new)
                with mock.patch.dict(os.environ, self.env), mock.patch("tempfile.mkdtemp", replaced):
                    with self.assertRaises(test_database.Stop):
                        test_database.own_folder()
                self.assertEqual(files(theirs if theirs.exists() else made[0]), before)
                self.assertEqual(list(moved.iterdir()), [])

    def own(self):
        with mock.patch.dict(os.environ, self.env):
            owned = test_database.own_folder()
        for fd in (owned.parent, owned.fd, owned.data, owned.lock):
            self.addCleanup(os.close, fd)
        return owned

    def kept(self):
        """As `own`, but its run is over."""
        owned = self.own()
        fcntl.flock(owned.lock, fcntl.LOCK_UN)
        return owned

    def test_the_data_folder_of_another_run_alone_is_found_before_anything_is_removed(self):
        for made, to in (("PG_VERSION", "renamed"), ("PG_VERSION", "base/renamed"), ("postgresql.conf", "base/2"), ("global/pg_control", "base/2"),
                         ("keep", "renamed"), ("keep", "base/2")):  # the last two can only be told by their label
            with self.subTest(made=made, to=to):
                mine, other = self.own(), self.own()
                if made == "keep" and not test_database.labelled(other.data):
                    self.skipTest("no extended attributes here")
                if made != "keep":
                    with contextlib.suppress(OSError):
                        os.removexattr(other.data, test_database.LABEL)
                for file in (mine.path / "data/PG_VERSION", mine.path / "data/global/pg_control", mine.path / "data/base/1/PG_VERSION", other.path / "data" / made):
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text("17")
                place = mine.path / "data" / to
                (other.path / "data").rename(place)
                before = sorted(mine.path.rglob("*"))
                self.assertIn(f"data/{to} may belong to another run", test_database.delete(mine))
                self.assertEqual(sorted(mine.path.rglob("*")), before)
                place.rename(other.path / "data")
                self.assertIsNone(test_database.delete(mine))  # the databases of its own are no reason to refuse
                self.assertIsNone(test_database.delete(other))

    def test_a_replaced_parent_folder_does_not_lead_to_the_database_of_another_run(self):
        def contents(folder):
            return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))
        mine, other = self.kept(), self.kept()
        (mine.path / "data/keep").write_text("mine")
        (other.path / "data/keep").write_text("theirs")
        first, second = self.tmp / "first/disk", self.tmp / "second/disk"
        for place, owned in ((first, mine), (second, other)):
            place.mkdir(parents=True)
            owned.path = owned.path.rename(place / "test-db-same")
        # Opened through the folder it is in now, as a removal would.
        held = test_database.Owned(mine.path)
        for fd in (held.parent, held.fd):
            self.addCleanup(os.close, fd)
        held.open_data()
        self.addCleanup(os.close, held.data)
        held.lock = mine.lock
        for depth, (part, target) in enumerate(((first, second), (first.parent, second.parent))):
            with self.subTest(depth):
                aside = part.rename(self.tmp / "aside")
                part.symlink_to(target)
                before = contents(second)
                self.assertIn("left alone", self.remove(first / "test-db-same", code=1))
                self.assertIn("moved or replaced", test_database.delete(held))
                self.assertEqual(contents(second), before)
                self.assertEqual(len(list(aside.rglob("keep"))), 1)
                part.unlink()
                aside.rename(part)
        self.remove(first / "test-db-same")
        self.assertFalse((first / "test-db-same").exists())
        self.assertEqual((second / "test-db-same/data/keep").read_text(), "theirs")

    def test_a_parent_that_is_replaced_during_the_removal_does_not_redirect_it(self):
        mine, second = self.own(), self.tmp / "second"
        (mine.path / "data/keep").write_text("mine")
        (second / mine.path.name).mkdir(parents=True)  # empty, so that removing it by path would work
        real, moved = os.unlink, self.tmp / "moved"

        def swapped(name, *args, **options):
            if name == "password" and not moved.exists():
                self.scratch.rename(moved)
                self.scratch.symlink_to(second)
            return real(name, *args, **options)
        with mock.patch("os.unlink", swapped):
            self.assertIsNone(test_database.delete(mine))
        self.assertTrue((second / mine.path.name).is_dir())
        self.assertFalse((moved / mine.path.name).exists())

    def test_a_process_file_that_is_not_a_file_is_reported_without_waiting(self):
        for name, put in (("pipe", os.mkfifo), ("link", lambda path: path.symlink_to(self.tmp / "home/keep")), ("folder", os.mkdir)):
            with self.subTest(name):
                owned = self.kept()
                file = owned.path / "data/postmaster.pid"
                put(file)
                run = subprocess.run([sys.executable, str(SCRIPT), "remove", "--stop-timeout", "1", str(owned.path)], env=self.env,
                                     capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertIn("may still be running: its postmaster.pid", run.stderr)
                self.assertNotIn("stopped", run.stderr)
                self.assertIn(f"kept in {owned.path}", run.stderr)
                self.assertTrue(os.path.lexists(file))
                file.rmdir() if name == "folder" else file.unlink()
                self.remove(owned.path)
                self.assertEqual(self.databases(), [])

    def test_a_record_for_another_file_system_or_without_one_is_refused(self):
        owned = self.kept()
        lock, record = owned.path / "run.lock", owned.record()
        mark, *known = record.split()
        other = " ".join([mark, *(f"{int(one.split(':')[0]) + 1}:{one.split(':')[1]}" for one in known)])
        legacy = " ".join([mark, *(one.split(":")[1] for one in known)])
        for text, why in ((other, "not made by this script"), (legacy, "earlier version"), (f"{legacy} emptied", "earlier version")):
            with self.subTest(text):
                lock.write_text(text)
                message = self.remove(owned.path, code=1)
                self.assertIn(why, message)
                self.assertIn("left alone", message)
                self.assertTrue((owned.path / "data").is_dir())
        lock.write_text(record)
        self.remove(owned.path)
        self.assertEqual(self.databases(), [])

    def test_the_scratch_setup_does_not_load_ralph(self):
        code = "import sys, test_database; assert 'ralph' not in sys.modules; import ralph; assert ralph.Stop is test_database.Stop"
        run = subprocess.run([sys.executable, "-c", code], env={**self.env, "PYTHONPATH": str(SCRIPT.parent)}, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_what_arrives_after_the_check_for_other_runs_is_not_removed(self):
        def files(folder):
            return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
        # What moves, where to, and just before which step: the removal as a whole, or that of the first file.
        removal, unlink = "test_database.empty", "os.unlink"
        for what, to, step, why in ((".", "base/renamed", removal, "data/base/renamed may belong to another run"),
                                    (".", "base", removal, "data/base may belong to another run"),
                                    (".", "test-db-new", removal, "data/test-db-new may belong to another run"),
                                    ("data", "base", removal, "data/base was put there"),  # without a label, as on some file systems
                                    ("data", "base/renamed", removal, "data/base/renamed was put there"),
                                    (".", "base/renamed", unlink, "not empty")):
            with self.subTest(what=what, to=to, step=step):
                with mock.patch("os.setxattr", side_effect=OSError(errno.ENOTSUP, "Operation not supported")):
                    mine, other = self.own(), self.own()
                (mine.path / "data/base").mkdir()
                (mine.path / "data/base/1").write_text("old")
                (other.path / "data/keep").write_text("mine")
                theirs, place, aside = other.path / what, mine.path / "data" / to, self.tmp / "aside"
                before, came = files(theirs), []
                real = os.unlink if step == unlink else test_database.empty

                def arrive(*args, **options):
                    if not came:
                        came.append(True)
                        if place.exists():
                            place.rename(aside)
                        theirs.rename(place)
                    return real(*args, **options)
                with mock.patch(step, arrive):
                    self.assertIn(why, test_database.delete(mine))
                self.assertTrue(came)
                self.assertEqual(files(place), before)
                place.rename(self.tmp / "theirs")
                self.assertIsNone(test_database.delete(mine))  # it can be repeated
                self.assertFalse(mine.path.exists())
                for left in (aside, self.tmp / "theirs", other.path):
                    shutil.rmtree(left, ignore_errors=True)

    def test_an_empty_folder_that_is_shared_or_of_someone_else_is_not_taken(self):
        make = tempfile.mkdtemp

        def shared(**options):
            folder = make(**options)
            os.chmod(folder, 0o750)
            return folder
        for name, patch in (("shared", mock.patch("tempfile.mkdtemp", shared)),
                            ("of someone else", mock.patch("os.getuid", return_value=os.getuid() + 1))):
            with self.subTest(name), mock.patch.dict(os.environ, self.env), patch:
                with self.assertRaisesRegex(test_database.Stop, "left alone"):
                    test_database.own_folder()
                folder, = self.databases()
                self.assertEqual(list(folder.iterdir()), [])
                folder.rmdir()

    def test_only_the_start_of_a_lock_that_is_a_file_is_read(self):
        lock, target = self.scratch / "run.lock", self.tmp / "target"
        target.write_text(test_database.MARK)
        for name, put in (("link", lambda: lock.symlink_to(target)), ("pipe", lambda: os.mkfifo(lock))):
            with self.subTest(name):
                put()
                self.assertIsNone(test_database.delete(self.own()))
                lock.unlink()
        lock.write_text(test_database.MARK)
        os.truncate(lock, 1 << 40)  # more than fits in memory, but takes no space on disk
        with self.assertRaisesRegex(test_database.Stop, "inside the folder of another test database"):
            self.own()

    def test_a_new_folder_that_cannot_be_set_up_is_removed(self):
        make = os.mkdir

        def full(path, *args, **options):
            if path == "data":
                raise OSError(errno.ENOSPC, "No space left on device")
            make(path, *args, **options)
        with mock.patch.dict(os.environ, self.env), mock.patch("os.mkdir", full):
            with self.assertRaisesRegex(test_database.Stop, "No space left"):
                test_database.own_folder()
        self.assertEqual(self.databases(), [])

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
