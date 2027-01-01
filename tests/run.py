#!/usr/bin/env python3
"""Run every test in parallel. Pass names to run some: `python3 tests/run.py test_ralph test_setup.Sandbox`."""
import argparse
import io
import json
import multiprocessing
import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TIMINGS = ROOT / "tests/__pycache__/.timings.json"


def ids(suite):
    for item in suite:
        yield from ids(item) if isinstance(item, unittest.TestSuite) else [item.id()]


def _init_worker():
    os.chdir(ROOT)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests import fakes
    fakes.start_zygote()


def _run_one(test_id):
    t0 = time.perf_counter()
    stream = io.StringIO()
    suite = unittest.defaultTestLoader.loadTestsFromName(test_id)
    result = unittest.TextTestRunner(stream=stream, verbosity=0).run(suite)
    dt = time.perf_counter() - t0
    ok = result.wasSuccessful()
    return test_id, dt, ok, "" if ok else stream.getvalue()


def _load_timings():
    try:
        return json.loads(TIMINGS.read_text())
    except (OSError, ValueError):
        return {}


def _save_timings(timings):
    try:
        TIMINGS.parent.mkdir(parents=True, exist_ok=True)
        tmp = TIMINGS.with_suffix(".tmp")
        tmp.write_text(json.dumps(timings))
        tmp.replace(TIMINGS)
    except OSError:
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tests", nargs="*", help="test modules, classes, or methods to run")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 2, help="worker processes")
    parser.add_argument("--profile", action="store_true", help="print per-module and slowest test timings")
    args = parser.parse_args()

    names = [f"tests.{n.removeprefix('tests.')}" for n in args.tests] or [
        f"tests.{p.stem}" for p in sorted((ROOT / "tests").glob("test_*.py"))]
    found = sorted(set(ids(unittest.defaultTestLoader.loadTestsFromNames(names))))
    if not found:
        sys.exit("no tests found")

    # Compile the fake CLI and guard shims once before workers spawn.
    from tests import fakes
    fakes.client_binary()
    fakes.guard_binary()

    timings = _load_timings()
    # Schedule slowest tests first (LPT) so worker tails finish together.
    # Unknown tests default to 1.0s (higher for factory/ralph) so they start early.
    def est(tid):
        if tid in timings:
            return timings[tid]
        return 2.0 if "test_factory." in tid else 1.5 if "test_ralph." in tid else 0.5

    ordered = sorted(found, key=est, reverse=True)
    workers = max(1, min(args.jobs, len(ordered)))

    t0 = time.perf_counter()
    results = []
    if workers == 1:
        _init_worker()
        results = [_run_one(tid) for tid in ordered]
    else:
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(workers, initializer=_init_worker) as pool:
            for item in pool.imap_unordered(_run_one, ordered, chunksize=1):
                results.append(item)
    wall = time.perf_counter() - t0

    failures = 0
    for tid, dt, ok, out in results:
        timings[tid] = round(dt, 3)
        if not ok:
            failures += 1
            print(out)
    _save_timings(timings)

    if args.profile:
        by_mod = {}
        for tid, dt, _, _ in results:
            mod = tid.split(".")[1]
            by_mod.setdefault(mod, [0.0, 0])
            by_mod[mod][0] += dt
            by_mod[mod][1] += 1
        print("\nBy module (cumulative CPU-wait):")
        for mod, (dt, cnt) in sorted(by_mod.items(), key=lambda x: -x[1][0]):
            print(f"  {dt:6.2f}s ({cnt:3d} tests, {dt / cnt:4.2f}s/test) {mod}")
        print("\nSlowest 25 tests:")
        for tid, dt, _, _ in sorted(results, key=lambda x: -x[1])[:25]:
            print(f"  {dt:6.2f}s  {tid}")
        print()

    print(f"{len(found)} tests in {wall:.2f}s, " + (f"FAILURES in {failures}" if failures else "all passed"))
    sys.exit(bool(failures))


if __name__ == "__main__":
    main()
