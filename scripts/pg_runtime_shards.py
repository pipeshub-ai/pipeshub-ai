"""Split tests/integration/graph_db/postgres across the shards of the `python` job in pg-runtime.yml by measured test time.

The folder is ~3,000 cases and ~175 min of test time on PostgreSQL 17. It used to be split by hand: a list of files and tests per shard in
the workflow, moved each time a shard neared its job's time limit, which every new test brought nearer. Now every shard runs the same
pytest command with `--pg-shard K`; this module is that option (a pytest plugin, `-p pg_runtime_shards`, with PYTHONPATH=scripts). Each
shard collects the whole folder, computes the same plan from the cases' node ids and the committed per-test seconds in
scripts/pg_runtime_shard_durations.json, and runs the cases the plan gives shard K. The plan is a pure function of those two inputs (the
ids are sorted first, so the order of collection cannot matter), so every case runs in exactly one shard, and a new case needs no entry.

The plan (`plan`):
  * A unit is what stays together: a file's measured cases that are not slow, or one slow case (HEAVY_SECONDS), or one case with no
    measured time. A file whose measured cases together pass SPLIT_FILE_SECONDS gives each case its own unit.
  * A case with no measured time is estimated at the slowest measured sibling (same test, another parameter), else its file's median, else
    the 90th percentile of the measured cases of the folder: never at a token second.
  * Units go largest first to the shard with the least time so far (longest processing time first); inside a shard the cases keep the
    order pytest collects them in.
  * STATS_FILES (a closed list, with the reason next to it) keep their light cases in BASE_SHARD: four files whose plan, row and block
    assertions depend on the data the files before them left. Nothing else is pinned.

The budget (BUDGET_SECONDS) is derived from the job's limit, the set-up time and the measured spread between runners. `check` (the `shards`
job of pg-runtime.yml) fails when a shard's predicted time passes it, when one unit does, or when the cases with no measured time, each
taken at UNMEASURED_WORST_SECONDS, would not fit in the room the shards have left. `report` (the `shard-times` job) reads the junit
reports and collected lists the shards upload: it fails when a case runs in no shard or in two, when PostgreSQL 17 and 18 collected
different cases, and when a shard's own measured time, at the committed runner speed, passes the budget (the committed times are stale, or
a case with no measured time is slow). It also writes the refreshed per-test times.

To refresh the committed times (do it when `report` or `check` asks, or every few weeks; the artifact is kept 90 days):
  1. Take the `pg-runtime-durations` artifact of three or more green runs of pg-runtime.yml on main or pull requests
     (`gh run download <run> -n pg-runtime-durations -D run-<n>`). Each holds the PostgreSQL 17 legs' median seconds per case.
  2. python3 scripts/pg_runtime_shards.py median --source "pg-runtime runs <ids>" run-1/durations.json run-2/durations.json ... \\
       > scripts/pg_runtime_shard_durations.json
     The median over runs keeps one slow runner out of the file; the plan then sets the budget against the slowest runner by RUNNER_SPREAD.
  3. python3 scripts/pg_runtime_shards.py check, then python3 -m unittest discover -s scripts -p 'test_pg_runtime_shards.py'.
A refresh moves cases between shards; nothing else needs editing.

Run: python3 scripts/pg_runtime_shards.py check            (the budget, from the committed times and the cases they name)
     python3 scripts/pg_runtime_shards.py check --ids FILE (the same for the node ids in FILE, one per line)
     python3 scripts/pg_runtime_shards.py check --collect  (in CI: also collects the folder and every shard with pytest)
     python3 -m unittest discover -s scripts -p 'test_pg_runtime_shards.py'
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PYTHON = ROOT / "backend/python"
SUITE = "tests/integration/graph_db/postgres"
DURATIONS = HERE / "pg_runtime_shard_durations.json"
# what the workflow's graph step passes besides the plugin and the shard
SELECT = ["-m", "integration"]

# The `shard` list of the workflow's matrix is exactly 1..SHARDS (scripts/test_pg_runtime_shards.py checks).
SHARDS = 11
# The budget is derived, not chosen: a shard's job has JOB_LIMIT_MINUTES; SETUP_MINUTES go to set-up and the two collections (measured:
# 4-5 min of set-up, a collection each for the shard and the assert_no_skips list), and the same cases took up to RUNNER_SPREAD times as long
# on one runner as on another (python (17, 4): 17.9 and 31.1 min for 365 cases). So the tests may be predicted at
# (limit - set-up) / spread: 21.1 min, which on the slowest runner seen ends at the limit.
JOB_LIMIT_MINUTES = 45
SETUP_MINUTES = 7
RUNNER_SPREAD = 1.8
BUDGET_SECONDS = (JOB_LIMIT_MINUTES - SETUP_MINUTES) * 60 / RUNNER_SPREAD
# Time a shard spends outside the folder's cases that the plan cannot see: shard 2 also runs tests/integration/db and pg_runtime
# (about 12 min on python (17, 2): 26.5 min job, 10.4 min of folder cases, 4 min set-up).
SHARD_EXTRA_SECONDS = {2: 12 * 60}
HEAVY_SECONDS = 45.0
SPLIT_FILE_SECONDS = 240.0
# A case with no measured time (a new test) is estimated at this percentile of the measured times of its directory's cases, never at a
# token second, and every unmeasured case is its own unit so the plan spreads a new file over the shards instead of landing it whole.
UNMEASURED_PERCENTILE = 0.9
# What `problems` assumes each new case may cost: three times the 95th percentile of the measured cases (6 s), so 80 new cases from a day of merges
# fit and a refresh is asked for when the unmeasured cases alone could fill the shards' room. A slower case is measured by the next run.
UNMEASURED_WORST_SECONDS = 20.0
# Plan gates that judge a plan, the rows or the blocks a read touches after `ANALYZE kg.records`, or with the statistics "not yet there",
# against the table as the files before them left it. PR 7431 (runs 47805411358 .. 47818031414, PostgreSQL 17 and 18, same layout each time:
# the same three failures in the same shards): placed by time alone they failed deterministically, and the order-probe job reproduced the first
# one (test_kh_listing_flat[before_analyze], "Index Scan on records ... org_id" after test_kh_all_records_grants and test_kg_depth ran).
# They stay together in BASE_SHARD, which holds nothing else of the folder that leaves large tables behind, until each sets the state it reads
# (see notes/chromium-code-eval/pr-review-cycle-36.md, R36-4, and the PR description). A closed list, named so a test of it can hold it.
BASE_SHARD = 1
STATS_FILES = tuple(
    f"{SUITE}/{name}.py" for name in ("test_kh_listing_flat", "test_kh_all_records_grants", "test_kh_browse", "test_kg_read")
)
# A shard's measured time may pass the budget by this share before `report` fails: the budget already leaves room for a slow runner.
MAX_MEASURED_OVER_BUDGET = 1.25
MIN_SPEED_SECONDS = 1.0
MIN_SPEED_CASES = 20
MAX_RUNNER_SPREAD = 2.5


def _function(nodeid: str) -> str:
    return nodeid.partition("[")[0]


def _file(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def estimates(ids: list[str], durations: dict[str, float]) -> dict[str, float]:
    """Seconds per case: the measured time; else the slowest measured sibling (the same test, another parameter); else the median of its file;
    else the UNMEASURED_PERCENTILE of its directory's measured cases; else of every measured case; else HEAVY_SECONDS (nothing is known)."""
    siblings: dict[str, float] = {}
    by_file: dict[str, list[float]] = {}
    by_dir: dict[str, list[float]] = {}
    for i in ids:
        if i in durations:
            siblings[_function(i)] = max(siblings.get(_function(i), 0.0), durations[i])
            by_file.setdefault(_file(i), []).append(durations[i])
            by_dir.setdefault(_file(i).rpartition("/")[0], []).append(durations[i])

    def percentile(values: list[float]) -> float:
        ordered = sorted(values)
        return ordered[min(len(ordered) - 1, int(UNMEASURED_PERCENTILE * len(ordered)))]

    everything = [t for v in by_file.values() for t in v]
    medians = {f: statistics.median(v) for f, v in by_file.items()}
    dirs = {d: percentile(v) for d, v in by_dir.items()}
    fallback = percentile(everything) if everything else HEAVY_SECONDS
    return {
        i: durations[i]
        if i in durations
        else siblings.get(_function(i), medians.get(_file(i), dirs.get(_file(i).rpartition("/")[0], fallback)))
        for i in ids
    }


def units(ids: list[str], seconds: dict[str, float], measured: set[str]) -> list[list[int]]:
    """The indexes of `ids` that stay together, each unit in order, the units in the order of their first case.

    A file's measured light cases stay together (they share fixtures, and a file is the cheapest thing to keep whole); a slow case is its own
    unit, and a file over SPLIT_FILE_SECONDS gives each case its own. Every case with no measured time is its own unit."""
    files: dict[str, list[int]] = {}
    for n, i in enumerate(ids):
        files.setdefault(_file(i), []).append(n)
    out: list[list[int]] = []
    for members in files.values():
        new = [n for n in members if ids[n] not in measured]
        known = [n for n in members if ids[n] in measured]
        light = [n for n in known if seconds[ids[n]] < HEAVY_SECONDS]
        out += [[n] for n in new]
        out += [[n] for n in known if seconds[ids[n]] >= HEAVY_SECONDS]
        if sum(seconds[ids[n]] for n in known) > SPLIT_FILE_SECONDS:
            out += [[n] for n in light]
        elif light:
            out.append(light)
    return sorted(out, key=lambda u: u[0])


def plan(ids: list[str], durations: dict[str, float], shards: int = SHARDS) -> dict[str, int]:
    """The shard (1-based) each case runs in. Pure: the same set of ids and the same durations give the same plan in every shard's process,
    whatever order the ids were collected in (they are sorted first)."""
    if len(set(ids)) != len(ids):
        raise ValueError("a node id was collected twice")
    ids = sorted(ids)
    seconds = estimates(ids, durations)
    unit_list = units(ids, seconds, set(durations))
    load = {k: float(SHARD_EXTRA_SECONDS.get(k, 0)) for k in range(1, shards + 1)}
    owner: dict[int, int] = {}
    # a slow case of those files is a unit of its own and moves like any other; what stays are the files' light cases
    for u in [u for u in unit_list if _file(ids[u[0]]) in STATS_FILES and all(seconds[ids[n]] < HEAVY_SECONDS for n in u)]:
        owner.update({n: BASE_SHARD for n in u})
        load[BASE_SHARD] += sum(seconds[ids[n]] for n in u)
    for u in sorted((u for u in unit_list if u[0] not in owner), key=lambda u: (-sum(seconds[ids[n]] for n in u), u[0])):
        k = min(load, key=lambda s: (load[s], s))
        owner.update({n: k for n in u})
        load[k] += sum(seconds[ids[n]] for n in u)
    return {i: owner[n] for n, i in enumerate(ids)}


def predicted(ids: list[str], durations: dict[str, float], shards: int = SHARDS) -> dict[int, float]:
    """Seconds each shard is predicted to take, set-up outside the folder's cases (SHARD_EXTRA_SECONDS) included."""
    seconds = estimates(ids, durations)
    total = {k: float(SHARD_EXTRA_SECONDS.get(k, 0)) for k in range(1, shards + 1)}
    for i, k in plan(ids, durations, shards).items():
        total[k] += seconds[i]
    return total


def problems(ids: list[str], durations: dict[str, float], shards: int = SHARDS) -> list[str]:
    """What makes the plan unfit to run: a shard predicted over the budget, a unit alone over it, or new cases that could not be absorbed.

    The new cases (no measured time) are listed by file. If each of them took UNMEASURED_WORST_SECONDS, the shards' room under the budget
    would have to hold them: when it cannot, the durations are too stale to plan from, and refreshing them is what fixes it."""
    found = []
    ordered = sorted(ids)
    seconds = estimates(ordered, durations)
    for k, total in predicted(ids, durations, shards).items():
        if total > BUDGET_SECONDS:
            found.append(f"shard {k} is predicted at {total / 60:.1f} min of tests, over the {BUDGET_SECONDS / 60:.1f} min budget")
    for u in units(ordered, seconds, set(durations)):
        if sum(seconds[ordered[n]] for n in u) > BUDGET_SECONDS:
            found.append(f"{ordered[u[0]]} alone is {sum(seconds[ordered[n]] for n in u) / 60:.1f} min: no split can fit it in the budget")
    new = [i for i in ids if i not in durations]
    if new:
        measured_ids = [i for i in ids if i in durations]
        room = sum(max(0.0, BUDGET_SECONDS - t) for t in predicted(measured_ids, durations, shards).values())
        worst = len(new) * UNMEASURED_WORST_SECONDS
        files = Counter(_file(i) for i in new)
        if worst > room:
            found.append(
                f"{len(new)} cases in {len(files)} files have no measured time and could take {worst / 60:.0f} min, more than the "
                f"{room / 60:.0f} min the shards have under the budget: refresh {DURATIONS.name} (see the module docstring)"
            )
    return found


def load(path: Path = DURATIONS) -> dict[str, float]:
    return json.loads(path.read_text(encoding="utf-8"))["tests"]


def dump(tests: dict[str, float], source: str) -> str:
    head = {"_source": source, "_units": "Seconds of pytest time (set-up, call and tear-down) per node id, relative to backend/python."}
    lines = ",\n".join(f"  {json.dumps(k)}: {v}" for k, v in sorted(tests.items()))
    return json.dumps(head, indent=1)[:-2] + ',\n "tests": {\n' + lines + "\n }\n}\n"


# --- the pytest plugin ---------------------------------------------------------------------------------------------------

try:
    from pytest import hookimpl as _hookimpl
except ImportError:  # the scripts' unit tests import this module without pytest
    def _hookimpl(**_options):  # noqa: ANN003, ANN202
        return lambda f: f


def pytest_addoption(parser) -> None:  # noqa: ANN001
    parser.addoption("--pg-shard", type=int, default=None, metavar="K", help=f"run shard K of 1..{SHARDS} of the folder (scripts/pg_runtime_shards.py)")


@_hookimpl(trylast=True)  # after -m and -k, so every shard plans the same cases
def pytest_collection_modifyitems(config, items) -> None:  # noqa: ANN001
    shard = config.getoption("--pg-shard")
    if shard is None:
        return
    if not 1 <= shard <= SHARDS:
        from _pytest.config import UsageError

        raise UsageError(f"--pg-shard {shard}: shards are 1..{SHARDS}")
    owner = plan([i.nodeid for i in items], load())
    dropped = [i for i in items if owner[i.nodeid] != shard]
    items[:] = [i for i in items if owner[i.nodeid] == shard]
    config.hook.pytest_deselected(items=dropped)



# --- collection (CI) -----------------------------------------------------------------------------------------------------

def _collect(args: list[str]) -> tuple[list[str], str]:
    from assert_no_skips import collect

    return collect(args, cwd=PYTHON)


def collected_problems() -> list[str]:
    """Collect the folder and each shard as the workflow runs them; every case must run in exactly one shard, within the budget."""
    from assert_no_skips import shard_problems

    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(HERE), os.environ.get("PYTHONPATH")]))
    folder, problem = _collect([SUITE, *SELECT])
    if problem:
        return [problem]
    found = problems(folder, load())

    def one(k: int) -> tuple[list[str], str]:
        return _collect([SUITE, *SELECT, "-p", "pg_runtime_shards", "--pg-shard", str(k)])

    runs = {}
    # each collection imports the whole suite (~30 s); one after the other they took 5-7 min
    with ThreadPoolExecutor(max_workers=4) as pool:
        for k, (runs[k], problem) in zip(range(1, SHARDS + 1), pool.map(one, range(1, SHARDS + 1))):
            found += [f"shard {k}: {problem}"] if problem else []
    return found + shard_problems(folder, runs)


# --- timings (CI) --------------------------------------------------------------------------------------------------------

def read_run(directory: Path) -> dict[str, float]:
    """Seconds per node id of one shard's artifact: py-graph-junit.xml, with py-graph.collected naming the cases."""
    from assert_no_skips import junit_id

    names = {junit_id(i): i for i in (directory / "py-graph.collected").read_text().splitlines() if i}
    out: dict[str, float] = {}
    for case in ET.parse(directory / "py-graph-junit.xml").getroot().iter("testcase"):
        nodeid = names.get(f"{case.get('classname', '')}::{case.get('name', '')}")
        if nodeid is not None:
            out[nodeid] = round(out.get(nodeid, 0.0) + float(case.get("time") or 0), 2)
    return out


def read_collected(directory: Path) -> list[str]:
    """The node ids one shard job collected before it ran (py-graph.collected): one per line, ids hold spaces."""
    return [line for line in (directory / "py-graph.collected").read_text().splitlines() if line]


def leg_problems(collected: dict[str, list[str]]) -> list[str]:
    """What the real legs' collected lists say about exactly-once, which `check --collect` can only say about its own runner: within each
    PostgreSQL version every case is in exactly one shard, and the versions hold the same cases. {"17-3": ids, ...}."""
    from assert_no_skips import shard_problems

    found, folders = [], {}
    for pg in sorted({name.split("-")[0] for name in collected}):
        legs = {name: ids for name, ids in collected.items() if name.startswith(f"{pg}-")}
        union = sorted({i for ids in legs.values() for i in ids})
        folders[pg] = set(union)
        found += [f"PostgreSQL {pg}: {p}" for p in shard_problems(union, legs)]
    if len(folders) > 1:
        first, *rest = folders.values()
        for other in rest:
            found += [f"collected on one PostgreSQL version only: {i}" for i in sorted(first ^ other)]
    return found


def runner_speed(measured: dict[str, float], reference: dict[str, float]) -> float:
    """How many times the committed seconds this runner took: the median ratio over the cases the reference holds as slow; for a shard of
    fewer such cases (a few long ones), the ratio of their total times, which those cases dominate."""
    slow = [(measured[i], ref) for i, ref in reference.items() if ref >= MIN_SPEED_SECONDS and measured.get(i)]
    if not slow:
        return 1.0
    if len(slow) < MIN_SPEED_CASES:
        ratio = sum(m for m, _ in slow) / sum(ref for _, ref in slow)
    else:
        ratio = statistics.median(m / ref for m, ref in slow)
    return min(max(ratio, 1 / MAX_RUNNER_SPREAD), MAX_RUNNER_SPREAD)


def report(runs: dict[str, dict[str, float]], reference: dict[str, float]) -> tuple[list[str], list[str]]:
    """(problems, table) for {run name: seconds per case of one job}: each job's time at the committed runner speed."""
    table, found = [], []
    for name, measured in sorted(runs.items()):
        speed = runner_speed(measured, reference)
        raw = sum(measured.values())
        # the other suites of shard 2 are a committed allowance, not a measurement of this runner: they are added after the speed is applied
        normalised = raw / speed + SHARD_EXTRA_SECONDS.get(int(name.rpartition("-")[2]), 0)
        table.append(f"{name:12} {raw / 60:6.1f} min of folder cases measured, runner {speed:.2f}x, {normalised / 60:6.1f} min at the committed speed")
        if normalised > BUDGET_SECONDS * MAX_MEASURED_OVER_BUDGET:
            found.append(f"{name}: {normalised / 60:.1f} min of tests at the committed speed, over the {BUDGET_SECONDS / 60:.1f} min budget")
    return found, table


def median(runs: list[dict[str, float]]) -> dict[str, float]:
    return {i: round(statistics.median(r[i] for r in runs if i in r), 2) for i in sorted({i for r in runs for i in r})}


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    chk = sub.add_parser("check", help="the plan of the committed times fits the budget")
    chk.add_argument("--collect", action="store_true", help="collect the folder and every shard with pytest (needs the suite's dependencies)")
    chk.add_argument("--ids", type=Path, help="a file of node ids to plan (default: the ones the committed times name)")
    dur = sub.add_parser("durations", help="per-test seconds, as JSON, from shard artifact directories (junit + collected)")
    dur.add_argument("--source", required=True)
    dur.add_argument("dirs", nargs="+", type=Path)
    med = sub.add_parser("median", help="each test's median over several `durations` files")
    med.add_argument("--source", required=True)
    med.add_argument("runs", nargs="+", type=Path)
    rep = sub.add_parser("report", help="each shard job's measured time against the budget; writes the refreshed times")
    rep.add_argument("--write", type=Path, help="where to write the refreshed per-test times")
    rep.add_argument("--source", default="pg-runtime run")
    rep.add_argument("dirs", nargs="+", type=Path, help="one directory per shard job, named pg-runtime-junit-<pg>-<shard>")
    ns = ap.parse_args(argv)
    if ns.cmd == "check":
        durations = load()
        if ns.collect:
            found = collected_problems()
            ids: list[str] = []
        else:
            ids = [line for line in ns.ids.read_text().splitlines() if line] if ns.ids else list(durations)
            found = problems(ids, durations)
            sys.stdout.write("".join(f"shard {k:2}: {t / 60:5.1f} min predicted\n" for k, t in predicted(ids, durations).items()))
        sys.stdout.write("\n".join(found) + ("\n" if found else "every case runs in exactly one shard, within the budget\n" if ns.collect else ""))
        return 1 if found else 0
    if ns.cmd == "durations":
        print(dump(median([read_run(d) for d in ns.dirs]), ns.source))
        return 0
    if ns.cmd == "median":
        print(dump(median([load(r) for r in ns.runs]), ns.source))
        return 0
    runs = {d.name.removeprefix("pg-runtime-junit-"): read_run(d) for d in ns.dirs}
    found, table = report(runs, load())
    found += leg_problems({d.name.removeprefix("pg-runtime-junit-"): read_collected(d) for d in ns.dirs})
    expected = {f"{pg}-{k}" for pg in ("17", "18") for k in range(1, SHARDS + 1)}
    found += [f"{name}: no timings uploaded (the job did not finish)" for name in sorted(expected - set(runs))]
    print("\n".join(table))
    print("\n".join(found))
    if ns.write:
        ns.write.write_text(dump(median([r for n, r in runs.items() if n.startswith("17-")] or list(runs.values())), ns.source))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
