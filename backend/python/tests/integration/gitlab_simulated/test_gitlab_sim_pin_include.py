"""Pinned revisions and Include paths against the simulated GitLab, listed through git.

A project pinned to a tag syncs that tree; moving the tag syncs only what changed; a tag deleted in GitLab leaves the run incomplete and every
record where it was. Include paths narrow the files on top of Exclude Paths and the built-in rules.
"""

from __future__ import annotations

import pytest

from app.connectors.core.registry.code_repo_canonical import (
    CanonicalisationError,
    canonicalise_entries,
)
from app.connectors.sources.gitlab.repos import ReposSync

pytestmark = pytest.mark.git

V1 = {"README.md": "# readme\n", "src/app.py": "print('v1')\n", "src/util/helpers.py": "def h():\n    return 1\n",
      "docs/guide.md": "# guide\n", "docs/private.md": "# private\n"}


def blob(p, path: str) -> str:
    return f"/{p.path_with_namespace}/-/blob/HEAD/{path}"


async def code_ids(world) -> dict[str, str]:
    return {k: d["id"] for k, d in (await world.live_docs()).items() if "/-/blob/" in k}


def listing_calls(world, since: int) -> list[str]:
    return [c.path for c in world.api_calls(since=since)
            if "/repository/tree" in c.path or c.operation == "tree" or c.path.endswith("/files/.gitattributes")]


def count_walks(monkeypatch) -> list[str]:
    walks: list[str] = []
    walk = ReposSync._full_walk  # a listing of the whole tree, checked by the include and exclude guard before anything is written

    async def counted(self, *args, **kw):  # noqa: ANN202
        walks.append(str(args[2]) if len(args) > 2 else "")
        return await walk(self, *args, **kw)

    monkeypatch.setattr(ReposSync, "_full_walk", counted)
    return walks


async def test_a_pinned_tag_syncs_that_tree_and_moving_it_syncs_only_the_difference(world, org, monkeypatch) -> None:
    """T1: the tag's tree, not the branch's; the tag moved syncs the delta (no walk, an untouched file's record is not written again)."""
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    gl.add_tag(p, "v1")
    v2 = gl.commit(p, {"src/app.py": "print('v2')\n", "src/new.py": "n = 1\n", "src/util/helpers.py": None})
    world.set_pin(p, "v1")
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == [], "git listed the pinned commit"
    assert (await world.diff()).clean()
    ids = await code_ids(world)
    assert blob(p, "src/util/helpers.py") in ids and blob(p, "src/new.py") not in ids
    assert await world.stream(blob(p, "src/app.py")) == b"print('v1')\n"
    readme = await world.typed(blob(p, "README.md"))

    walks = count_walks(monkeypatch)
    gl.add_tag(p, "v1", ref=v2.sha)  # the tag is moved by a forced push
    await world.sync()
    assert (await world.diff()).clean()
    assert walks == [], "a moved pin is a difference sync"
    ids = await code_ids(world)
    assert blob(p, "src/new.py") in ids and blob(p, "src/util/helpers.py") not in ids
    assert await world.stream(blob(p, "src/app.py")) == b"print('v2')\n"
    after = await world.typed(blob(p, "README.md"))
    assert (after.updated_at, after.version) == (readme.updated_at, readme.version)
    folder = await world.typed(f"/{p.path_with_namespace}/-/tree/HEAD/src")
    assert folder.weburl.endswith("/-/tree/v1/src")


async def test_pinning_then_unpinning_moves_between_the_pin_and_the_branch_by_difference(world, org, monkeypatch) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    gl.add_tag(p, "v1")
    gl.commit(p, {"src/new.py": "n = 1\n"})
    await world.sync()
    assert blob(p, "src/new.py") in await code_ids(world)
    walks = count_walks(monkeypatch)
    world.set_pin(p, "v1")
    await world.sync()
    assert (await world.diff()).clean() and blob(p, "src/new.py") not in await code_ids(world)
    world.set_pin(p, None)
    await world.sync()
    assert (await world.diff()).clean() and blob(p, "src/new.py") in await code_ids(world)
    assert walks == []


async def test_a_pinned_commit_must_be_on_the_branch_or_the_ref_named_with_it(world, org) -> None:
    gl, p = world.gl, org["project"]
    first = gl.commit(p, V1)
    gl.add_branch(p, "release")
    side = gl.commit(p, {"side.py": "s = 1\n"}, branch="release")
    gl.commit(p, {"src/new.py": "n = 1\n"})
    world.set_pin(p, first.sha)  # an ancestor of the default branch
    await world.sync()
    assert (await world.diff()).clean()
    # a commit only the release branch has is refused without `~release`, and every record stays
    before = await code_ids(world)
    world.set_pin(p, side.sha)
    err = await world.sync(expect_error=True)
    assert type(err).__name__ == "GitLabSyncIncompleteError", repr(err)
    assert "not an ancestor" in str(world.connector.sync_problems)
    assert await code_ids(world) == before
    world.set_pin(p, side.sha, ref="refs/heads/release")
    await world.sync()
    assert blob(p, "side.py") in await code_ids(world)


async def test_a_pinned_tag_deleted_in_gitlab_leaves_the_run_incomplete_and_prunes_nothing(world, org) -> None:
    """T3: the tag is gone. The run says so, every record is where it was, the checkpoint is not moved, and the branch is not read in its place."""
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    gl.add_tag(p, "v1")
    gl.commit(p, {"src/app.py": "print('v2')\n"})
    world.set_pin(p, "v1")
    await world.sync()
    before, readme = await code_ids(world), await world.typed(blob(p, "README.md"))
    gl.delete_tag(p, "v1")
    since = len(gl.calls)
    err = await world.sync(expect_error=True, full=True)  # even a full sync prunes nothing
    assert type(err).__name__ == "GitLabSyncIncompleteError", repr(err)
    assert "no tag 'v1'" in str(world.connector.sync_problems)
    assert await code_ids(world) == before
    assert await world.stream(blob(p, "src/app.py")) == b"print('v1')\n", "the branch's content did not replace the pin's"
    assert not [c for c in world.api_calls(since=since) if "/repository/branches/" in c.path]
    after = await world.typed(blob(p, "README.md"))
    assert (after.updated_at, after.version) == (readme.updated_at, readme.version)
    gl.add_tag(p, "v1")  # recreated (at the branch's head now): the next run applies it
    await world.sync(full=True)
    assert (await world.diff()).clean()
    assert await world.stream(blob(p, "src/app.py")) == b"print('v2')\n"


async def test_include_paths_with_exclude_paths_sync_the_files_both_allow(world, org) -> None:
    """T2: Include selects, Exclude still removes, the built-in rules still apply; widening or narrowing the list is a full resync."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {**V1, "src/gen/out.py": "g = 1\n", "src/node_modules/x/index.js": "x\n", "other/z.py": "z = 1\n"})
    world.set_include(p, "src/", "docs/*.md")
    world.set_exclude("src/gen/**", "docs/private.md")
    await world.sync()
    assert (await world.diff()).clean()
    ids = set(await code_ids(world))
    assert ids == {blob(p, f) for f in ("src/app.py", "src/util/helpers.py", "docs/guide.md")}
    world.set_include(p, "src/app.py")
    await world.sync()
    assert (await world.diff()).clean()
    assert set(await code_ids(world)) == {blob(p, "src/app.py")}
    world.set_include(p)
    await world.sync()
    assert (await world.diff()).clean()


async def test_an_include_that_selects_nothing_fails_the_project_and_removes_nothing(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    await world.sync()
    before = await code_ids(world)
    world.set_include(p, "typo/")
    err = await world.sync(expect_error=True)
    assert type(err).__name__ == "GitLabSyncIncompleteError", repr(err)
    assert "Include path 'typo/' selects no file" in str(world.connector.sync_problems)
    assert await code_ids(world) == before


async def test_a_pin_moved_under_an_include_is_checked_on_a_full_listing(world, org, monkeypatch) -> None:
    """A difference sync would delete the records of a commit that lacks the included path; the move is one guarded listing."""
    gl, p = world.gl, org["project"]
    gl.commit(p, V1)
    gl.add_tag(p, "v1")
    gl.commit(p, {"src/app.py": None, "src/util/helpers.py": None})
    gl.add_tag(p, "v2")
    world.set_include(p, "src/")
    world.set_pin(p, "v1")
    await world.sync()
    assert (await world.diff()).clean()
    before = await code_ids(world)
    assert before
    walks = count_walks(monkeypatch)
    world.set_pin(p, "v2")  # v2 has nothing under src/
    err = await world.sync(expect_error=True)
    assert type(err).__name__ == "GitLabSyncIncompleteError", repr(err)
    assert len(walks) == 1, "one guarded listing, not a difference sync"
    assert await code_ids(world) == before, "nothing was removed"


async def test_the_save_lookup_reads_the_simulated_project_through_the_api(world, org) -> None:
    """The entries an admin types are stored with the project's id and a qualified ref, found through GitLab's own answers."""
    gl, p = world.gl, org["project"]
    first = gl.commit(p, V1)
    gl.add_branch(p, "release/1.2")
    await world.start()
    values = {
        "pinned_revisions": {"operator": "in", "value": [f"{p.path_with_namespace}@{first.sha}~release/1.2"]},
        "include_paths": {"operator": "in", "value": [f"{p.path_with_namespace}:src/"]},
    }
    await canonicalise_entries(values, world.connector)
    assert values["pinned_revisions"]["value"] == [f"{p.path_with_namespace}#{p.id}@{first.sha}~refs/heads/release/1.2"]
    assert values["include_paths"]["value"] == [f"{p.path_with_namespace}#{p.id}:src/"]
    with pytest.raises(CanonicalisationError, match="not found"):
        await canonicalise_entries({"include_paths": {"operator": "in", "value": ["nobody/nothing:src/"]}}, world.connector)
    with pytest.raises(CanonicalisationError, match="is not a branch or tag"):
        await canonicalise_entries({"pinned_revisions": {"operator": "in", "value": [f"{p.path_with_namespace}@{first.sha}~nope"]}},
                                   world.connector)
