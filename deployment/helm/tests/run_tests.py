#!/usr/bin/env python3
"""Run the chart's test files (`test_*.py`) side by side, as many at once as there are cores.

Each file runs in a process of its own, as `python3 -m unittest discover -p <file>` runs it. Many of them rebuild the
chart's `charts/` folder while others render the chart, so each worker has its own copy of `deployment/`; the rest of the
checkout is linked beside it, for the tests that read files outside the chart.

Exits 1, with the output of the file, when a file fails, runs no test or is killed; and when fewer or more tests ran than
the files hold. Needs what check_chart.sh needs, which calls it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from queue import SimpleQueue

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parents[2]
RAN = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)


def checkout(at: Path) -> Path:
    """A checkout at `at` whose `deployment/` a worker may write to; the tests' folder in it."""
    at.mkdir()
    for entry in REPO.iterdir():
        if entry.name != "deployment":
            (at / entry.name).symlink_to(entry)
    shutil.copytree(REPO / "deployment", at / "deployment", symlinks=True)
    return at / TESTS.relative_to(REPO)


def run(name: str, tests: Path) -> tuple[int, str, str]:
    """How many tests of the file ran, what is wrong with the run ("" when nothing is), and its output."""
    done = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(tests), "-p", name],
        cwd=tests.parent / "pipeshub-ai", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace",
    )
    found = RAN.findall(done.stdout)
    ran = int(found[-1]) if found else 0
    if done.returncode < 0:
        return ran, f"killed by signal {-done.returncode}", done.stdout
    if ran == 0:
        return ran, "ran no test", done.stdout
    return ran, f"exit {done.returncode}" if done.returncode else "", done.stdout


def main() -> int:
    # The largest first: a long file started last would keep the others' cores idle.
    names = [p.name for p in sorted(TESTS.glob("test_*.py"), key=lambda p: -p.stat().st_size)]
    held = unittest.defaultTestLoader.discover(str(TESTS), pattern="test_*.py").countTestCases()
    workers = min(os.cpu_count() or 1, len(names))
    total, bad = 0, 0
    with tempfile.TemporaryDirectory(prefix="chart-tests.") as tmp, ThreadPoolExecutor(workers) as pool:
        free: SimpleQueue[Path] = SimpleQueue()
        for n in range(workers):
            free.put(checkout(Path(tmp).resolve() / str(n)))

        def one(name: str) -> tuple[str, float, int, str, str]:
            tests, start = free.get(), time.monotonic()
            try:
                result = run(name, tests)
                return (name, time.monotonic() - start, *result)
            finally:
                free.put(tests)

        # Each as it ends: when the job is cut off, the log holds every file that was done by then.
        for done in as_completed([pool.submit(one, name) for name in names]):
            name, seconds, ran, wrong, output = done.result()
            total += ran
            if wrong:
                bad += 1
                print(output)
            print(f"{'!!' if wrong else 'ok'} {name}: {ran} tests in {seconds:.0f} s{f', {wrong}' if wrong else ''}", flush=True)
    print(f"chart tests: {total} of {held} ran, {len(names)} files, {bad} not green, {workers} at once")
    return 1 if bad or total != held or not names else 0


if __name__ == "__main__":
    sys.exit(main())
