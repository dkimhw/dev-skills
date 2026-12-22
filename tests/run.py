#!/usr/bin/env python3
"""Run every test, several at a time. Pass names to run some: `python3 tests/run.py test_ralph test_setup.Sandbox`."""
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def ids(suite):
    for item in suite:
        yield from ids(item) if isinstance(item, unittest.TestSuite) else [item.id()]


def run(group):
    result = subprocess.run([sys.executable, "-m", "unittest", *group], cwd=ROOT, capture_output=True, text=True)
    return result.returncode, result.stderr


def main():
    names = [f"tests.{n.removeprefix('tests.')}" for n in sys.argv[1:]] or [f"tests.{p.stem}" for p in (ROOT / "tests").glob("test_*.py")]
    found = sorted(set(ids(unittest.defaultTestLoader.loadTestsFromNames(names))))
    if not found:
        sys.exit("no tests found")
    workers = 2 * (os.cpu_count() or 2)  # they mostly wait for other processes
    groups = [found[i::workers * 4] for i in range(workers * 4) if found[i::workers * 4]]
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(run, groups))
    for code, output in results:
        if code:
            print(output)
    bad = sum(code != 0 for code, _ in results)
    print(f"{len(found)} tests, " + (f"FAILURES in {bad} of {len(groups)} groups" if bad else "all passed"))
    sys.exit(bool(bad))


if __name__ == "__main__":
    main()
