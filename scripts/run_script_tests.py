"""Run every scripts/test_*.py, each file in a process of its own, several at a time.

One `unittest discover` process ran them one after another: 5.3 minutes on a
runner whose other three cores sat idle, in a required check of every pull
request. The files share no state (each builds its fixtures in a temporary
directory), so each runs alone here and the check takes as long as the slowest.

The files are found the way `unittest discover -s scripts -p 'test_*.py'` finds
them, so a new one needs no entry; test files in a package below scripts/, which
discover would enter, are refused, not left out. A file that runs no test, or
skips every one, fails the run: a skipped module must not read as a pass.

Run (from the repository root): python3 scripts/run_script_tests.py [-j JOBS]
One file: python3 -m unittest discover -s scripts -p 'test_<name>.py'
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
# Files so slow that one of them would set the length of the whole run (160 s of 175 on a hosted runner): each of their
# tests gets a process of its own. The tests are listed by unittest at run time, so a new one needs no entry.
PER_TEST_FILES = frozenset({"test_e2e_covering_array.py"})
_LIST = (
    "import sys, unittest\n"
    "def walk(s):\n"
    "    for t in s:\n"
    "        if isinstance(t, unittest.TestSuite): walk(t)\n"
    "        else: print('TEST ' + t.id())\n"
    "walk(unittest.defaultTestLoader.discover(sys.argv[1], sys.argv[2]))\n"
)
_RAN = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_SKIPPED = re.compile(r"^OK \(.*\bskipped=(\d+)", re.MULTILINE)


def units(path: Path) -> list[tuple[Path, str | None]]:
    """What runs in a process of its own: the file, or each of its tests (a file whose tests cannot be listed runs whole, and fails there)."""
    if path.name not in PER_TEST_FILES:
        return [(path, None)]
    listed = subprocess.run([sys.executable, "-c", _LIST, str(path.parent), path.name],
                            capture_output=True, text=True, check=False, cwd=path.parent.parent)
    tests = [line.removeprefix("TEST ") for line in listed.stdout.splitlines() if line.startswith("TEST ")]
    if listed.returncode or not tests or any("_FailedTest" in test for test in tests):
        return [(path, None)]
    return [(path, test) for test in tests]


def run_unit(unit: tuple[Path, str | None]) -> tuple[str, int, int, float, str]:
    """(name, exit code, tests run, seconds, output) of one file or one test."""
    path, test = unit
    what = [test] if test else ["discover", "-s", str(path.parent), "-p", path.name]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(path.parent), os.environ.get("PYTHONPATH")]))} if test else None
    start = time.monotonic()
    done = subprocess.run([sys.executable, "-m", "unittest", *what],
                          capture_output=True, text=True, check=False, cwd=path.parent.parent, env=env)
    output = done.stdout + done.stderr
    ran = int((_RAN.findall(output) or [0])[-1])
    # One skipped test of a slow file is no skipped file.
    if test is None and ran == int((_SKIPPED.findall(output) or [0])[-1]):
        ran = 0
    return test or path.name, done.returncode, ran, time.monotonic() - start, output


def main(argv: list[str] | None = None, scripts: Path = SCRIPTS) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    jobs = parser.parse_args(argv).jobs
    files = sorted(scripts.glob("test_*.py"))
    if not files:
        print(f"no test_*.py in {scripts}", file=sys.stderr)
        return 1
    nested = sorted(str(p.relative_to(scripts)) for p in scripts.rglob("test_*.py") if p.parent != scripts and (p.parent / "__init__.py").exists())
    if nested:
        print(f"not run here, move them to {scripts} or run them in a step of their own: {nested}", file=sys.stderr)
        return 1
    work = [unit for path in files for unit in units(path)]
    # The slow files' tests first, so the longest of them does not start last.
    work.sort(key=lambda unit: unit[1] is None)
    with ThreadPoolExecutor(jobs) as pool:
        results = list(pool.map(run_unit, work))
    failed = [r for r in results if r[1] != 0 or r[2] == 0]
    for name, _, count, seconds, _ in sorted(results, key=lambda r: -r[3]):
        print(f"{seconds:6.1f}s  {count:4d} tests  {name}")
    for name, code, count, _, output in failed:
        print(f"\n===== {name}: {'ran no test, or skipped them all' if count == 0 else 'failed'} (exit {code})\n{output}")
    print(f"\n{sum(r[2] for r in results)} tests in {len(files)} files, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
