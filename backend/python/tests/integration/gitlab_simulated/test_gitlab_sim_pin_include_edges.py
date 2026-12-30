"""Pinned revisions and Include paths on the simulated GitLab: annotated tags, unpinning under an Include, vendored folders and a crash,
each on both listing paths (git, and the API walk) where the path matters.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from app.connectors.sources.gitlab.repos import ReposSync

V1 = {"README.md": "# readme\n", "src/app.py": "print('v1')\n", "src/util/helpers.py": "def h():\n    return 1\n",
      "docs/guide.md": "# guide\n", "docs/private.md": "# private\n"}
BOTH = [pytest.param(True, marks=pytest.mark.git, id="git"), pytest.param(False, id="api")]


def blob(p, path: str) -> str:
    return f"/{p.path_with_namespace}/-/blob/HEAD/{path}"


async def code_ids(world) -> dict[str, str]:
    return {k: d["id"] for k, d in (await world.live_docs()).items() if "/-/blob/" in k}


def count_walks(monkeypatch) -> list[str]:
    walks: list[str] = []
    walk = ReposSync._full_walk

    async def counted(self, *args, **kw):  # noqa: ANN202
        walks.append(str(args[2]) if len(args) > 2 else "")
        return await walk(self, *args, **kw)

    monkeypatch.setattr(ReposSync, "_full_walk", counted)
    return walks


@pytest.mark.parametrize("via_git", BOTH)
async def test_an_annotated_tag_syncs_the_commit_it_peels_to(world, org, via_git) -> None:
    """GitLab names the tag object as an annotated tag's ``target`` and the peeled commit as its ``commit``: the commit is what is synced."""
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    gl.add_tag(p, "v1", annotated=True)
    gl.commit(p, {"src/new.py": "n = 1\n"})
    assert p.tag_objects["v1"] != p.tags["v1"], "the simulated tag object is not the commit"
    world.set_pin(p, "v1")
    await world.sync()
    assert (await world.diff()).clean()
    assert blob(p, "src/app.py") in await code_ids(world) and blob(p, "src/new.py") not in await code_ids(world)


@pytest.mark.parametrize("via_git", BOTH)
async def test_unpinning_under_an_include_that_the_branch_head_cannot_meet_removes_nothing(world, org, via_git) -> None:
    """The pinned tag has ``src/``, the branch head does not. Clearing the pin must be judged against the branch head: incomplete, nothing removed."""
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    gl.add_tag(p, "v1")
    gl.commit(p, {"src/app.py": None, "src/util/helpers.py": None})
    world.set_pin(p, "v1")
    world.set_include(p, "src/")
    await world.sync()
    assert (await world.diff()).clean()
    before = await code_ids(world)
    assert set(before) == {blob(p, "src/app.py"), blob(p, "src/util/helpers.py")}
    world.set_pin(p, None)
    err = await world.sync(expect_error=True)
    assert type(err).__name__ == "GitLabSyncIncompleteError", repr(err)
    assert "Include path 'src/' selects no file" in str(world.connector.sync_problems)
    assert await code_ids(world) == before, "nothing removed"


@pytest.mark.parametrize("via_git", BOTH)
async def test_an_include_of_a_vendored_folder_selects_nothing_until_gitattributes_forces_it_in(world, org, via_git) -> None:
    """The built-in vendored rules still apply under Include: an entry whose files they all drop selects no file; ``-linguist-vendored`` brings it in."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {**V1, "vendor/lib/a.py": "a = 1\n", "src/vendor/b.py": "b = 1\n"})
    await world.sync()
    before = await code_ids(world)
    world.set_include(p, "vendor/", "src/")
    err = await world.sync(expect_error=True)
    assert type(err).__name__ == "GitLabSyncIncompleteError", repr(err)
    assert "Include path 'vendor/' selects no file" in str(world.connector.sync_problems)
    assert await code_ids(world) == before, "nothing removed"
    gl.commit(p, {".gitattributes": "vendor/** -linguist-vendored\n"})
    world.pending_full_sync = True
    await world.sync()
    ids = set(await code_ids(world))
    assert blob(p, "vendor/lib/a.py") in ids and blob(p, "src/app.py") in ids and blob(p, "docs/guide.md") not in ids, sorted(ids)
    assert blob(p, "src/vendor/b.py") not in ids, "a vendored folder under an included one stays out"


@pytest.mark.git
async def test_a_crash_between_the_marker_and_the_checkpoint_is_healed_by_a_full_listing(world, org, monkeypatch) -> None:
    """The worker dies after a difference sync began writing the new commit's records: the next run lists the whole tree once and converges."""
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    gl.add_tag(p, "v1")
    gl.commit(p, {"src/app.py": "print('v2')\n", "src/new.py": "n = 1\n", "docs/guide.md": None})
    gl.add_tag(p, "v2")
    world.set_pin(p, "v1")
    await world.sync()
    real = ReposSync._sync_repo_incremental_git

    async def crashing(self, *a, **kw):  # noqa: ANN202
        raise asyncio.CancelledError

    monkeypatch.setattr(ReposSync, "_sync_repo_incremental_git", crashing)
    world.set_pin(p, "v2")
    with contextlib.suppress(BaseException):  # the worker's death, whatever form the harness gives it
        await world.sync()
    monkeypatch.setattr(ReposSync, "_sync_repo_incremental_git", real)
    walks = count_walks(monkeypatch)
    await world.sync()
    assert (await world.diff()).clean()
    assert len(walks) == 1, "the interrupted difference sync is followed by one full listing"
    assert blob(p, "src/new.py") in await code_ids(world) and blob(p, "docs/guide.md") not in await code_ids(world)


@pytest.mark.git
async def test_a_project_stopped_by_an_unreadable_exclude_is_not_read_at_the_pin_of_the_run_before(world, org) -> None:
    """The date backfill reads a pinned project's history only at the commit its own run synced. A later run that stops before the project is
    resolved (an Exclude entry that cannot be read) must not leave the earlier run's commit answering for it."""
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    gl.add_tag(p, "v1")
    world.set_pin(p, "v1")
    await world.sync()
    repos = world.connector.repos
    assert repos.ref_for_reads(p.id, p.path_with_namespace) == p.tags["v1"], "a synced pin is read at its commit"
    world.set_exclude("[z-a]/x")
    await world.sync(expect_error=True)
    assert "cannot be read" in str(world.connector.sync_problems)
    assert repos.ref_for_reads(p.id, p.path_with_namespace) is None, "never the commit of the run before, nor the moving branch"
