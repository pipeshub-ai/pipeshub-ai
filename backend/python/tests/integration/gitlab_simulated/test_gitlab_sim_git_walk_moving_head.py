"""A git walk that continues after its last written path while the branch moves between runs.

Reference model: the simulator's tree at the final head. After the walk finishes (and after one more run), the store must hold
exactly the head's files, each with the head's blob id, and what indexing last read for a file changed during the walk must
be the head's content. Fresh seed per session (WALK_SEED to replay), written to WALK_SEED_LOG.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import random

import pytest

from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.sources.gitlab import repos as repos_module

from .test_gitlab_sim_large_delta import Killed, files, kill_after_writes, stored_blobs
from .test_gitlab_sim_walk_resume import assert_exact, position

SEED = int(os.environ.get("WALK_SEED") or random.SystemRandom().randrange(1 << 30))
if os.environ.get("WALK_SEED_LOG"):
    with open(os.environ["WALK_SEED_LOG"], "a") as _fh:
        _fh.write(f"test_gitlab_sim_git_walk_moving_head SEED={SEED} pid={os.getpid()}\n")

pytestmark = [pytest.mark.git, pytest.mark.timeout(900)]


def git_blob(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\x00" % len(content) + content).hexdigest()


def blob_id(p, path: str) -> str:
    return f"/{p.path_with_namespace}/-/blob/HEAD/{path}"


async def index_capture(world, indexed: dict[str, bytes | Exception]) -> None:
    """``World.index`` plus what was read: the last body streamed per external id (or the error)."""
    from app.config.constants.arangodb import CollectionNames
    events, world.producer.events = world.producer.events, []
    ids: list[str] = []
    for _, m in events:
        if isinstance(m, dict) and m.get("eventType") in ("newRecord", "updateRecord", "reindexRecord"):
            rid = (m.get("payload") or {}).get("recordId")
            if rid and rid not in ids:
                ids.append(rid)
    for rid in ids:
        record = await world.graph.get_record_by_id(rid)
        if record is None or getattr(record, "mime_type", None) == "text/directory" or getattr(record, "is_file", True) is False:
            continue
        if getattr(record, "indexing_status", None) == "AUTO_INDEX_OFF":
            continue
        try:
            with streaming_for_indexing():  # as World.index reads: the git content reader serves only indexing reads
                response = await world.connector.stream_record(record)
                chunks = [c async for c in response.body_iterator]
            indexed[record.external_record_id] = b"".join(c if isinstance(c, bytes) else c.encode() for c in chunks)
        except Exception as e:
            indexed[record.external_record_id] = e
            continue
        await world.graph.update_node(rid, CollectionNames.RECORDS.value, {"indexingStatus": "COMPLETED"})


async def run_once(world, indexed) -> bool:
    """One sync; True when it finished (no cut, no error)."""
    try:
        await world.sync(index=False)
        ok = True
    except Exception:
        ok = False
    await index_capture(world, indexed)
    return ok


async def check_model(world, p, indexed, touched: set[str], why: str) -> None:
    await assert_exact(world, p, why)
    head = world.code_tree(p)
    docs = {d["externalRecordId"]: d for d in await world.record_docs(connectorId=world.connector_id)
            if "/-/blob/" in d.get("externalRecordId", "") and not d.get("isDeleted")}
    wrong_rev = sorted(path for path, content in head.items() if not path.startswith(".")
                       and docs[blob_id(p, path)].get("externalRevisionId") != git_blob(content))
    assert not wrong_rev, (why, "revision is not the head's blob", wrong_rev[:8])
    stale_index = []
    for path in sorted(touched):
        if path not in head or path.startswith("."):
            continue
        got = indexed.get(blob_id(p, path))
        if not isinstance(got, bytes) or head[path] not in got:
            stale_index.append((path, repr(got)[:60], head[path][:30]))
    assert not stale_index, (why, "indexed content is not the head's", stale_index[:6])


def after(head: dict, cursor: str, k: int, rng: random.Random | None = None) -> list[str]:
    later = sorted(x for x in head if x > cursor and not x.startswith("."))
    return later[:k] if rng is None else rng.sample(later[:400], min(k, len(later[:400])))


def before(head: dict, cursor: str, k: int, rng: random.Random) -> list[str]:
    earlier = sorted(x for x in head if x <= cursor and not x.startswith("."))
    return rng.sample(earlier, min(k, len(earlier)))


@pytest.fixture(autouse=True)
def _one_page_per_run(monkeypatch) -> None:
    monkeypatch.setenv("GITLAB_CODE_BUDGET_SECONDS", "0.000001")
    monkeypatch.setenv("GITLAB_WALK_SAVE_PAGES", "1")


async def test_control_fresh_sync_matches_the_model(world, org, monkeypatch) -> None:
    """Non-vacuity: with no budget and no moves, every check of the model holds (content compare included)."""
    monkeypatch.setenv("GITLAB_CODE_BUDGET_SECONDS", "0")
    gl, p = world.gl, org["project"]
    gl.commit(p, files(700))
    indexed: dict = {}
    await world.start()
    assert await run_once(world, indexed)
    await check_model(world, p, indexed, set(world.code_tree(p)), "control")


async def test_a_file_deleted_then_restored_during_the_walk_is_stored(world, org) -> None:
    """Deleted after run 1's cursor at head 2 (run 2 passes its place), restored unchanged at head 3: the head has it."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    c1 = (await position(world, p)).cursor
    victim = after(world.code_tree(p), c1, 1)[0]
    content = world.code_tree(p)[victim]
    gl.commit(p, {victim: None})
    assert not await run_once(world, indexed)
    c2 = (await position(world, p)).cursor
    assert victim < c2, (victim, c2)
    gl.commit(p, {victim: content})
    for _ in range(6):
        if await run_once(world, indexed):
            break
    else:
        pytest.fail("walk never finished")
    await check_model(world, p, indexed, {victim}, f"deleted then restored {victim}")


async def test_a_file_edited_then_reverted_during_the_walk_keeps_the_heads_blob(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    c1 = (await position(world, p)).cursor
    victim = after(world.code_tree(p), c1, 1)[0]
    content = world.code_tree(p)[victim]
    gl.commit(p, {victim: "edited = 1\n"})
    assert not await run_once(world, indexed)
    gl.commit(p, {victim: content})
    for _ in range(6):
        if await run_once(world, indexed):
            break
    else:
        pytest.fail("walk never finished")
    await check_model(world, p, indexed, {victim}, f"edited then reverted {victim}")


@pytest.mark.parametrize("kind", ["edit", "add"])
async def test_a_file_changed_after_the_cursor_is_indexed_at_the_head(world, org, kind) -> None:
    """Edited (or added) after run 1's cursor at head 2 and left so: run 2 writes it from head 2's listing; indexing must read
    the head's content, not the walk commit's (or a 404 for a file the walk commit does not have)."""
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    c1 = (await position(world, p)).cursor
    if kind == "edit":
        victim = after(world.code_tree(p), c1, 1)[0]
    else:
        nxt = after(world.code_tree(p), c1, 1)[0]
        victim = nxt.replace(".py", "a.py")
    gl.commit(p, {victim: "changed = 2\n"})
    for _ in range(6):
        if await run_once(world, indexed):
            break
    else:
        pytest.fail("walk never finished")
    await check_model(world, p, indexed, {victim}, f"{kind} after cursor {victim}")


async def test_a_force_push_that_drops_the_walk_commit(world, org) -> None:
    """The branch is reset to the initial commit and rebuilt (the walk's commit is no longer on it and GitLab dropped it):
    the walk still finishes and the store equals the new head."""
    gl, p = world.gl, org["project"]
    initial = p.branches[p.default_branch]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    walk_sha = (await position(world, p)).sha
    p.branches[p.default_branch] = initial
    gl.commit(p, files(1_500, "v2", dirs=5) | {"forced/x.py": "x = 1\n"})
    del p.commits[walk_sha]
    for _ in range(8):
        if await run_once(world, indexed):
            break
    else:
        pytest.fail("walk never finished after a force push")
    await check_model(world, p, indexed, set(world.code_tree(p)), "force push dropped walk commit")
    assert await position(world, p) is None


@pytest.mark.parametrize("case", range(3))
async def test_many_pushes_during_a_long_walk_reference_model(world, org, case) -> None:
    """Fresh seed: between every two runs, edits, adds, deletes and renames before and after the cursor, renames across
    it, a delete restored a run later and an edit reverted a run later. The walk must finish, and the store must equal the
    head, then again after one more run."""
    rng = random.Random(SEED * 31 + case)
    why = f"seed={SEED} case={case}"
    gl, p = world.gl, org["project"]
    n = rng.randrange(1_200, 2_200)
    gl.commit(p, files(n, dirs=rng.randrange(3, 12)))
    indexed: dict = {}
    touched: set[str] = set()
    pending: dict[str, bytes | None] = {}
    await world.start()
    finished = None
    for run in range(16):
        if await run_once(world, indexed):
            finished = run
            break
        state = await position(world, p)
        assert state is not None, (why, run, "cut without a position")
        head = dict(world.code_tree(p))
        cur = state.cursor
        ch: dict[str, bytes | None] = dict(pending)
        pending = {}
        for x in after(head, cur, rng.randrange(1, 4), rng):
            ch[x] = f"edit{run} = 1\n"
        for x in before(head, cur, rng.randrange(0, 3), rng):
            ch[x] = f"bedit{run} = 1\n"
        for x in after(head, cur, rng.randrange(0, 3), rng):
            if x not in ch:
                ch[x] = None
        for x in before(head, cur, rng.randrange(0, 2), rng):
            if x not in ch:
                ch[x] = None
        # restored or reverted next run
        for x in after(head, cur, 1, rng):
            if x not in ch:
                if rng.random() < 0.5:
                    ch[x], pending[x] = None, head[x]
                else:
                    ch[x], pending[x] = f"tmp{run} = 1\n", head[x]
        # renames across the cursor, both ways
        for x in before(head, cur, 1, rng):
            if x not in ch:
                ch[x] = None
                ch[x.replace(".py", f"_r{run}z.py").replace("d", "z", 1)] = head[x]
        for x in after(head, cur, 1, rng):
            if x not in ch:
                ch[x] = None
                ch["a" + x.replace(".py", f"_r{run}.py")] = head[x]
        ch[f"busy/c{run}.py"] = f"c = {run}\n"
        touched.update(ch)
        gl.commit(p, ch)
    assert finished is not None, (why, "the walk never finished in 16 runs")
    await check_model(world, p, indexed, touched, f"{why} finished at run {finished}")
    assert await position(world, p) is None, why
    assert (await world.checkpoint(f"{p.id}-code-repository"))["last_commit_sha"] == p.branches[p.default_branch], why
    assert await run_once(world, indexed), why
    await check_model(world, p, indexed, touched, f"{why} one more run")


async def test_a_killed_git_walk_resumed_after_pushes_keeps_no_extra_record(world, org, monkeypatch) -> None:
    """Killed mid-page (between writes) twice with commits in between: no duplicate, no stale, no missing record."""
    monkeypatch.setenv("GITLAB_CODE_BUDGET_SECONDS", "0")  # no time share: a one-page share would cut the walk before the kill
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_600))
    indexed: dict = {}
    await world.start()
    for k, writes in enumerate((2, 3)):
        kill_after_writes(world, writes)
        with contextlib.suppress(Killed):
            await world.sync(index=False)
        head = world.code_tree(p)
        cur = (await position(world, p)).cursor
        victims = after(head, cur, 3)
        gl.commit(p, {victims[0]: None, victims[1]: f"k{k} = 1\n", "a" + victims[2]: head[victims[2]], victims[2]: None})
        await world.restart()
    for _ in range(8):
        if await run_once(world, indexed):
            break
    else:
        pytest.fail("never finished")
    stored = await stored_blobs(world, p)
    assert max(stored.values()) == 1
    await assert_exact(world, p, "killed twice with pushes")


@pytest.mark.parametrize("case", range(3))
async def test_a_run_killed_between_applying_the_move_and_saving_it_finishes_that_move(world, org, monkeypatch, case) -> None:
    """The run that brings the walked part to a new head dies after the difference is applied and before the position is saved,
    and a push in the same window undoes part of it (a file deleted is restored, a file edited is reverted). The next run must
    finish the unfinished move first: a difference from the old commit to the newest head sees no change for those files, and
    would leave them as the dead run left them."""
    rng = random.Random(SEED * 17 + case)
    why = f"seed={SEED} case={case}"
    gl, p = world.gl, org["project"]
    gl.commit(p, files(rng.randrange(1_300, 2_000), dirs=rng.randrange(3, 12)))
    indexed: dict = {}
    await world.start()
    assert not await run_once(world, indexed)
    cursor = (await position(world, p)).cursor
    head = dict(world.code_tree(p))
    victims = before(head, cursor, 4, rng)
    gone, edited = victims[:2], victims[2:]
    gl.commit(p, dict.fromkeys(gone) | dict.fromkeys(edited, f"edited{case} = 1\n"))
    moving_to = p.branches[p.default_branch]

    real, state_at_kill = repos_module.save_walk, []

    async def dying(sync_point, project_id, state):  # noqa: ANN202
        if state.sha == moving_to and not state.moving_to:
            state_at_kill.append(state)
            raise Killed
        return await real(sync_point, project_id, state)

    monkeypatch.setattr(repos_module, "save_walk", dying)
    with contextlib.suppress(Killed):
        await world.sync(index=False)
    monkeypatch.setattr(repos_module, "save_walk", real)
    assert state_at_kill, (why, "the move was never reached")
    saved = await position(world, p)
    assert saved.moving_to == moving_to and saved.sha != moving_to, (why, "the intent was written before the difference", saved)

    gl.commit(p, {x: head[x] for x in gone} | {x: head[x] for x in edited})  # restored and reverted: the old commit's content again
    await world.restart()
    for _ in range(10):
        if await run_once(world, indexed):
            break
    else:
        pytest.fail(f"{why}: never finished")
    await check_model(world, p, indexed, set(victims), why)
    assert await position(world, p) is None, why
