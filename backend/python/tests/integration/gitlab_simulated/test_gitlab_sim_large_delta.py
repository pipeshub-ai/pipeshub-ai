"""A big change set is applied in batches, one project's share of a run is bounded, and a cut-short full sync continues.

* A push of thousands of files costs a few store calls per hundred files, not per file (``_DELTA_CHUNK``).
* A full sync that stops (killed, or out of its share of the run) saves where it stood in the project's keep-point; the next run
  continues there: no record is written twice, none is lost, and what GitLab no longer has is still removed.
* The continued walk runs at the commit it began at, even when the branch has moved on, and the changes since are applied after it.
* One project's code step is bounded in time (and its API walk in calls), so the other projects of the connector still sync.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections import Counter

import pytest

from app.connectors.sources.gitlab import repos as repos_module
from app.connectors.sources.gitlab.walk_state import read_walk, save_walk
from app.utils.logger import log_record_fields

from .test_gitlab_sim_git_listing import blob


class Killed(BaseException):
    """The process dies: not an Exception, so nothing in the connector handles it."""


def files(count: int, tag: str = "v1", *, dirs: int = 6) -> dict[str, str]:
    return {f"d{i % dirs}/f{i:05d}.py": f"{tag} = {i}\n" for i in range(count)}


def kill_after_writes(world, writes: int) -> list[int]:
    """The process dies when it is about to write the ``writes``-th page of records."""
    repos = world.connector.repos
    real, seen = repos._write_page, [0]

    async def write(*args, **kwargs):  # noqa: ANN202
        seen[0] += 1
        if seen[0] > writes:
            raise Killed
        return await real(*args, **kwargs)

    repos._write_page = write
    return seen


def record_walk_requests(world) -> list[tuple[str, str]]:
    """``(cursor, commit)`` of every tree page the API walk asks for."""
    repos, asked = world.connector.repos, []
    real = repos._fetch_entries_page

    async def fetch(project_path, project_id, after_cursor, walk_ref="HEAD"):  # noqa: ANN202
        asked.append((after_cursor, walk_ref))
        return await real(project_path, project_id, after_cursor, walk_ref)

    repos._fetch_entries_page = fetch
    return asked


async def stored_blobs(world, p) -> Counter:
    """Live code files per external id (a count above 1 is a duplicate)."""
    docs = await world.record_docs(connectorId=world.connector_id)
    prefix = f"/{p.path_with_namespace}/-/blob/"
    return Counter(d["externalRecordId"] for d in docs if d.get("externalRecordId", "").startswith(prefix) and not d.get("isDeleted"))


def expected_blobs(world, p) -> set[str]:
    return {blob(p, path) for path in world.code_tree(p) if not path.startswith(".")}


def run_end(world) -> tuple[str, dict[str, object]]:
    """The level and the fields of the last run's own closing line."""
    end = [r for r in world.logs.records if r.getMessage() == "sync_run.end"][-1]
    return end.levelname, log_record_fields(end)


async def walk_state(world, p):  # noqa: ANN201
    return await read_walk(world.connector.record_sync_point, p.id)


@pytest.fixture(autouse=True)
def _small_saves(monkeypatch) -> None:
    monkeypatch.setenv("GITLAB_WALK_SAVE_PAGES", "1")


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_killed_api_walk_continues_where_it_stopped(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    state = await walk_state(world, p)
    assert state is not None and state.source == "api" and 0 < state.page < 7, "the walk saved where it stood"
    assert state.virgin and state.cursor

    await world.restart()
    asked = record_walk_requests(world)
    await world.sync(index=False)
    assert asked[0][0] == state.cursor, "the first page asked for is the saved one"
    assert len(asked) < 7, "the pages before it were not read again"
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p), "no file lost"
    assert max(stored.values()) == 1, "no file twice"
    assert await walk_state(world, p) is None, "a finished walk leaves no position"
    assert (await world.checkpoint(f"{p.id}-code-repository"))["last_commit_sha"] == p.branches[p.default_branch]


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_continued_api_walk_runs_at_its_own_commit_and_then_follows_the_head(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    old_head = p.branches[p.default_branch]
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)

    # The branch moves while the walk is open: a file changes, one goes, one is new.
    gl.commit(p, {"d0/f00000.py": "edited = 1\n", "d1/f00001.py": None, "fresh/new.py": "new = 1\n"})
    await world.restart()
    asked = record_walk_requests(world)
    await world.sync(index=False)
    assert asked and all(commit == old_head for _, commit in asked), "the walk continued at the commit it began at"
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p), "the changes since that commit were applied after it"
    assert blob(p, "d1/f00001.py") not in stored and blob(p, "fresh/new.py") in stored
    assert max(stored.values()) == 1
    assert (await world.checkpoint(f"{p.id}-code-repository"))["last_commit_sha"] == p.branches[p.default_branch]


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_platform_full_sync_does_not_lose_the_position(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    saved = await walk_state(world, p)
    assert saved is not None

    await world.restart()
    asked = record_walk_requests(world)
    await world.sync(full=True, index=False)  # deletes the connector's sync points: the code checkpoint, not the keep-point
    assert asked[0][0] == saved.cursor
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p) and max(stored.values()) == 1


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_walk_commit_gitlab_no_longer_has_restarts_the_walk(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    old_head = p.branches[p.default_branch]
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    gl.commit(p, {"d0/f00000.py": "edited = 1\n"})
    del p.commits[old_head]  # a force push and GitLab's housekeeping: the walk's commit is gone

    assert await walk_state(world, p) is not None, "a position was open before the commit went"
    await world.restart()
    asked = record_walk_requests(world)
    await world.sync(index=False)
    assert any(cursor == "" and commit == p.branches[p.default_branch] for cursor, commit in asked), "walked again from the first page"
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p) and max(stored.values()) == 1
    assert await walk_state(world, p) is None


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_position_taken_under_other_rules_is_not_continued(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    kill_after_writes(world, 8)
    with pytest.raises(Killed):
        await world.sync(index=False)
    state = await walk_state(world, p)
    assert state is not None
    await save_walk(world.connector.record_sync_point, p.id, type(state)(**{**state.__dict__, "policy": "another-rule-set"}))

    await world.restart()
    asked = record_walk_requests(world)
    await world.sync(index=False)
    assert asked[0][0] == "", "walked from the first page"
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p) and max(stored.values()) == 1


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_the_api_walk_spends_at_most_its_share_of_calls_in_a_run(world, org, monkeypatch) -> None:
    monkeypatch.setenv("GITLAB_WALK_PAGES_PER_RUN", "3")
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    await world.start()
    runs, per_run = 0, []
    while True:
        asked = record_walk_requests(world)
        error = None
        try:
            await world.sync(index=False)
        except Exception as e:
            error = e
        per_run.append(len(asked))
        runs += 1
        if error is None or runs > 8:
            break
        assert "share" in str(error), "the run says it stopped for its share, and that the next sync continues"
    assert runs > 1 and max(per_run) <= 3 + 1, per_run  # one page is read ahead of the one being written
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p) and max(stored.values()) == 1
    assert await walk_state(world, p) is None


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_project_that_spent_its_time_leaves_the_others_their_turn(world, org, monkeypatch) -> None:
    gl = world.gl
    big = org["project"]
    small = gl.add_project(org["group"], "small", members={org["dev"]: 30}, files={"a.py": "a = 1\n", "b/c.py": "c = 1\n"})
    gl.commit(big, files(60))
    world.set_sync_filter("project_ids", [big.path_with_namespace, small.path_with_namespace])
    monkeypatch.setenv("GITLAB_CODE_BUDGET_SECONDS", "0.000001")  # spent by the first page
    await world.start()
    error = await world.sync(index=False, expect_error=True)
    assert "time share" in str(error)
    by_level = [(r.levelname, r.getMessage()) for r in world.logs.records]
    assert ("WARNING", f"GitLab sync paused: {error}") in by_level, "a planned stop is logged as a pause"
    assert run_end(world)[0] == "WARNING", "and not as an error"
    assert expected_blobs(world, small) <= set(await stored_blobs(world, small)), "the other project synced in the same run"
    partial = set(await stored_blobs(world, big))
    assert partial and partial < expected_blobs(world, big), "the big project stopped part-way"

    monkeypatch.delenv("GITLAB_CODE_BUDGET_SECONDS")
    await world.sync(index=False)
    stored = await stored_blobs(world, big)
    assert set(stored) == expected_blobs(world, big) and max(stored.values()) == 1


@pytest.mark.behaviour(graphql_tree_page_size=10)
async def test_a_pause_beside_a_real_problem_is_still_logged_as_an_error(world, org, monkeypatch) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(60))
    monkeypatch.setenv("GITLAB_CODE_BUDGET_SECONDS", "0.000001")
    await world.start()
    projects, real = world.connector.projects, world.connector.projects.sync_all_projects

    async def with_a_problem(*args, **kwargs):  # noqa: ANN202
        await real(*args, **kwargs)
        world.connector.note_sync_problem("something else could not be read")

    monkeypatch.setattr(projects, "sync_all_projects", with_a_problem)
    error = await world.sync(index=False, expect_error=True)
    assert "time share" in str(error) and "something else" in str(error)
    assert not [m for m in world.logs.messages() if m.startswith("GitLab sync paused")], "a pause that comes with a real problem is not told as a mere pause"
    level, end = run_end(world)
    assert level in ("WARNING", "ERROR") and end["outcome"] == "failure", "the run is reported as failed"
    assert "something else could not be read" in str(end["error_message"]), "and its line names the problem"


# ---------------------------------------------------------------------------------------------------------- git listing


@pytest.mark.git
async def test_a_killed_git_full_sync_continues_and_still_prunes_exactly(world, org, monkeypatch) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, files(1_300))
    await world.sync(index=False)
    gl.commit(p, {"d0/f00000.py": None, "d1/f00001.py": None, "extra/x.py": "x = 1\n"})
    await world.restart()
    kill_after_writes(world, 3)
    with pytest.raises(Killed):
        await world.sync(full=True, index=False)
    state = await walk_state(world, p)
    assert state is not None and state.source == "git" and state.page >= 1

    await world.restart()
    written: list[int] = []
    real = world.connector.repos._write_page

    async def counting(updates, *args, **kwargs):  # noqa: ANN202
        written.append(len(updates))
        return await real(updates, *args, **kwargs)

    world.connector.repos._write_page = counting
    await world.sync(index=False)
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p), "no file lost, and the two that GitLab dropped are gone"
    assert max(stored.values()) == 1
    assert blob(p, "d0/f00000.py") not in stored and blob(p, "extra/x.py") in stored
    assert sum(written) < 1_300, "the pages the first run wrote were not written again"
    assert await walk_state(world, p) is None


# ---------------------------------------------------------------------------------------------------------- batches


class StoreCalls:
    """What the connector asks of the data-entities processor and the store, by name. ``graph=True`` counts the graph provider's own
    calls too, which includes what the processor does per record inside one ``on_new_records`` (each is at least one round trip)."""

    def __init__(self, world, *, graph: bool = False) -> None:
        self.counts, self._undo = Counter(), []
        targets = [world.processor, *( [world.graph] if graph else [])]
        for obj in targets:
            for name in dir(obj):
                if name.startswith("_"):
                    continue
                fn = getattr(obj, name)
                if callable(fn) and _is_coroutine(fn):
                    self._undo.append((obj, name))
                    setattr(obj, name, self._wrap(f"{type(obj).__name__}.{name}", fn))
        real = world.store.transaction

        def transaction(*args, **kwargs):  # noqa: ANN202
            self.counts["store.transaction"] += 1
            return real(*args, **kwargs)

        self._undo.append((world.store, "transaction"))
        world.store.transaction = transaction

    def _wrap(self, name, fn):  # noqa: ANN202
        async def counted(*args, **kwargs):  # noqa: ANN202
            self.counts[name] += 1
            return await fn(*args, **kwargs)
        return counted

    @property
    def total(self) -> int:
        """Calls that read or write the store. ``skips_permission_writes`` is a licence flag answered without a store read."""
        return sum(n for name, n in self.counts.items() if not name.endswith(".skips_permission_writes"))

    def close(self) -> None:
        for obj, name in self._undo:
            with contextlib.suppress(AttributeError):
                delattr(obj, name)


def _is_coroutine(fn) -> bool:
    import inspect
    return inspect.iscoroutinefunction(fn)


PER_FILE_BOUND = 1  # the gate allows 2; the base build costs 4.25 (deletes) and 2.34 (adds in new folders)


async def _calls_for(world, org, before: dict[str, str], changes: dict[str, str | None]) -> tuple[float, StoreCalls]:
    gl, p = world.gl, org["project"]
    gl.commit(p, before)
    await world.sync(index=False)
    gl.commit(p, changes)
    calls = StoreCalls(world)
    try:
        await world.sync(index=False)
    finally:
        calls.close()
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p) and max(stored.values()) == 1
    return calls.total / len(changes), calls


@pytest.mark.git
async def test_a_push_that_deletes_a_thousand_files_costs_few_store_calls_per_file(world, org) -> None:
    """A delete-only push is the dearest per path before batching (a read and a delete each, plus the folder checks)."""
    before = files(1_200, dirs=40)
    per_file, calls = await _calls_for(world, org, before, dict.fromkeys(list(before)[:1_000]))
    assert per_file <= PER_FILE_BOUND, (per_file, calls.counts.most_common(8))


@pytest.mark.git
async def test_a_push_that_adds_a_thousand_files_in_new_folders_costs_few_store_calls_per_file(world, org) -> None:
    per_file, calls = await _calls_for(
        world, org, files(50), {f"n{i % 100}/m{i // 100}/x{i:05d}.py": f"x = {i}\n" for i in range(1_000)},
    )
    assert per_file <= PER_FILE_BOUND, (per_file, calls.counts.most_common(8))


@pytest.mark.git
async def test_the_chunk_size_is_what_bounds_the_calls(world, org, monkeypatch) -> None:
    """Negative control: with one path per chunk the same change costs far more than 2 calls per file."""
    monkeypatch.setattr(repos_module, "_DELTA_CHUNK", 1)
    gl, p = world.gl, org["project"]
    gl.commit(p, files(400))
    await world.sync(index=False)
    changes = dict.fromkeys(list(files(400))[:200]) | {f"new/n{i:04d}.py": "n = 1\n" for i in range(100)}
    gl.commit(p, changes)
    calls = StoreCalls(world)
    try:
        await world.sync(index=False)
    finally:
        calls.close()
    assert calls.total / len(changes) > 2, calls.counts.most_common(5)


@pytest.mark.git
# stress: backend-matrix deselects it (-m "not stress"), where a skip would fail the job; by hand: GITLAB_SIM_SCALE=1 pytest -m stress
@pytest.mark.stress
@pytest.mark.skipif(not os.environ.get("GITLAB_SIM_SCALE"), reason="manual 10,000-file timing run: set GITLAB_SIM_SCALE=1 (no CI job selects it)")
async def test_ten_thousand_files_at_once_cost_no_more_than_ten_pushes_of_a_thousand(world, org) -> None:
    """Records the time of one 10,000-file push against ten of 1,000 (about 8 minutes on glsim). A run by hand, not a gate: the
    walls match on the build without batching, which is why the call-count tests above carry the gate."""
    gl, p = world.gl, org["project"]
    base = files(10_000)
    gl.commit(p, base)
    await world.sync(index=False)

    started = time.monotonic()
    for step in range(10):
        gl.commit(p, dict.fromkeys(list(base)[step * 1000:(step + 1) * 1000], f"step{step} = 1\n"))
        await world.sync(index=False)
    in_tens = time.monotonic() - started

    gl.commit(p, dict.fromkeys(base, "all = 1\n"))
    started = time.monotonic()
    await world.sync(index=False)
    at_once = time.monotonic() - started
    print(f"SCALE at_once={at_once:.1f}s ten_pushes={in_tens:.1f}s ratio={at_once / in_tens:.2f}")
    assert at_once <= 2 * in_tens, (at_once, in_tens)
    stored = await stored_blobs(world, p)
    assert set(stored) == expected_blobs(world, p) and max(stored.values()) == 1
