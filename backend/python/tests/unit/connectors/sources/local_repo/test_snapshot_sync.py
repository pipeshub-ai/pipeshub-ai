"""The Local Repository sync reading a snapshot of the manifest instead of the tree: the same records for the same repository, the lease checked before
anything is deleted, change detection by sha, and the object reader's checks."""

# ruff: noqa: ANN201, ANN202, ANN001, S101
from __future__ import annotations

import random
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_repo import store
from tests.unit.connectors.sources.local_folder.harness import FilterCollection, mod
from tests.unit.connectors.sources.local_repo.test_connector import KEY, connector, push, sha

PRE_SORT = [" lead.tmp", "#hash.tmp", "%pct.tmp", "(paren).tmp", "+plus.tmp", ",comma.tmp", "-dash.tmp", "!bang.tmp"]  # names that sort before ".gitignore"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org-1", "u1", KEY)
    repo.save_meta(name="shop")
    patcher = patch.object(mod, "load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection())))
    patcher.start()
    yield repo
    patcher.stop()


def summary(graph):
    return {k: (type(r).__name__, r.mime_type, r.size_in_bytes, getattr(r, "language", None)) for k, r in graph.records.items()}


async def sync(monkeypatch, snapshots: bool):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1" if snapshots else "0")
    c, graph = connector()
    await c.run_sync()
    return c, graph


def make_world(rng: random.Random) -> dict[str, str]:
    files: dict[str, str] = {}
    folders = ["", "src/", "src/deep/", "docs/", "build/", "out/tools/", "node_modules/x/", "third_party/lib/"]
    for i in range(rng.randint(12, 30)):
        folder = rng.choice(folders)
        name = rng.choice([f"m{i}.py", f"n{i}.md", f"d{i}.json", f"x{i}.min.js", f"y{i}.lock", f"z{i}.txt", rng.choice(PRE_SORT), f"w{i}.xml"])
        files[f"{folder}{name}"] = f"content {i} {rng.random()}\n"
    for folder in rng.sample(folders, 3):
        files[f"{folder}.gitignore"] = rng.choice(["*.tmp\n", "*.md\n!keep.md\n", "-gen/\n*.txt\n", "d*.json\n"])
    files["keep.md"] = "keep\n"
    return files


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
async def test_a_snapshot_sync_makes_the_records_a_tree_sync_makes_over_generated_repositories(world, monkeypatch, seed):
    rng = random.Random(seed)
    files = make_world(rng)
    push(world, **files)
    _, tree_graph = await sync(monkeypatch, False)
    _, snap_graph = await sync(monkeypatch, True)
    assert summary(snap_graph) == summary(tree_graph) and snap_graph.records
    # a second commit: replacements, deletions, a file that becomes a folder; both modes again
    paths = sorted(files)
    for victim in rng.sample(paths, 4):
        world.diff([], False, [victim])
    changed = {p: f"changed {p}\n" for p in rng.sample(paths, 5) if p not in ()}
    push(world, **changed)
    _, tree_graph2 = await sync(monkeypatch, False)
    _, snap_graph2 = await sync(monkeypatch, True)
    assert summary(snap_graph2) == summary(tree_graph2)


async def test_names_that_sort_before_gitignore_are_judged_by_it(world, monkeypatch):
    files = {"a/.gitignore": "*.tmp\n-gen/\n", **{f"a/{n}": "x\n" for n in PRE_SORT}, "a/-gen/inside.py": "x = 1\n", "a/keep.py": "k = 1\n"}
    push(world, **files)
    _, snap = await sync(monkeypatch, True)
    _, tree = await sync(monkeypatch, False)
    assert sorted(k for k in snap.records if not k.endswith("/")) == sorted(k for k in tree.records if not k.endswith("/"))
    assert not any(k.endswith(".tmp") for k in snap.records) and "a/-gen/inside.py" not in snap.records and "a/keep.py" in snap.records


async def test_a_second_snapshot_sync_of_an_unchanged_repository_indexes_nothing(world, monkeypatch):
    push(world, **{"a.py": "a = 1\n", "d/b.py": "b = 1\n", "n.md": "# n\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    first = len(graph.new_calls)
    await c.run_sync()
    assert len(graph.new_calls) == first  # nothing new was written the second time


async def test_two_files_that_swap_contents_with_equal_size_and_stamp_are_both_indexed_again(world, monkeypatch):
    push(world, **{"a.py": "a = 1\n", "b.py": "b = 2\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    before = {k: r.external_revision_id for k, r in graph.records.items() if k.endswith(".py")}
    push(world, **{"a.py": "a = 2\n", "b.py": "b = 1\n"})  # same sizes
    with world._db().tx() as conn:  # and the same stamp, as on a file system with coarse time
        conn.execute("UPDATE files SET mtime_ns = 1000 WHERE state = 0")
        conn.execute("UPDATE history SET mtime_ns = 1000")
    await c.run_sync()
    after = {k: r.external_revision_id for k, r in graph.records.items() if k.endswith(".py")}
    assert after["a.py"] == sha("a = 2\n") and after["b.py"] == sha("b = 1\n") and before != after


async def test_a_sync_that_lost_its_lease_deletes_nothing(world, monkeypatch):
    push(world, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    world.diff([], False, ["b.py"])
    world.commit()
    real = store.Repo.renew_lease
    monkeypatch.setattr(store.Repo, "renew_lease", lambda self, lease_id, seconds: False)  # the lease ran out before the delete
    with pytest.raises(scan.WalkFailed):
        await c.run_sync()
    assert graph.deleted == [] and "b.py" in graph.records  # a path absent from a snapshot that may be collected is not taken for a removed one
    monkeypatch.setattr(store.Repo, "renew_lease", real)
    await c.run_sync()
    assert graph.deleted == ["b.py"]  # a sync that holds its lease retires it


async def test_the_lease_check_is_what_stops_the_delete(world, monkeypatch):
    """Negative control: with the check removed, the same lost lease deletes the record."""
    push(world, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    world.diff([], False, ["b.py"])
    world.commit()
    monkeypatch.setattr(store.Repo, "renew_lease", lambda self, lease_id, seconds: False)

    async def no_check():
        return None

    monkeypatch.setattr(type(c), "_before_delete", lambda self: no_check())
    await c.run_sync()
    assert graph.deleted == ["b.py"]


async def test_the_sync_holds_a_lease_while_it_runs_and_lets_it_go_after(world, monkeypatch):
    push(world, **{"a.py": "a = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    seen = []
    real = type(c)._list_entries

    def spy(self, filters):
        with world._db().read() as conn:
            seen.append(conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0])
        return real(self, filters)

    monkeypatch.setattr(type(c), "_list_entries", spy)
    await c.run_sync()
    with world._db().read() as conn:
        assert seen == [1] and conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0] == 0


async def test_an_object_that_is_not_what_its_row_says_leaves_the_record_alone(world, monkeypatch):
    push(world, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    push(world, **{"b.py": "b = 22\n"})
    world._object(sha("b = 22\n")).write_text("short")  # damaged: not the size the row says
    await c.run_sync()
    assert graph.records["b.py"].external_revision_id == sha("b = 1\n") and graph.deleted == []  # kept as it was, not deleted, not replaced


async def test_content_is_read_from_the_object_of_the_row_outside_a_sync_too(world, monkeypatch):
    push(world, **{"a.py": "a = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    response = await c.stream_record(graph.records["a.py"])
    body = b"".join([chunk async for chunk in response.body_iterator])
    assert body == b"a = 1\n"


def test_the_object_reader_checks_what_it_opens(world):
    push(world, **{"a.py": "abc\n"})
    obj = world._object(sha("abc\n"))
    import os

    fd = world.open_object(sha("abc\n"), 4)
    assert os.read(fd, 10) == b"abc\n"
    os.close(fd)
    with pytest.raises(store.StoreError):
        world.open_object(sha("abc\n"), 5)  # the size is not the row's
    with pytest.raises(store.StoreError):
        world.open_object("not a sha")
    shard = obj.parent
    moved = shard.with_name("zz-moved")
    shard.rename(moved)
    shard.symlink_to(moved)  # a link in the place of the folder
    with pytest.raises(store.StoreError):
        world.open_object(sha("abc\n"), 4)
