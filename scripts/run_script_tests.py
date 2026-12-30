"""Run every scripts/test_*.py, each file in a process of its own, several at a time.

One `unittest discover` process ran them one after another: 5.3 minutes on a
runner whose other three cores sat idle, in a required check of every pull
request. The files share no state (each builds its fixtures in a temporary
directory), so each runs alone here and the check takes as long as the slowest.

The files are the ones `unittest discover -s scripts -p 'test_*.py'` loads, so a
new one needs no entry: those in scripts/ and those in a package below it (a
folder is entered only when it and every folder above it has an __init__.py). A
file with no test in it fails the run; skipped tests pass, as they do under
discover.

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
# A class or module skipped in its set-up runs no test and passes under discover: "Ran 0 tests", then "OK (skipped=1)".
_ALL_SKIPPED = re.compile(r"^OK \(skipped=\d+\)$", re.MULTILINE)


def units(path: Path) -> list[tuple[Path, str | None]]:
    """What runs in a process of its own: the file, or each of its tests (a file whose tests cannot be listed runs whole, and fails there)."""
    if path.name not in PER_TEST_FILES:
        return [(path, None)]
    listed = subprocess.run([sys.executable, "-c", _LIST, str(path.parent), path.name],
                            capture_output=True, text=True, check=False, cwd=path.parent.parent)
    tests = [line.removeprefix("TEST ") for line in listed.stdout.splitlines() if line.startswith("TEST ")]
    if listed.returncode or not tests or any("_FailedTest" in test or "ModuleSkipped" in test for test in tests):
        return [(path, None)]
    return [(path, test) for test in tests]


def run_unit(unit: tuple[Path, str | None]) -> tuple[str, int, int, float, str]:
    """(name, exit code, tests run, seconds, output) of one file, or of the one test or module named beside it."""
    path, test = unit
    what = [test] if test else ["discover", "-s", str(path.parent), "-p", path.name]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(path.parent), os.environ.get("PYTHONPATH")]))} if test else None
    start = time.monotonic()
    done = subprocess.run([sys.executable, "-m", "unittest", *what],
                          capture_output=True, text=True, check=False, cwd=path.parent.parent, env=env)
    output = done.stdout + done.stderr
    ran = _RAN.findall(output)
    return test or path.name, done.returncode, int(ran[-1]) if ran else 0, time.monotonic() - start, output


def main(argv: list[str] | None = None, scripts: Path = SCRIPTS) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    jobs = parser.parse_args(argv).jobs
    found = [p for p in scripts.rglob("test_*.py")
             if all((d / "__init__.py").is_file() for d in p.parents if scripts in d.parents)]
    if not found:
        print(f"no test_*.py in {scripts}", file=sys.stderr)
        return 1
    # One process per file: discover, started at scripts/ so that a package's imports resolve, loads the file of that
    # name wherever it lies. Files that share a name run by module name instead, so each one's tests are counted alone.
    named: dict[str, list[Path]] = {}
    for path in found:
        named.setdefault(path.name, []).append(path)
    work = []
    for name, paths in sorted(named.items()):
        if len(paths) == 1:
            work += units(scripts / name)
        else:
            work += [(scripts / name, ".".join(p.relative_to(scripts).with_suffix("").parts)) for p in sorted(paths)]
    # The slow files' tests first, so the longest of them does not start last.
    work.sort(key=lambda unit: unit[1] is None)
    with ThreadPoolExecutor(jobs) as pool:
        results = list(pool.map(run_unit, work))
    failed = [r for r in results if r[1] != 0 or (r[2] == 0 and not _ALL_SKIPPED.search(r[4]))]
    for name, _, count, seconds, _ in sorted(results, key=lambda r: -r[3]):
        print(f"{seconds:6.1f}s  {count:4d} tests  {name}")
    for name, code, count, _, output in failed:
        print(f"\n===== {name}: {'ran no test' if count == 0 else 'failed'} (exit {code})\n{output}")
    print(f"\n{sum(r[2] for r in results)} tests in {len(found)} files, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
