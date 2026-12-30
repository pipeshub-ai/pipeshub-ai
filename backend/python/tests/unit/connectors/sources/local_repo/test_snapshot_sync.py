"""The Local Repository sync reading a snapshot of the manifest instead of the tree: the same records for the same repository, the lease checked before
anything is deleted, change detection by sha, and the object reader's checks."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import random
import shutil
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_repo import snapshot_walk, store
from app.connectors.sources.local_repo.connector import (
    REPOSITORY_REMOVED,
    LocalRepoConnector,
)
from app.utils.error_class import classify_error
from tests.support.descriptors import open_under
from tests.support.eventually import until
from tests.support.log_capture import assert_event_absent, failure_line, logged_line
from tests.support.read_while_held import returns_while_held
from tests.unit.connectors.sources.local_folder.harness import FilterCollection, mod
from tests.unit.connectors.sources.local_repo.test_connector import (
    KEY,
    connector,
    push,
    push_uncommitted,
    sha,
)
from tests.unit.connectors.sources.local_repo.test_store import commit_and_retire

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
    """One sync, with the mirror's own .gitignore turned on (a pushed repository's sync leaves it off, the client having applied it), so that the two
    walks are compared on the rules too."""
    real = LocalRepoConnector._load_config

    async def with_ignore_rules(self):
        await real(self)
        self.use_gitignore = True

    monkeypatch.setattr(LocalRepoConnector, "_load_config", with_ignore_rules)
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

    def spy(self, filters, skipped=None):
        with world._db().read() as conn:
            seen.append(conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0])
        return real(self, filters, skipped)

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


# ---- repairs after the first review -----------------------------------------------------------------------------------------------------------------
RULE_LINES = ["node_modules/", "*.lock", "*.png", ".DS_Store", "build/", "/vendor/", "/coverage/", "*.min.js", "docs/", "*.so/", "tmp", "/top.log", "a/b",
              "!keep.lock", "!docs/*.png", "*.[ch]", "a/**/c", "*/x", "?.tmp", "-gen/", "out/*.o"]
NAMES = ["src", "lib", "a", "b", "c", "x", "node_modules", "build", "docs", "keep.lock", "y.lock", "z.png", "t.min.js", "tmp", "vendor", "top.log", "q.c", "?.tmp",
         "-gen", "out", "m.o", ".DS_Store", "plain.py"]


@pytest.mark.parametrize("seed", [11, 22, 33, "fresh"])  # "fresh" is a new seed on every run, printed; a literal id keeps pytest-xdist workers in agreement
def test_the_compiled_decision_equals_the_stack_for_stacks_with_plain_and_general_layers(seed):
    """Plain layers from sets, general ones (a pushed .gitignore with negations and globs) by the matcher: the same verdict as ``IgnoreStack.ignored``."""
    seed = int.from_bytes(os.urandom(3), "big") if seed == "fresh" else seed
    print("seed", seed)
    rng = random.Random(seed)
    for _ in range(40):
        stack = scan.IgnoreStack()
        for _layer in range(rng.randint(1, 4)):
            lines = rng.sample(RULE_LINES, rng.randint(1, 6))
            base = rng.choice(["", "", "a", "a/b"])
            stack = stack.extended(base, scan.parse_ignore(lines))
        stack = stack.extended("", scan.parse_ignore(rng.sample(RULE_LINES, rng.randint(0, 3))))  # the user's patterns last
        compiled = snapshot_walk._Compiled(stack.layers, {})
        for _p in range(150):
            path = "/".join(rng.choice(NAMES) for _ in range(rng.randint(1, 5)))
            for is_dir in (False, True):
                assert compiled.ignored(path, is_dir) == stack.ignored(path, is_dir), (path, is_dir, [(b, len(r)) for b, r in stack.layers])


async def test_a_damaged_object_of_the_right_size_is_never_indexed_as_the_rows_bytes_and_is_made_again(world, monkeypatch):
    push(world, **{"a.py": "x = 1\n", "b.py": "y = 2\n"})
    obj = world._object(sha("x = 1\n"))
    obj.unlink()
    obj.write_text("x = 9\n")  # same size, other bytes
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    assert "a.py" not in graph.records and "b.py" in graph.records  # not created from bytes that are not the row's
    assert not obj.exists()  # the object was taken away, so it is not read again
    world.repair_objects()  # the repair pass makes it again from the tree file, after checking its sha
    assert obj.read_text() == "x = 1\n"
    await c.run_sync()
    assert graph.records["a.py"].external_revision_id.startswith(sha("x = 1\n"))  # a repaired file's record is sent with a revision that is new


def test_damaged_ignore_rules_of_the_right_size_are_never_read_as_the_rows_bytes_and_are_made_again(world):
    """A pushed repository's sync does not apply the mirror's .gitignore today; the reader still checks what it reads, so a setting that turns it on
    cannot make ignore rules out of bytes that are not the row's."""
    push(world, **{".gitignore": "zz.tmp\n", "sub/.gitignore": "yy.tmp\n", "a.py": "x = 1\n"})
    g = world.generation()
    reader = LocalRepoConnector._read_ignore_file
    assert reader(world, g, "") == "zz.tmp\n" and reader(world, g, "sub") == "yy.tmp\n" and reader(world, g, "other") is None
    obj = world._object(sha("zz.tmp\n"))
    obj.unlink()
    obj.write_text("*.py\n#\n")  # same size, other bytes: it would hide every tracked file
    with pytest.raises(scan.WalkFailed):
        reader(world, g, "")
    assert not obj.exists()  # taken away, so it is not read again
    world.repair_objects()  # made again from the tree file after its sha is checked
    assert reader(world, g, "") == "zz.tmp\n"


async def test_a_damaged_object_is_not_served_to_the_indexer(world, monkeypatch):
    push(world, **{"a.py": "x = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    obj = world._object(sha("x = 1\n"))
    obj.unlink()
    obj.write_text("x = 9\n")
    response = await c.stream_record(graph.records["a.py"])
    served = []
    with pytest.raises(scan.PathRefused):
        async for chunk in response.body_iterator:  # the read fails at the end of the file, before the last chunk is handed over
            served.append(chunk)  # noqa: PERF401 - what was served before the refusal is kept
    assert served == [] and not obj.exists()  # a file of one chunk: not a byte of the damaged object went out, and the object is taken away


async def test_a_large_damaged_object_fails_its_read_at_the_end_whatever_its_size(world, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_FILE_BYTES", str(40 * 1024 * 1024))
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    big = ("0123456789abcdef" * 64 + "\n") * 1050 * 17  # about 17.5 MiB, over what a fixed limit would have verified
    repo = store.Repo("org-1", "u1", KEY)
    repo.store([{"path": "data.csv", "sha256": sha(big), "content": big}])
    repo.commit()
    c, graph = connector(extra_sync={"max_file_size_mb": 64})
    await c.run_sync()
    assert "data.csv" in graph.records and len(big) > 16 * 1024 * 1024
    obj = repo._object(sha(big))
    data = bytearray(obj.read_bytes())
    data[len(data) // 2] ^= 0x01  # one flipped bit, same size
    obj.write_bytes(bytes(data))
    response = await c.stream_record(graph.records["data.csv"])
    got = 0
    with pytest.raises(scan.PathRefused):
        async for chunk in response.body_iterator:
            got += len(chunk)
    assert 0 < got < len(big) and not obj.exists()  # earlier chunks went out; the read fails before the last one, and the object is taken away
    intact = ("x" * 100 + "\n") * 3000
    repo.store([{"path": "ok.csv", "sha256": sha(intact), "content": intact}])
    repo.commit()
    await c.run_sync()
    ok = await c.stream_record(graph.records["ok.csv"])
    assert b"".join([chunk async for chunk in ok.body_iterator]) == intact.encode()  # an intact file is served whole


def test_an_object_that_is_a_fifo_does_not_block_the_open(world):
    push(world, **{"a.py": "abc\n"})
    obj = world._object(sha("abc\n"))
    obj.unlink()
    os.mkfifo(obj)
    with pytest.raises(store.StoreError):  # the open returns (refused) without waiting for a writer to open the other end
        returns_while_held(lambda: world.open_object(sha("abc\n"), 4), lambda: os.close(os.open(obj, os.O_WRONLY)))


async def test_a_lost_lease_records_its_gap_so_the_next_lease_is_longer(world, monkeypatch):
    push(world, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    world.diff([], False, ["b.py"])
    world.commit()
    first = world.lease_seconds()
    monkeypatch.setattr(store.Repo, "renew_lease", lambda self, lease_id, seconds: False)
    real_take = type(c)._take_lease

    async def take(self):
        await real_take(self)
        self._lease["ok_at"] -= 500  # the last renewal that got through is 500 s old when the delete checks
    monkeypatch.setattr(type(c), "_take_lease", take)
    with pytest.raises(scan.WalkFailed):
        await c.run_sync()
    assert world.lease_seconds() >= max(first, 1000)  # twice the gap it was lost in


async def test_a_snapshot_sync_applies_the_rules_of_the_generation_it_leases_not_of_the_tree_pinned_before_it(world, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    push(world, **{".gitattributes": "*.gen linguist-generated\n", "a.gen": "x = 1\n", "b.py": "y = 1\n"})
    c, graph = connector()
    real_take = type(c)._take_lease

    async def take(self):
        push(world, **{".gitattributes": "# no rules\n"})  # lands after the tree was pinned and before the lease: the rule is gone, the file is still there
        await real_take(self)

    monkeypatch.setattr(type(c), "_take_lease", take)
    await c.run_sync()
    assert "a.gen" in graph.records  # the listing is the new generation's, so the exclusion is its rules', not the old ones

# ---- the tree-seam tests of test_connector.py, in snapshot mode ------------------------------------------------------------------------------
async def test_a_snapshot_sync_reads_one_generation_while_a_commit_lands(world, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    from tests.unit.connectors.sources.local_repo.test_connector import push_uncommitted

    push(world, **{"a.py": "v = 1\n", "b.py": "w = 1\n", "c.py": "z = 1\n"})
    push_uncommitted(world, **{"a.py": "v = 2\n", "d.py": "n = 1\n"})
    c, graph = connector()
    real = snapshot_walk.entries
    landed = []

    def entries(*a, **k):
        for i, entry in enumerate(real(*a, **k)):
            yield entry
            if i == 0:
                landed.append(world.commit())

    with patch.object(snapshot_walk, "entries", entries):
        await c.run_sync()
    assert landed and sorted(r for r in graph.records if r.endswith(".py")) == ["a.py", "b.py", "c.py"]
    assert graph.records["a.py"].external_revision_id == sha("v = 1\n")
    await c.run_sync()
    assert graph.records["a.py"].external_revision_id == sha("v = 2\n") and "d.py" in graph.records


async def test_a_snapshot_full_sync_keeps_the_links_of_a_committed_file_it_could_not_read(world, monkeypatch):
    from tests.unit.connectors.sources.local_folder.harness import full_sync_unlinks

    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    push(world, **{"src/app.py": "def run():\n    return 1\n", "lib/util.py": "u = 1\n", "gone.py": "g = 1\n"})
    c, graph = connector()
    await c.run_sync()
    assert set(graph.records) == {"src", "src/app.py", "lib", "lib/util.py", "gone.py"}
    world.diff([], False, ["gone.py"])
    world.commit()
    util_sha = world.manifest()["lib/util.py"][0]
    real = store.Repo.open_object

    def flaky(self, s, size=None):
        if s == util_sha:
            raise store.StoreError("object_missing")
        return real(self, s, size)

    with patch.object(store.Repo, "open_object", flaky):
        unlinked = await full_sync_unlinks(c, graph)
    assert "gone.py" in graph.deleted and "gone.py" not in graph.records
    assert unlinked & {"lib", "lib/util.py"} == set()  # committed and still stored: unreadable this run is not gone


def test_a_damage_report_does_not_take_away_an_object_that_a_valid_upload_has_replaced_it_with(world):
    push(world, **{"a.py": "x = 1\n"})
    world.report_damaged_object(sha("x = 1\n"))  # a reader's report about the file it opened earlier: the object at this path is whole now
    assert world._object(sha("x = 1\n")).read_text() == "x = 1\n"


def test_the_resend_request_of_a_repaired_object_is_recorded_before_the_object_is_made(world, monkeypatch):
    push(world, **{"a.py": "x = 1\n"})
    world._object(sha("x = 1\n")).unlink()  # a committed row whose object is gone: repaired from the tree file
    seen = []
    real = os.link

    def link(src, dst, *a, **k):
        with world._db().read() as conn:
            seen.append(conn.execute("SELECT COUNT(*) FROM resend WHERE path = 'a.py'").fetchone()[0])
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", link)
    assert world.repair_objects() == 1
    assert seen == [1]  # a failure after the object was made would otherwise lose the request: the next pass sees an intact object and skips it


async def test_a_repair_that_cannot_be_done_keeps_the_path_and_its_record_and_asks_the_client_for_the_bytes(world, monkeypatch):
    push(world, **{"a.py": "x = 1\n", "b.py": "y = 2\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    world._object(sha("x = 1\n"))
    (world.current_tree() / "a.py").write_text("x = 9\n")  # damaged in place: the tree file shares the object's inode, so there is no intact source
    world.report_damaged_object(sha("x = 1\n"))  # what a read that found the object damaged does
    world.repair_objects()
    assert sorted(p for p, *_ in world.snapshot_entries(world.generation())) == ["a.py", "b.py"]  # still in the generation
    await c.run_sync()
    assert "a.py" in graph.records and "a.py" not in graph.deleted  # its record is kept, not retired
    d = world.diff([{"path": "a.py", "sha256": sha("x = 1\n"), "size": 6}], False, [])
    assert d.upload == ["a.py"]  # and the client is asked for it again
    push(world, **{"a.py": "x = 1\n"})
    assert world.snapshot_row(world.generation(), "a.py")[0] == sha("x = 1\n") and world._object(sha("x = 1\n")).read_text() == "x = 1\n"
    assert "a.py" in world.resend_paths()  # the record may have been truncated or failed: it is sent again once the client's bytes are in
    await c.run_sync()
    assert graph.records["a.py"].external_revision_id.startswith(sha("x = 1\n")) and "+" in graph.records["a.py"].external_revision_id
    assert world.resend_paths() == set()


async def test_a_repaired_object_makes_the_next_sync_send_its_record_again(world, monkeypatch):
    push(world, **{"a.py": "x = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    first = graph.records["a.py"].external_revision_id
    world._object(sha("x = 1\n")).unlink()
    assert world.repair_objects() == 1
    await c.run_sync()
    assert graph.records["a.py"].external_revision_id != first and world.resend_paths() == set()  # sent again with a new revision, then forgotten
    count = len(graph.new_calls)
    await c.run_sync()
    assert len(graph.new_calls) == count  # and not again


async def test_the_verifier_and_its_hashing_run_off_the_event_loop(world, monkeypatch):
    import asyncio
    import threading

    push(world, **{"a.csv": "a,b\n" * 200000})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector(extra_sync={"max_file_size_mb": 64})
    await c.run_sync()
    seen = set()
    loop_thread = threading.get_ident()
    import hashlib

    real = hashlib.sha256

    class Spy:
        def __init__(self) -> None:
            self.h = real()

        def update(self, b):
            seen.add(threading.get_ident())
            self.h.update(b)

        def hexdigest(self):
            return self.h.hexdigest()

    monkeypatch.setattr("app.connectors.sources.local_repo.connector.hashlib", type("H", (), {"sha256": staticmethod(Spy)}))
    response = await c.stream_record(graph.records["a.csv"])
    async for _ in response.body_iterator:
        pass
    assert seen and loop_thread not in seen and asyncio.get_running_loop()
    assert response.headers["X-Content-SHA256"] == sha("a,b\n" * 200000) and response.headers["Content-Length"] == str(len("a,b\n" * 200000))


def test_open_object_closes_its_descriptor_when_the_repository_goes_before_the_device_check(world, monkeypatch):
    push_uncommitted(world, **{"a.py": "abc\n"})
    commit_and_retire(world)  # the build's worker has files of the repository open until it ends, after ``commit`` returns
    before = open_under(world.dir)
    real, objects = os.stat, str(world.objects)

    def gone(path, *args, **kwargs):
        if str(path) == objects:
            raise FileNotFoundError(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", gone)
    for _ in range(20):
        with pytest.raises(store.StoreError):
            world.open_object(sha("abc\n"), 4)
    monkeypatch.undo()
    assert open_under(world.dir) == before


def test_a_repository_removed_mid_sync_is_not_made_again_by_its_lease_or_its_bookkeeping(world):
    push(world, **{"a.py": "abc\n"})
    lease_id, _g = world.pin_lease(60)
    world.destroy()
    assert world.renew_lease(lease_id, 60) is False
    world.release_lease(lease_id)
    world.note_lease_gap(5)
    world.note_sync_cost(1)
    assert not world.dir.exists(), sorted(p.name for p in world.dir.rglob("*"))


def test_a_lease_on_a_removed_repository_is_refused_and_leaves_nothing(world):
    push(world, **{"a.py": "abc\n"})
    world.destroy()
    with pytest.raises(FileNotFoundError):
        world.pin_lease(60)
    assert not world.dir.exists()


def test_a_lease_racing_the_removal_of_its_repository_never_brings_the_database_back(world, monkeypatch):
    """The removal is forced to land exactly between the lease's look at the database and its transaction (no timing involved): the transaction must
    find the database gone and refuse, not make a new one beside a repository that no longer exists."""
    from app.connectors.sources.local_repo.manifest_db import ManifestDB

    push(world, **{"a.py": "abc\n"})
    real = ManifestDB._begin

    def removal_lands_first(self):
        world.destroy()  # after pin_lease opened the database handle, before its transaction begins
        return real(self)

    monkeypatch.setattr(ManifestDB, "_begin", removal_lands_first)
    with pytest.raises(FileNotFoundError):
        world.pin_lease(60)
    assert not world.dir.exists(), sorted(p.name for p in world.dir.rglob("*"))


def test_a_lease_whose_database_files_were_unlinked_but_whose_folder_remains_does_not_make_a_new_database(world, monkeypatch):
    """A removal half way: the database and its log files are gone and the folder is still there. Here a handle that may create would quietly make a new,
    empty ``manifest.db``, so the check is on the files, not on the kind of error."""
    from app.connectors.sources.local_repo.manifest_db import ManifestDB

    push(world, **{"a.py": "abc\n"})
    real = ManifestDB._begin

    def database_unlinked_first(self):
        for suffix in ("", "-wal", "-shm"):
            (world.dir / f"manifest.db{suffix}").unlink(missing_ok=True)
        return real(self)

    monkeypatch.setattr(ManifestDB, "_begin", database_unlinked_first)
    with pytest.raises(FileNotFoundError):
        world.pin_lease(60)
    assert not (world.dir / "manifest.db").exists()  # no database came back beside the folder


async def test_a_resend_request_stays_when_its_file_could_not_be_read_this_run(world, monkeypatch):
    push(world, **{"a.py": "x = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    world._object(sha("x = 1\n")).unlink()
    assert world.repair_objects() == 1  # the object is made again, and the record must be sent again
    assert "a.py" in world.resend_paths()
    real = c._inspect

    def failing(entry):
        if entry.rel == "a.py":
            raise scan.PathRefused("cannot open: unreadable this time")
        return real(entry)

    monkeypatch.setattr(c, "_inspect", failing)
    await c.run_sync()
    assert "a.py" in world.resend_paths()  # the sync that could not read it did not forget the request
    monkeypatch.setattr(c, "_inspect", real)
    await c.run_sync()
    assert world.resend_paths() == set()  # sent again once it could be read


async def test_a_stream_opens_its_object_and_finishes_its_check_off_the_event_loop(world, monkeypatch):
    import threading

    push(world, **{"a.py": "x = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    loop_thread = threading.get_ident()
    seen = {}
    real_open, real_info = c._open_for_reading, c._stream_info

    def open_(rel):
        seen["open"] = threading.get_ident()
        return real_open(rel)

    def info(fd):
        verifier, headers = real_info(fd)
        real_finish = verifier.finish

        def finish():
            seen["finish"] = threading.get_ident()
            return real_finish()

        verifier.finish = finish
        return verifier, headers

    monkeypatch.setattr(c, "_open_for_reading", open_)
    monkeypatch.setattr(c, "_stream_info", info)
    response = await c.stream_record(graph.records["a.py"])
    assert b"".join([chunk async for chunk in response.body_iterator]) == b"x = 1\n"
    assert seen["open"] != loop_thread and seen["finish"] != loop_thread


def test_a_lease_does_not_wait_for_the_repository_lock_another_process_holds(world):
    import subprocess
    import sys

    from tests.support.read_while_held import returns_while_held

    push(world, **{"a.py": "abc\n"})
    holder = subprocess.Popen(
        [sys.executable, "-c", "import fcntl,os,sys\nfd=os.open(sys.argv[1],os.O_RDWR|os.O_CREAT)\nfcntl.flock(fd,fcntl.LOCK_EX)\nprint('held',flush=True)\nsys.stdin.readline()", str(world.dir / ".repo.lock")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"

        def release():
            holder.stdin.write("\n")
            holder.stdin.flush()

        lease_id, g = returns_while_held(lambda: world.pin_lease(60), release)
        assert lease_id >= 1 and g >= 0
    finally:
        holder.kill()
        holder.wait()


def test_a_database_that_goes_while_a_write_opens_is_a_missing_repository_not_an_io_error(world, monkeypatch):
    import sqlite3

    from app.connectors.sources.local_repo.manifest_db import ManifestDB

    push(world, **{"a.py": "abc\n"})
    db = world._db()

    def vanish(conn):
        world.destroy()
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(ManifestDB, "_count_objects", staticmethod(vanish))
    with pytest.raises(FileNotFoundError), db.tx():
        pass


async def test_a_resend_request_for_a_file_that_left_the_repository_is_forgotten(world, monkeypatch):
    push(world, **{"a.py": "x = 1\n", "b.py": "y = 2\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    world._object(sha("x = 1\n")).unlink()
    assert world.repair_objects() == 1 and "a.py" in world.resend_paths()
    world.diff([], False, ["a.py"])  # the file is removed before the sync that would have sent it again
    world.commit()
    await c.run_sync()
    assert world.resend_paths() == set()


async def test_a_stream_cancelled_while_its_object_is_being_opened_does_not_leak_the_descriptor(world, monkeypatch, tmp_path):
    import asyncio
    import threading

    push(world, **{"a.py": "x = 1\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    before = open_under(tmp_path)  # the store's base folder: the repository and its read snapshots
    real = c._open_for_reading
    attempt: dict[str, threading.Event] = {}

    def slow(rel):
        mine = dict(attempt)  # this attempt's events
        mine["entered"].set()
        assert mine["go"].wait(20)
        try:
            return real(rel)
        finally:
            mine["finished"].set()  # the descriptor is open (or the open failed): what is left is the cleanup

    monkeypatch.setattr(c, "_open_for_reading", slow)
    for _ in range(3):
        attempt.update(entered=threading.Event(), go=threading.Event(), finished=threading.Event())
        task = asyncio.create_task(c.stream_record(graph.records["a.py"]))
        assert await asyncio.to_thread(attempt["entered"].wait, 20)  # the worker thread is inside the open
        task.cancel()
        attempt["go"].set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(attempt["finished"].wait, 20)  # this attempt's worker is done before the next starts
        assert await until(lambda: open_under(tmp_path) <= before and not getattr(c, "_opened", {}))  # and so is its cleanup
    assert open_under(tmp_path) <= before and not getattr(c, "_opened", {})


def test_a_write_on_a_removed_repository_refuses_and_leaves_no_folder_behind(world):
    push(world, **{"a.py": "abc\n"})
    stale = world
    world.destroy()
    for write in (lambda: stale.store([{"path": "b.py", "sha256": sha("b\n"), "content": "b\n"}]), stale.request_commit,
                  lambda: stale.diff([], False, ["a.py"]), lambda: stale.set_cursor("c1", 1)):
        with pytest.raises(FileNotFoundError):
            write()
        assert not stale.dir.exists(), sorted(p.name for p in stale.dir.rglob("*"))


def test_what_looks_damaged_while_a_removal_is_under_way_is_a_removed_repository(world):
    import sqlite3

    push(world, **{"a.py": "abc\n"})
    (world.dir / "repo.json").unlink()  # destroy() removes files one by one: repo.json can be gone while the database is half there
    con = sqlite3.connect(world.dir / "manifest.db")
    con.execute("DROP TABLE meta")
    con.commit()
    con.close()
    from app.connectors.sources.local_repo import manifest_db

    manifest_db._PREPARED.clear()
    for read in (world.file_count, world.commit_status, world.meta):
        with pytest.raises(FileNotFoundError):
            read()


def _remove_during_the_build(monkeypatch):
    """A DELETE that lands after the build, before it publishes (the removal runs on the build's worker thread)."""
    real = store.Repo._changes_code

    def remove_then_report_a_change(self, *args, **kwargs):
        real(self, *args, **kwargs)
        self.destroy()
        return True

    monkeypatch.setattr(store.Repo, "_changes_code", remove_then_report_a_change)


def _worker_ended(world) -> None:
    """The worker that removed the repository has finished: the folder is checked then, not when a caller is told the repository is gone."""
    with store._builds_guard:
        worker = store._builds.get(str(world.dir))
    assert worker is None or worker.done.wait(30)


def test_a_build_whose_repository_was_removed_while_it_ran_switches_nothing_and_makes_no_folder(world, monkeypatch):
    push(world, **{"a.py": "abc\n"})
    _remove_during_the_build(monkeypatch)
    with pytest.raises(FileNotFoundError):  # told by the request or by the wait, whichever meets the removal first (a slow host decides which)
        status = world.request_commit()
        world.wait_commit(status["requestedEpoch"], 60)  # the epoch this call asked for: once the repository is gone ``status["epoch"]`` is the idle placeholder 0
    _worker_ended(world)
    assert not world.dir.exists(), sorted(p.name for p in world.dir.rglob("*"))


def test_a_request_whose_status_is_read_after_the_removal_is_waited_for_by_the_epoch_it_asked_for(world, monkeypatch):
    import threading

    push(world, **{"a.py": "abc\n"})
    _remove_during_the_build(monkeypatch)
    real_status = store.Repo.commit_status

    def status_after_the_worker_ended(self):
        if threading.current_thread() is threading.main_thread():
            with store._builds_guard:
                worker = store._builds.get(str(self.dir))
            if worker is not None:
                assert worker.done.wait(30)  # the removal is complete before the request reads its own status: what a slow host does
        return real_status(self)

    monkeypatch.setattr(store.Repo, "commit_status", status_after_the_worker_ended)
    status = world.request_commit()
    assert status["requestedEpoch"] >= 1 and status["epoch"] >= status["requestedEpoch"]  # the request answers with the epoch it queued, not the idle placeholder 0 of a repository with no database
    with pytest.raises(FileNotFoundError):
        world.wait_commit(status["requestedEpoch"], 60)
    _worker_ended(world)
    assert not world.dir.exists()


def test_a_build_that_finds_the_marker_gone_while_the_folder_is_still_there_makes_nothing_in_it(world, monkeypatch):
    """A removal takes ``repo.json`` first and the rest of the folder later. A build that opened its database before that and reaches its generation
    after it must not make ``generations/.build-*`` in the folder that is being removed (its ``rmtree`` may have passed that place already)."""
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)  # the worker of ``push``'s commit loops once more before it ends: an epoch queued now would be built by it, before the hook
    real = store.Repo._build_generation
    reached = []

    def marker_gone_first(self, db, progress=None):
        reached.append(True)
        (self.dir / "repo.json").unlink()  # destroy has begun
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", marker_gone_first)
    with world._db().tx() as conn:  # an epoch the commit of ``push`` did not build
        committed = int(store.ManifestDB.get_meta(conn, "committed_epoch", "0"))
        store.ManifestDB.set_meta(conn, "commit_epoch", committed + 1)
        store.ManifestDB.set_meta(conn, "commit_state", "queued")
    with world._db().read() as conn:
        assert int(store.ManifestDB.get_meta(conn, "commit_epoch")) > int(store.ManifestDB.get_meta(conn, "committed_epoch"))  # it is pending
    before = sorted(str(p.relative_to(world.dir)) for p in world.dir.rglob("*"))
    run = world._start_build()
    assert run.done.wait(30)
    assert reached, "the epoch was not built: the scenario was not exercised"
    assert not [p for p in (world.generations).iterdir() if p.name.startswith(".build-")], "a build directory was made in a folder being removed"
    assert [n for n in sorted(str(p.relative_to(world.dir)) for p in world.dir.rglob("*")) if n not in before] in ([], [".build.lock"])


def _destroy_in_another_thread(repo) -> None:
    """The DELETE route: its own thread, joined, so the build resumes only once ``destroy()`` has returned."""
    import threading

    out: dict[str, bool] = {}
    thread = threading.Thread(target=lambda: out.setdefault("done", repo.destroy()))
    thread.start()
    thread.join(30)
    assert out.get("done") is True and not repo.dir.exists()


def _queue_the_next_epoch(world) -> None:
    with world._db().tx() as conn:
        committed = int(store.ManifestDB.get_meta(conn, "committed_epoch", "0"))
        store.ManifestDB.set_meta(conn, "commit_epoch", committed + 1)
        store.ManifestDB.set_meta(conn, "commit_state", "queued")


def test_a_removal_that_lands_between_two_rows_of_a_build_makes_no_folder(world, monkeypatch):
    push(world, **{"a.py": "abc\n", "src/b.py": "def f(): pass\n"})
    push_uncommitted(world, **{"a.py": "changed\n"})
    _worker_ended(world)
    real_place = store.Repo._place
    fired: list[str] = []

    def place_then_destroy(self, src, dest, *, own_inode):
        placed = real_place(self, src, dest, own_inode=own_inode)
        if not fired:
            fired.append(dest)
            _destroy_in_another_thread(self)  # after the first row, before ``src/`` (a new folder) is made
        return placed

    monkeypatch.setattr(store.Repo, "_place", place_then_destroy)
    _queue_the_next_epoch(world)
    run = world._start_build()
    assert run.done.wait(30)
    assert fired, "the scenario was not exercised"
    assert not world.dir.exists(), sorted(str(p.relative_to(world.dir)) for p in world.dir.rglob("*")) if world.dir.exists() else None


def test_a_removal_that_completes_right_after_the_builds_marker_check_makes_no_folder(world, monkeypatch):
    import threading

    push(world, **{"a.py": "abc\n"})
    push_uncommitted(world, **{"a.py": "changed\n"})
    _worker_ended(world)
    real_build, real_exists = store.Repo._build_generation, store.Repo.exists
    inside, fired = threading.local(), []

    def exists_then_destroy(self):
        found = real_exists(self)
        if getattr(inside, "on", False) and not fired:
            fired.append(found)
            _destroy_in_another_thread(self)  # the whole removal lands between the check and the first mkdir
        return found

    def build(self, db, progress=None):
        inside.on = True
        try:
            return real_build(self, db, progress)
        finally:
            inside.on = False

    monkeypatch.setattr(store.Repo, "_build_generation", build)
    monkeypatch.setattr(store.Repo, "exists", exists_then_destroy)
    _queue_the_next_epoch(world)
    run = world._start_build()
    assert run.done.wait(30)
    assert fired, "the scenario was not exercised"
    assert not world.dir.exists()


def test_a_removal_takes_the_repository_marker_before_anything_else(world, monkeypatch):
    push(world, **{"a.py": "abc\n", "src/b.py": "x\n"})
    order: list[str] = []
    real_unlink, real_rmdir = os.unlink, os.rmdir

    def unlink(path, *args, **kwargs):
        order.append(os.path.basename(str(path)))
        return real_unlink(path, *args, **kwargs)

    def rmdir(path, *args, **kwargs):
        order.append(os.path.basename(str(path)))
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "rmdir", rmdir)
    world.destroy()
    assert order[0] == "repo.json", order  # writers that check the marker see the removal from its first step


def _leftover_of_a_failed_removal(world, monkeypatch):
    """What ``destroy`` leaves when ``rmtree`` fails after it took the marker: the folder, with its files, and no ``repo.json``."""
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    real = store.shutil.rmtree

    def failing(path, *args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(store.shutil, "rmtree", failing)
    with pytest.raises(store.StoreError) as exc:
        world.destroy()
    assert exc.value.reason == "remove_failed"
    monkeypatch.setattr(store.shutil, "rmtree", real)
    assert world.dir.is_dir() and not (world.dir / "repo.json").exists() and (world.dir / "manifest.db").exists()


def test_a_removal_by_connector_finishes_a_folder_a_failed_removal_left(world, monkeypatch):
    world.save_meta(name="x", connectorId="c1")
    _leftover_of_a_failed_removal(world, monkeypatch)
    assert world.destroy("c1") is True  # the marker that named the connector is gone with the removal's first step: it is this removal's own leftover
    assert not world.dir.exists()


def test_registration_is_refused_over_a_folder_a_failed_removal_left(world, monkeypatch):
    _leftover_of_a_failed_removal(world, monkeypatch)
    with pytest.raises(store.StoreError) as exc:
        world.save_meta(name="again", connectorId=None)  # a new marker over the surviving database and generations would adopt the deleted contents
    assert exc.value.reason == "removal_incomplete"
    assert not (world.dir / "repo.json").exists()
    assert world.clear_leftover() is True and not world.dir.exists()  # what a registration does first, under the lock
    assert world.clear_leftover() is False  # and a folder that is not a leftover is not touched


def _tree_state(world):
    return {str(p.relative_to(world.dir)): (p.stat().st_mtime_ns, p.stat().st_size) for p in world.dir.rglob("*") if not p.is_symlink()}


def _leftover_with_a_running_sync(world, monkeypatch):
    """A sync holds a lease and a cursor when the removal takes the marker and then fails: the leftover keeps both rows."""
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    lease, _ = world.pin_lease(600, "sync")
    world.set_cursor("c1", world.generation(), "fp")
    real = store.shutil.rmtree
    monkeypatch.setattr(store.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(store.StoreError):
        world.destroy()
    monkeypatch.setattr(store.shutil, "rmtree", real)
    assert world.leftover()
    return lease


def test_a_lease_of_a_removed_repository_is_not_renewed_so_its_sync_stops(world, monkeypatch):
    lease = _leftover_with_a_running_sync(world, monkeypatch)
    before = _tree_state(world)
    assert world.renew_lease(lease, 600) is False
    assert _tree_state(world) == before


def test_a_removed_repository_takes_no_lease_release(world, monkeypatch):
    lease = _leftover_with_a_running_sync(world, monkeypatch)
    before = _tree_state(world)
    world.release_lease(lease)
    assert _tree_state(world) == before  # the lease row is still there: the rows of a removed repository are nobody's to change


def test_a_removed_repository_takes_no_cursor(world, monkeypatch):
    _leftover_with_a_running_sync(world, monkeypatch)
    before = _tree_state(world)
    with pytest.raises(FileNotFoundError):
        world.set_cursor("c1", 5, "other")
    assert _tree_state(world) == before


def test_a_removed_repository_records_no_lease_gap(world, monkeypatch):
    _leftover_with_a_running_sync(world, monkeypatch)
    before = _tree_state(world)
    world.note_lease_gap(120.0)  # what the sync does when its renewal is refused: it must not restart the janitor's grace period
    assert _tree_state(world) == before


def test_a_removed_repository_records_no_sync_cost(world, monkeypatch):
    _leftover_with_a_running_sync(world, monkeypatch)
    before = _tree_state(world)
    world.note_sync_cost(30.0)
    assert _tree_state(world) == before


def _folder_state(world):
    """``_tree_state`` with the folder's own mtime and every file's bytes: a file made and removed again, or rewritten with the same size, shows."""
    files = {str(p.relative_to(world.dir)): (p.stat().st_mtime_ns, p.read_bytes()) for p in world.dir.rglob("*") if p.is_file() and not p.is_symlink()}
    return world.dir.stat().st_mtime_ns, _tree_state(world), files


def _gone(world, names) -> None:
    for name in names:
        path = world.dir / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()


def _aged(world) -> None:
    """Untouched for longer than the grace: not a registration in progress, so the next janitor pass takes it unless something touches it."""
    import time

    old = time.time() - 2 * store.SKELETON_GRACE_SECONDS
    for p in [world.dir, *world.dir.rglob("*")]:
        os.utime(p, (old, old), follow_symlinks=False)


# What a removal whose ``rmtree`` stopped part-way leaves: it takes the marker first, then names in directory order. A shape is the names taken,
# or ``("only", ...)``: everything taken but those.
PARTIAL = [
    pytest.param((), id="whole"),
    pytest.param(("files.json",), id="no-files-json"),
    pytest.param((".build.lock", "current"), id="no-build-lock-no-current"),
    pytest.param((".repo.lock", ".build.lock", "current", "generations"), id="no-locks-no-tree"),
    pytest.param(("manifest.db", ".repo.lock"), id="no-database"),
    pytest.param(("only", "files.json"), id="files-json-only"),
    pytest.param(("only", ".removing", ".repo.lock"), id="removing-file-only"),
]


def _partial_leftover(world, monkeypatch, drop):
    lease = _leftover_with_a_running_sync(world, monkeypatch)
    if drop[:1] == ("only",):
        if ".removing" in drop:  # what a removal of a repository with a connector writes before it takes the marker
            (world.dir / ".removing").write_text('{"connectorId": "c1"}')
        drop = tuple(p.name for p in world.dir.iterdir() if p.name not in drop[1:])
    _gone(world, drop)
    return lease


def _worker(world):
    with store._builds_guard:
        return store._builds.get(str(world.dir))


# Every call a sync, a status read or a commit makes of the repository. On a folder with no marker each one answers "removed" (FileNotFoundError,
# False or nothing) or "never written" (no database), and none of them opens its database.
REMOVED_ANSWERS = {
    "renew_lease": lambda repo, lease: repo.renew_lease(lease, 600),
    "release_lease": lambda repo, lease: repo.release_lease(lease),
    "note_sync_cost": lambda repo, lease: repo.note_sync_cost(30.0),
    "note_lease_gap": lambda repo, lease: repo.note_lease_gap(120.0),
    "clear_resend": lambda repo, lease: repo.clear_resend({"a.py"}),
    "drop_cursor": lambda repo, lease: repo.drop_cursor("c1"),
    "set_cursor": lambda repo, lease: repo.set_cursor("c1", 9, "late"),
    "lease_seconds": lambda repo, lease: repo.lease_seconds(),
    "commit_status": lambda repo, lease: repo.commit_status(),
    "meta": lambda repo, lease: repo.meta(),
    "file_count": lambda repo, lease: repo.file_count(),
    "generation": lambda repo, lease: repo.generation(),
    "manifest": lambda repo, lease: repo.manifest(),
    "request_commit": lambda repo, lease: repo.request_commit(),
}
READS = {"lease_seconds", "commit_status", "meta", "file_count", "generation", "manifest", "request_commit"}
REFUSED = {"set_cursor", "request_commit"}  # a write that would make the database: refused whether or not one is there


@pytest.mark.parametrize("drop", PARTIAL)
@pytest.mark.parametrize("name", sorted(REMOVED_ANSWERS))
def test_a_folder_a_removal_left_is_not_opened_by_any_call(world, monkeypatch, name, drop):
    """A folder with no marker is a removed repository: no call opens its database, so nothing in it changes, the folder's own mtime included (an open
    makes and removes SQLite's ``-wal`` and ``-shm``, and the janitor measures a leftover's age from the folder and everything in it). A call that
    reads it is told the repository was removed while the database is there, never the removed repository's rows."""
    lease = _partial_leftover(world, monkeypatch, drop)
    before, worker = _folder_state(world), _worker(world)
    if name in REFUSED or (name in READS and (world.dir / "manifest.db").exists()):
        with pytest.raises(FileNotFoundError):
            REMOVED_ANSWERS[name](world, lease)
    else:  # a sync's own writes answer a removed repository quietly (the sync stops on its lease), and a read of no database is "never written"
        assert REMOVED_ANSWERS[name](world, lease) in (None, False, 0, 60.0, {}) or name == "commit_status"
    assert _folder_state(world) == before
    assert _worker(world) is worker  # no worker was started for it


@pytest.mark.parametrize("drop", PARTIAL)
def test_a_folder_a_removal_left_is_a_leftover_whatever_rmtree_took(world, monkeypatch, drop):
    """``leftover`` (what a registration and the PUT route ask) holds for each part-removed shape, not only for one that kept its database."""
    _partial_leftover(world, monkeypatch, drop)
    assert world.leftover()
    with pytest.raises(store.StoreError) as exc:
        world.save_meta(name="again")
    assert exc.value.reason == "removal_incomplete" and not world.exists()


@pytest.mark.parametrize("drop", PARTIAL)
def test_a_commit_requested_of_a_folder_left_by_a_failed_removal_is_answered_as_removed_and_queues_nothing(world, monkeypatch, drop):
    """A request that finds no marker is looking at what a removal left: a removal under way holds the repository lock from before it takes the
    marker until its ``rmtree`` ends, and a request queues under that lock. It is refused at once, no epoch is queued, no worker starts, and nothing
    in the folder changes (no lock file, no generation, no ``current``)."""
    _partial_leftover(world, monkeypatch, drop)
    before, worker = _folder_state(world), _worker(world)
    with pytest.raises(FileNotFoundError):
        world.request_commit()
    assert _worker(world) is worker
    assert _folder_state(world) == before


def test_a_marker_taken_between_the_first_look_and_the_lock_is_a_removed_repository(world, monkeypatch):
    """``_db_open`` looks for the marker before its lock-free path and again under the repository lock: a removal can take it in between (it holds
    that lock from before it takes the marker). The second look is what keeps the open from taking in, adopting or marking anything in the folder."""
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    before = _folder_state(world)[2]
    real = store.Repo._legacy_taken_in

    def removal_lands(legacy):
        (legacy.parent / "repo.json").unlink()  # the removal's first step, between the open's first look and its lock
        return False  # the open goes on to the locked path

    monkeypatch.setattr(store.Repo, "_legacy_taken_in", staticmethod(removal_lands))
    with pytest.raises(FileNotFoundError):
        world.file_count()
    monkeypatch.setattr(store.Repo, "_legacy_taken_in", staticmethod(real))
    after = _folder_state(world)[2]
    assert after == {n: v for n, v in before.items() if n != "repo.json"}


@pytest.mark.parametrize("drop", PARTIAL)
def test_an_upload_to_another_repository_of_the_user_leaves_a_leftover_to_the_janitor_and_out_of_the_quota(world, monkeypatch, tmp_path, drop):
    """Every upload sums the user's repositories for the quota. A folder with no marker holds nothing for it, and its database is not opened: an
    open would touch the folder, and a user who keeps pushing to another repository would keep the leftover from ever being collected."""
    _partial_leftover(world, monkeypatch, drop)
    kept_its_lock_file = (world.dir / ".repo.lock").exists()
    other = store.Repo("org-1", "u1", "repo-key-0002")
    other.save_meta(name="other")
    _aged(world)
    before = _folder_state(world)
    assert other.user_bytes() == 0 and store._physical_of(world.dir / "manifest.db") == 0
    put = other.store([{"path": "x.py", "sha256": sha("x\n"), "content": "x\n"}])
    assert put is not None and other.user_bytes() == len("x\n")
    assert _folder_state(world) == before
    store._remove_skeletons(tmp_path)
    # The janitor takes the repository lock to remove a leftover, and makes its lock file again where rmtree took it: that touch is its own, and such a
    # leftover goes on a later pass. One that kept its lock file goes on this one.
    assert world.dir.exists() != kept_its_lock_file


def test_a_renewal_does_not_wait_for_the_repository_lock(world):
    """A lease is renewed without the repository lock (as it is taken): an upload or a commit that holds the lock must not make a sync lose its lease."""
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    lease, _ = world.pin_lease(600, "sync")
    held, release, out = threading.Event(), threading.Event(), {}

    def hold():
        with world._lock:
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(10)
    renewal = threading.Thread(target=lambda: out.setdefault("renewed", world.renew_lease(lease, 600)))
    try:
        renewal.start()
        renewal.join(5)
        assert not renewal.is_alive() and out["renewed"] is True
    finally:
        release.set()
        holder.join()
        renewal.join()


def test_a_renewal_is_not_refused_while_another_process_holds_the_repository_lock(world, monkeypatch):
    """Another process's ``flock`` held past ``LOCK_WAIT_SECONDS`` would make a renewal that took the lock raise ``repository_busy``, which ends the
    sync's renewal timer: the lease is renewed without it."""
    import fcntl

    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    lease, _ = world.pin_lease(600, "sync")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.2)
    fd = os.open(world.dir / ".repo.lock", os.O_RDWR | os.O_CREAT, 0o600)  # an open file description of its own: what another process holds
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert world.renew_lease(lease, 600) is True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_a_renewal_whose_repository_was_removed_while_it_wrote_is_refused(world, monkeypatch):
    """The removal takes the marker before anything else, and the renewal looks at it again after its write: a marker gone by then means the sync
    that holds the lease must stop."""
    from app.connectors.sources.local_repo import manifest_db

    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    lease, _ = world.pin_lease(600, "sync")
    real_begin = manifest_db.ManifestDB._begin

    def removal_lands(self):
        with contextlib.suppress(FileNotFoundError):
            (world.dir / "repo.json").unlink()
        return real_begin(self)

    monkeypatch.setattr(manifest_db.ManifestDB, "_begin", removal_lands)
    assert world.renew_lease(lease, 600) is False


def test_a_registered_repository_whose_files_json_is_gone_gets_the_tombstone_again(world):
    """The tombstone keeps a release without the database from reading the repository as empty after a rollback: a repository that is still
    registered gets it back on its next open."""
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    (world.dir / "files.json").unlink()
    world.commit_status()
    assert (world.dir / "files.json").read_bytes().strip() == store.TOMBSTONE


def test_a_removed_repository_clears_no_resend_request(world, monkeypatch):
    import sqlite3

    _leftover_with_a_running_sync(world, monkeypatch)
    con = sqlite3.connect(world.dir / "manifest.db")
    con.execute("INSERT OR IGNORE INTO resend (path) VALUES ('a.py')")
    con.commit()
    con.close()
    before = _tree_state(world)
    world.clear_resend({"a.py"})  # a sync that began before the marker went finishes and clears what it sent: not into a removed repository
    assert _tree_state(world) == before


def test_a_removed_repository_makes_no_reader_mark(world, monkeypatch):
    _leftover_with_a_running_sync(world, monkeypatch)
    before = _tree_state(world)
    with pytest.raises(FileNotFoundError):
        world.pin()
    assert _tree_state(world) == before and not (world.dir / "readers").exists()


def test_a_diff_asked_of_a_folder_left_by_a_failed_removal_is_refused_and_writes_nothing_in_it(world, monkeypatch):
    """A diff that raced the removal reaches the store with no marker: it is refused as removed, and it does not touch the folder (a touched folder
    keeps the janitor from taking it for another ``SKELETON_GRACE_SECONDS``)."""
    _leftover_of_a_failed_removal(world, monkeypatch)
    before = _tree_state(world)
    with pytest.raises(FileNotFoundError):
        world.diff([], False, ["a.py"])
    assert _tree_state(world) == before


def test_the_next_removal_of_a_folder_left_by_a_failed_removal_removes_it(world, monkeypatch):
    _leftover_of_a_failed_removal(world, monkeypatch)
    assert world.destroy() is True  # what the DELETE route does for a folder with no marker
    assert not world.dir.exists()


def test_the_janitor_removes_a_folder_left_by_a_failed_removal(world, monkeypatch, tmp_path):
    import time

    _leftover_of_a_failed_removal(world, monkeypatch)
    old = time.time() - 2 * store.SKELETON_GRACE_SECONDS
    for p in [world.dir, *world.dir.rglob("*")]:
        os.utime(p, (old, old), follow_symlinks=False)  # untouched for longer than the grace: not a registration in progress
    store.janitor_all(tmp_path)
    assert not world.dir.exists(), "the janitor skipped a folder with no marker"


def _remove_after_the_build(monkeypatch):
    real = store.Repo._changes_code

    def remove_then_report_a_change(self, *args, **kwargs):
        real(self, *args, **kwargs)
        self.destroy()
        return True

    monkeypatch.setattr(store.Repo, "_changes_code", remove_then_report_a_change)


def test_a_commit_whose_build_ended_with_the_repository_removed_before_the_request_returned_still_reports_its_epoch(world, monkeypatch):
    """The interleaving that was a race: the build the request started has removed the repository, and ended, before the request reads its status."""
    push(world, **{"a.py": "abc\n"})
    _remove_after_the_build(monkeypatch)
    real_attach = store.Repo._attach

    def attach_then_let_the_build_end(self, epoch, on_published):
        real_attach(self, epoch, on_published)
        with store._builds_guard:
            run = store._builds.get(str(self.dir))
        if run is not None:
            assert run.done.wait(60)

    monkeypatch.setattr(store.Repo, "_attach", attach_then_let_the_build_end)
    status = world.request_commit()  # raised FileNotFoundError, or reported epoch 0 (nothing to wait for)
    assert status["requestedEpoch"] >= 1 and status["epoch"] >= status["requestedEpoch"]
    with pytest.raises(FileNotFoundError):
        world.wait_commit(status["epoch"], 60)
    assert not world.dir.exists()


def test_a_wait_for_a_commit_of_a_repository_being_removed_ends_with_the_build_and_not_in_the_middle_of_the_removal(world, monkeypatch):
    """The interleaving that was a race: the waiter reads the status while the removal is half made (the database is gone, the folder is not yet)."""
    push(world, **{"a.py": "abc\n"})
    real = store.Repo._changes_code
    half_made = threading.Event()
    waiter_looked = threading.Event()

    def remove_in_two_steps(self, *args, **kwargs):
        real(self, *args, **kwargs)
        (self.dir / "repo.json").unlink()
        (self.dir / "manifest.db").unlink()
        half_made.set()
        assert waiter_looked.wait(60)
        self.destroy()
        return True

    monkeypatch.setattr(store.Repo, "_changes_code", remove_in_two_steps)
    real_status = store.Repo.commit_status

    def status_that_tells_when_it_looked_at_the_half_removed_repository(self):
        try:
            return real_status(self)
        finally:
            if half_made.is_set():
                waiter_looked.set()

    status = world.request_commit()
    monkeypatch.setattr(store.Repo, "commit_status", status_that_tells_when_it_looked_at_the_half_removed_repository)
    with pytest.raises(FileNotFoundError):
        world.wait_commit(status["requestedEpoch"], 60)
    assert not world.dir.exists(), sorted(p.name for p in world.dir.rglob("*"))


def test_a_delete_from_another_thread_that_lands_as_the_build_starts_leaves_no_folder(world, monkeypatch):
    """The DELETE runs in its own thread (as the route's does), after the commit was queued and before the build makes its generation folder."""
    push(world, **{"a.py": "abc\n"})
    real = store.Repo._build_generation

    def delete_from_another_thread_then_build(self, *args, **kwargs):
        deleter = threading.Thread(target=store.Repo("org-1", "u1", KEY).destroy)
        deleter.start()
        deleter.join(60)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(store.Repo, "_build_generation", delete_from_another_thread_then_build)
    status = world.request_commit()
    with pytest.raises(FileNotFoundError):
        world.wait_commit(status["requestedEpoch"], 60)
    with store._builds_guard:
        run = store._builds.get(str(world.dir))
    assert run is None or run.done.wait(10)
    assert not world.dir.exists(), sorted(p.name for p in world.dir.rglob("*"))


def test_a_delete_from_another_thread_that_lands_as_the_first_folder_of_the_tree_is_placed_leaves_no_folder(world, monkeypatch):
    """The DELETE lands between the build's start and its first file: the folders of the tree are made below the build folder, never above it."""
    push(world, **{"a.py": "abc\n"})
    world.store([{"path": "src/deep/b.py", "sha256": sha("b\n"), "content": "b\n"}])
    real = store.Repo._progress
    fired = []

    def progress_that_deletes_first(*args, **kwargs):  # ``_progress`` is a static method
        inner = real(*args, **kwargs)

        def report(done, copied):
            if not fired and done >= 1:  # a.py (in the build folder itself) is placed; src/deep/ is the next folder to make
                fired.append(1)
                deleter = threading.Thread(target=store.Repo("org-1", "u1", KEY).destroy)
                deleter.start()
                deleter.join(60)
            return inner(done, copied)

        return report

    monkeypatch.setattr(store.Repo, "_progress", staticmethod(progress_that_deletes_first))
    status = world.request_commit()
    with pytest.raises(FileNotFoundError):
        world.wait_commit(status["requestedEpoch"], 60)
    with store._builds_guard:
        run = store._builds.get(str(world.dir))
    assert run is None or run.done.wait(10)
    assert fired and not world.dir.exists(), sorted(p.name for p in world.dir.rglob("*"))


@pytest.mark.parametrize("seed", range(20))
def test_a_delete_from_another_thread_at_a_random_moment_of_the_commit_leaves_no_folder(world, monkeypatch, seed):
    """The DELETE is released, from another thread, at a build boundary the seed picks: before the request, as the build starts, after its k-th
    placed file, or as the build returns. The build does not wait for it, so the two still race from there."""
    rng = random.Random(seed)
    push(world, **{"a.py": "abc\n"})
    files = rng.randint(1, 40)
    for k in range(files):
        world.store([{"path": f"src/f{k}.py", "sha256": sha(f"x = {k}\n"), "content": f"x = {k}\n"}])
    boundary = rng.choice(["request", "build_start", "file", "build_end"])
    after_file = rng.randint(1, files + 1)
    go = threading.Event()
    real_build, real_progress = store.Repo._build_generation, store.Repo._progress

    def build(self, *args, **kwargs):
        if boundary == "build_start":
            go.set()
        try:
            return real_build(self, *args, **kwargs)
        finally:
            if boundary == "build_end":
                go.set()

    def progress(*args, **kwargs):  # ``_progress`` is a static method
        inner = real_progress(*args, **kwargs)

        def report(done, copied=0):
            if boundary == "file" and done >= after_file:
                go.set()
            return inner(done, copied)

        return report

    monkeypatch.setattr(store.Repo, "_build_generation", build)
    monkeypatch.setattr(store.Repo, "_progress", staticmethod(progress))
    deleter = threading.Thread(target=lambda: go.wait(30) and store.Repo("org-1", "u1", KEY).destroy())
    deleter.start()
    if boundary == "request":
        go.set()
        deleter.join(60)
    with contextlib.suppress(FileNotFoundError):  # the delete may land before the request, or while it builds
        status = world.request_commit()
        with contextlib.suppress(FileNotFoundError):
            assert world.wait_commit(status["requestedEpoch"], 30) in (True,)
    go.set()  # a boundary the build did not reach (a delete before it ran, or fewer reports than ``after_file``): release the DELETE now
    deleter.join(60)
    with store._builds_guard:
        run = store._builds.get(str(world.dir))
    assert run is None or run.done.wait(30)
    assert not world.dir.exists(), (seed, boundary, sorted(p.name for p in world.dir.rglob("*")))


def test_a_wait_on_a_repository_that_does_not_exist_and_has_no_build_raises(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org-1", "u1", "never-registered-0001")
    with pytest.raises(FileNotFoundError):
        repo.wait_commit(1, 1)
    assert not repo.dir.exists()


def test_a_status_read_that_meets_a_half_removed_repository_as_an_io_error_is_reported_as_its_removal(world, monkeypatch):
    """repo.json goes (the removal is under way) after the request queued its epoch and before it reads its status back, and the database under that
    read raises an I/O error: ``request_commit`` still answers with the epoch it queued, ``wait_commit`` answers not yet (False) while the build still
    runs, and ``FileNotFoundError`` once it has ended, never the driver's error."""
    import sqlite3

    push(world, **{"a.py": "abc\n"})
    release, inside = threading.Event(), threading.Event()
    real_status, real_build, real_attach = store.Repo.commit_status, store.Repo._build_generation, store.Repo._attach

    def status(self):
        if not (self.dir / "repo.json").exists():
            raise sqlite3.OperationalError("disk I/O error")
        return real_status(self)

    def held_build(self, *args, **kwargs):
        inside.set()
        assert release.wait(60)
        return real_build(self, *args, **kwargs)

    def removal_after_the_queue(self, *args, **kwargs):
        # A request that finds no marker is refused before it queues anything (a removal holds the repository lock from before it takes the marker),
        # so the marker goes once the epoch is queued and its build is running: the read that follows meets the removal.
        real_attach(self, *args, **kwargs)
        assert inside.wait(60)
        (self.dir / "repo.json").rename(self.dir / "repo.json.away")

    monkeypatch.setattr(store.Repo, "_build_generation", held_build)
    monkeypatch.setattr(store.Repo, "commit_status", status)
    monkeypatch.setattr(store.Repo, "_attach", removal_after_the_queue)
    try:
        queued = world.request_commit()  # an I/O error here was raised to the caller
        assert queued["requestedEpoch"] >= 1
        assert world.wait_commit(queued["requestedEpoch"], 1) is False  # its build is still running
        release.set()
        with store._builds_guard:
            run = store._builds.get(str(world.dir))
        assert run is None or run.done.wait(60)
        with pytest.raises(FileNotFoundError):
            world.wait_commit(queued["requestedEpoch"], 1)
    finally:
        if (world.dir / "repo.json.away").exists():
            (world.dir / "repo.json.away").rename(world.dir / "repo.json")
        release.set()
        with store._builds_guard:
            run = store._builds.get(str(world.dir))
        assert run is None or run.done.wait(60)


def test_a_build_that_meets_the_folders_of_a_removed_repository_is_reported_as_its_removal(world, monkeypatch):
    """repo.json went first and the generations after it while the build ran: the pointer names a folder that is not there, which reads as damage."""
    push(world, **{"a.py": "abc\n"})
    real_build = store.Repo._build_generation

    def removed_build(self, *args, **kwargs):
        (self.dir / "repo.json").unlink()
        shutil.rmtree(self.current_tree())
        return real_build(self, *args, **kwargs)

    monkeypatch.setattr(store.Repo, "_build_generation", removed_build)
    with pytest.raises(FileNotFoundError):
        world.wait_commit(world.request_commit()["requestedEpoch"], 30)


@pytest.mark.parametrize("removal", ["whole", "half_made"])
def test_a_wait_that_saw_its_epoch_published_reports_a_removal_that_lands_before_the_run_ends(world, monkeypatch, removal):
    """The worker publishes and wakes the waiter, then tells the callers of that epoch before it ends the run. A removal in that gap makes the waiter's
    last read miss the repository (it reads as never written, or the read fails while the removal is half made): that is the removal
    (``FileNotFoundError``), not a wait that timed out (False)."""
    import sqlite3

    push(world, **{"a.py": "abc\n"})
    waiter = threading.current_thread()
    saw_published, removed, waited = threading.Event(), threading.Event(), threading.Event()
    real_status, real_call_published = store.Repo.commit_status, store.Repo._call_published
    epoch = {}

    def status(self):
        if threading.current_thread() is waiter and saw_published.is_set():
            assert removed.wait(60)  # the waiter's last read, made outside the run's condition, which the worker takes to wake its waiters
        if not (self.dir / "repo.json").exists() and self.dir.exists():
            raise sqlite3.OperationalError("disk I/O error")  # the database going under the read
        out = real_status(self)
        if threading.current_thread() is waiter and "n" in epoch and out["committedEpoch"] >= epoch["n"]:
            saw_published.set()
        return out

    def remove_then_call_published(self, run, published):
        if saw_published.wait(60):
            if removal == "whole":
                store.Repo("org-1", "u1", KEY).destroy()
            else:
                (self.dir / "repo.json").unlink()
        removed.set()
        assert waited.wait(60)  # the run stays open until the waiter has answered: the gap this test is about
        return real_call_published(self, run, published)

    monkeypatch.setattr(store.Repo, "_call_published", remove_then_call_published)
    queued = world.request_commit()
    epoch["n"] = queued["requestedEpoch"]
    monkeypatch.setattr(store.Repo, "commit_status", status)
    try:
        with pytest.raises(FileNotFoundError):
            world.wait_commit(queued["requestedEpoch"], 30)
        assert saw_published.is_set()
    finally:
        saw_published.set()
        waited.set()
        with store._builds_guard:
            run = store._builds.get(str(world.dir))
        assert run is None or run.done.wait(60)
        world.destroy()
    assert not world.dir.exists()


def test_a_commit_whose_repository_was_removed_starts_no_second_build(world, monkeypatch):
    """The worker ends before the request looks at it, as on a slow runner. Each worker of a removed repository ends at once, so a request that
    started another whenever it found one ended went on starting them."""
    push(world, **{"a.py": "abc\n"})
    _remove_after_the_build(monkeypatch)
    real_start, runs, told = store.Repo._start_build, [], []

    def start_and_let_it_end(self):
        run = real_start(self)
        runs.append(run)
        assert len(runs) < 5, "a removed repository is built again and again"
        assert run.done.wait(60)
        return run

    monkeypatch.setattr(store.Repo, "_start_build", start_and_let_it_end)
    status = world.request_commit(lambda: told.append(True))
    with pytest.raises(FileNotFoundError):
        world.wait_commit(status["requestedEpoch"], 60)
    assert len(runs) == 1 and told == []


def test_a_removal_during_a_commit_is_logged_as_a_removal_and_not_as_a_failure(world, monkeypatch, caplog):
    import logging

    push(world, **{"a.py": "abc\n"})
    _remove_after_the_build(monkeypatch)
    with caplog.at_level(logging.INFO, logger=store.logger.name):
        status = world.request_commit()
        with pytest.raises(FileNotFoundError):
            world.wait_commit(status["requestedEpoch"], 60)
        with store._builds_guard:
            run = store._builds.get(str(world.dir))
        assert run is None or run.done.wait(10)
    mine = [r for r in caplog.records if r.name == store.logger.name]
    removed = logged_line(mine, logging.INFO, "local_repo.commit_removed")
    assert removed.getMessage() == "local_repo.commit_removed" and not removed.exc_info and not removed.exc_text
    assert_event_absent(mine, "local_repo.commit_failed")
    assert not [r for r in mine if r.levelno >= logging.WARNING], [(r.levelname, r.getMessage()) for r in mine]


@pytest.mark.parametrize("kind", ["file_not_found", "store_error", "os_error"])
def test_a_build_failure_of_a_repository_that_still_exists_is_logged_as_a_failure(world, monkeypatch, caplog, kind):
    """Only a removal goes to INFO: a FileNotFoundError (or any failure) of a repository that is still there stays an ERROR."""
    import logging

    push(world, **{"a.py": "abc\n"})
    world.store([{"path": "b.py", "sha256": sha("b\n"), "content": "b\n"}])

    errors = {
        "file_not_found": FileNotFoundError("an object of a repository that is still there"),
        "store_error": store.StoreError("staged_bytes_missing"),
        "os_error": OSError(5, "a driver's io text"),
    }

    def broken(self, *args, **kwargs):
        raise errors[kind]

    monkeypatch.setattr(store.Repo, "_build_generation", broken)
    with caplog.at_level(logging.INFO, logger=store.logger.name):
        status = world.request_commit()
        with pytest.raises((FileNotFoundError, store.StoreError, OSError)):
            world.wait_commit(status["requestedEpoch"], 30)
    assert world.exists()
    mine = [r for r in caplog.records if r.name == store.logger.name]
    fields = failure_line(mine, "local_repo.commit_failed", classify_error(errors[kind]), logging.ERROR,
                          "an object of a repository that is still there", "a driver's io text", str(world.dir))
    assert fields["repo_key"] == world.key
    assert_event_absent(mine, "local_repo.commit_removed")


def test_an_io_error_from_a_database_that_went_under_a_transaction_is_a_removed_repository(world):
    import sqlite3

    push(world, **{"a.py": "abc\n"})
    db = world._db()
    with pytest.raises(FileNotFoundError), db.tx() as conn:
        world.destroy()
        conn.execute("SELECT 1 FROM meta")
        raise sqlite3.OperationalError("disk I/O error")


def test_the_janitor_removes_an_old_folder_with_no_repo_json_and_leaves_a_fresh_one(world, tmp_path):
    import os
    import time

    stale = tmp_path / "org-1" / "u1" / ("a" * 32)
    fresh = tmp_path / "org-1" / "u1" / ("b" * 32)
    for d in (stale, fresh):
        (d / "generations").mkdir(parents=True)
        (d / ".repo.lock").write_text("")
    old = time.time() - 2 * store.SKELETON_GRACE_SECONDS
    for p in (stale / "generations", stale / ".repo.lock", stale):
        os.utime(p, (old, old))
    push(world, **{"a.py": "abc\n"})  # a real repository next to them
    store.janitor_all(tmp_path)
    assert not stale.exists() and fresh.exists() and world.dir.exists()


def test_an_io_error_while_a_removed_repositorys_database_is_opened_is_a_missing_repository(world, monkeypatch):
    import sqlite3

    from app.connectors.sources.local_repo import manifest_db

    push(world, **{"a.py": "abc\n"})
    db = manifest_db.ManifestDB(world.dir / "manifest.db", create=False)

    class Gone:
        def execute(self, sql):
            world.destroy()
            raise sqlite3.OperationalError("disk I/O error")

        def close(self):
            pass

    monkeypatch.setattr(manifest_db.ManifestDB, "_connect_existing", lambda self, timeout=60: Gone())
    with pytest.raises(FileNotFoundError):
        db._open()


def _aged_skeleton(tmp_path, name="a" * 32, org="org-1", user="u1"):
    import os
    import time

    d = tmp_path / org / user / name
    (d / "generations").mkdir(parents=True)
    (d / ".repo.lock").write_text("")
    old = time.time() - 2 * store.SKELETON_GRACE_SECONDS
    for p in (d / "generations", d / ".repo.lock", d):
        os.utime(p, (old, old))
    return d


def test_the_skeleton_sweep_leaves_hidden_folders_and_does_nothing_while_the_store_is_migrating(tmp_path):
    hidden = _aged_skeleton(tmp_path, org=".org-1.moving")  # a copy in progress
    migrating = _aged_skeleton(tmp_path, org="org-2")
    assert store._remove_skeletons(tmp_path) == 1 and hidden.exists() and not migrating.exists()
    again = _aged_skeleton(tmp_path, org="org-3")
    (tmp_path / ".migrating").write_text("")
    assert store._remove_skeletons(tmp_path) == 0 and again.exists()


def test_the_skeleton_sweep_does_not_remove_a_folder_whose_registration_finished_before_it_got_the_lock(tmp_path, monkeypatch):
    d = _aged_skeleton(tmp_path)
    real = store._RepoLock.__enter__

    def registration_finishes_first(self):
        result = real(self)
        (d / "repo.json").write_text("{}")  # the registration that held the lock wrote its repo.json before the sweep got in
        return result

    monkeypatch.setattr(store._RepoLock, "__enter__", registration_finishes_first)
    assert store._remove_skeletons(tmp_path) == 0 and d.exists()


# Where a sync of a pushed repository reads the store, and what it must answer when a removal took the marker just before that read: the one refusal
# (never the store's path in a FileNotFoundError), no record retired, and nothing written into what the removal left.
SYNC_READS = ["lease_seconds", "pin_lease", "resend_paths", "snapshot_entries", "_sync_finished"]


@pytest.mark.parametrize("read", SYNC_READS)
async def test_a_removal_that_lands_during_a_sync_stops_it_with_the_one_refusal_and_retires_nothing(world, monkeypatch, read):
    push(world, **{"a.py": "abc\n", "gone.py": "x\n"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    c, graph = connector()
    await c.run_sync()
    records = sorted(graph.records)
    world.diff([], False, ["gone.py"])  # the next sync has a record to retire
    world.commit()
    _worker_ended(world)
    owner = LocalRepoConnector if read == "_sync_finished" else store.Repo  # ``_sync_finished``: after the listing, when the sync records what it left out
    real, taken = getattr(owner, read), []

    def take_the_marker():
        if not taken:
            (world.dir / "repo.json").unlink()
            taken.append(_folder_state(world))  # from here on the sync writes nothing into what the removal left

    if read == "_sync_finished":
        async def hooked(self, *args, **kwargs):
            take_the_marker()
            return await real(self, *args, **kwargs)
    else:
        def hooked(self, *args, **kwargs):
            take_the_marker()
            return real(self, *args, **kwargs)

    monkeypatch.setattr(owner, read, hooked)
    try:
        await c.run_sync()
        outcome = None
    except (ValueError, scan.WalkFailed) as exc:  # a refusal before the listing reaches the caller as the connector's ValueError
        outcome = exc
    assert taken
    if read == "_sync_finished":
        assert outcome is None  # listed and retired before the removal: there is no status left to keep, and none is written
    else:
        assert outcome is not None and REPOSITORY_REMOVED in str(outcome) and str(world.dir) not in str(outcome), outcome
        assert sorted(graph.records) == records
    def without_its_own_reader_mark(state):  # the sync takes away the mark it made before the removal began, and only that
        return state[0], {k: v for k, v in state[1].items() if not k.startswith("readers")}, {k: v for k, v in state[2].items() if not k.startswith("readers")}

    after = _folder_state(world)
    assert without_its_own_reader_mark(after) == without_its_own_reader_mark(taken[0])
    assert {k for k in after[2] if k.startswith("readers/")} <= {k for k in taken[0][2] if k.startswith("readers/")}


@pytest.mark.parametrize("locks", [(".repo.lock",), (".build.lock",), (".repo.lock", ".build.lock")])
def test_a_folder_holding_only_the_lock_files_a_refused_call_makes_is_not_a_leftover(world, locks):
    """A call refused on a key that was never registered may still have made a lock file: that is not what a removal left, so the key registers."""
    fresh = store.Repo("org-1", "u1", "repo-key-0003")
    fresh.dir.mkdir(parents=True)
    for name in locks:
        (fresh.dir / name).touch()
    assert not fresh.leftover()
    fresh.save_meta(name="fresh")
    assert fresh.exists() and fresh.meta()["name"] == "fresh"


@pytest.mark.parametrize("removing", [True, False])
def test_a_removal_by_connector_finishes_a_leftover_whoever_it_was_left_by(world, monkeypatch, removing):
    """With no marker there is no connector to compare: the connector-deleted event finishes what a failed removal left, whichever connector's
    ``.removing`` it holds, or with none. A repository with a marker is left alone unless it is the connector's (the test after this one)."""
    world.save_meta(connectorId="c2")
    _leftover_with_a_running_sync(world, monkeypatch)
    if removing:
        assert json.loads((world.dir / ".removing").read_text())["connectorId"] == "c2"
    else:
        (world.dir / ".removing").unlink()
    assert world.destroy("c1") is True and not world.dir.exists()


def test_a_removal_by_connector_leaves_another_connectors_repository(world):
    world.save_meta(connectorId="c2")
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    assert world.destroy("c1") is False and world.exists() and world.manifest()


@pytest.fixture
def unlistable_leftover(world):
    """``world`` with its marker gone and its folder made unlistable (mode 0300); the mode is given back after the test."""
    if os.geteuid() == 0:
        pytest.skip("root lists any folder")
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    (world.dir / "repo.json").unlink()
    world.dir.chmod(0o300)
    yield world
    if world.dir.exists():
        world.dir.chmod(0o700)


def test_a_folder_with_no_marker_that_cannot_be_listed_is_not_answered_as_no_folder(unlistable_leftover, caplog):
    """``leftover`` tells "cannot be looked at" from "not there": the listing's error is raised and logged (no path in the line), a folder that is
    there is a leftover again once it can be listed, and a missing folder, or a key path that is not a folder, is still no leftover."""
    world = unlistable_leftover
    with caplog.at_level(logging.ERROR, logger=store.logger.name), pytest.raises(PermissionError) as raised:
        world.leftover()
    mine = [r for r in caplog.records if r.name == store.logger.name]
    fields = failure_line(mine, "local_repo.folder_unlistable", classify_error(raised.value), logging.ERROR, str(world.dir), handler="leftover")
    assert fields["repo_key"] == world.key
    world.dir.chmod(0o700)
    assert world.leftover()
    shutil.rmtree(world.dir)
    assert not world.leftover()
    world.dir.write_text("not a folder")
    assert not world.leftover()


def test_a_sync_pin_on_a_folder_with_no_marker_that_cannot_be_listed_is_refused_as_unreadable_state(unlistable_leftover):
    """The sync's pin is refused like any unreadable state (``state_unreadable``), not with the system's error, whose text is the store path."""
    with pytest.raises(store.StoreError) as refused:
        unlistable_leftover.pin()
    assert refused.value.reason == "state_unreadable" and str(unlistable_leftover.dir) not in str(refused.value)


def test_a_marker_is_not_written_over_a_folder_with_no_marker_that_cannot_be_listed(unlistable_leftover):
    """``save_meta`` cannot tell whether a removal left the folder: it raises the listing's error and writes no marker over the contents."""
    with pytest.raises(PermissionError):
        unlistable_leftover.save_meta(name="again")
    unlistable_leftover.dir.chmod(0o700)
    assert not unlistable_leftover.exists() and unlistable_leftover.leftover()


@pytest.mark.parametrize("marker", ["names-a-connector", "names-none", "names-an-empty-string", "holds-an-empty-object", "cannot-be-decoded", "none",
                                    "none-and-no-folder"])
def test_a_removal_of_what_no_connector_claims_leaves_only_a_repository_whose_marker_names_one(world, marker):
    """``remove_unclaimed``: a marker naming a connector is left (False); a marker naming none, holding ``{}`` or that cannot be decoded, a folder
    with no marker, and a missing folder all go, so a damaged or half-registered repository stays deletable."""
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    if marker == "names-a-connector":
        world.save_meta(connectorId="c2")
    elif marker == "names-none":
        world.save_meta(connectorId=None)
    elif marker == "names-an-empty-string":
        world.save_meta(connectorId="")
    elif marker == "holds-an-empty-object":
        (world.dir / "repo.json").write_text("{}")
    elif marker == "cannot-be-decoded":
        (world.dir / "repo.json").write_text("{not json")
    elif marker == "none":
        (world.dir / "repo.json").unlink()
    else:
        shutil.rmtree(world.dir)
    if marker == "names-a-connector":
        assert world.remove_unclaimed() is False and world.exists() and world.manifest()
    else:
        assert world.remove_unclaimed() is True and not world.dir.exists()


@pytest.mark.parametrize("error", [errno.EIO, errno.EACCES, errno.EMFILE], ids=["EIO", "EACCES", "EMFILE"])
def test_a_removal_of_what_no_connector_claims_removes_nothing_when_the_marker_cannot_be_read(world, monkeypatch, error):
    """A marker the system fails to read (not one that cannot be decoded): whether a connector claims it cannot be told, so it is raised as
    ``state_unreadable`` and nothing is removed."""
    world.save_meta(connectorId="c2")
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        if self.name == "repo.json":
            raise OSError(error, os.strerror(error))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    with pytest.raises(store.StoreError) as refused:
        world.remove_unclaimed()
    monkeypatch.setattr(Path, "read_text", real)
    assert refused.value.reason == "state_unreadable"
    assert world.exists() and world.meta()["connectorId"] == "c2" and world.manifest()


def test_a_removal_of_what_no_connector_claims_holds_the_repository_lock_while_it_removes(world, monkeypatch):
    """The look and the removal are one step under the lock: while ``destroy`` runs, another thread cannot take the repository lock."""
    (world.dir / "repo.json").unlink()
    real, taken_by_another = store.Repo.destroy, []

    def destroy(self, *args, **kwargs):
        lock = store._lock_for(str(self.dir))
        probe = threading.Thread(target=lambda: taken_by_another.append(lock.acquire(blocking=False) and (lock.release() or True)))
        probe.start()
        probe.join(10)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(store.Repo, "destroy", destroy)
    assert world.remove_unclaimed() is True and not world.dir.exists()
    assert taken_by_another == [False]


@pytest.mark.parametrize("removal", ["clear_leftover", "remove_unclaimed"])
def test_a_removal_of_a_leftover_looks_only_once_it_holds_the_repository_lock(world, monkeypatch, removal):
    """The removal waits for the repository lock while the key is registered again (the leftover cleared, a marker naming a connector written).
    It looks under the lock, so it sees the new repository and leaves it; a look made before the lock would remove it. The registration starts
    once the removal's thread is at the lock, however long that thread took to get there."""
    push(world, **{"a.py": "abc\n"})
    _worker_ended(world)
    (world.dir / "repo.json").unlink()
    assert world.leftover()
    real, real_enter = getattr(store.Repo, removal), store._RepoLock.__enter__
    at_lock, answers, worker = threading.Event(), [], []

    def entering(self):
        if worker and threading.current_thread() is worker[0]:
            at_lock.set()
        return real_enter(self)

    monkeypatch.setattr(store._RepoLock, "__enter__", entering)
    waiting = threading.Thread(target=lambda: answers.append(getattr(store.Repo("org-1", "u1", KEY), removal)()))
    worker.append(waiting)
    with world._lock:
        waiting.start()
        reached = at_lock.wait(10)
        if reached:
            assert real(world) is True
            world.save_meta(name="new", connectorId="c9")
    waiting.join(30)
    assert reached and not waiting.is_alive() and answers == [False]
    assert world.exists() and world.meta()["connectorId"] == "c9"
