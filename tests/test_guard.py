"""Runs commands under the guard, which stops them when their caller is gone."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills/setup/scripts"))
import containment  # noqa: E402
import guard  # noqa: E402
from tests.test_ralph import alive, gone  # noqa: E402

LEAVE = "setsid sleep 60 >/dev/null 2>&1 </dev/null & echo $!; "


@unittest.skipUnless(sys.platform == "linux", "reads /proc")
class Guard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def start(self, script, **options):
        process = containment.Guarded(["bash", "-c", script], cwd=self.tmp, stdout=subprocess.PIPE, text=True, **options)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stop)
        return process

    def test_passes_on_input_output_and_the_exit_code(self):
        process = containment.Guarded(["bash", "-c", "cat; echo bad >&2; exit 7"], cwd=self.tmp, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.stop)
        self.assertEqual((process.communicate("hello"), process.returncode), (("hello", "bad\n"), 7))
        self.assertEqual(containment.run_guarded(["bash", "-c", "kill -9 $$"], self.tmp).returncode, 137)

    def test_the_exit_code_of_a_command_that_is_over_at_once(self):
        codes = []
        for _ in range(10):
            started = [containment.Guarded(["sh", "-c", f"exit {n}"]) for n in (0, 5)]
            codes.append([process.wait(20) for process in started])
            for process in started:
                process.stop()
        self.assertEqual(codes, [[0, 5]] * 10)

    def test_a_command_that_does_not_exist(self):
        before = len(os.listdir("/proc/self/fd"))
        with self.assertRaises(FileNotFoundError):
            containment.Guarded(["no-such-command"])
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_what_a_command_leaves_behind_is_stopped_when_it_ends(self):
        process = self.start(LEAVE + "exit 3")
        self.assertEqual(process.wait(20), 3)
        self.assertFalse(alive(int(process.stdout.readline())))

    def test_stop_ends_other_sessions_too(self):
        process = self.start(LEAVE + "sleep 60")
        left = int(process.stdout.readline())
        self.assertTrue(alive(left))
        process.stop()
        self.assertFalse(alive(left))

    def test_the_command_goes_when_the_guard_is_killed(self):
        process = self.start("echo $$; exec sleep 60")
        command = int(process.stdout.readline())
        os.kill(process.pid, signal.SIGKILL)
        self.assertTrue(gone([command]))

    def test_the_lock_stays_taken_while_anything_is_left(self):
        path = self.tmp / "lock"
        with containment.only_one(path) as lock:
            process = self.start(LEAVE + "sleep 60", hold=(lock,))
            left = int(process.stdout.readline())
        os.kill(process.pid, signal.SIGKILL)  # so that nobody stops what is in the other session
        process.wait()
        self.addCleanup(lambda: alive(left) and os.kill(left, signal.SIGKILL))
        self.assertTrue(alive(left))
        with containment.only_one(path, seconds=0.1) as lock:
            self.assertIsNone(lock)
        os.kill(left, signal.SIGKILL)
        with containment.only_one(path) as lock:
            self.assertIsNotNone(lock)

    def test_without_linux_the_group_is_stopped(self):
        code = "import sys; sys.path.insert(0, sys.argv.pop(1)); import guard; guard.LINUX = False; sys.exit(guard.main())"
        for script, let_go, expected in (("sleep 60 & echo $!; exit 3", False, 3), ("sleep 60 & echo $!; wait", True, -signal.SIGKILL)):
            with self.subTest(script):
                theirs, ours = os.pipe()
                process = subprocess.Popen([sys.executable, "-c", code, str(Path(guard.__file__).parent), str(theirs), "", "bash", "-c", script],
                                           pass_fds=(theirs,), start_new_session=True, stdout=subprocess.PIPE, text=True)
                self.addCleanup(process.stdout.close)
                os.close(theirs)
                left = int(process.stdout.readline())
                if let_go:
                    os.close(ours)
                self.assertEqual(process.wait(20), expected)
                self.assertTrue(gone([left]))
                if not let_go:
                    os.close(ours)

    def test_an_id_that_went_to_another_process_is_not_killed(self):
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        guard.end(other.pid, os.getpid() + 1)  # found when it was a child of something else
        time.sleep(0.03)
        self.assertIsNone(other.poll())
        guard.end(other.pid, os.getpid())
        self.assertEqual(other.wait(10), -signal.SIGKILL)

    def detached(self, lock):
        """Something in another session that has closed the lock file, as most programs do for what they start."""
        code = "import subprocess, time; print(subprocess.Popen(['sleep', '60'], start_new_session=True, stdout=-3).pid, flush=True); time.sleep(60)"
        process = containment.Guarded([sys.executable, "-c", code], (lock,), cwd=self.tmp, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        left = int(process.stdout.readline())
        self.addCleanup(lambda: alive(left) and os.kill(left, signal.SIGKILL))
        os.kill(process.pid, signal.SIGKILL)
        return process, left

    def test_what_closed_the_lock_file_and_lost_its_guard_still_counts(self):
        with containment.only_one(self.tmp / "lock") as lock:
            process, left = self.detached(lock)
            process.wait()
        with containment.only_one(self.tmp / "lock", seconds=0.1) as lock:
            self.assertIsNone(lock)
        self.assertTrue(alive(left))

    def test_stop_ends_what_lost_its_guard(self):
        with containment.only_one(self.tmp / "lock") as lock:
            process, left = self.detached(lock)
            process.stop()
            self.assertFalse(alive(left))

    def test_stop_signals_no_group_once_the_guard_was_waited_for(self):
        process = self.start("exit 0")
        process.wait()
        with mock.patch.object(containment.os, "killpg") as killpg:
            process.stop()
        killpg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
