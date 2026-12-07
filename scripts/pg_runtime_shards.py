"""Split tests/integration/graph_db/postgres across the shards of the `python` job in pg-runtime.yml by measured test time.

The folder is ~3,000 cases and ~150 min of test time on PostgreSQL 17. It used to be split by hand: a list of files and tests per
shard in the workflow, moved each time a shard neared its job's time limit, which every new test brought nearer. Now every shard
runs the same pytest command with `--pg-shard K`; this module is that option (a pytest plugin, `-p pg_runtime_shards`, with
PYTHONPATH=scripts). Each shard collects the whole folder, computes the same plan from the cases' node ids and the committed
per-test seconds in scripts/pg_runtime_shard_durations.json, and runs the cases the plan gives shard K. The plan is a pure
function of those two inputs, so every case runs in exactly one shard, and a new case needs no entry anywhere.

The plan (`plan`):
  * A unit is what stays together: a test file's cases that are not slow, or one slow case. A case is slow at HEAVY_SECONDS; a
    file whose cases together pass SPLIT_FILE_SECONDS gives each case its own unit. A case with no measured time counts as its
    slowest sibling (the same test function, another parameter), else its file's median, else DEFAULT_SECONDS.
  * Ordering: the plan gates of test_kg_read.py (STATS_GATES) depend on the planner statistics the files before them in the
    folder leave. Those gates and every whole-file unit before the last of them stay together, in folder order, in BASE_SHARD.
    Only slow cases and files that were split leave that stretch, as the hand-made split did.
  * The other units go largest first to the shard with the least time so far (longest processing time first); inside a shard the
    cases keep the folder's order.

`check` (run by the `shards` job of pg-runtime.yml) fails when a shard's predicted time passes BUDGET_SECONDS, when one unit does,
or when too many cases have no measured time to trust the prediction. `report` (the `shard-times` job) reads the junit reports the
shards upload, fails when a shard's own measured time, at the committed runner speed, passes the budget (the committed times
are stale, or a case with no measured time is slow), and writes the refreshed per-test times.

To refresh the committed times, take the `pg-runtime-durations` artifact of a few green runs and keep each test's median:
  python3 scripts/pg_runtime_shards.py median --source "<runs>" run1.json run2.json ... > scripts/pg_runtime_shard_durations.json
A refresh moves cases between shards; nothing else needs editing.

Run: python3 scripts/pg_runtime_shards.py check            (the budget, from the committed times and the cases they name)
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
# Seconds of test time a shard may be predicted to take. The job's limit is 45 min; set-up and the two collections take about 6 min,
# and the same cases took up to 1.8 times as long on one runner as on another (python (17, 4): 17.9 min and 31.1 min, 365 cases).
BUDGET_SECONDS = 24 * 60
# Time a shard spends outside the folder's cases that the plan cannot see: shard 2 also runs tests/integration/db and pg_runtime.
SHARD_EXTRA_SECONDS = {2: 8 * 60}
HEAVY_SECONDS = 45.0
SPLIT_FILE_SECONDS = 240.0
DEFAULT_SECONDS = 1.0
# The share of the cases that may have no measured time before the prediction is not trusted.
MAX_UNMEASURED_SHARE = 0.15

BASE_SHARD = 1
STATS_GATES = tuple(
    f"{SUITE}/test_kg_read.py::{name}"
    for name in (
        "test_every_statement_of_the_reader_is_answered_by_index_searches",
        "test_a_chunk_of_asked_ids_is_read_without_compiling_the_statement",
        "test_a_blocked_or_slow_read_hands_the_call_to_the_walk_at_once",
        "test_the_read_profile_ends_with_the_read_on_its_pooled_connection",
    )
)
# Files whose assertions read planner statistics or block counts that the files before them leave (they failed when placed by time alone in
# PR 7431: "scoped admitted ASC next (before ANALYZE)", "blocks grow by a fraction of a block per grant"). Their light cases stay in BASE_SHARD,
# which runs the folder in order like the single shard did.
STATS_FILES = tuple(f"{SUITE}/{name}.py" for name in ("test_kh_listing_flat", "test_kh_all_records_grants"))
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
    """Seconds per case: the measured time, else the slowest measured sibling, else the file's median, else DEFAULT_SECONDS."""
    siblings: dict[str, float] = {}
    by_file: dict[str, list[float]] = {}
    for i in ids:
        if i in durations:
            siblings[_function(i)] = max(siblings.get(_function(i), 0.0), durations[i])
            by_file.setdefault(_file(i), []).append(durations[i])
    medians = {f: statistics.median(v) for f, v in by_file.items()}
    return {i: durations[i] if i in durations else siblings.get(_function(i), medians.get(_file(i), DEFAULT_SECONDS)) for i in ids}


def units(ids: list[str], seconds: dict[str, float]) -> list[list[int]]:
    """The indexes of `ids` that stay together, each unit in folder order, the units in the order of their first case."""
    files: dict[str, list[int]] = {}
    for n, i in enumerate(ids):
        files.setdefault(_file(i), []).append(n)
    out: list[list[int]] = []
    for members in files.values():
        light = [n for n in members if seconds[ids[n]] < HEAVY_SECONDS]
        out += [[n] for n in members if seconds[ids[n]] >= HEAVY_SECONDS]
        if sum(seconds[ids[n]] for n in members) > SPLIT_FILE_SECONDS:
            out += [[n] for n in light]
        elif light:
            out.append(light)
    return sorted(out, key=lambda u: u[0])


def pinned(ids: list[str], seconds: dict[str, float], unit_list: list[list[int]]) -> list[list[int]]:
    """The units that stay together in BASE_SHARD: the gates' units, and the whole-file units before the last gate (see the module docstring)."""
    gates = {n for n, i in enumerate(ids) if _function(i).startswith(STATS_GATES)}
    last = max(gates, default=-1)
    size = Counter(_file(i) for i in ids)
    return [
        u
        for u in unit_list
        if gates & set(u)
        or (_file(ids[u[0]]) in STATS_FILES and not any(seconds[ids[n]] >= HEAVY_SECONDS for n in u))
        or (u[0] < last and len(u) == size[_file(ids[u[0]])] and not any(seconds[ids[n]] >= HEAVY_SECONDS for n in u))
    ]


def plan(ids: list[str], durations: dict[str, float], shards: int = SHARDS) -> dict[str, int]:
    """The shard (1-based) each case runs in. Pure: the same ids and durations give the same plan in every shard's process."""
    if len(set(ids)) != len(ids):
        raise ValueError("a node id was collected twice")
    seconds = estimates(ids, durations)
    unit_list = units(ids, seconds)
    load = {k: float(SHARD_EXTRA_SECONDS.get(k, 0)) for k in range(1, shards + 1)}
    owner: dict[int, int] = {}
    base = pinned(ids, seconds, unit_list)
    for u in base:
        owner.update({n: BASE_SHARD for n in u})
        load[BASE_SHARD] += sum(seconds[ids[n]] for n in u)
    taken = {u[0] for u in base}
    free = [u for u in unit_list if u[0] not in taken]
    for u in sorted(free, key=lambda u: (-sum(seconds[ids[n]] for n in u), u[0])):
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
    """What makes the plan unfit to run: a shard predicted over the budget, a unit alone over it, too few measured cases."""
    found = []
    seconds = estimates(ids, durations)
    for k, total in predicted(ids, durations, shards).items():
        if total > BUDGET_SECONDS:
            found.append(f"shard {k} is predicted at {total / 60:.1f} min of tests, over the {BUDGET_SECONDS / 60:.0f} min budget")
    for u in units(ids, seconds):
        if sum(seconds[ids[n]] for n in u) > BUDGET_SECONDS:
            found.append(f"{ids[u[0]]} alone is {sum(seconds[ids[n]] for n in u) / 60:.1f} min: no split can fit it in the budget")
    unmeasured = [i for i in ids if i not in durations]
    if len(unmeasured) > MAX_UNMEASURED_SHARE * len(ids):
        found.append(
            f"{len(unmeasured)} of {len(ids)} cases have no measured time (over {MAX_UNMEASURED_SHARE:.0%}): refresh "
            f"{DURATIONS.name} (see the module docstring)"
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


def runner_speed(measured: dict[str, float], reference: dict[str, float]) -> float:
    """How many times the committed seconds this runner took: the median ratio over the cases the reference holds as slow."""
    ratios = [measured[i] / ref for i, ref in reference.items() if ref >= MIN_SPEED_SECONDS and measured.get(i)]
    if len(ratios) < MIN_SPEED_CASES:
        return 1.0
    return min(max(statistics.median(ratios), 1 / MAX_RUNNER_SPREAD), MAX_RUNNER_SPREAD)


def report(runs: dict[str, dict[str, float]], reference: dict[str, float]) -> tuple[list[str], list[str]]:
    """(problems, table) for {run name: seconds per case of one job}: each job's time at the committed runner speed."""
    table, found = [], []
    for name, measured in sorted(runs.items()):
        speed = runner_speed(measured, reference)
        total = sum(measured.values())
        table.append(f"{name:12} {total / 60:6.1f} min measured, runner {speed:.2f}x, {total / speed / 60:6.1f} min at the committed speed")
        if total / speed > BUDGET_SECONDS * MAX_MEASURED_OVER_BUDGET:
            found.append(f"{name}: {total / speed / 60:.1f} min of tests at the committed speed, over the {BUDGET_SECONDS / 60:.0f} min budget")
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
            ids = ns.ids.read_text().split() if ns.ids else list(durations)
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
    expected = {f"{pg}-{k}" for pg in ("17", "18") for k in range(1, SHARDS + 1)}
    found += [f"{name}: no timings uploaded (the job did not finish)" for name in sorted(expected - set(runs))]
    print("\n".join(table))
    print("\n".join(found))
    if ns.write:
        ns.write.write_text(dump(median([r for n, r in runs.items() if n.startswith("17-")] or list(runs.values())), ns.source))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
