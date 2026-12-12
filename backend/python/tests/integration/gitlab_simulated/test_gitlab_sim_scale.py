"""A full and an incremental sync of a generated world at three sizes, with what each cost recorded.

S runs in the two Neo4j legs; M runs nightly and L weekly (``gitlab-scale`` leg). Each case writes one JSON line
to ``$GITLAB_SCALE_OUT/gitlab-scale-<size>.jsonl`` (and a table to ``$GITHUB_STEP_SUMMARY``): the numbers that
a change to the connector's cost is measured against. ``scale/budgets.json`` holds the limits a case enforces.
A defect the base has at a size is declared with ``xfail(strict=True, raises=DeclaredDefect)`` and the world's
digest, so the fix flips it and must delete the declaration, and any other failure stays a failure.
"""

import asyncio
import json
import os
import pathlib
from typing import Any

import pytest

from tests.integration.gitlab_simulated import scale
from tests.integration.gitlab_simulated.scale import Measurement

BUDGETS = json.loads((pathlib.Path(__file__).parent / "scale" / "budgets.json").read_text())
SEED = 20260101
# GitLab answers a page of members in about 0.6 s on a loaded instance (read live); the M sync cuts that to one
# hundredth and keeps the connector's real budgets (a sync spends real time in the connector and the graph).
FACTOR = 0.01
PAGE_LATENCY = {r"/members/all$": 0.6 * FACTOR}
# The L member read is on a clock 0.4 times as long: the operation budget is 120 s (300 s), a page 0.08 s on a
# fast instance (0.2 s) and 0.4 s on a slow one (1.0 s). A simulated page takes at least that long, the
# simulator's own work inside it (about 50 ms at 50,000 members, under the fast page), so the time a read takes is
# GitLab's modelled time plus the connector's own (``connector_s``); the fast-instance case checks that the
# simulator's work never outgrew a page. 500 pages take 40 s on the fast
# instance, which fits the budget with room, and 200 s on the slow one, which does not: the cut is GitLab's page
# time against the budget, and a fix to the connector turns it green.
MEMBERS_FACTOR = 0.4
FAST_MEMBER_PAGE = {r"/members/all$": 0.2 * MEMBERS_FACTOR}
SLOW_MEMBER_PAGE = {r"/members/all$": 1.0 * MEMBERS_FACTOR}
# The worlds the declared defects were measured on (``ScaleWorld.digest()``), and what each run measured.
WORLD_DIGESTS = {"S": "15eab41e06680d93", "M": "37e02f298a467eb8", "L": "b97476ba8a592b1b"}
# The sync case's runs and world digest, by store and size: the cost checks below reuse them.
_RUNS: dict[tuple[str, str], tuple[list[dict], str]] = {}
# The M world's GitLab: its sync case and the cost checks that may run it.
M_WORLD = pytest.mark.behaviour(latency_s=PAGE_LATENCY, x_total_cap=1000)


class DeclaredDefect(Exception):
    """A declared defect showed its base number; the only failure an expected failure here accepts."""


def _record(size: str, runs: list[dict], digest: str, counts: dict) -> None:
    line = {"size": size, "seed": SEED, "digest": digest, "counts": counts, "runs": runs}
    out = pathlib.Path(os.environ.get("GITLAB_SCALE_OUT") or os.environ.get("TMPDIR") or "/tmp")
    out.mkdir(parents=True, exist_ok=True)
    with (out / f"gitlab-scale-{size.lower()}.jsonl").open("a") as f:
        f.write(json.dumps(line) + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(f"### GitLab scale {size} (digest {digest})\n\n| run | wall s | calls | longest op s | rss before MB | rss peak MB |\n"
                    "|---|---|---|---|---|---|\n")
            for r in runs:
                f.write(f"| {r['label']} | {r['wall_s']} | {r['calls']} | {r['longest_op_s']} | "
                        f"{r['rss_before_mb']} | {r['rss_peak_mb']} |\n")
            f.write("\n")
    print("GITLAB_SCALE", json.dumps(line))


def _within(size: str, run: dict) -> list[str]:
    """The budgets a run is over. A budget naming no run, or a number a run does not report, is an error: it
    would otherwise never apply."""
    assert set(BUDGETS.get(size, {})) <= scale.RUN_LABELS[size], f"budgets for runs that {size} does not measure"
    assert run["label"] in scale.RUN_LABELS[size], run["label"]
    limits = BUDGETS.get(size, {}).get(run["label"], {})
    assert set(limits) <= scale.BUDGET_KEYS, f"unknown budget key in {size} {run['label']}: {set(limits)}"
    over = []
    for key, limit in limits.items():
        if run[key] > limit:
            over.append(f"{run['label']}: {key} {run[key]} is over its budget {limit}")
    return over


async def _scale_sync(world, size: str, *, trace: bool) -> None:
    gl = world.gl
    sw = scale.build(gl, size, SEED, domain=world.domain)
    counts = sw.counts()
    shape = sw.shape
    assert (counts["members"], counts["issues"], counts["mrs"], counts["uploads"]) == (
        shape.members, shape.issues, shape.mrs, shape.uploads)
    # PipesHub users for members of every level whose email is public, so the access check has people to differ.
    matched = [m for m in sw.members if m.public_email][:12]
    for m in matched:
        await world.add_pipeshub_user(m.email)
    world.configure(sw.project)
    runs = []
    with Measurement(gl, "full", trace=trace) as full:
        await world.sync(full=True)
    runs.append(full.result)
    try:
        with Measurement(gl, "incremental", trace=trace) as again:
            await world.sync()
        runs.append(again.result)
    finally:
        _record(size, runs, sw.digest(), counts)  # one line per case, with the full run even if the next one fails
    assert len(await world.by_type("TICKET")) == shape.issues
    assert len(await world.by_type("PULL_REQUEST")) == shape.mrs
    diff = await world.diff()
    assert diff.clean(), diff
    over = [msg for r in runs for msg in _within(size, r)]
    assert not over, "\n".join(over)
    _RUNS[(world.backend, size)] = runs, sw.digest()  # only a run that passed is reused by the cost checks




@pytest.mark.gitlab_scale_s
async def test_a_small_world_syncs_and_records_its_cost(world) -> None:
    await _scale_sync(world, "S", trace=os.environ.get("GITLAB_SCALE_TRACE") == "1")


@pytest.mark.gitlab_scale_m
@pytest.mark.timeout(2700)
@M_WORLD
async def test_medium_world_baseline(world) -> None:
    # The connector's budgets stay as they are: only GitLab's page time is scaled (the members pages above),
    # and a full sync spends real time in the connector and the graph that a shorter clock would cut.
    await _scale_sync(world, "M", trace=False)


@pytest.mark.gitlab_scale_l
@pytest.mark.timeout(6600)
@pytest.mark.behaviour(cache_membership=True)
async def test_large_world_listings(world) -> None:
    """The reads that break at L, one at a time: 100,000 issues and an 11,000-commit merge request."""
    gl = world.gl
    sw = scale.build(gl, "L", SEED, domain=world.domain)
    world.configure(sw.project)
    connector = await world.start()
    pid = sw.project.id
    runs, results = [], {}
    with Measurement(gl, "issues") as m:
        results["issues"] = await connector.listing.list(
            connector.data_source.list_issues, project_id=pid,
            updated_after=None, updated_before=None, created_after=None, created_before=None)
    runs.append(m.result)
    with Measurement(gl, "mr_commits") as m:
        results["mr_commits"] = await connector.runtime.ds_call(
            connector.data_source.list_merge_requests_commits, project_id=pid, mr_iid=1, get_all=True)
        if results["mr_commits"].success:  # python-gitlab pages lazily: reading the list is the work
            results["mr_commits"].data = await asyncio.to_thread(list, results["mr_commits"].data)
    runs.append(m.result)
    _record("L", runs, sw.digest(), sw.counts())
    shape = sw.shape
    assert results["issues"].success and len(results["issues"].data) == shape.issues
    assert results["mr_commits"].success and len(results["mr_commits"].data) == shape.biggest_mr_commits
    over = [msg for r in runs for msg in _within("L", r)]
    assert not over, "\n".join(over)


_MEMBER_ROWS = scale.SHAPES["L"].members + 1  # the members and the sync account, who owns the group


async def _read_members(world, latency: dict[str, float]) -> tuple[Any, dict, str]:
    """All 50,000 members through the connector's own call, on the short clock (120 s operation budget)."""
    gl = world.gl
    gl.behaviour.latency_s = latency
    sw = scale.build(gl, "L", SEED, domain=world.domain)
    world.configure(sw.project)
    connector = await world.start()
    from app.connectors.sources.gitlab import constants, runtime

    with pytest.MonkeyPatch.context() as shortened:
        for module in (constants, runtime):
            shortened.setattr(module, "_GITLAB_OP_DEFAULT_TIMEOUT_SECONDS", 300 * MEMBERS_FACTOR)
        with Measurement(gl, "members_fast" if latency is FAST_MEMBER_PAGE else "members") as m:
            result = await connector.runtime.ds_call(
                connector.data_source.list_project_members_all, project_id=sw.project.id, get_all=True)
    return result, m.result, sw.digest()


@pytest.mark.gitlab_scale_l
@pytest.mark.timeout(900)
@pytest.mark.behaviour(cache_membership=True)
async def test_l_a_fast_instance_reads_every_member(world) -> None:
    """The control for the declared defect below: with the same budget and a fast instance (0.2 s a page, 500
    pages) every member is read, so a cut on the slow one is the instance's time and not the simulator's."""
    result, run, digest = await _read_members(world, FAST_MEMBER_PAGE)
    _record("L", [run], digest, {"members": scale.SHAPES["L"].members})
    assert result.success, result.error
    assert len(result.data) == _MEMBER_ROWS
    # The pages took GitLab's modelled time and no more: the simulator's own work did not slow them.
    modelled = scale.pages(_MEMBER_ROWS) * FAST_MEMBER_PAGE[r"/members/all$"]
    assert run["simulator_s"] < modelled * 1.25, f"the simulator took {run['simulator_s']} s for {modelled:.0f} s of pages"
    over = _within("L", run)
    assert not over, "\n".join(over)


@pytest.mark.gitlab_scale_l
@pytest.mark.timeout(900)
@pytest.mark.behaviour(cache_membership=True)
@pytest.mark.xfail(strict=True, raises=DeclaredDefect,
                   reason="50,000 members take 500 pages of 1.0 s (a slow instance) against the 300 s operation "
                          "budget, so the read is cut after the budget and the member list is not read")
async def test_l_the_member_read_fits_a_slow_instance(world) -> None:
    result, run, digest = await _read_members(world, SLOW_MEMBER_PAGE)
    _record("L", [run], digest, {"members": scale.SHAPES["L"].members})
    if digest != WORLD_DIGESTS["L"]:
        pytest.fail(f"the L world changed ({digest}); remeasure the declaration")
    read = len(result.data or []) if result.success else None
    cut_by_budget = (not result.success) and f"timed out after {300 * MEMBERS_FACTOR:.0f}s" in (result.error or "")
    if not (read == _MEMBER_ROWS or cut_by_budget):
        pytest.fail(f"neither fixed nor the declared defect (the op budget cut): success={result.success} "
                    f"error={result.error!r}")  # e.g. a 403 or a 500 is a different defect
    if read != _MEMBER_ROWS:
        raise DeclaredDefect(f"cut by the operation budget: {result.error}")


# ---------------------------------------------------------------- defects the baseline shows
# Each is a strict expected failure on the base: the slice that fixes it turns it green and deletes the
# declaration. Each first checks it ran on the world it was measured on and found one of the two states it
# knows (the base number, or the fixed behaviour); anything else is a real failure, not an expected one. They
# reuse the numbers the sync case above recorded on the same store, or run that sync themselves when it did
# not run in this process (a check selected on its own, or another worker).

async def _recorded(world, size: str) -> list[dict]:
    if (world.backend, size) not in _RUNS:
        await _scale_sync(world, size, trace=False)  # its own failures are real ones: they are not DeclaredDefect
    runs, digest = _RUNS[(world.backend, size)]
    if digest != WORLD_DIGESTS[size]:
        pytest.fail(f"the {size} world changed ({digest}); remeasure the declaration")
    return runs


def _route_count(run: dict, *fragments: str) -> int:
    return sum(n for route, n in run["calls_by_route"].items() if any(f in route for f in fragments))


# What the base reads in an incremental run that changed nothing on GitLab: (notes, profiles).
BASE_UNCHANGED_READS = {"S": (74, 86), "M": (167, 1720)}
# What the base reads in a full sync: file contents + last commits, for this many code files.
BASE_FILE_READS = {"S": 623, "M": 2103}
_UNCHANGED_RUN = pytest.mark.xfail(strict=True, raises=DeclaredDefect,
                                   reason="an incremental run with nothing changed on GitLab still reads the notes of "
                                          "recently edited issues and merge requests and every hidden-email member's profile")
_TWICE = pytest.mark.xfail(strict=True, raises=DeclaredDefect,
                           reason="a full sync asks for each code file twice: its content and its last commit")


async def _unchanged_run_reads(world, size: str) -> None:
    run = (await _recorded(world, size))[1]
    reads = (_route_count(run, "/notes"), _route_count(run, "/users/:n"))
    if reads not in (BASE_UNCHANGED_READS[size], (0, 0)):
        pytest.fail(f"{size}: an unchanged incremental run read {reads} (notes, profiles); the base reads "
                    f"{BASE_UNCHANGED_READS[size]}, a fix reads (0, 0)")
    if reads != (0, 0):
        raise DeclaredDefect(f"{size}: an unchanged incremental run read {reads} (notes, profiles)")


async def _file_reads(world, size: str) -> None:
    reads = _route_count((await _recorded(world, size))[0], "/repository/files/", "/repository/commits")
    files = scale.SHAPES[size].files + scale.SHAPES[size].special_paths + 1  # + README.md
    allowed = files + 1  # one read per file, plus the root .gitattributes probe made before the walk
    if reads != BASE_FILE_READS[size] and reads > allowed:
        pytest.fail(f"{size}: a full sync made {reads} file requests for {files} files; the base makes "
                    f"{BASE_FILE_READS[size]}, a fix at most {allowed}")
    if reads > allowed:
        raise DeclaredDefect(f"{size}: a full sync made {reads} file requests for {files} files")


@pytest.mark.gitlab_scale_s
@_UNCHANGED_RUN
async def test_s_an_unchanged_incremental_run_reads_no_notes_and_no_profiles(world) -> None:
    await _unchanged_run_reads(world, "S")


@pytest.mark.gitlab_scale_m
@pytest.mark.timeout(2700)
@M_WORLD
@_UNCHANGED_RUN
async def test_m_an_unchanged_incremental_run_reads_no_notes_and_no_profiles(world) -> None:
    await _unchanged_run_reads(world, "M")


@pytest.mark.gitlab_scale_s
@_TWICE
async def test_s_a_full_sync_asks_once_for_each_code_file(world) -> None:
    await _file_reads(world, "S")


@pytest.mark.gitlab_scale_m
@pytest.mark.timeout(2700)
@M_WORLD
@_TWICE
async def test_m_a_full_sync_asks_once_for_each_code_file(world) -> None:
    await _file_reads(world, "M")
