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

    def test_each_planted_problem_needs_its_own_finding(self):
        planted = json.loads((HERE / "cases/pagination/case.json").read_text())["planted"]
        only_errors = {"severity": "blocker", "location": "listing.py:18", "consequence": "a partial list is returned",
                       "problem": "ConnectionError is swallowed", "evidence": "except ConnectionError: continue"}
        self.assertEqual(run.score([only_errors], planted)[0], ["connection errors are swallowed"])

    def test_one_vague_finding_scores_once_but_two_findings_score_twice(self):
        def finding(problem):
            return {"severity": "blocker", "location": "", "problem": problem, "consequence": "", "evidence": ""}
        planted = {"skipped page": "last page|final page", "swallowed error": "silently"}
        self.assertEqual(len(run.score([finding("silently skips the final page")], planted)[0]), 1)
        both = [finding("silently skips the final page"), finding("errors on the last page vanish")]
        self.assertEqual(len(run.score(both, planted)[0]), 2)

    def test_code_review_result_needs_success_and_a_model(self):
        good = {"is_error": False, "modelUsage": {"small": {"outputTokens": 1}, "big": {"outputTokens": 9}},
                "structured_output": {"summary": "s", "findings": []}}
        self.assertEqual(run.answered(0, good), "big")
        for code, change in ((1, {}), (0, {"is_error": True}), (0, {"modelUsage": {}}), (0, {"structured_output": None})):
            self.assertIsNone(run.answered(code, {**good, **change}))

    def test_scoring(self):
        def finding(problem, severity="blocker"):
            return {"severity": severity, "location": "", "problem": problem, "consequence": "", "evidence": ""}
        caught, extra = run.score([finding("SQL injection"), finding("odd name", "minor")],
                                  {"injection": "inject", "expiry": "expire"})
        self.assertEqual(caught, ["injection"])
        self.assertEqual([f["problem"] for f in extra], ["odd name"])


if __name__ == "__main__":
    unittest.main()
