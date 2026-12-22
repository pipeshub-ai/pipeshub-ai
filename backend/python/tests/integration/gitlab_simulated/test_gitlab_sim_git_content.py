"""Code file contents come from git: one size-filtered fetch per project at sync, batched fetches at index time, no API call per file.

A file over 5 MiB is never downloaded: the host leaves it out of the filtered fetch and the record stores why (the over-limit marker on
its code-file document). Sizes are stored on every record the git path builds. ``@pytest.mark.git`` gives the world its git host; the
connector's cache lives in the world's own directory.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.content_cache import layout
from app.connectors.core.code_file_limits import CODE_FILE_MAX_SIZE_BYTES as LIMIT
from app.connectors.sources.gitlab import git_sync
from app.connectors.sources.gitlab.code_scheme import read_code_scheme
from app.connectors.sources.gitlab.git_content import FIELD_TIP
from app.connectors.sources.gitlab.repos import KEEP_SETTLED_PACKS
from tests.integration.gitlab_simulated.test_gitlab_sim_git_listing import blob

pytestmark = pytest.mark.git

SMALL = {
    "README.md": "# project\n",
    "src/app.py": "print('hi')\n" * 200,
    "src/util/helpers.py": "def h():\n    return 1\n",
    "empty/__init__.py": "",
    "data/blob.txt": bytes(range(256)) * 400,
}


def raw_calls(world, since: int) -> list[str]:
    """API calls that read a file's content (the per-file path this slice removes)."""
    return [c.path for c in world.api_calls(since=since) if "/repository/files/" in c.path and "/.gitattributes" not in c.path]


def filtered_fetches(world, since: int = 0) -> int:
    """Fetches the host served that asked for the size filter (the content fetch; the listing's is ``blob:none``)."""
    return sum(1 for body in world.git_host.bodies[since:] if b"filter blob:limit" in body)


async def docs(world) -> dict[str, dict]:
    return await world.live_docs()


async def code_file_docs(world, p) -> dict[str, dict]:
    """The code-file documents (the over-limit marker lives here) by file path."""
    nodes = await world.graph.get_nodes_by_filters(CollectionNames.CODE_FILES.value, {"connectorId": world.connector_id})
    return {n["filePath"]: n for n in nodes}


def forget_commit(world, p, sha: str) -> None:
    """The host no longer has ``sha`` (as after its housekeeping prune): the refs that kept it are dropped and it is pruned."""
    bare = world.gl.git_mirror.bare(p)
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    refs = subprocess.run(["git", f"--git-dir={bare}", "for-each-ref", "--format=%(refname) %(objectname)", "refs/mirror"],
                          capture_output=True, text=True, env=env, check=True).stdout.splitlines()
    for line in refs:
        name, _, target = line.partition(" ")
        if target == sha:
            subprocess.run(["git", f"--git-dir={bare}", "update-ref", "-d", name], check=True, env=env)
    subprocess.run(["git", f"--git-dir={bare}", "reflog", "expire", "--expire=now", "--all"], check=True, env=env)
    subprocess.run(["git", f"--git-dir={bare}", "gc", "--prune=now", "-q"], check=True, env=env)


async def test_bytes_equal_base(world, org) -> None:
    """Every indexed file's bytes are the commit's; nothing is read file by file through the API; the sizes are stored."""
    gl, p = world.gl, org["project"]
    gl.commit(p, SMALL)
    since = len(gl.calls)
    await world.sync()
    assert raw_calls(world, since) == [], "no per-file API call at sync or at index time"
    tree = world.code_tree(p)
    stored = await docs(world)
    for path, content in SMALL.items():
        body = content if isinstance(content, bytes) else content.encode()
        if path == "empty/__init__.py":
            continue  # an empty file is never streamed by the indexer (its record may have no stream)
        assert await world.index_read(blob(p, path)) == body == tree[path], path
        assert stored[blob(p, path)]["sizeInBytes"] == len(body), path
    assert stored[blob(p, "empty/__init__.py")]["sizeInBytes"] == 0
    assert raw_calls(world, since) == [], "reading the files back made no API call"
    assert (await world.diff()).clean()


async def test_size_boundary(world, org) -> None:
    """Exactly 5 MiB is indexed, one byte more is marked at sync with the reason and never downloaded."""
    gl, p = world.gl, org["project"]
    exact = os.urandom(LIMIT)
    over = os.urandom(LIMIT + 1)
    gl.commit(p, {"ok.py": "ok = 1\n", "exact.bin.txt": exact, "over.bin.txt": over, "huge.txt": os.urandom(LIMIT + 4096)})
    since = len(gl.calls)
    await world.sync()
    git = world.connector.repos.git
    stored, marks = await docs(world), await code_file_docs(world, p)
    assert stored[blob(p, "exact.bin.txt")]["sizeInBytes"] == LIMIT
    assert marks["exact.bin.txt"].get("sourceOverSizeLimit") is False
    for name in ("over.bin.txt", "huge.txt"):
        record = stored[blob(p, name)]
        assert record["indexingStatus"] == "AUTO_INDEX_OFF", name
        assert "content-indexing limit" in (record.get("reason") or ""), record.get("reason")
        assert record.get("sizeInBytes") is None, "no size is invented for a file that was not read"
        assert marks[name]["sourceOverSizeLimit"] is True, name
    assert git.stats["bytes"] < LIMIT + 1024 * 1024, f"only the 5 MiB file was downloaded ({git.stats['bytes']} bytes)"
    assert raw_calls(world, since) == [], "no raw read, so no API call to learn that a file is large"
    assert await world.index_read(blob(p, "exact.bin.txt")) == exact


async def test_incremental_with_tip(world, org) -> None:
    """The previous synced commit is the negotiation tip, so a copy, an empty file and a file re-added from older history are sized
    from what is held and what arrived, and a new large file is the only one called over the limit; one small push costs its file."""
    gl, p = world.gl, org["project"]
    readd = "def old():\n    return 'from older history'\n" * 30
    shared = "def shared():\n    return 7\n" * 40
    gl.commit(p, {"src/a.py": shared, "pkg/__init__.py": "", "old.py": readd, "keep.py": "keep = 1\n" * 50})
    await world.sync()
    gl.commit(p, {"old.py": None})
    await world.sync()
    tip_before = (await read_code_scheme(world.connector.record_sync_point, p.id)).get(FIELD_TIP)
    assert tip_before == p.branches[p.default_branch], "the tip is the last commit whose content step finished"
    new_big = os.urandom(LIMIT + 4096)
    gl.commit(p, {
        "old.py": readd, "copy/a_copy.py": shared, "other/__init__.py": "", "big/new.bin.txt": new_big,
        "fresh.py": "fresh = 'new'\n" * 10,
    })
    since, fetched_before = len(gl.calls), world.connector.repos.git.stats["bytes"]
    log_mark = len(world.logs.records)
    await world.sync()
    spent = world.connector.repos.git.stats["bytes"] - fetched_before
    assert spent <= len(readd) + len("fresh = 'new'\n" * 10) + 64 * 1024, f"a push of two small files cost {spent} bytes"
    messages = "\n".join(r.getMessage() for r in world.logs.records[log_mark:])
    assert ", tip)" in messages, "the incremental fetch ran with the tip"
    stored, marks = await docs(world), await code_file_docs(world, p)
    for path, content in {"old.py": readd, "copy/a_copy.py": shared, "fresh.py": "fresh = 'new'\n" * 10}.items():
        assert stored[blob(p, path)]["sizeInBytes"] == len(content.encode()), path
        assert await world.index_read(blob(p, path)) == content.encode(), path
        assert marks[path].get("sourceOverSizeLimit") is False, f"{path} is small, not over the limit"
    assert stored[blob(p, "other/__init__.py")]["sizeInBytes"] == 0, "an empty file is small"
    assert stored[blob(p, "big/new.bin.txt")]["indexingStatus"] == "AUTO_INDEX_OFF"
    assert marks["big/new.bin.txt"]["sourceOverSizeLimit"] is True
    assert raw_calls(world, since) == []
    assert (await world.diff()).clean()


async def test_tip_dropped(world, org) -> None:
    """A tip the host no longer has costs one more fetch, never a record of a small file marked over the limit and never a raw call."""
    gl, p = world.gl, org["project"]
    body = "x = 1\n" * 60
    gl.commit(p, {"a.py": body, "b/__init__.py": "", "c.py": "c = 3\n"})
    await world.sync()
    tip = (await read_code_scheme(world.connector.record_sync_point, p.id)).get(FIELD_TIP)
    assert tip
    forget_commit(world, p, tip)
    gl.commit(p, {"copy.py": body, "d.py": "d = 4\n", "big.bin.txt": os.urandom(LIMIT + 1)})
    since_git, since = len(world.git_host.bodies), len(gl.calls)
    await world.sync()
    assert filtered_fetches(world, since_git) <= 2, "one content fetch (and the tip's failed one)"
    stored, marks = await docs(world), await code_file_docs(world, p)
    for path in ("copy.py", "d.py", "a.py", "c.py"):
        assert marks[path].get("sourceOverSizeLimit") is not True, f"{path} is small: marked over the limit"
        assert stored[blob(p, path)]["sizeInBytes"] is not None, path
    assert marks["big.bin.txt"]["sourceOverSizeLimit"] is True
    assert raw_calls(world, since) == []


async def test_reindex_batched(world, org) -> None:
    """1,000 records whose bytes were evicted are read back with at most two fetches and no API call; sizes are in place."""
    gl, p = world.gl, org["project"]
    files = {f"mod{i // 50:02d}/f{i:04d}.py": f"value = {i}\n" * 5 for i in range(1_000)}
    gl.commit(p, files)
    await world.sync()
    git = world.connector.repos.git
    key = git.key_of(p.id)
    cache = git.content
    from app.connectors.core.base.content_cache import layout
    shutil.rmtree(layout.content_dir(git.cache_root, key))  # the cache lost the bytes
    await cache.restart_server(key)
    since, before = len(gl.calls), len(world.git_host.bodies)
    ids = [blob(p, path) for path in files]
    bodies = await asyncio.gather(*(world.index_read(i) for i in ids))
    assert bodies == [files[path].encode() for path in files]
    assert raw_calls(world, since) == []
    posts = sum(1 for b in world.git_host.bodies[before:] if b"want " in b)
    assert posts <= 2, f"{posts} fetches for 1,000 misses"


@pytest.fixture
def instant(monkeypatch) -> None:
    async def now(_seconds: float) -> None:
        return None

    monkeypatch.setattr(git_sync, "_sleep", now)


def rename_project(world, p, name: str) -> None:
    """The project is renamed on the host: its repository moves with it."""
    old = world.gl.git_mirror.bare(p)
    p.old_paths.append(p.path_with_namespace)
    p.path = name
    shutil.move(str(old), str(world.gl.git_mirror.bare(p)))


async def _dropped_by_filters(world, org) -> None:
    world.set_sync_filter("exclude_paths", ["docs/"])


async def _dropped_by_rename(world, org) -> None:
    rename_project(world, org["project"], "widgets-renamed")


async def _dropped_by_repository_off(world, org) -> None:
    p = org["project"]
    p.repository_enabled = False
    await world.sync()
    p.repository_enabled = True


@pytest.mark.parametrize("change", [_dropped_by_filters, _dropped_by_rename, _dropped_by_repository_off],
                         ids=["exclude_added", "project_renamed", "repository_off_then_on"])
async def test_tip_dropped_by_the_events_that_rekey_or_remove_records(world, org, instant, change) -> None:
    """Each event that deletes or re-keys the project's code, or changes what the filters keep, drops the tip: the next content step is
    one fetch with no tip (so a small file is never read as over the limit), costs no raw call, and the tip is written again after."""
    gl, p = world.gl, org["project"]
    body = "same = 1\n" * 80
    gl.commit(p, {"a.py": body, "docs/d.py": "d = 1\n", "b/__init__.py": "", "c/__init__.py": ""})
    await world.sync()
    assert (await read_code_scheme(world.connector.record_sync_point, p.id)).get(FIELD_TIP)
    await change(world, org)
    gl.commit(p, {"copy.py": body, "new/__init__.py": "", "huge.bin.txt": os.urandom(LIMIT + 1)})
    since_git, since, mark = len(world.git_host.bodies), len(gl.calls), len(world.logs.records)
    await world.sync()
    messages = "\n".join(r.getMessage() for r in world.logs.records[mark:])
    assert ", no tip)" in messages and ", tip)" not in messages, "the tip was not used"
    assert filtered_fetches(world, since_git) <= 1, "one content fetch"
    assert raw_calls(world, since) == []
    marks = await code_file_docs(world, p)
    assert marks["huge.bin.txt"]["sourceOverSizeLimit"] is True
    for path in ("copy.py", "new/__init__.py", "a.py"):
        assert marks[path].get("sourceOverSizeLimit") is not True, f"{path} is small and was marked over the limit"
    assert (await read_code_scheme(world.connector.record_sync_point, p.id)).get(FIELD_TIP) == p.branches[p.default_branch]


async def test_content_rate_limited(world, org, instant) -> None:
    """A git rate limit in the content step defers the project's code (nothing is written, no raw API call), and at index time it
    holds the connector's indexing for the wait instead of reading files through the API."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n", "b.py": "b = 2\n"})
    await world.sync()
    git = world.connector.repos.git
    opened = git.open

    async def open_then_limit(*args: object, **kwargs: object) -> object:
        ready = await opened(*args, **kwargs)
        world.git_host.fault = "rate_limited"
        return ready

    git.open = open_then_limit
    gl.commit(p, {"c.py": "c = 3\n"})
    since = len(gl.calls)
    err = await world.sync(expect_error=True)
    git.open = opened
    assert "rate_limit" in str(err)
    assert raw_calls(world, since) == []
    assert blob(p, "c.py") not in await docs(world), "nothing was written for the deferred project"
    world.git_host.fault = None
    git._blocked_until = 0.0
    await world.sync()
    assert await world.index_read(blob(p, "c.py")) == b"c = 3\n"
    # Index time: the bytes are gone from the cache and the host refuses.
    shutil.rmtree(git.content.content_dir(git.key_of(p.id)))
    await git.content.restart_server(git.key_of(p.id))
    world.git_host.fault = "rate_limited"
    since = len(gl.calls)
    with pytest.raises(Exception) as paused:
        await world.index_read(blob(p, "a.py"))
    assert getattr(paused.value, "status_code", None) == 429
    assert (paused.value.headers or {}).get("X-Source-Paused-Scope") == "connector"
    assert raw_calls(world, since) == [], "a git rate limit at index time never becomes a raw API call"


async def test_upgrade_backfills_sizes_without_reindexing(world, org) -> None:
    """Records written before sizes were kept get their size (and the over-limit marker) from the first fetch that ran with no tip: metadata
    only, nothing of an unchanged record is queued for indexing."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n" * 30, "b/c.py": "c = 1\n" * 30, "e/__init__.py": "", "big.bin.txt": os.urandom(LIMIT + 10)})
    await world.sync()
    graph = world.graph
    stored = await docs(world)
    keys = [d["id"] for k, d in stored.items() if k.endswith((".py", ".txt"))]
    await graph.batch_update_nodes([{"_key": k, "sizeInBytes": None} for k in keys], CollectionNames.RECORDS.value)
    await graph.batch_update_nodes([{"_key": k, "sourceOverSizeLimit": None} for k in keys], CollectionNames.CODE_FILES.value)
    await world.connector.record_sync_point.update_sync_point(
        f"gitlab-code-scheme/{p.id}", {FIELD_TIP: "", "keepOnFullSync": True},
    )
    assert all(d.get("sizeInBytes") is None for d in (await docs(world)).values() if d["id"] in keys)
    gl.commit(p, {"later.py": "later = 1\n"})
    world.producer.events.clear()
    await world.sync(index=False)
    stored = await docs(world)
    assert stored[blob(p, "a.py")]["sizeInBytes"] == len(b"a = 1\n" * 30)
    assert stored[blob(p, "b/c.py")]["sizeInBytes"] == len(b"c = 1\n" * 30)
    assert stored[blob(p, "e/__init__.py")]["sizeInBytes"] == 0
    assert (await code_file_docs(world, p))["big.bin.txt"]["sourceOverSizeLimit"] is True
    changed = {(m.get("payload") or {}).get("recordId") for _, m in world.producer.events if isinstance(m, dict)}
    unchanged = {stored[blob(p, path)]["id"] for path in ("a.py", "b/c.py", "e/__init__.py", "big.bin.txt")}
    assert not (changed & unchanged), "a back-filled record was queued for indexing again"


async def test_a_failed_backfill_runs_again_on_the_next_change(world, org, monkeypatch) -> None:
    """A back-fill that fails leaves no tip, so the next content step fetches with none again and the sizes are back-filled then."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n" * 30, "big.bin.txt": os.urandom(LIMIT + 10)})
    await world.sync()
    stored = await docs(world)
    keys = [d["id"] for k, d in stored.items() if k.endswith((".py", ".txt"))]
    await world.graph.batch_update_nodes([{"_key": k, "sizeInBytes": None} for k in keys], CollectionNames.RECORDS.value)
    await world.graph.batch_update_nodes([{"_key": k, "sourceOverSizeLimit": None} for k in keys], CollectionNames.CODE_FILES.value)
    await world.connector.record_sync_point.update_sync_point(f"gitlab-code-scheme/{p.id}", {FIELD_TIP: "", "keepOnFullSync": True})
    content = world.connector.repos.git.content
    real, calls = content.present_sizes, [0]

    async def fails_once(*args, **kwargs):  # noqa: ANN202
        if sys._getframe(1).f_code.co_name == "_backfill_sizes":  # the fetch reads the cache the same way
            calls[0] += 1
            if calls[0] == 1:
                raise ConnectionError("store unavailable")
        return await real(*args, **kwargs)

    monkeypatch.setattr(content, "present_sizes", fails_once)
    gl.commit(p, {"later.py": "later = 1\n"})
    await world.sync(index=False)
    assert (await docs(world))[blob(p, "a.py")].get("sizeInBytes") is None
    assert not (await read_code_scheme(world.connector.record_sync_point, p.id)).get(FIELD_TIP), "a tip would end the back-fill"
    gl.commit(p, {"later2.py": "later = 2\n"})
    await world.sync(index=False)
    assert calls[0] == 2
    assert (await docs(world))[blob(p, "a.py")]["sizeInBytes"] == len(b"a = 1\n" * 30)
    assert (await code_file_docs(world, p))["big.bin.txt"]["sourceOverSizeLimit"] is True
    assert (await read_code_scheme(world.connector.record_sync_point, p.id)).get(FIELD_TIP) == p.branches[p.default_branch]


# --- cache, eviction, marker and restart cases -------------------------------------------------------------------------
def _packs(world, p) -> list[str]:
    git = world.connector.repos.git
    d = layout.content_dir(git.cache_root, git.key_of(p.id)) / "objects" / "pack"
    return sorted(n for n in os.listdir(d) if n.endswith(".pack")) if d.is_dir() else []


def _content_bytes(world, p) -> int:
    git = world.connector.repos.git
    d = layout.content_dir(git.cache_root, git.key_of(p.id))
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) if d.exists() else 0


async def test_marker_cleared_when_rewritten_without_git(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n", "big.txt": os.urandom(LIMIT + 1)})
    await world.sync()
    assert (await code_file_docs(world, p))["big.txt"]["sourceOverSizeLimit"] is True
    world.connector.repos.git.mode = "api"  # git off (kill switch / fallback): the API path rewrites the record
    gl.commit(p, {"big.txt": "now small\n"})
    await world.sync()
    marks = await code_file_docs(world, p)
    assert marks["big.txt"].get("sourceOverSizeLimit") is not True, "stale over-limit marker kept on a now-small file"
    assert await world.index_read(blob(p, "big.txt")) == b"now small\n"


async def test_incremental_edit_uses_the_tip(world, org) -> None:
    gl, p = world.gl, org["project"]
    filler = {f"lib/m{i:03d}.py": (f"# module {i}\n" + "".join(f"v{j} = {i * j}\n" for j in range(400))) for i in range(150)}
    body = "".join(f"line_{i} = {i}\n" for i in range(3000))
    gl.commit(p, {**filler, "edit_me.py": body})
    await world.sync()
    gl.commit(p, {"edit_me.py": "# edited\n" + body})
    git = world.connector.repos.git
    before, mark = git.stats["bytes"], len(world.logs.records)
    await world.sync()
    spent = git.stats["bytes"] - before
    messages = "\n".join(r.getMessage() for r in world.logs.records[mark:])
    assert await world.index_read(blob(p, "edit_me.py")) == ("# edited\n" + body).encode()
    assert ", tip)" in messages, "the edit fell back to a fetch with no tip"
    assert spent <= len(body) + 64 * 1024, f"one-file edit cost {spent} bytes"


async def test_packs_evicted_once_indexed(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 0\n"})
    await world.sync()
    n0 = len(_packs(world, p))
    for i in range(1, 9):
        gl.commit(p, {f"f{i}.py": f"v = {i}\n" * 2000})
        await world.sync()  # world.sync indexes every queued record
    n1 = len(_packs(world, p))
    assert n1 <= KEEP_SETTLED_PACKS + 1, f"{n1} packs after 8 incrementals (from {n0}): the indexed ones are not evicted"
    assert n1 < 9, "the directory grew by a pack per run"
    # A pack whose blobs are all replaced goes at once, whatever the bound: rewrite every file and the old packs are superseded.
    for i in range(1, 9):
        gl.commit(p, {f"f{i}.py": f"v = {i + 100}\n" * 2000})
    gl.commit(p, {"a.py": "a = 1\n"})
    await world.sync()
    n2 = len(_packs(world, p))
    assert n2 <= 2, f"{n2} packs hold only blobs no record has any more"


async def test_packs_of_records_not_yet_indexed_are_kept(world, org) -> None:
    """A pack goes only once no record waiting to be indexed has one of its blobs: the manifests name them, and the files are still readable."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 0\n"})
    await world.sync(index=False)
    for i in range(1, 4):
        gl.commit(p, {f"f{i}.py": f"v = {i}\n" * 500})
        await world.sync(index=False)
    assert len(_packs(world, p)) == 4, "a pack of a record still queued was evicted"
    since = len(gl.calls)
    for i in range(1, 4):
        assert await world.index_read(blob(p, f"f{i}.py")) == (f"v = {i}\n" * 500).encode()
    assert raw_calls(world, since) == []


async def test_no_pack_of_a_queued_record_is_evicted_however_many_there_are(world, org) -> None:
    """More unindexed runs than the bound of kept packs: every pack stays (the bound is for indexed ones), and reading every file
    afterwards makes no fetch at all."""
    gl, p = world.gl, org["project"]
    runs = KEEP_SETTLED_PACKS + 4
    for i in range(runs):
        gl.commit(p, {f"n{i}.py": f"n = {i}\n" * 400})
        await world.sync(index=False)
    assert len(_packs(world, p)) >= runs, "a pack of a record still queued was evicted"
    before, since = len(world.git_host.bodies), len(gl.calls)
    for i in range(runs):
        assert await world.index_read(blob(p, f"n{i}.py")) == (f"n = {i}\n" * 400).encode()
    assert len(world.git_host.bodies) == before and raw_calls(world, since) == [], "a file was fetched again at index time"


async def test_read_after_restart_keeps_the_cache(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n" * 10, "b.py": "b = 2\n" * 10})
    await world.sync()
    git = world.connector.repos.git
    content = layout.content_dir(git.cache_root, git.key_of(p.id))
    assert content.exists()
    await world.restart()  # a connector service restart: the account is read only by the next sync
    git = world.connector.repos.git
    before, since = len(world.git_host.bodies), len(gl.calls)
    assert await world.index_read(blob(p, "a.py")) == b"a = 1\n" * 10
    wants = sum(1 for b in world.git_host.bodies[before:] if b"want " in b)
    raws = raw_calls(world, since)
    assert raws == [], "a read after a restart went to the API"
    assert wants == 0 and content.exists(), "the cache filled by the sync was dropped by a read after a restart"


async def test_evicted_cache_never_downloads_oversize(world, org) -> None:
    gl, p = world.gl, org["project"]
    files = {f"m/f{i:03d}.py": f"x = {i}\n" * 3 for i in range(300)}
    big = os.urandom(LIMIT + 1)
    gl.commit(p, {**files, "big.txt": big, "exact.txt": os.urandom(LIMIT)})
    await world.sync()
    git = world.connector.repos.git
    key = git.key_of(p.id)
    shutil.rmtree(layout.content_dir(git.cache_root, key))
    await git.content.restart_server(key)
    before_bytes, since = git.stats["bytes"], len(gl.calls)
    ids = [blob(p, x) for x in files]
    # two waves 1 s apart: the second is inside the storm window (whole-commit fetch)
    await asyncio.gather(*(world.index_read(i) for i in ids[:5]))
    await asyncio.sleep(1)
    await asyncio.gather(*(world.index_read(i) for i in ids[5:]))
    assert await world.index_read(blob(p, "exact.txt")) is not None
    with pytest.raises(Exception) as over:
        await world.index_read(blob(p, "big.txt"))
    spent = git.stats["bytes"] - before_bytes
    assert getattr(over.value, "status_code", None) == 413
    assert spent < 2 * LIMIT + 1024 * 1024, f"{spent} bytes: the > 5 MiB blob was downloaded"
    assert raw_calls(world, since) == []
    present = await git.content.present_sizes(key, [(await docs(world))[blob(p, "big.txt")]["externalRevisionId"]])
    assert present == {}, "the over-limit blob is in content.git"


async def test_rename_keeps_size_and_marker(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"old/name.py": "keep = 1\n" * 40, "big.txt": os.urandom(LIMIT + 1)})
    await world.sync()
    gl.commit(p, {"old/name.py": None, "new/name.py": "keep = 1\n" * 40, "big.txt": None, "moved/big.txt": os.urandom(0) + (await _same(world, p))})
    since = len(gl.calls)
    await world.sync()
    stored, marks = await docs(world), await code_file_docs(world, p)
    assert stored[blob(p, "new/name.py")]["sizeInBytes"] == len("keep = 1\n" * 40)
    assert marks["moved/big.txt"]["sourceOverSizeLimit"] is True
    assert raw_calls(world, since) == []


async def _same(world, p) -> bytes:
    return world.code_tree(p)["big.txt"]


async def test_marker_shape(world, org) -> None:
    """The marker shape on the codeFiles document matches the record field and from_arango round-trips."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"big.txt": os.urandom(LIMIT + 1), "s.py": "s = 1\n"})
    await world.sync()
    rec_big = await world.graph.get_record_by_id((await docs(world))[blob(p, "big.txt")]["id"])
    rec_s = await world.graph.get_record_by_id((await docs(world))[blob(p, "s.py")]["id"])
    assert rec_big.source_over_size_limit is True and rec_big.size_in_bytes is None
    assert rec_s.source_over_size_limit is False and rec_s.size_in_bytes == 6
    nodes = await world.graph.get_nodes_by_filters(CollectionNames.CODE_FILES.value, {"connectorId": world.connector_id})
    assert {type(n.get("sourceOverSizeLimit")) for n in nodes} <= {bool}


async def test_backfill_uses_what_arrived(world, org) -> None:
    """Back-fill: the cache is dropped (a 403/404 at index time, an account change) between the no-tip fetch and the back-fill.
    A small record must not be marked over the limit because its blob is no longer in content.git."""
    from app.connectors.sources.gitlab.git_content import FIELD_TIP
    from harness_core.repos import git_cli

    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n" * 30, "b/c.py": "c = 1\n" * 30})
    await world.sync()
    stored = await docs(world)
    keys = [d["id"] for k, d in stored.items() if k.endswith(".py")]
    await world.graph.batch_update_nodes([{"_key": k, "sizeInBytes": None} for k in keys], CollectionNames.RECORDS.value)
    await world.graph.batch_update_nodes([{"_key": k, "sourceOverSizeLimit": None} for k in keys], CollectionNames.CODE_FILES.value)
    await world.connector.record_sync_point.update_sync_point(f"gitlab-code-scheme/{p.id}", {FIELD_TIP: "", "keepOnFullSync": True})
    repos = world.connector.repos
    original = repos._backfill_sizes

    async def dropped_first(project_id: int) -> None:
        await repos.git.drop_if_refused(repos.git.key_of(project_id), git_cli.GitFailure("not_found"))
        await original(project_id)

    repos._backfill_sizes = dropped_first
    gl.commit(p, {"later.py": "later = 1\n"})
    await world.sync(index=False)
    marks = await code_file_docs(world, p)
    assert marks["a.py"].get("sourceOverSizeLimit") is not True, "a 180-byte file marked over 5 MB"


# --- edits of existing files (thin-pack delta bases) -------------------------------------------------------------------
def _lines(n: int, tag: str = "") -> str:
    return "".join(f"line_{i} = {i}{tag}\n" for i in range(n))


async def test_rename_with_an_edit_uses_the_tip(world, org) -> None:
    """A renamed and edited file is sent as a delta against its old version, which the cache holds as the tip's blob."""
    gl, p = world.gl, org["project"]
    body = _lines(3000)
    gl.commit(p, {**{f"lib/m{i:03d}.py": _lines(300, str(i)) for i in range(100)}, "old/place.py": body})
    await world.sync()
    git = world.connector.repos.git
    gl.commit(p, {"old/place.py": None, "new/home.py": "# edited and moved\n" + body})
    before, mark = git.stats["bytes"], len(world.logs.records)
    since = len(gl.calls)
    await world.sync()
    spent = git.stats["bytes"] - before
    messages = "\n".join(r.getMessage() for r in world.logs.records[mark:])
    assert ", tip)" in messages and git.stats.get("tip_fallbacks", 0) == 0, "the rename with an edit fell back to a fetch with no tip"
    assert spent <= len(body) + 64 * 1024, f"{spent} bytes for one edited file"
    assert await world.index_read(blob(p, "new/home.py")) == ("# edited and moved\n" + body).encode()
    assert raw_calls(world, since) == []


async def test_a_base_the_cache_lacks_is_a_logged_and_counted_fallback_not_a_failure(world, org) -> None:
    """The cache lost the old version of a file that is then edited (evicted, or never downloaded): git sends the edit as a delta
    against it, the tip attempt fails, the head is fetched with no tip, the records are right, and the attempt is in the log and the
    stats. Nothing is retried for a base that will not appear."""
    gl, p = world.gl, org["project"]
    body = _lines(3000)
    gl.commit(p, {**{f"lib/m{i:03d}.py": _lines(300, str(i)) for i in range(100)}, "edit_me.py": body})
    await world.sync()
    git = world.connector.repos.git
    key = git.key_of(p.id)
    shutil.rmtree(layout.content_dir(git.cache_root, key))
    await git.content.restart_server(key)
    gl.commit(p, {"edit_me.py": "# edited\n" + body})
    before, mark, since = git.stats["bytes"], len(world.logs.records), len(gl.calls)
    await world.sync()
    messages = "\n".join(r.getMessage() for r in world.logs.records[mark:])
    assert await world.index_read(blob(p, "edit_me.py")) == ("# edited\n" + body).encode()
    assert (await docs(world))[blob(p, "edit_me.py")]["sizeInBytes"] == len(("# edited\n" + body).encode())
    assert raw_calls(world, since) == []
    assert git.stats.get("tip_fallbacks") == 1, "the delta base is not in the cache: the tip attempt fails once, and is not retried"
    assert "tip_failed" in messages, "a failed tip attempt is logged"
    assert "no tip)" in messages
    assert git.stats["bytes"] - before > 0, "the attempt's bytes are counted"
