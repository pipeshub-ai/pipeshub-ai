"""Split backend/python/tests/unit into the shards unit-test.yml runs in parallel.

One process ran the whole unit suite: ~5 min collecting 78k tests and ~36 min
running them, so every Python pull request waited ~48 min for one job. The
`python-unit` matrix in `.github/workflows/unit-test.yml` runs one job per shard
here instead, and a later job combines their coverage data for the gate.

A shard owns paths under backend/python. A test file belongs to the shard owning
the deepest path that contains it, so a shard can own a directory while another
owns something inside it. `core` owns `tests/unit` itself: anything no other
shard claims runs there, so a new test directory is never left out, it just
makes `core` longer. Glob entries expand to the files they match.

Run (from backend/python): python3 ../../scripts/unit_shards.py args <shard>
prints the pytest arguments for that shard, one per line.
`owns <shard> <test file>` prints true or false: whether that shard runs the file.

The run ends when the slowest shard ends. scripts/unit_shard_durations.json
holds measured minutes per test file, and `balance` prints each shard's total;
scripts/test_unit_shards.py fails when one exceeds MAX_OVER_MEAN times the
average. To refresh the minutes, download the py-junit-* artifacts of a few
green unit-test runs, turn each into a durations file and keep each file's
median, so no shard's minutes come from one runner's speed:
  python3 scripts/unit_shards.py durations --source "<run>" junit-<run>/*/*.xml > <run>.json
  python3 scripts/unit_shards.py median --source "<runs>" <run>.json ... \
    > scripts/unit_shard_durations.json
To rebalance, move paths between SHARDS until `balance` is even. unit-test.yml
also runs `balance --durations` on each run's own timings, so a shard that
grows past the bound fails the run that grew it, before it reaches its job's
time limit.

Each shard runs on a runner of its own, and hosted runners differ in speed:
one run measured every services file at a median 1.48 times another's, with
the same tests. So `balance --durations` first reads how fast each shard's
runner was, as the median ratio of its files' minutes to the committed ones
(`runner_speeds`), and compares the shards' minutes at the committed speed. A
shard that grew still shows: new files have no committed minutes and count in
full, and files that slowed down move the median only when most of the shard
did.
"""

from __future__ import annotations

import argparse
import glob
import json
import statistics
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

PYTHON_ROOT = Path(__file__).resolve().parent.parent / "backend" / "python"
UNIT_ROOT = "tests/unit"
DURATIONS = Path(__file__).resolve().parent / "unit_shard_durations.json"

# How far the longest shard may sit above the average before the guard fails.
MAX_OVER_MEAN = 1.35
# The same bound for a run's own timings, which are read at an estimated runner speed: that estimate was 0.76 for a shard whose
# files had not changed speed much (connectors-ms read 40.0 min for 30.6 measured, the plan said 33.6), so the run's check keeps
# a margin over the plan's.
MAX_OVER_MEAN_RUN = 1.6

# A unit-test job is cancelled after JOB_LIMIT_MINUTES. The shards of five green runs (2026-12-08) took about half their
# measured test minutes as wall clock (WALL_PER_MEASURED: connectors-c 55 measured, 27 wall; modules 43, 22), and a slow
# runner added a third. A shard planned above MAX_SHARD_MINUTES, 60 % of the limit in wall clock, would reach the limit on
# a slow runner: add a shard rather than raise it.
JOB_LIMIT_MINUTES = 30.0
LIMIT_SHARE = 0.6
WALL_PER_MEASURED = 0.5
MAX_SHARD_MINUTES = JOB_LIMIT_MINUTES * LIMIT_SHARE / WALL_PER_MEASURED

SHARDS: dict[str, tuple[str, ...]] = {
    # The connector test files directly under sources/, and the parser engine's suite.
    "connectors-a": (
        "tests/unit/connectors/sources/test_*.py",
        "tests/unit/modules/parse_engine",
    ),
    # The API routes and middlewares, and the file-type decision suites (out of connectors-a and services, which outgrew
    # the bound).
    "api": (
        "tests/unit/api",
        "tests/unit/config/file_types",
    ),
    # The Microsoft connectors' suites, but for the SharePoint ones in sharepoint and sharepoint-access.
    "connectors-ms": ("tests/unit/connectors/sources/microsoft",),
    # web, localKB and the smaller connector directories.
    "connectors-b": (
        "tests/unit/connectors/sources",
    ),
    # The code graph's edge builder, bounded build and their equivalence suites, the dashboards' reference worlds, and the
    # graph modules' suites (out of connectors-b, which outgrew the bound).
    "code-graph": (
        "tests/unit/modules/code_graph",
        "tests/unit/modules/dashboards",
        "tests/unit/modules/named_entities",
        "tests/unit/modules/graph_view",
        "tests/unit/modules/retrieval",
    ),
    # google, and the connector tests outside sources/.
    "connectors-c": (
        "tests/unit/connectors",
        "tests/unit/connectors/sources/google",
    ),
    # The git-host connectors' suites (GitHub and GitLab, out of connectors-b, which outgrew the bound). They start many git
    # processes; beside connectors-c they slowed its whole-tree scans past the 60 s test limit.
    "git-hosts": (
        "tests/unit/connectors/sources/test_github_teams",
        "tests/unit/connectors/sources/test_gitlab",
        "tests/unit/connectors/sources/gitlab_behaviour",
    ),
    # Box and the result cache, out of git-hosts, and Google Drive's largest suite, out of connectors-c: both outgrew the bound.
    "box": (
        "tests/unit/connectors/sources/box",
        "tests/unit/services/paid_cache",
        "tests/unit/connectors/sources/google/behaviour/test_drive_workspace_items_that_change_drive.py",
    ),
    # The record consumer's replay and sweep suites, the deployment checks, the parsing service and the indexing module.
    "messaging": (
        "tests/unit/services/messaging",
        "tests/unit/deployment",
        "tests/unit/services/parsing",
        "tests/unit/modules/indexing",
    ),
    # The connector core, out of messaging, and the index admission's world simulations (about 13 min), out of pipeline.
    "connectors-core": (
        "tests/unit/connectors/core",
        "tests/unit/services/resource_governor/test_committed_memory_worlds.py",
        "tests/unit/services/resource_governor/test_committed_memory_rsim_worlds.py",
    ),
    # The SharePoint folder-filter behaviour suites (the suite proper is ~14 min, the largest file of the four), the suite about
    # rights taken away above an item, and the schema suites.
    "sharepoint": (
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_folder_filter_*.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_rights_taken_above.py",
        "tests/unit/schema",
    ),
    # SharePoint's suites about who may read an item, what comes back and which version readers see (out of connectors-ms, which
    # took 27 of its job's 30 minutes with them).
    "sharepoint-access": (
        "tests/unit/connectors/sources/microsoft/test_sharepoint_draft_worlds.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_access_changed_during_a_run.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_claims_on_files.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_draft_*.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_gone_before_it_is_read.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_groups_made_during_a_run.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_move_between_libraries.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_one_part_unread.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_reindex_beside_a_sync.py",
        "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_what_comes_back.py",
    ),
    # agents and the agent loop library.
    "agents": (
        "tests/unit/agents",
        "tests/unit/agent_loop_lib",
    ),
    # modules/pipeline: its followers-model suite alone is about 23 min, its pause-budget simulation 9.
    "pipeline": (
        "tests/unit/modules/pipeline",
    ),
    # Keeps tests/unit/services/vector_db: unit-test.yml runs the pgvector suites again in this shard.
    "services": (
        "tests/unit/services",
        "tests/unit/sandbox",
        "tests/unit/containers",
        "tests/unit/config",
    ),
    # The shared rate bucket's suites (about 10 min under coverage) and the utilities.
    "gateway": (
        "tests/unit/services/llm_gateway/test_rate_bucket*.py",
        "tests/unit/utils",
    ),
    # The resource governor's suites, with the closed-loop simulators of its record-concurrency controller (one file, which
    # --dist loadfile gives to a single worker: about 3 minutes alone, more under coverage). In modules they ran at the end of
    # a shard that already took 19 minutes, and it reached its job limit.
    "governor": ("tests/unit/services/resource_governor",),
    # Keeps tests/unit/modules/parsers and tests/unit/modules/ocr: unit-test.yml installs LibreOffice, Tesseract and the PDF and
    # OCR models for this shard.
    "modules": (
        "tests/unit/modules/parsers",
        "tests/unit/modules/ocr",
    ),
    # The rest of modules, and the parser suites that need none of what the modules shard installs. Telemetry, the events and
    # the paid calls keep services, once the largest shard, under the bound.
    "modules-b": (
        "tests/unit/modules",
        "tests/unit/modules/transformers",
        "tests/unit/modules/parsers/code_parser",
        "tests/unit/modules/parsers/test_excel_*.py",
        "tests/unit/modules/parsers/test_inline_html.py",
        "tests/unit/telemetry",
        "tests/unit/events",
        "tests/unit/services/paid_calls",
    ),
    # The agent harness's service tests.
    "harness": (
        "tests/unit/harness",
    ),
    # The harness's kernel, and its assembly and engine suites.
    "harness-core": (
        "tests/unit/harness_core",
        "tests/unit/harness/assembly",
        "tests/unit/harness/engines",
    ),
    # The harness engines, its generated contracts (the generative suite alone is about 27 min) and the control plane.
    "harness-contracts": (
        "tests/unit/harness_engines",
        "tests/unit/contracts_harness",
        "tests/unit/control_plane",
    ),
    # Top-level test files, sources, models and the rest.
    "core": (UNIT_ROOT,),
}

# A marker expression a shard adds. The harness's `slow` modules are gate runs (quiet-host benchmarks, crash and
# fault matrices; tests/cohesion/test_c25_slow_lanes.py) that a shared per-PR runner cannot time; main's own `slow`
# modules run in its shards.
SHARD_MARKERS: dict[str, str] = {
    "harness": "not slow",
    "harness-core": "not slow",
    "harness-contracts": "not slow",
}


def _expand(entry: str, root: Path) -> list[str]:
    if not glob.has_magic(entry):
        return [entry]
    return sorted(
        Path(p).relative_to(root).as_posix() for p in glob.glob(str(root / entry))
    )


def owned_paths(root: Path = PYTHON_ROOT) -> dict[str, str]:
    """Every owned path (globs expanded), mapped to the shard that owns it."""
    owners: dict[str, str] = {}
    for shard, entries in SHARDS.items():
        for entry in entries:
            for path in _expand(entry, root):
                if path in owners:
                    raise ValueError(f"{path} is owned by both {owners[path]} and {shard}")
                owners[path] = shard
    return owners


def _contains(parent: str, child: str) -> bool:
    return child == parent or child.startswith(parent + "/")


def nearest_owner(path: str, owners: dict[str, str], *, strict: bool = False) -> str | None:
    """The deepest owned path containing `path` (excluding `path` itself when strict)."""
    candidate = path.rpartition("/")[0] if strict else path
    while candidate:
        if candidate in owners:
            return candidate
        candidate = candidate.rpartition("/")[0]
    return None


def _is_collectable(path: Path) -> bool:
    if path.is_dir():
        return path.name != "__pycache__"
    return path.name.startswith("test_") and path.suffix == ".py"


def pytest_args(shard: str, root: Path = PYTHON_ROOT) -> list[str]:
    """Paths to collect plus --ignore for what other shards own inside them.

    --ignore stops pytest descending into a path even to reach a path given on
    the command line under it, so a directory is ignored only when nothing
    inside it is ours. Where another shard's directory holds something of ours,
    the directories above it are passed child by child instead.
    """
    if shard not in SHARDS:
        raise KeyError(f"unknown shard {shard!r}; known: {', '.join(SHARDS)}")
    owners = owned_paths(root)
    positional: list[str] = []
    ignores: list[str] = []

    def inside(path: str) -> list[str]:
        return [p for p in owners if p != path and _contains(path, p)]

    def visit(path: str, owner: str) -> None:
        nested = inside(path)
        theirs = [p for p in nested if owners[p] != shard]
        ours = [p for p in nested if owners[p] == shard]
        if owner == shard and not theirs:
            positional.append(path)
            return
        if owner != shard and not ours:
            return
        # Outermost paths of other shards, each with nothing of ours inside.
        outer = [p for p in theirs if not any(q != p and _contains(q, p) for q in theirs)]
        if owner == shard and not any(_contains(p, q) for p in outer for q in ours):
            positional.append(path)
            ignores.extend(f"--ignore={p}" for p in outer)
            return
        for child in sorted((root / path).iterdir()):
            if _is_collectable(child):
                rel = child.relative_to(root).as_posix()
                visit(rel, owners.get(rel, owner))

    visit(UNIT_ROOT, owners[UNIT_ROOT])
    marker = ["-m", SHARD_MARKERS[shard]] if shard in SHARD_MARKERS else []
    return positional + sorted(ignores) + marker


def shard_owns(shard: str, test_file: str, root: Path = PYTHON_ROOT) -> bool:
    """Whether `shard` runs `test_file` (a path relative to backend/python)."""
    if shard not in SHARDS:
        raise KeyError(f"unknown shard {shard!r}; known: {', '.join(SHARDS)}")
    owners = owned_paths(root)
    return owners[nearest_owner(test_file, owners)] == shard


def test_files(root: Path = PYTHON_ROOT) -> list[str]:
    """Every file pytest collects under tests/unit (pytest.ini: python_files = test_*.py)."""
    return sorted(
        p.relative_to(root).as_posix()
        for p in (root / UNIT_ROOT).rglob("test_*.py")
        if "__pycache__" not in p.parts
    )


def _file_of(classname: str, files: set[str]) -> str | None:
    """The test file a JUnit classname (tests.unit.x.test_y.TestZ) comes from."""
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        candidate = "/".join(parts[:end]) + ".py"
        if candidate in files:
            return candidate
    return None


def file_minutes(junit_paths: list[Path], root: Path = PYTHON_ROOT) -> dict[str, float]:
    """Minutes of test time per test file, summed over every report."""
    files = set(test_files(root))
    seconds: dict[str, float] = {}
    for junit in junit_paths:
        for case in ET.parse(junit).iter("testcase"):
            path = _file_of(case.get("classname", ""), files)
            if path is not None:
                seconds[path] = seconds.get(path, 0.0) + float(case.get("time") or 0)
    return {path: round(sec / 60, 3) for path, sec in sorted(seconds.items())}


def load_durations(path: Path = DURATIONS) -> dict[str, float]:
    return json.loads(path.read_text(encoding="utf-8"))["files"]


def shard_minutes(durations: dict[str, float], root: Path = PYTHON_ROOT) -> dict[str, float]:
    """Measured minutes per shard. A file with no measurement counts as zero."""
    owners = owned_paths(root)
    totals = dict.fromkeys(SHARDS, 0.0)
    for test_file in test_files(root):
        totals[owners[nearest_owner(test_file, owners)]] += durations.get(test_file, 0.0)
    return totals


# Files the reference measured under this many minutes are mostly fixture and import time, which runner speed
# barely moves; they would only blur the median.
MIN_SPEED_MINUTES = 0.05
# Below this many such files a shard's runner speed is not estimated, and its minutes are taken as measured.
MIN_SPEED_FILES = 20
# The furthest a runner's speed is credited from the reference's. The shards of the five runs behind the committed
# minutes read 0.76 to 1.23 against them; a shard twice as slow is more likely one whose every test got slower.
MAX_RUNNER_SPREAD = 2.0


def runner_speeds(
    durations: dict[str, float], reference: dict[str, float], root: Path = PYTHON_ROOT
) -> dict[str, float]:
    """How many times its reference minutes each shard's files took (its runner's speed), clamped to the spread."""
    owners = owned_paths(root)
    ratios: dict[str, list[float]] = {shard: [] for shard in SHARDS}
    for test_file in test_files(root):
        ref, now = reference.get(test_file, 0.0), durations.get(test_file, 0.0)
        if ref >= MIN_SPEED_MINUTES and now > 0:
            ratios[owners[nearest_owner(test_file, owners)]].append(now / ref)
    return {
        shard: (
            min(max(statistics.median(found), 1 / MAX_RUNNER_SPREAD), MAX_RUNNER_SPREAD)
            if len(found) >= MIN_SPEED_FILES else 1.0
        )
        for shard, found in ratios.items()
    }


def median_durations(runs: list[dict[str, float]]) -> dict[str, float]:
    """Each file's median minutes over the runs that measured it."""
    files = sorted({f for run in runs for f in run})
    return {f: round(statistics.median(run[f] for run in runs if f in run), 3) for f in files}


def balance_problems(totals: dict[str, float], *, planned: bool = True) -> list[str]:
    """What is wrong with *totals*. ``planned`` is the committed plan (the default of ``balance``): its largest shard must also
    stay under MAX_SHARD_MINUTES. A run's own timings are read at an estimated runner speed, a few minutes of noise on a shard
    planned just under the cap, so for them only the shards' balance against each other is checked."""
    mean = sum(totals.values()) / len(totals)
    over_mean = MAX_OVER_MEAN if planned else MAX_OVER_MEAN_RUN
    limit = mean * over_mean
    too_long = [
        f"{shard} has {minutes:.1f} min of tests, over {MAX_SHARD_MINUTES:.1f}, the most a shard may plan to stay under "
        f"{LIMIT_SHARE:.0%} of its {JOB_LIMIT_MINUTES:.0f} min job limit: split it in SHARDS (and in unit-test.yml's matrix)"
        for shard, minutes in totals.items()
        if planned and minutes > MAX_SHARD_MINUTES
    ]
    return too_long + [
        f"{shard} has {minutes:.1f} min of tests, over {limit:.1f} "
        f"({over_mean} x the {mean:.1f} min average): move paths out of it in SHARDS"
        for shard, minutes in totals.items()
        if minutes > limit
    ]


# The share of a shard's test files that may have no measured minutes. Past it the
# balance check is reading zeros: 1,250 new test directories' files once counted
# as nothing while the shard holding them ran into the job's time limit. Files
# added since the last refresh stay well under it.
MAX_UNMEASURED_SHARE = 0.5


def unmeasured_problems(durations: dict[str, float], root: Path = PYTHON_ROOT) -> list[str]:
    owners = owned_paths(root)
    files = dict.fromkeys(SHARDS, 0)
    unmeasured = dict.fromkeys(SHARDS, 0)
    for test_file in test_files(root):
        shard = owners[nearest_owner(test_file, owners)]
        files[shard] += 1
        unmeasured[shard] += test_file not in durations
    return [
        f"{shard}: {unmeasured[shard]} of its {files[shard]} test files have no measured minutes: "
        "refresh unit_shard_durations.json (see the module docstring)"
        for shard in SHARDS
        if files[shard] and unmeasured[shard] > files[shard] * MAX_UNMEASURED_SHARE
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    args_cmd = sub.add_parser("args", help="print the pytest arguments for a shard")
    args_cmd.add_argument("shard", choices=list(SHARDS))
    owns_cmd = sub.add_parser("owns", help="print true if the shard runs the test file, else false")
    owns_cmd.add_argument("shard", choices=list(SHARDS))
    owns_cmd.add_argument("test_file", help="path relative to backend/python")
    sub.add_parser("list", help="print the shard names")
    durations_cmd = sub.add_parser("durations", help="per-file minutes from JUnit reports, as JSON")
    durations_cmd.add_argument("--source", required=True, help="where the reports came from")
    durations_cmd.add_argument("junit", nargs="+", type=Path)
    balance_cmd = sub.add_parser("balance", help="print measured minutes per shard")
    # unit-test.yml passes this run's own timings: the committed file is a snapshot, and main's merges once grew a
    # shard past its job's time limit while the snapshot still read balanced.
    balance_cmd.add_argument("--durations", type=Path, default=DURATIONS, help="a `durations` JSON file")
    balance_cmd.add_argument(
        "--reference", type=Path, default=DURATIONS, help="the minutes runner speeds are read against"
    )
    median_cmd = sub.add_parser("median", help="each file's median minutes over several `durations` files")
    median_cmd.add_argument("--source", required=True, help="where the runs came from")
    median_cmd.add_argument("runs", nargs="+", type=Path)
    ns = parser.parse_args(argv)
    if ns.command == "list":
        print("\n".join(SHARDS))
    elif ns.command == "owns":
        print("true" if shard_owns(ns.shard, ns.test_file) else "false")
    elif ns.command == "args":
        print("\n".join(pytest_args(ns.shard)))
    elif ns.command in ("durations", "median"):
        files = file_minutes(ns.junit) if ns.command == "durations" else median_durations(
            [load_durations(run) for run in ns.runs]
        )
        print(json.dumps({
            "_source": ns.source,
            "_units": "Minutes of test time per file, summed over xdist workers; "
                      "a shard's wall clock is about its total / 4 plus setup and collection.",
            "files": files,
        }, indent=1))
    else:
        durations = load_durations(ns.durations)
        measured = shard_minutes(durations)
        speeds = runner_speeds(durations, load_durations(ns.reference))
        totals = {shard: minutes / speeds[shard] for shard, minutes in measured.items()}
        for shard, minutes in sorted(totals.items(), key=lambda item: -item[1]):
            print(f"{shard:18} {minutes:6.1f} min  ({measured[shard]:.1f} measured, runner {speeds[shard]:.2f}x)")
        problems = unmeasured_problems(durations) + balance_problems(
            totals, planned=ns.durations.resolve() == DURATIONS.resolve()
        )
        print("\n".join(problems) or "balanced")
        return 1 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
