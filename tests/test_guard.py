"""Runs commands under the guard, which stops them when their caller is gone."""
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills/setup/scripts"))
import containment  # noqa: E402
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
        for _ in range(30):
            started = [containment.Guarded(["sh", "-c", f"exit {n}"]) for n in (0, 5)]
            codes.append([process.wait(20) for process in started])
            for process in started:
                process.stop()
        self.assertEqual(codes, [[0, 5]] * 30)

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
        with containment.only_one(path, seconds=0.2) as lock:
            self.assertIsNone(lock)
        os.kill(left, signal.SIGKILL)
        with containment.only_one(path) as lock:
            self.assertIsNotNone(lock)


if __name__ == "__main__":
    unittest.main()
