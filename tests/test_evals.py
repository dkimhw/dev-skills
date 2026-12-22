"""Checks the review evals themselves. No model is called."""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "evals/reviews"
module = importlib.util.spec_from_file_location("review_evals", HERE / "run.py")
run = importlib.util.module_from_spec(module)
module.loader.exec_module(run)


class Evals(unittest.TestCase):
    def test_own_tests_of_every_change_pass(self):
        """Otherwise a reviewer could find the planted problem just by a red test."""
        for case in (HERE / "cases").iterdir():
            if (case / "after").exists():
                with self.subTest(case.name), tempfile.TemporaryDirectory() as tmp:
                    run.build(case, Path(tmp))
                    result = subprocess.run([sys.executable, "-m", "unittest"], cwd=tmp, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_scoring(self):
        def finding(problem, severity="blocker"):
            return {"severity": severity, "location": "", "problem": problem, "consequence": "", "evidence": ""}
        caught, extra = run.score([finding("SQL injection"), finding("odd name", "minor")],
                                  {"injection": "inject", "expiry": "expire"})
        self.assertEqual(caught, ["injection"])
        self.assertEqual([f["problem"] for f in extra], ["odd name"])


if __name__ == "__main__":
    unittest.main()
