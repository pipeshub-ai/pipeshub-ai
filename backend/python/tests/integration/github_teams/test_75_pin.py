"""Pinned revisions end to end: the real connector, the real graph stores, a simulated GitHub with a real commit graph.

Covers the pin resolving to a commit, the repository staying exactly at it while the branch moves, moving a pin, the
containment proof (a commit that exists only in a fork, or was force-pushed away, is refused although GitHub's
``commits/{sha}`` answers for it), an interrupted difference sync followed by moving the pin back, refs outside a run,
and a connector with several repositories.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.github_teams.repos import ReposSync

if TYPE_CHECKING:
    from tests.integration.github_teams.sim.model import Repo

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
BOTH_TRASH_MODES = True


def _code(repo: Repo, *paths: str) -> set[str]:
    return {f"/{repo.id}/blob/{p}" for p in paths}


async def _code_ids(world) -> set[str]:
    return set(await world.by_type("CODE_FILE"))


def _history(gh, repo) -> dict[str, str]:
    """main: v1 (README, src/app.py) -> v2 (+ src/two.py) -> tip (+ src/three.py, app.py changed)."""
    v1 = repo.head().sha
    gh.tag(repo, "v1", v1)
    v2 = gh.commit(repo, {"src/two.py": "two = 2\n"}).sha
    gh.tag(repo, "v2", v2, annotated=True)
    tip = gh.commit(repo, {"src/three.py": "three = 3\n", "src/app.py": "print('tip')\n"}).sha
    return {"v1": v1, "v2": v2, "tip": tip}


async def test_a_tag_pin_syncs_the_tagged_tree_while_the_branch_moves_on(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    shas = _history(gh, repo)
    world.set_pins([f"{repo.full_name}@v1"])

    await world.sync()

    assert await _code_ids(world) == _code(repo, "README.md", "src/app.py")
    assert await world.stream(f"/{repo.id}/blob/src/app.py") == b"print('hi')\n"
    app = await world.typed(f"/{repo.id}/blob/src/app.py")
    assert app.commit_sha == shas["v1"]
    assert (await world.checkpoint(f"{repo.id}-code-repository"))["default_branch"] == "pin:v1"

    # The branch moves again: a pinned repository neither lists nor fetches anything.
    gh.commit(repo, {"src/four.py": "four = 4\n"})
    before = len(world.gh.calls)
    await world.sync()
    assert await _code_ids(world) == _code(repo, "README.md", "src/app.py")
    paths = [c.path for c in world.api_calls(since=before)]
    # Nothing listed or compared; the only file read is the repository's .gitattributes, which every run reads.
    assert not any("/git/trees/" in p or "/compare/" in p for p in paths), paths
    assert {p for p in paths if "/contents/" in p} <= {f"/repos/{repo.full_name}/contents/.gitattributes"}, paths


async def test_moving_the_pin_syncs_only_the_difference_and_links_never_name_the_branch(world, org, monkeypatch) -> None:
    gh, repo = world.gh, org["repo"]
    shas = _history(gh, repo)
    world.set_pins([f"{repo.full_name}@v1"])
    await world.sync()
    readme = await world.record(f"/{repo.id}/blob/README.md")
    walks: list[str] = []
    walk = ReposSync._full_sync

    async def counted(self, *args: object) -> bool:
        walks.append(args[1])
        return await walk(self, *args)

    monkeypatch.setattr(ReposSync, "_full_sync", counted)
    world.set_pins([f"{repo.full_name}@v2"])  # an annotated tag: peeled to its commit
    await world.sync()

    assert walks == []  # a pin edit is no resync: the difference between the two commits
    assert await _code_ids(world) == _code(repo, "README.md", "src/app.py", "src/two.py")
    after = await world.record(f"/{repo.id}/blob/README.md")
    assert (after.updated_at, after.version) == (readme.updated_at, readme.version)  # unchanged file not rewritten
    two = await world.record(f"/{repo.id}/blob/src/two.py")
    assert two.weburl == f"https://github.com/{repo.full_name}/blob/{shas['v2']}/src/two.py"
    folder = (await world.by_type("FILE"))[f"/{repo.id}/tree/src"]
    # The folder record was written under v1 and is not rewritten (no change to the folder itself): its link is still a
    # permanent link to a pinned commit, never the moving branch.
    assert folder["webUrl"] in {f"https://github.com/{repo.full_name}/tree/{shas[k]}/src" for k in ("v1", "v2")}

    world.set_pins(None)  # back to the branch
    await world.sync()
    assert await _code_ids(world) == _code(repo, "README.md", "src/app.py", "src/two.py", "src/three.py")


async def test_a_tag_moved_upstream_is_followed_and_a_deleted_tag_fails_closed(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    shas = _history(gh, repo)
    world.set_pins([f"{repo.full_name}@v1"])
    await world.sync()
    gh.tag(repo, "v1", shas["v2"])  # the tag is re-pointed
    await world.sync()
    assert await _code_ids(world) == _code(repo, "README.md", "src/app.py", "src/two.py")

    del repo.tags["v1"]
    exc = await world.sync(expect_error=True)
    assert "sync did not complete" in str(exc)
    assert "no tag 'v1'" in world.logs.text()
    assert await _code_ids(world) == _code(repo, "README.md", "src/app.py", "src/two.py")  # records kept


async def test_a_commit_pin_is_accepted_only_when_it_is_an_ancestor_of_the_branch(world, org) -> None:
    """The simulator, like GitHub (live spike), answers ``commits/{sha}`` for a commit that only a fork holds and for a
    force-pushed-away one, and ``compare`` calls both ``behind`` the tip. Only the ancestor is accepted."""
    gh, repo = world.gh, org["repo"]
    shas = _history(gh, repo)
    fork_only = gh.orphan_commit(repo, {"src/stolen.py": "secret = 1\n"}, "fork commit", parent=shas["tip"]).sha
    pushed_away = gh.orphan_commit(repo, {"src/gone.py": "gone = 1\n"}, "force-pushed away", parent=shas["tip"]).sha
    await world.sync()  # branch mode first: the tip's tree
    tip_ids = await _code_ids(world)

    for label, sha in (("fork-only", fork_only), ("force-pushed", pushed_away)):
        world.set_pins([f"{repo.full_name}@{sha}"])
        mark = len(world.gh.calls)
        logged = len(world.logs.records)  # this attempt's records only: the other pin's refusal must not satisfy it
        exc = await world.sync(expect_error=True)
        assert "sync did not complete" in str(exc), label
        assert any("not an ancestor" in r.getMessage() for r in world.logs.records[logged:]), label
        served = [c for c in world.api_calls(since=mark) if c.path.endswith(f"/commits/{sha}")]
        assert served and all(c.status == 200 for c in served), f"{label}: the commit endpoint answers for it, so only the proof refuses it"
        assert await _code_ids(world) == tip_ids, label  # nothing indexed from it, nothing removed

    world.set_pins([f"{repo.full_name}@{shas['v1']}"])  # an ancestor of main: accepted
    await world.sync()
    assert await _code_ids(world) == _code(repo, "README.md", "src/app.py")
    assert (await world.checkpoint(f"{repo.id}-code-repository"))["last_commit_sha"] == shas["v1"]


async def test_a_commit_on_another_branch_needs_that_branch_named(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    _history(gh, repo)
    repo.branches["release/1"] = repo.branches["main"]
    release = gh.commit(repo, {"src/rel.py": "rel = 1\n"}, branch="release/1").sha
    world.set_pins([f"{repo.full_name}@{release}"])
    exc = await world.sync(expect_error=True)
    assert "not an ancestor" in world.logs.text() and exc is not None

    world.set_pins([f"{repo.full_name}@{release}~release/1"])
    await world.sync()
    assert "src/rel.py" in {k.split("/blob/")[1] for k in await _code_ids(world)}
    assert (await world.checkpoint(f"{repo.id}-pin-check"))["ref"] == "refs/heads/release/1"


async def test_a_branch_whose_name_starts_with_two_underscores_is_a_branch(world, org) -> None:
    """The simulated ``git/ref`` endpoint hid every ``heads/__*`` branch; only the scratch branch of ``orphan_commit`` is hidden (it removes it itself)."""
    gh, repo = world.gh, org["repo"]
    _history(gh, repo)
    repo.branches["__release"] = repo.branches["main"]
    release = gh.commit(repo, {"src/rel.py": "rel = 1\n"}, branch="__release").sha
    world.set_pins([f"{repo.full_name}@{release}~__release"])
    await world.sync()
    assert "src/rel.py" in {k.split("/blob/")[1] for k in await _code_ids(world)}
    assert (await world.checkpoint(f"{repo.id}-pin-check"))["ref"] == "refs/heads/__release"


async def test_moving_the_pin_to_a_commit_without_the_included_folder_refuses_and_deletes_nothing(world, org) -> None:
    """A pin edit keeps the checkpoint, and a difference sync has no "selects nothing" guard: it used to delete every record under the Include.
    Under path filters a moved pin takes a guarded full listing, which refuses, keeps the records and does not advance."""
    gh, repo = world.gh, org["repo"]
    v1 = repo.head().sha
    gh.tag(repo, "v1", v1)
    gh.commit(repo, {"src/app.py": None, "src/two.py": None, "lib/x.py": "x = 1\n"})  # v2 has no src/
    gh.tag(repo, "v2", repo.head().sha)
    world.set_includes([f"{repo.full_name}:src/"])
    world.set_pins([f"{repo.full_name}@v1"])
    await world.sync()
    before = await _code_ids(world)
    assert before == _code(repo, "src/app.py")

    world.set_pins([f"{repo.full_name}@v2"])
    exc = await world.sync(expect_error=True)

    assert exc is not None and "selects no file" in world.logs.text()
    assert await _code_ids(world) == before
    assert not world.deleted_records()
    assert (await world.checkpoint(f"{repo.id}-code-repository"))["default_branch"] == "pin:v1"


async def test_an_interrupted_difference_sync_is_repaired_when_the_pin_goes_back(world, org, monkeypatch) -> None:
    """the run toward B writes some records and dies; the pin is put back to A, the commit the checkpoint still says.
    Without the marker that run would say "unchanged" and leave a mixed index."""
    gh, repo = world.gh, org["repo"]
    _history(gh, repo)
    world.set_pins([f"{repo.full_name}@v1"])
    await world.sync()
    a_ids = await _code_ids(world)

    real_incremental = ReposSync._incremental_sync

    async def writes_then_dies(self, *args: object) -> bool:
        await real_incremental(self, *args)  # the records of B are written
        return False

    async def full_dies(self, *args: object) -> bool:
        return False

    with monkeypatch.context() as broken:
        broken.setattr(ReposSync, "_incremental_sync", writes_then_dies)
        broken.setattr(ReposSync, "_full_sync", full_dies)
        world.set_pins([f"{repo.full_name}@v2"])
        assert await world.sync(expect_error=True) is not None
    cp = await world.checkpoint(f"{repo.id}-code-repository")
    assert cp.get("applying_label") == "pin:v2", cp
    assert await _code_ids(world) != a_ids  # the index holds B's file under A's checkpoint

    world.set_pins([f"{repo.full_name}@v1"])
    await world.sync()

    assert await _code_ids(world) == a_ids
    assert not (await world.checkpoint(f"{repo.id}-code-repository")).get("applying")  # null or absent: both read as clean


async def test_a_stream_after_a_restart_and_a_filter_save_asks_for_the_pinned_commit(world, org) -> None:
    """saving changed filters runs the full-sync prep, which deletes every checkpoint. Until the next full sync,
    a stream (here of a file added by a difference sync, whose record has no size and is read through the Contents API)
    must ask for the pinned commit, never the moving branch."""
    gh, repo = world.gh, org["repo"]
    shas = _history(gh, repo)
    world.set_pins([f"{repo.full_name}@v1"])
    await world.sync()
    world.set_pins([f"{repo.full_name}@v2"])
    await world.sync()
    await world.restart()  # a new process: nothing remembered from the run
    await world.graph.delete_sync_points_by_connector_id(connector_id=world.connector_id)  # what the prep does

    mark = len(world.gh.calls)
    assert await world.stream(f"/{repo.id}/blob/src/two.py") == b"two = 2\n"
    asked = [c for c in world.api_calls(since=mark) if "/contents/src/two.py" in c.path]
    assert asked and all(c.query.get("ref") == shas["v2"] for c in asked), [c.query for c in asked]


async def test_a_connector_with_several_repositories_pins_only_the_one_that_names_one(world, org) -> None:
    """one repository pinned to a tag, one pinned to a commit, one following its branch; a pin that cannot be applied
    fails only its own repository."""
    gh = world.gh
    first = org["repo"]
    second = gh.add_repo(org["org"], "gadgets", files={"g.py": "g = 1\n"})
    third = gh.add_repo(org["org"], "plain", files={"p.py": "p = 1\n"})
    first_shas = _history(gh, first)
    second_v1 = second.head().sha
    gh.commit(second, {"g2.py": "g2 = 2\n"})
    gh.commit(third, {"p2.py": "p2 = 2\n"})
    world.configure([first, second, third])
    world.set_pins([f"{first.full_name}@v1", f"{second.full_name}@{second_v1}"])

    await world.sync()

    ids = await _code_ids(world)
    assert ids >= _code(first, "README.md", "src/app.py") and f"/{first.id}/blob/src/two.py" not in ids
    assert ids >= _code(second, "g.py") and f"/{second.id}/blob/g2.py" not in ids
    assert ids >= _code(third, "p.py", "p2.py")  # no entry: the branch head
    assert (await world.checkpoint(f"{first.id}-code-repository"))["last_commit_sha"] == first_shas["v1"]

    world.set_pins([f"{first.full_name}@v1", f"{second.full_name}@nope", f"{third.full_name}@{second_v1}"])
    exc = await world.sync(expect_error=True)
    assert exc is not None
    assert (await world.checkpoint(f"{first.id}-code-repository"))["last_commit_sha"] == first_shas["v1"]
    assert f"/{second.id}/blob/g.py" in await _code_ids(world)  # records of the failing repositories kept


async def test_a_pin_follows_a_renamed_repository_by_id(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    shas = _history(gh, repo)
    world.set_pins([f"{repo.full_name}#{repo.id}@v1"])
    await world.sync()
    repo.old_names.append(repo.full_name)
    repo.name = "widgets-renamed"
    gh.commit(repo, {"src/after_rename.py": "x = 1\n"})
    await world.sync()
    assert (await world.checkpoint(f"{repo.id}-code-repository"))["last_commit_sha"] == shas["v1"]
    assert f"/{repo.id}/blob/src/after_rename.py" not in await _code_ids(world)
