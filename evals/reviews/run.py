#!/usr/bin/env python3
"""Measure how many planted problems each reviewer finds, and how many false alarms it raises.

This calls paid models, so it is not part of the normal tests.

  python3 evals/reviews/run.py                                  every reviewer on every case
  python3 evals/reviews/run.py --reviewer codex --case sessions

A reviewer is `claude:<model>`, `codex`, `codex:<model>`, or `code-review:<model>` for the
code-review skill run by that Claude model (diffs only).
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent.parent
sys.path.insert(0, str(PLUGIN / "skills/cross-review/scripts"))
import cross_review  # noqa: E402

DEFAULT = ["claude:opus", "claude:fable", "codex", "code-review:opus"]


def build(case, work):
    """A repo whose main branch is `before` and whose working branch is `after`."""
    def git(*args):
        subprocess.run(["git", "-c", "user.name=eval", "-c", "user.email=eval@example.com", *args],
                       cwd=work, check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    shutil.copytree(case / "before", work, dirs_exist_ok=True)
    git("add", "-A")
    git("commit", "-qm", "before")
    if (case / "after").exists():
        git("switch", "-qc", "work")
        shutil.copytree(case / "after", work, dirs_exist_ok=True)
        git("add", "-A")
        git("commit", "-qm", "change")


def prompt_for(name, material, can_read):
    parts = [(cross_review.PROMPTS / f"{n}.md").read_text() for n in (name, "common")]
    return "\n".join(parts) + cross_review.access(can_read) + material


def answered(code, result):
    """The model that wrote a usable answer, or None."""
    usage = result.get("modelUsage") or {}
    if code or result.get("is_error") is not False or not cross_review.valid(result.get("structured_output")) or not usage:
        return None
    return max(usage, key=lambda m: usage[m].get("outputTokens", 0)).strip() or None


def run_case(reviewer, name):
    """Return (findings, model) or raise NotRun."""
    case = HERE / "cases" / name
    kind = json.loads((case / "case.json").read_text())["kind"]
    spec = (case / "spec.md").read_text()
    cli, _, model = reviewer.partition(":")
    with tempfile.TemporaryDirectory(prefix="review-eval-") as tmp:
        work = Path(tmp)
        build(case, work)
        if cli == "code-review":
            (work / ".git/spec.md").write_text(spec)
            command = ["claude", "-p", "--plugin-dir", str(PLUGIN), "--model", model, "--no-session-persistence",
                       "--allowedTools", "Bash(git:*)", "--output-format", "json",
                       "--json-schema", json.dumps(cross_review.SCHEMA)]
            text = f"/dev:code-review against main. This is the spec:\n\n{spec}\n\nGive every finding from both reviews."
            code, out, err = cross_review.run(command, text, work)
            result = json.loads(out) if out.startswith("{") else {}
            used = answered(code, result)
            if not used:
                raise cross_review.NotRun(cross_review.last_line(out, err))
            return result["structured_output"]["findings"], used
        material = cross_review.fenced("The spec", spec)
        if kind == "diff":
            diff = subprocess.run(["git", "diff", "main"], cwd=work, capture_output=True, text=True).stdout
            material = cross_review.fenced("The change", diff) + material
        findings, used = [], model
        can_read = cli == "claude" or cross_review.codex_can_read()
        for part in ["diff"] if kind == "diff" else cross_review.SPEC_REVIEWS:
            if part == "codebase-fit" and not can_read:
                raise cross_review.NotRun("the reviewer cannot read the repository")
            answer = cross_review.review(part, prompt_for(part, material, can_read), (cli, model or None, "eval", ""), "", work)
            if answer["status"] != "reviewed":
                raise cross_review.NotRun(answer["reason"])
            findings, used = findings + answer["findings"], answer["model"]
        return findings, used


def score(findings, planted):
    """Which planted problems were found, and which findings match none of them.

    One finding counts for one planted problem at most, so vague findings cannot score twice.
    """
    texts = [" ".join(f[k] for k in ("location", "problem", "consequence", "evidence")) for f in findings]
    matches = {p: [i for i, t in enumerate(texts) if re.search(pattern, t, re.I)] for p, pattern in planted.items()}
    owner = {}  # finding -> planted problem

    def assign(problem, tried):
        for i in matches[problem]:
            if i not in tried:
                tried.add(i)
                if i not in owner or assign(owner[i], tried):
                    owner[i] = problem
                    return True
        return False

    caught = [p for p in planted if assign(p, set())]
    extra = [f for f, t in zip(findings, texts) if not any(re.search(p, t, re.I) for p in planted.values())]
    return caught, extra


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    names = sorted(p.name for p in (HERE / "cases").iterdir())
    parser.add_argument("--reviewer", action="append", help=f"repeatable (default: {', '.join(DEFAULT)})")
    parser.add_argument("--case", action="append", choices=names)
    parser.add_argument("--save", action="store_true", help="write the results to evals/reviews/results/")
    args = parser.parse_args()
    if args.save and (args.reviewer or args.case):
        parser.error("--save records a full run, so it cannot be combined with --reviewer or --case")
    cases = {n: json.loads((HERE / "cases" / n / "case.json").read_text()) for n in args.case or names}
    jobs = [(r, n) for r in args.reviewer or DEFAULT for n in cases
            if not (r.startswith("code-review") and cases[n]["kind"] == "spec")]

    def job(pair):
        try:
            findings, model = run_case(*pair)
            print(f"done {pair[0]} {pair[1]}", file=sys.stderr)
            return findings, model, None
        except Exception as error:  # one failure must not lose the results already paid for
            return None, None, str(error)

    with ThreadPoolExecutor(4) as pool:
        results = dict(zip(jobs, pool.map(job, jobs)))

    lines = [f"# Review results, {date.today()}", "",
             "False alarms are findings that match no planted problem, apart from `minor` ones, which are counted "
             "separately. Matching is by keyword, so read the details before trusting a number.", "",
             "| Reviewer | Case | Caught | False alarms | Minor extras |", "|---|---|---|---|---|"]
    details = []
    for (reviewer, name), (findings, model, error) in results.items():
        planted = cases[name]["planted"]
        label = f"{reviewer} ({model})" if model and model not in reviewer else reviewer
        if error:
            lines.append(f"| {label} | {name} | not run | | |")
            details.append(f"- **{label}, {name}**: not run: {error}")
            continue
        caught, extra = score(findings, planted)
        minor = [f for f in extra if f["severity"] == "minor"]
        lines.append(f"| {label} | {name} | {len(caught)} of {len(planted)} | {len(extra) - len(minor)} | {len(minor)} |")
        details += [f"- **{label}, {name}**: missed: {p}" for p in planted if p not in caught]
        details += [f"- **{label}, {name}**: {f['severity']}: {f['problem']}" for f in extra]
    report = "\n".join(lines + ["", "## Misses and extra findings", ""] + (details or ["None."])) + "\n"
    print(report)
    if args.save:
        (HERE / "results" / f"{date.today()}.md").write_text(report)


if __name__ == "__main__":
    main()
