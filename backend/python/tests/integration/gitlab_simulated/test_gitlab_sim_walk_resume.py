"""The resumable full-sync walk (API and git) under kills, moved heads, rule changes, corrupt positions and platform full syncs.

Random kill points use a seed from ``WALK_SEED`` (default: a fresh one, written into every assertion message).
"""

from __future__ import annotations

import contextlib
import os
import random
from collections import Counter

import pytest

from app.connectors.sources.gitlab import repos as repos_module
from app.connectors.sources.gitlab.walk_state import read_walk, save_walk

from .test_gitlab_sim_git_listing import blob, tree
from .test_gitlab_sim_large_delta import (
    Killed,
    expected_blobs,
    files,
    kill_after_writes,
    record_walk_requests,
    stored_blobs,
)

SEED = int(os.environ.get("WALK_SEED") or random.SystemRandom().randrange(1 << 30))
if os.environ.get("WALK_SEED_LOG"):
    with open(os.environ["WALK_SEED_LOG"], "a") as _fh:
        _fh.write(f"test_gitlab_sim_walk_resume SEED={SEED}\n")


@pytest.fixture(autouse=True)
def _small_saves(monkeypatch) -> None:
    monkeypatch.setenv("GITLAB_WALK_SAVE_PAGES", "1")


async def position(world, p):  # noqa: ANN201
    return await read_walk(world.connector.record_sync_point, p.id)


async def stored_folders(world, p) -> Counter:
    docs = await world.record_docs(connectorId=world.connector_id)
    prefix = f"/{p.path_with_namespace}/-/tree/"
    return Counter(d["externalRecordId"] for d in docs if d.get("externalRecordId", "").startswith(prefix) and not d.get("isDeleted"))


def expected_folders(world, p) -> set[str]:
    out = set()
    for path in world.code_tree(p):
        if path.startswith("."):
            continue
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            out.add(tree(p, "/".join(parts[:i])))
    return out


async def assert_exact(world, p, why: str) -> None:
    stored = await stored_blobs(world, p)
    want = expected_blobs(world, p)
    assert set(stored) == want, (why, "missing", sorted(want - set(stored))[:5], "extra", sorted(set(stored) - want)[:5])
    assert max(stored.values()) == 1, (why, "duplicate", [k for k, n in stored.items() if n > 1][:5])
    folders = await stored_folders(world, p)
    assert not folders or max(folders.values()) == 1, (why, "duplicate folder", [k for k, n in folders.items() if n > 1][:5])
    assert set(folders) == expected_folders(world, p), (why, "folders", sorted(set(folders) ^ expected_folders(world, p))[:5])
    diff = await world.diff()
    assert not diff.over and not diff.under and not diff.stale and not diff.missing, (why, diff)


def unexpected_logs(world) -> list[str]:
    allowed = ("saved walk position", "walking from the first page", "share is spent", "Retrying repository entries page",
               "completed with errors", "the walk finished at", "GitLab sync incomplete", "skipped part of the source",
               "Full sync", "rate_limited")
    return [m for m in world.logs.messages() if not any(a in m for a in allowed)]


# ------------------------------------------------------------------------------------------------------------------ API

@pytest.mark.parametrize("case", range(4))
@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_api_walk_killed_at_random_points(world, org, monkeypatch, case) -> None:
    rng = random.Random(SEED * 31 + case)
    why = f"seed={SEED} case={case}"
    gl, p = world.gl, org["project"]
    n = rng.randrange(35, 95)
    monkeypatch.setenv("GITLAB_WALK_SAVE_PAGES", str(rng.choice([1, 2, 3])))
    gl.commit(p, files(n, dirs=rng.randrange(2, 9)))
    await world.start()
    for kill_round in range(rng.choice([1, 2])):
        kill_after_writes(world, rng.randrange(1, 2 * (n // 10)))
        with contextlib.suppress(Killed):
            await world.sync(index=False)
        if rng.random() < 0.5:  # the branch moves while the walk is open
            k = rng.randrange(n)
            gl.commit(p, {f"d0/f{k:05d}.py": None, f"moved{kill_round}/new.py": "x = 1\n", f"d1/f{(k + 1) % n:05d}.py": "edit = 1\n"})
        await world.restart()
    await world.sync(index=False)
    await assert_exact(world, p, why)
    assert await position(world, p) is None, why
    assert (await world.checkpoint(f"{p.id}-code-repository"))["last_commit_sha"] == p.branches[p.default_branch], why


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_transient_fault_on_the_first_resumed_page_keeps_the_position(world, org) -> None:
    """GitLab is down (or answers a GraphQL error) for the first page of a continued walk: nothing tells the walk's commit is
    gone, so the saved position must survive for the next run (and the run must not turn into an uncapped walk)."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    saved = await position(world, p)
    assert saved is not None

    await world.restart()
    repos = world.connector.repos
    real, asked = repos._fetch_entries_page, []

    async def down(project_path, project_id, after_cursor, walk_ref="HEAD"):  # noqa: ANN202
        asked.append(after_cursor)
        return "abort", [], [], {}

    repos._fetch_entries_page = down
    await world.sync(index=False, expect_error=True)
    after = await position(world, p)
    repos._fetch_entries_page = real
    assert after == saved, f"the position was thrown away by a transient fault: {after} (asked {asked})"
    assert asked == [saved.cursor], "no second attempt from the first page (that walk would be uncapped)"
    asked = record_walk_requests(world)
    await world.sync(index=False)
    assert asked[0][0] == saved.cursor, "the next run continues where the position says"
    await assert_exact(world, p, "after an outage at the first resumed page")


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_force_push_with_the_walk_commit_still_answerable(world, org) -> None:
    """The walk's commit was dropped from the branch by a force push but GitLab still answers for it (no housekeeping yet):
    the walk finishes there and the straight compare to the new head removes what only the dropped commit had."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    base_sha = p.branches[p.default_branch]
    gl.commit(p, {"dropped/only_here.py": "x = 1\n", "d0/f00000.py": "dropped edit\n"})
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    assert await position(world, p) is not None
    # Force push: the branch now points at a new commit on top of base_sha; the walked commit stays in p.commits.
    gl.add_branch(p, "tmp-branch", ref=base_sha)
    gl.commit(p, {"after/push.py": "y = 1\n"}, branch="tmp-branch")
    p.branches[p.default_branch] = p.branches.pop("tmp-branch")

    await world.restart()
    await world.sync(index=False)
    await assert_exact(world, p, "force push")
    assert blob(p, "dropped/only_here.py") not in await stored_blobs(world, p)


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_platform_full_sync_continuing_a_walk_keeps_everyones_access(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    await world.restart()
    await world.sync(full=True, index=False)
    await assert_exact(world, p, "platform full sync after a cut walk")


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_platform_full_sync_cut_again_keeps_everyones_access(world, org, monkeypatch) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(80))
    await world.start()
    monkeypatch.setenv("GITLAB_WALK_PAGES_PER_RUN", "2")
    await world.sync(index=False, expect_error=True)  # cut after 2 pages
    await world.sync(full=True, index=False, expect_error=True)  # a platform full sync, cut again
    diff = await world.diff(check_missing=False)
    assert not diff.under and not diff.over, diff
    monkeypatch.delenv("GITLAB_WALK_PAGES_PER_RUN")
    await world.sync(index=False)
    await assert_exact(world, p, "after two cut runs")


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_exclude_added_between_runs_restarts_and_removes(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    world.set_sync_filter("exclude_paths", ["d0/"])
    await world.restart()
    await world.sync(index=False)
    stored = await stored_blobs(world, p)
    assert not [k for k in stored if "/d0/" in k], "excluded files were left"
    assert max(stored.values()) == 1
    assert await position(world, p) is None


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_an_include_that_selects_nothing_is_refused_after_a_run_ran_out_of_pages(world, org, monkeypatch) -> None:
    """Include entries are judged on the whole walk: a walk one run could not finish does not let the next run skip the check."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(240))
    world.set_include(p, "d0/", "typo/")
    await world.start()
    monkeypatch.setenv("GITLAB_WALK_PAGES_PER_RUN", "2")
    await world.sync(index=False, expect_error=True)
    monkeypatch.delenv("GITLAB_WALK_PAGES_PER_RUN")
    await world.sync(index=False, expect_error=True)
    assert "Include path 'typo/' selects no file" in str(world.connector.sync_problems)
    assert not (await world.checkpoint(f"{p.id}-code-repository")).get("last_commit_sha")


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_two_runs_racing_on_an_open_walk(world, org) -> None:
    import asyncio
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    await world.restart()
    results = await asyncio.gather(world.sync(index=False), world.sync(index=False), return_exceptions=True)
    await world.sync(index=False)
    await assert_exact(world, p, f"race {results}")
    assert await position(world, p) is None


@pytest.mark.parametrize("corrupt", ["cursor", "sha", "virgin_str", "page_neg"])
@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_corrupt_api_position(world, org, corrupt) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    sp = world.connector.record_sync_point
    state = await position(world, p)
    from app.connectors.sources.gitlab.code_scheme import write_code_scheme
    if corrupt == "cursor":
        await save_walk(sp, p.id, type(state)(**{**state.__dict__, "cursor": "bm90LWEtY3Vyc29y"}))
    elif corrupt == "sha":
        await save_walk(sp, p.id, type(state)(**{**state.__dict__, "sha": "0" * 40}))
    elif corrupt == "virgin_str":
        await write_code_scheme(sp, p.id, walkVirgin="yes")
    else:
        await write_code_scheme(sp, p.id, walkPage=-3)
    await world.restart()
    await world.sync(index=False)
    await assert_exact(world, p, f"corrupt {corrupt}")


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_repository_turned_off_and_on_with_an_open_walk(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    assert await position(world, p) is not None
    await world.restart()
    p.repository_enabled = False
    await world.sync(index=False)
    assert not await stored_blobs(world, p)
    assert await position(world, p) is None, "turning the repository off closes the walk"
    p.repository_enabled = True
    await world.sync(index=False)
    await assert_exact(world, p, "repository back on")


# ------------------------------------------------------------------------------------------------------------------ git

@pytest.mark.git
@pytest.mark.parametrize("case", range(3))
async def test_git_walk_killed_at_random_points(world, org, monkeypatch, case) -> None:
    rng = random.Random(SEED * 17 + case)
    why = f"seed={SEED} case={case}"
    gl, p = world.gl, org["project"]
    n = rng.randrange(1_100, 2_300)
    monkeypatch.setenv("GITLAB_WALK_SAVE_PAGES", str(rng.choice([1, 2])))
    gl.commit(p, files(n, dirs=rng.randrange(3, 30)))
    platform_full = rng.random() < 0.5
    await world.start()
    if platform_full:
        await world.sync(index=False)
        gl.commit(p, {**dict.fromkeys(rng.sample(sorted(world.code_tree(p)), 7)), "extra/x.py": "x = 1\n"})
        await world.restart()
    kill_after_writes(world, rng.randrange(1, 2 * (n // 500) + 1))
    with contextlib.suppress(Killed):
        await world.sync(full=platform_full, index=False)
    state = await position(world, p)
    moved = rng.random() < 0.4
    if moved:
        gl.commit(p, dict.fromkeys(rng.sample(sorted(world.code_tree(p)), 3)) | {"later/y.py": "y = 1\n"})
    await world.restart()
    await world.sync(index=False)
    await assert_exact(world, p, f"{why} platform_full={platform_full} moved={moved} state={state}")
    assert await position(world, p) is None, why


@pytest.mark.git
@pytest.mark.parametrize("corrupt", ["page_huge", "page_equal_total", "path_not_in_listing"])
async def test_a_corrupt_git_position_restarts_the_walk_and_loses_no_file(world, org, corrupt) -> None:
    """A saved position that claims more than was written (every page, or a page past the end) or a last path that is not in
    the listing is not trusted: the walk starts again, and no file is skipped."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    await world.start()
    kill_after_writes(world, 3)
    with pytest.raises(Killed):
        await world.sync(index=False)
    state = await position(world, p)
    assert state is not None and state.source == "git"
    total = -(-len(world.code_tree(p)) // repos_module.PAGE_SIZE)
    lie = {"page_huge": {"page": 10 ** 6}, "page_equal_total": {"page": total}, "path_not_in_listing": {"cursor": "no/such/file.py"}}[corrupt]
    await save_walk(world.connector.record_sync_point, p.id, type(state)(**{**state.__dict__, **lie}))
    await world.restart()
    written: list[int] = []
    real = world.connector.repos._write_page

    async def counting(updates, *args, **kwargs):  # noqa: ANN202
        written.append(len(updates))
        return await real(updates, *args, **kwargs)

    world.connector.repos._write_page = counting
    await world.sync(index=False)
    await assert_exact(world, p, f"corrupt git {corrupt}")
    assert sum(written) >= len(world.code_tree(p)), "the walk started again from the first page"


@pytest.mark.git
async def test_git_platform_full_sync_continuing_a_walk_keeps_access(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    await world.start()
    kill_after_writes(world, 3)
    with pytest.raises(Killed):
        await world.sync(index=False)
    await world.restart()
    await world.sync(full=True, index=False)
    await assert_exact(world, p, "git platform full sync after a cut walk")


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_cut_walk_over_stored_records_still_removes_what_gitlab_dropped(world, org, monkeypatch) -> None:
    """A platform full sync of a synced project through the API, files deleted in GitLab since, the run's share small:
    whatever the walk does across runs, the files GitLab dropped must go and no duplicate may appear."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    await world.sync(index=False)
    gl.commit(p, {f"d{k % 6}/f{k:05d}.py": None for k in range(0, 60, 7)})
    monkeypatch.setenv("GITLAB_WALK_PAGES_PER_RUN", "2")
    for _ in range(12):
        err = None
        try:
            await world.sync(full=_ == 0, index=False)
            break
        except Exception as e:
            err = e
    await assert_exact(world, p, f"cut walk over stored records ({err})")


@pytest.mark.parametrize("mode", ["api", pytest.param("git", marks=pytest.mark.git)])
async def test_a_nested_folder_emptied_in_one_push_goes(world, org, monkeypatch, mode) -> None:
    gl, p = world.gl, org["project"]
    deep = {f"a/b/c/f{i}.py": "x\n" for i in range(3)} | {f"a/b/g{i}.py": "y\n" for i in range(2)} | {"keep/k.py": "k\n"}
    gl.commit(p, deep)
    await world.start()
    await world.sync(index=False)
    gl.commit(p, dict.fromkeys([k for k in deep if k.startswith("a/")]))
    await world.sync(index=False)
    folders = await stored_folders(world, p)
    assert not [f for f in folders if "/-/tree/HEAD/a" in f], sorted(folders)
    await assert_exact(world, p, "nested folder emptied")


@pytest.mark.git
async def test_a_git_walk_over_budget_on_a_branch_that_moves_every_run_still_finishes(world, org, monkeypatch) -> None:
    """Scaled down: a git walk that needs more than one run's time share, on a branch that gets a commit between every two
    runs (a busy monorepo). Each run continues after the last path the one before it wrote, in the listing of the new head, so
    the walk makes progress and finishes; the commits that came in between are applied after it."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    monkeypatch.setenv("GITLAB_CODE_BUDGET_SECONDS", "0.000001")  # one page per run
    await world.start()
    finished_at = None
    for run in range(8):
        try:
            await world.sync(index=False)
            finished_at = run
            break
        except Exception:
            gl.commit(p, {f"busy/c{run}.py": f"c = {run}\n"})
    assert finished_at is not None, "the full sync never finished: every run restarted at the new head and was cut again"
    assert finished_at <= 6, "one page per run: the 1,600 files take 4 runs, not a restart each time"
    await assert_exact(world, p, "a long git walk on a moving branch")
    assert (await world.checkpoint(f"{p.id}-code-repository"))["last_commit_sha"] == p.branches[p.default_branch]
