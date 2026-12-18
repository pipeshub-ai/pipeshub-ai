"""Include paths and the guards before a prune, end to end on real graph stores.

An include narrows what a repository keeps; changing the list prunes what it drops (records leave the graph and a
``deleteRecord`` event is sent, which is what removes a record's vectors); an include that selects nothing, or one
misspelt entry among good ones, never deletes and never advances the checkpoint; a repository emptied by the built-in
rules alone is pruned, not refused; an Exclude written without a trailing slash now excludes the files below it.
"""

from __future__ import annotations

import pytest

from tests.support.log_capture import assert_not_logged

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
BOTH_TRASH_MODES = True

FILES = {
    "README.md": "# widgets\n",
    "src/app.py": "print('hi')\n",
    "src/util/helpers.py": "h = 1\n",
    "docs/guide.md": "guide\n",
    "lib/core.py": "core = 1\n",
    "ios/src/x.py": "x = 1\n",
}


def _ids(repo, *paths: str) -> set[str]:
    return {f"/{repo.id}/blob/{p}" for p in paths}


async def _code(world) -> set[str]:
    return set(await world.by_type("CODE_FILE"))


@pytest.fixture
def repo(world, org):  # noqa: ANN201 - a fixture; its type is the simulator's repository
    r = org["repo"]
    org_repo = world.gh.commit(r, FILES)  # the standard repository, with a richer tree
    assert org_repo
    return r


async def test_only_included_paths_are_indexed_and_roots_are_anchored(world, repo) -> None:
    world.set_includes([f"{repo.full_name}:src/"])
    await world.sync()
    assert await _code(world) == _ids(repo, "src/app.py", "src/util/helpers.py")  # not ios/src
    assert await world.stream(f"/{repo.id}/blob/src/app.py") == b"print('hi')\n"
    assert (await world.checkpoint(f"{repo.id}-code-repository"))["included"] == ["src/"]
    # Folders: the included one and its children, never an unrelated one.
    folders = set(await world.by_type("FILE"))
    assert f"/{repo.id}/tree/src" in folders and f"/{repo.id}/tree/lib" not in folders and f"/{repo.id}/tree/ios" not in folders


async def test_changing_the_list_prunes_what_it_drops_and_sends_the_delete_events(world, repo) -> None:
    """the removed records leave the graph, and a deleteRecord event is sent for each, the message that makes
    the indexing side remove their vectors."""
    world.set_includes([f"{repo.full_name}:src/", f"{repo.full_name}:docs/"])
    await world.sync()
    assert await _code(world) == _ids(repo, "src/app.py", "src/util/helpers.py", "docs/guide.md")
    removed_ids = {(await world.record(f"/{repo.id}/blob/{p}")).id for p in ("docs/guide.md", "src/util/helpers.py")}
    mark = len(world.deleted_records())

    assert world.set_includes([f"{repo.full_name}:src/app.py"]) is False  # an include edit owes no full sync: the repository lists itself
    await world.sync()

    assert await _code(world) == _ids(repo, "src/app.py")
    diff = await world.diff(check_missing=False)  # files outside the include are meant to be absent
    assert diff.clean(), diff
    if world.soft_delete:
        # With the trash on the records are trashed, not deleted: the vectors go when the trash is purged.
        assert not removed_ids & {d.get("id") or d.get("_key") for d in (await world.live_docs()).values()}
    else:
        sent = {e["payload"]["recordId"] for e in world.deleted_records()[mark:]}
        assert removed_ids <= sent, (removed_ids, sent, [m.get("eventType") for _, m in world.producer.history][-8:])

    world.set_includes([f"{repo.full_name}:docs/"])  # widening back and moving: adds and removes
    await world.sync()
    assert await _code(world) == _ids(repo, "docs/guide.md")


async def test_an_include_that_matches_nothing_deletes_nothing_and_does_not_advance(world, repo) -> None:
    """a typo must not wipe the repository (REST mode used to delete everything) nor be remembered as success."""
    await world.sync()
    before = await _code(world)
    cp_before = await world.checkpoint(f"{repo.id}-code-repository")

    world.set_includes([f"{repo.full_name}:contnet/"])
    exc = await world.sync(expect_error=True)

    assert exc is not None
    assert "selects no file" in world.logs.text() and "contnet/" in world.logs.text()
    assert await _code(world) == before
    assert not world.deleted_records()
    assert (await world.checkpoint(f"{repo.id}-code-repository")).get("last_commit_sha") in (None, cp_before.get("last_commit_sha"))
    # Fixed: the repository now holds exactly what the entry selects.
    world.set_includes([f"{repo.full_name}:docs/"])
    await world.sync()
    assert await _code(world) == _ids(repo, "docs/guide.md")


async def test_one_misspelt_entry_among_good_ones_refuses_and_keeps_the_good_ones_subtree(world, repo) -> None:
    world.set_includes([f"{repo.full_name}:src/", f"{repo.full_name}:docs/"])
    await world.sync()
    before = await _code(world)
    world.set_includes([f"{repo.full_name}:src/", f"{repo.full_name}:dcos/"])  # docs/ -> dcos/ : the docs records would go

    exc = await world.sync(expect_error=True)

    assert exc is not None and "dcos/" in world.logs.text()
    assert await _code(world) == before
    assert not world.deleted_records()


async def test_a_refusal_is_remembered_and_not_re_listed(world, repo) -> None:
    world.set_includes([f"{repo.full_name}:nothing/"])
    await world.sync(expect_error=True)
    mark = len(world.gh.calls)
    await world.sync(expect_error=True)
    assert not [c for c in world.api_calls(since=mark) if "/git/trees/" in c.path], "the same commit under the same filters is not listed again"


async def test_a_repository_the_builtin_rules_alone_empty_does_not_fail_every_run(world, repo) -> None:
    """The guard blames only the admin's filters: when the built-in rules alone leave nothing (only lock files remain) the run
    is not refused. The pre-existing empty-walk valve then keeps the records (gap G-53); what must not happen is a refusal
    that repeats on every run."""
    await world.sync()
    assert await _code(world)
    world.gh.commit(repo, dict.fromkeys(FILES) | {"package-lock.json": "{}\n", "yarn.lock": "x\n"})
    world.set_excludes(["docs/"])  # an unrelated admin filter, so the guard is armed
    await world.sync()  # no error
    await world.sync()  # and again
    assert_not_logged(world.logs.records, "selects no file", "leave no file")


async def test_an_exclude_without_a_trailing_slash_excludes_the_files_below_it(world, repo) -> None:
    """The old matcher left the folder out but kept `lib/core.py`; git (and now the connector) leaves both out."""
    await world.sync()
    assert f"/{repo.id}/blob/lib/core.py" in await _code(world)
    world.set_excludes(["lib"])
    await world.sync()
    diff = await world.diff(check_missing=False)
    assert diff.clean(), diff
    assert f"/{repo.id}/blob/lib/core.py" not in await _code(world)
    assert f"/{repo.id}/tree/lib" not in await world.by_type("FILE")


def _tree_calls(world, repo, since: int) -> int:
    return len([c for c in world.api_calls(since=since) if f"/repos/{repo.full_name}/git/trees/" in c.path or f"/repositories/{repo.id}/git/trees/" in c.path])


@pytest.fixture
def other(world, org, repo):  # noqa: ANN201 - a second repository of the same org
    r = world.gh.add_repo(org["org"], "gadgets", files={"g/a.py": "a = 1\n", "h/b.py": "b = 1\n"})
    world.configure([repo, r])
    return r


async def test_editing_one_repositorys_include_lists_only_that_repository(world, repo, other) -> None:
    world.set_includes([f"{repo.full_name}:src/", f"{other.full_name}:g/"])
    await world.sync()
    assert await _code(world) == _ids(repo, "src/app.py", "src/util/helpers.py") | _ids(other, "g/a.py")
    mark = len(world.gh.calls)

    assert world.set_includes([f"{repo.full_name}:src/app.py", f"{other.full_name}:g/"]) is False
    await world.sync()

    assert await _code(world) == _ids(repo, "src/app.py") | _ids(other, "g/a.py")
    assert _tree_calls(world, repo, mark) > 0, "the repository whose entry changed was listed"
    assert _tree_calls(world, other, mark) == 0, "the one whose entries did not change was not"
    diff = await world.diff(check_missing=False)
    assert diff.clean(), diff


async def test_a_change_of_anything_else_still_lists_every_repository(world, repo, other) -> None:
    world.set_includes([f"{repo.full_name}:src/", f"{other.full_name}:g/"])
    await world.sync()
    mark = len(world.gh.calls)

    assert world.set_excludes(["*.md"]) is True  # an Exclude is the connector's: a full sync
    await world.sync()

    assert _tree_calls(world, repo, mark) > 0 and _tree_calls(world, other, mark) > 0


async def test_removing_a_repositorys_include_returns_it_to_its_whole_file_set(world, repo, other) -> None:
    world.set_includes([f"{repo.full_name}:src/", f"{other.full_name}:g/"])
    await world.sync()
    mark = len(world.gh.calls)

    assert world.set_includes([f"{other.full_name}:g/"]) is False
    await world.sync()

    whole = {p for p in FILES if p != "README.md" and not p.endswith(".md")}
    assert {r for r in await _code(world) if r.startswith(f"/{repo.id}/")} >= _ids(repo, *whole)
    assert _tree_calls(world, other, mark) == 0
    assert not (await world.checkpoint(f"{repo.id}-code-repository")).get("included")


async def test_a_run_cut_short_after_the_filters_were_saved_finds_the_change_again(world, repo, monkeypatch) -> None:
    from app.connectors.sources.github_teams.repos import ReposSync

    world.set_includes([f"{repo.full_name}:src/", f"{repo.full_name}:docs/"])
    await world.sync()
    world.set_includes([f"{repo.full_name}:src/app.py"])  # saved; the run that should apply it dies first
    real, calls = ReposSync._full_sync, []

    async def dying(self: ReposSync, *a: object, **k: object) -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the process stopped")
        return await real(self, *a, **k)

    monkeypatch.setattr(ReposSync, "_full_sync", dying)
    await world.sync(expect_error=True)
    assert (await world.checkpoint(f"{repo.id}-code-repository"))["included"] == ["src/", "docs/"]  # still the entries it was last listed under

    await world.sync()  # the next run, with nothing owed, lists again

    assert await _code(world) == _ids(repo, "src/app.py")
    assert (await world.checkpoint(f"{repo.id}-code-repository"))["included"] == ["src/app.py"]


def _stored_include(world) -> dict:
    return world.config["filters"]["sync"]["values"]["include_paths"]


@pytest.mark.parametrize("damage", ["operator_empty", "no_type", "operator_unknown"])
async def test_an_unreadable_stored_include_row_stops_the_run_and_never_widens_the_repository(world, repo, damage) -> None:
    """The entries are still stored; only their filter row is one a lenient read would skip, and a skipped row reads as removed entries."""
    world.set_includes([f"{repo.full_name}:src/"])
    await world.sync()
    narrowed = await _code(world)
    assert narrowed == _ids(repo, "src/app.py", "src/util/helpers.py")
    row = _stored_include(world)
    if damage == "operator_empty":
        row["operator"] = ""
    elif damage == "no_type":
        row.pop("type")
    else:
        row["operator"] = "contains"
    world.gh.commit(repo, {"src/app.py": "print('v2')\n"})      # the commit moves, as it does between runs

    exc = await world.sync(expect_error=True)

    assert exc is not None
    assert await _code(world) == narrowed, "the repository was widened"
    assert (await world.checkpoint(f"{repo.id}-code-repository"))["included"] == ["src/"]
