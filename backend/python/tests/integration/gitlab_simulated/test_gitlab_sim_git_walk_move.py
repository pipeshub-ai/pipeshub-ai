"""The two-step move of a git walk's walked part (``walkMovingTo``) under kills at every step, corrupt markers,
folders emptied only in the walked part, a cursor deleted by a finished move, git tree-order names around the cursor, and a
reference model with kills at random points (inside the move included). Fresh seed per session (WALK_SEED to replay)."""

from __future__ import annotations

import contextlib
import os
import random

import pytest

from app.connectors.sources.gitlab import repos as repos_module

from .test_gitlab_sim_git_walk_moving_head import after, before, check_model, run_once
from .test_gitlab_sim_large_delta import Killed, files
from .test_gitlab_sim_walk_resume import assert_exact, position

SEED = int(os.environ.get("WALK_SEED") or random.SystemRandom().randrange(1 << 30))
if os.environ.get("WALK_SEED_LOG"):
    with open(os.environ["WALK_SEED_LOG"], "a") as _fh:
        _fh.write(f"test_gitlab_sim_git_walk_move SEED={SEED} pid={os.getpid()}\n")

pytestmark = [pytest.mark.git, pytest.mark.timeout(900)]


@pytest.fixture(autouse=True)
def _one_page_per_run(monkeypatch) -> None:
    monkeypatch.setenv("GITLAB_CODE_BUDGET_SECONDS", "0.000001")
    monkeypatch.setenv("GITLAB_WALK_SAVE_PAGES", "1")


def head_sha(p) -> str:
    return p.branches[p.default_branch]


async def finish(world, indexed, why, runs: int = 10) -> int:
    for k in range(runs):
        if await run_once(world, indexed):
            return k
    pytest.fail(f"{why}: the walk never finished")


hit_disarm: list = []


def arm_move_kill(world, monkeypatch, step: str, target: str) -> list[str]:
    """Kill the run at ``step`` of the move to ``target``. Returns a list that gets 'hit' when the kill fired."""
    hit: list[str] = []
    repos = world.connector.repos
    real_save, real_inc = repos_module.save_walk, repos._sync_repo_incremental_git
    real_del, real_up = repos._delete_code_files_by_paths, repos._upsert_code_files_by_paths
    in_move = [False]

    async def save(sync_point, project_id, state):  # noqa: ANN202
        if not hit and state.moving_to == target and step == "before_intent":
            hit.append(step)
            raise Killed
        if not hit and state.sha == target and not state.moving_to and step == "after_diff":
            hit.append(step)
            raise Killed
        return await real_save(sync_point, project_id, state)

    async def inc(*args, **kwargs):  # noqa: ANN202
        if kwargs.get("within") is not None:
            if not hit and step == "after_intent":
                hit.append(step)
                raise Killed
            in_move[0] = True
            try:
                return await real_inc(*args, **kwargs)
            finally:
                in_move[0] = False
        return await real_inc(*args, **kwargs)

    async def up(*args, **kwargs):  # noqa: ANN202
        if in_move[0] and not hit and step == "mid_diff":
            hit.append(step)
            raise Killed
        return await real_up(*args, **kwargs)

    monkeypatch.setattr(repos_module, "save_walk", save)
    repos._sync_repo_incremental_git = inc
    repos._upsert_code_files_by_paths = up
    del real_del

    def disarm() -> None:
        repos_module.save_walk = real_save
        repos._sync_repo_incremental_git = real_inc
        repos._upsert_code_files_by_paths = real_up

    hit_disarm.append(disarm)
    return hit


@pytest.mark.parametrize("second_push", [False, True])
@pytest.mark.parametrize("step", ["before_intent", "after_intent", "mid_diff", "after_diff"])
async def test_a_kill_at_every_step_of_the_move(world, org, monkeypatch, step, second_push) -> None:
    """Walked part: 2 deleted, 2 edited, 1 renamed across the cursor, 1 added; killed at ``step`` of the move; then a push
    restores and reverts them (and, with ``second_push``, one more push edits/deletes before the cursor). Exact at the head."""
    rng = random.Random(SEED * 13 + hash(step) % 97 + int(second_push))
    why = f"seed={SEED} step={step} second={second_push}"
    gl, p = world.gl, org["project"]
    gl.commit(p, files(rng.randrange(1_300, 1_900), dirs=rng.randrange(3, 9)))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    cursor = (await position(world, p)).cursor
    head = dict(world.code_tree(p))
    v = before(head, cursor, 5, rng)
    gl.commit(p, {v[0]: None, v[1]: None, v[2]: "e = 1\n", v[3]: "e = 2\n", v[4]: None,
                  "a" + v[4].replace(".py", "_mv.py"): head[v[4]], "a0new/x.py": "n = 1\n"})
    target = head_sha(p)
    hit = arm_move_kill(world, monkeypatch, step, target)
    with contextlib.suppress(Killed):
        await world.sync(index=False)
    assert hit == [step], (why, "kill never fired", hit)
    saved = await position(world, p)
    assert saved is not None, (why, "position lost")
    gl.commit(p, {v[0]: head[v[0]], v[1]: head[v[1]], v[2]: head[v[2]], v[3]: head[v[3]]})
    if second_push:
        w = before(dict(world.code_tree(p)), cursor, 2, rng)
        gl.commit(p, {w[0]: None, w[1]: "e = 3\n"})
    await world.restart()
    await finish(world, indexed, why)
    await check_model(world, p, indexed, set(v) | {"a0new/x.py"}, why)
    assert await position(world, p) is None, why
    assert await run_once(world, indexed), why
    await assert_exact(world, p, why + " one more run")


@pytest.mark.parametrize("marker", ["zeros", "garbage", "initial", "head_of_walk", "future_head"])
async def test_a_corrupt_moving_to_marker(world, org, marker) -> None:
    """``walkMovingTo`` points at a gone commit, garbage, the branch's first commit, the walk's own commit, or the head."""
    gl, p = world.gl, org["project"]
    initial = head_sha(p)
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    saved = await position(world, p)
    head = dict(world.code_tree(p))
    v = before(head, saved.cursor, 2, random.Random(SEED))
    gl.commit(p, {v[0]: None, v[1]: "edit = 1\n"})
    target = {"zeros": "0" * 40, "garbage": "not-a-sha; rm -rf /", "initial": initial, "head_of_walk": saved.sha,
              "future_head": head_sha(p)}[marker]
    from dataclasses import replace

    await repos_module.save_walk(world.connector.record_sync_point, p.id, replace(saved, moving_to=target))
    await world.restart()
    await finish(world, indexed, marker)
    await check_model(world, p, indexed, set(v), marker)
    assert await position(world, p) is None


async def test_a_folder_emptied_only_in_the_walked_part_keeps_its_record(world, org) -> None:
    """Every file of the cursor's folder up to the cursor is deleted; the folder still has files after the cursor. The move's
    clean-up must not take the folder for empty (its later files are not written yet)."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    cursor = (await position(world, p)).cursor
    folder = cursor.rstrip("/").split("/")[0]
    head = dict(world.code_tree(p))
    mine = sorted(x for x in head if x.startswith(folder + "/"))
    walked = [x for x in mine if x <= cursor]
    rest = [x for x in mine if x > cursor]
    assert walked and rest, (cursor, len(walked), len(rest))
    from .test_gitlab_sim_git_listing import tree as tree_id

    before_docs = {d["externalRecordId"]: d for d in await world.record_docs(connectorId=world.connector_id)}
    model = {k: v for k, v in before_docs[tree_id(p, folder)].items() if k in ("recordName", "isPlaceholder", "webUrl", "mimeType", "indexingStatus", "recordType")}
    gl.commit(p, dict.fromkeys(walked))
    await finish(world, indexed, "folder")
    await check_model(world, p, indexed, set(rest), f"folder {folder} cursor {cursor}")
    after_docs = {d["externalRecordId"]: d for d in await world.record_docs(connectorId=world.connector_id)}
    now = after_docs[tree_id(p, folder)]
    got = {k: v for k, v in now.items() if k in model}
    assert got == model, ("the folder record changed (removed by the move's clean-up and re-made as a placeholder?)", model, got)
    assert now.get("_key", now.get("id")) == before_docs[tree_id(p, folder)].get("_key", before_docs[tree_id(p, folder)].get("id")), "folder record re-created"
    assert any(m for m in world.logs.messages() if "Folder cleanup removed" in m) is False, [m for m in world.logs.messages() if "Folder cleanup removed" in m]
    assert await run_once(world, indexed)
    await assert_exact(world, p, "folder one more run")


async def test_a_cursor_deleted_by_a_finished_move_then_a_kill_then_a_push(world, org, monkeypatch) -> None:
    """Run 2 deletes the cursor's own path in its move (saved at the new head), then dies before writing a page; the head moves
    again. Realistic (a restart of the process). Must end exact; the test also notes whether the walk restarted from page 1."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    cursor = (await position(world, p)).cursor
    gl.commit(p, {cursor: None})
    repos = world.connector.repos
    real = repos._write_page

    async def die(*a, **k):  # noqa: ANN202
        raise Killed

    repos._write_page = die
    with contextlib.suppress(Killed):
        await world.sync(index=False)
    repos._write_page = real
    saved = await position(world, p)
    assert saved is not None and saved.sha == head_sha(p) and not saved.moving_to, saved
    gl.commit(p, {"zz/late.py": "z = 1\n"})
    await world.restart()
    await finish(world, indexed, "cursor deleted")
    restarted = [m for m in world.logs.messages() if "does not fit" in m or "walking from the first page" in m]
    await assert_exact(world, p, "cursor deleted")
    assert not restarted, ("the walk restarted from page 1 after a finished move deleted its cursor path", restarted[:2])


async def test_interrupted_move_then_the_cursor_path_deleted_after_its_target(world, org, monkeypatch) -> None:
    """The implementer's named limit, realistic form: the move to M dies after the diff; then the cursor's path is deleted (M->H).
    Must end exact (step 2 sees the delete)."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    cursor = (await position(world, p)).cursor
    head = dict(world.code_tree(p))
    v = before(head, cursor, 2, random.Random(SEED + 5))
    v = [x for x in v if x != cursor]
    gl.commit(p, {v[0]: None})
    target = head_sha(p)
    hit = arm_move_kill(world, monkeypatch, "after_diff", target)
    with contextlib.suppress(Killed):
        await world.sync(index=False)
    assert hit
    gl.commit(p, {cursor: None, v[0]: head[v[0]]})
    await world.restart()
    await finish(world, indexed, "limit")
    await check_model(world, p, indexed, {cursor, v[0]}, "limit")


def tricky_files(n: int) -> dict[str, str]:
    """Names around folder boundaries in git's tree order: ``k.py`` < ``k-x/`` < ``k.x`` < ``k/`` < ``k0``."""
    out: dict[str, str] = {}
    for i in range(n):
        k = f"k{i:03d}"
        out[f"{k}/f.py"] = f"a = {i}\n"
        out[f"{k}/g/h.py"] = f"b = {i}\n"
        out[f"{k}.py"] = f"c = {i}\n"
        out[f"{k}-x/f.py"] = f"d = {i}\n"
        out[f"{k}.x.py"] = f"e = {i}\n"
        out[f"{k}0.py"] = f"f = {i}\n"
    return out


@pytest.mark.parametrize("case", range(int(os.environ.get("WALK_MODEL_CASES") or 3)))
async def test_model_with_kills_inside_the_move_and_tree_order_names(world, org, monkeypatch, case) -> None:
    """Reference model: tree-order-tricky names; between runs edits/deletes/adds/renames on both sides of the cursor, restores
    and reverts a run later, whole folders removed; each run is killed at a random point (a move step, a page write) or cut."""
    rng = random.Random(SEED * 7 + case)
    why = f"seed={SEED} case={case}"
    gl, p = world.gl, org["project"]
    gl.commit(p, tricky_files(rng.randrange(220, 330)))
    indexed: dict = {}
    touched: set[str] = set()
    pending: dict = {}
    await world.start()
    repos = world.connector.repos
    real_write = repos._write_page
    finished = None
    for run in range(24):
        mode = rng.choice(["plain", "plain", "move", "write"])
        hit: list = []
        if mode == "move":
            hit = arm_move_kill(world, monkeypatch, rng.choice(["before_intent", "after_intent", "mid_diff", "after_diff"]),
                                head_sha(p))
        elif mode == "write":
            left = [rng.randrange(0, 2)]

            async def write(*a, _left=left, **k):  # noqa: ANN202
                if _left[0] <= 0:
                    raise Killed
                _left[0] -= 1
                return await real_write(*a, **k)  # noqa: B023

            repos._write_page = write
        try:
            ok = await run_once(world, indexed)
        except Killed:
            ok = False
        while hit_disarm:  # round-3 r1 of this probe used monkeypatch.undo(), which also undid the world's patches: INVALID
            hit_disarm.pop()()
        repos._write_page = real_write
        if ok and not hit:
            finished = run
            break
        await world.restart()
        repos = world.connector.repos
        real_write = repos._write_page
        state = await position(world, p)
        head = dict(world.code_tree(p))
        cur = state.cursor if state is not None else rng.choice(sorted(head))
        ch: dict = dict(pending)
        pending = {}
        for x in after(head, cur, rng.randrange(1, 3), rng):
            ch[x] = f"edit{run} = 1\n"
        for x in before(head, cur, rng.randrange(0, 3), rng):
            ch.setdefault(x, f"bedit{run} = 1\n")
        for x in before(head, cur, rng.randrange(0, 2), rng) + after(head, cur, rng.randrange(0, 2), rng):
            ch.setdefault(x, None)
        for x in before(head, cur, 1, rng) + after(head, cur, 1, rng):
            if x not in ch:
                ch[x], pending[x] = (None, head[x]) if rng.random() < 0.5 else (f"tmp{run} = 1\n", head[x])
        for x in before(head, cur, 1, rng):
            if x not in ch:
                ch[x] = None
                ch[x.replace("/", "-mv/", 1) if "/" in x else "zz/" + x] = head[x]
        if rng.random() < 0.3:  # a whole folder (tree-order neighbour of the cursor) goes
            top = cur.split("/")[0].rstrip("/")
            for x in head:
                if x.startswith(top + "/"):
                    ch.setdefault(x, None)
        ch[f"busy/c{run}.py"] = f"c = {run}\n"
        touched.update(ch)
        gl.commit(p, ch)
    assert finished is not None, (why, "never finished in 24 runs")
    restarted = [m for m in world.logs.messages() if "walking from the first page" in m]
    assert not restarted, (why, "the open walk restarted from the first page", restarted[:2])
    await check_model(world, p, indexed, touched, f"{why} finished at run {finished}")
    assert await position(world, p) is None, why
    assert await run_once(world, indexed), why
    await check_model(world, p, indexed, touched, f"{why} one more run")


async def test_a_move_that_cannot_be_applied_starts_the_walk_again(world, org, monkeypatch) -> None:
    """When the difference of the move fails, nothing may be assumed about the walked part: the position is dropped and the whole
    tree is walked again (the store ends exact either way; the restart is what is asserted)."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    walked_first = (await position(world, p)).page
    assert walked_first >= 1
    gl.commit(p, {"zz/late.py": "z = 1\n"})
    repos = world.connector.repos
    real_incremental, tries = repos._sync_repo_incremental_git, []

    async def failing(*args, **kwargs):  # noqa: ANN202
        if kwargs.get("within") is not None and not tries:
            tries.append(1)
            return False
        return await real_incremental(*args, **kwargs)

    monkeypatch.setattr(repos, "_sync_repo_incremental_git", failing)
    written: list[int] = []
    real_write = repos._write_page

    async def counting(updates, *args, **kwargs):  # noqa: ANN202
        written.append(len(updates))
        return await real_write(updates, *args, **kwargs)

    monkeypatch.setattr(repos, "_write_page", counting)
    await finish(world, indexed, "move failed once")
    assert tries, "the move was never attempted"
    assert [m for m in world.logs.messages() if "the open walk cannot go on" in m], "the walk said it starts again"
    assert sum(written) >= len(world.code_tree(p)), "every file was written again"
    await check_model(world, p, indexed, {"zz/late.py"}, "move failed once")


async def test_the_listing_cache_keeps_the_commit_of_an_open_walk_through_compaction(world, org, monkeypatch) -> None:
    """Runs that list a new head and die before the move's intent is saved leave the position at the walk's commit while the
    listing's head and previous head move on; the cache compacts every few listings and must not drop that commit, or the next run
    walks from the first page."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    state = await position(world, p)
    assert state is not None
    walk_sha = state.sha
    for k in range(10):
        gl.commit(p, {f"busy/c{k}.py": f"c = {k}\n"})
        hit = arm_move_kill(world, monkeypatch, "before_intent", head_sha(p))
        with contextlib.suppress(Killed):
            await run_once(world, indexed)
        while hit_disarm:
            hit_disarm.pop()()
        assert hit, k
        gone = [m for m in world.logs.messages() if "commit of the open walk is gone" in m]
        assert not gone, (k, gone[:1])
        st = await position(world, p)
        assert st is not None and st.sha == walk_sha and not st.moving_to, (k, st)
        await world.restart()
    gl.commit(p, {"zz/late.py": "z = 1\n"})
    await finish(world, indexed, "after the compactions")
    restarted = [m for m in world.logs.messages() if "walking from the first page" in m]
    assert not restarted, restarted[:2]
    await assert_exact(world, p, "after the compactions")
