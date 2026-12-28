"""Chunked blob-by-sha fetch, sizing checks, serving and eviction against a local smart-HTTP host
(part 2: fetch half)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import ssl
import stat
import subprocess
import time
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import git_spawn
from app.connectors.core.base.content_cache.content_fetch import (
    ChunkResult,
    ContentCache,
    GitRemote,
)
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.types import Budget, RepoKey, StopReason
from harness_core.repos.git_cli import GitFailure
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    git,
    https_pki,
    working_copy,
)
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = needs_setpriv

KEY = RepoKey("org1", "conn1", "repo1")
BUDGET = Budget(10 * 1024**3, 8 * 1024**3, 0, 10**6)
TOKEN = "ghp_NotARealToken0123456789"


class Never:
    def reason(self) -> StopReason | None:
        return None


class Flag:
    def __init__(self) -> None:
        self.on = False

    def reason(self) -> StopReason | None:
        return StopReason.EVENT if self.on else None


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


class Rig:
    def __init__(self, tmp: Path, host: GitHttpHost, ca: str, blobs: dict[str, bytes]) -> None:
        self.host, self.ca, self.blobs, self.tmp = host, ca, blobs, tmp
        self.url = f"https://localhost:{host.port}/acme/widgets.git"
        self.sha = {name: blob_sha(data) for name, data in blobs.items()}

    def cache(self, **kw) -> ContentCache:
        async def remote(_key: RepoKey) -> GitRemote:
            return GitRemote(self.url, TOKEN)

        return ContentCache(self.tmp / "cache", remote, ca_file=self.ca, tick_s=0.05, **kw)

    def plan(self, *names: str, index: int = 0, fsize: int = 0, known: bool = True) -> ChunkPlan:
        shas = tuple(self.sha[n] for n in names)
        sizes = tuple((self.sha[n], len(self.blobs[n])) for n in names) if known else ()
        return ChunkPlan(index, shas, sum(v for _, v in sizes), fsize, False, 0 if known else len(names), sizes)

    @property
    def uploads(self) -> int:
        return sum(1 for p in self.host.paths if p.endswith("git-upload-pack") and "service=" not in p)


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    blobs = {
        "a.txt": b"alpha\n" * 10,
        "b.txt": b"beta\r\n" * 10,
        "c.bin": os.urandom(2000),
        "d.bin": os.urandom(300_000),
        "e.bin": os.urandom(300_000),
        "f.bin": os.urandom(300_000),
        "g.bin": os.urandom(300_000),
    }
    seed = working_copy(tmp_path / "seed")
    for name, data in blobs.items():
        (seed / name).write_bytes(data)
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "all", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    yield Rig(tmp_path, host, str(tmp_path / "ca.pem"), blobs)
    await host.stop()


def packs(cache: ContentCache) -> list[str]:
    d = cache.content_dir(KEY) / "objects" / "pack"
    return sorted(os.listdir(d)) if d.is_dir() else []


async def test_a_chunk_is_one_request_without_a_filter_into_a_non_promisor_repo_with_measured_sizes(rig: Rig) -> None:
    cache = rig.cache()
    plan = rig.plan("a.txt", "b.txt", "c.bin")
    result = await cache.fetch_chunk(KEY, plan, stop=Never(), budget=BUDGET)
    assert result.failure is None and result.missing == () and result.fetched == 3
    assert result.sizes == {rig.sha[n]: len(rig.blobs[n]) for n in ("a.txt", "b.txt", "c.bin")}
    assert rig.uploads == 1, "one POST for the whole chunk"
    names = packs(cache)
    assert sum(n.endswith(".pack") for n in names) == sum(n.endswith(".idx") for n in names) == 1
    assert not any(n.endswith(".promisor") for n in names)
    config = (cache.content_dir(KEY) / "config").read_text()
    assert "url" not in config and "promisor" not in config.lower(), "no remote URL in any repo config"
    staging = cache.cache_dir / "org1" / "conn1" / "repo1" / "staging"
    assert not staging.exists() or os.listdir(staging) == []
    assert result.bytes_received > 0


async def test_a_one_blob_chunk_is_still_a_pack_not_a_loose_object(rig: Rig) -> None:
    """``fetch.unpackLimit=1``: git's default would unpack fewer than 100 objects loose, with no index to read."""
    cache = rig.cache()
    result = await cache.fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)
    assert result.failure is None and result.fetched == 1 and len(packs(cache)) >= 3


async def test_the_token_reaches_the_host_but_never_a_command_line(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[tuple[str, ...], dict[str, str]]] = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw) -> object:
        seen.append((tuple(argv), dict(kw.get("env") or {})))
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    cache = rig.cache()
    await cache.fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)
    expected = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert expected in rig.host.authorizations
    assert seen and all(TOKEN not in " ".join(argv) and expected not in " ".join(argv) for argv, _ in seen)
    fetches = [(a, e) for a, e in seen if "fetch" in a]
    assert fetches and all(TOKEN not in v for _, e in fetches for k, v in e.items() if k != "GIT_CONFIG_VALUE_0")
    reads = [e for a, e in seen if "cat-file" in a or "show-index" in a]
    assert reads and all(e["GIT_ALLOW_PROTOCOL"] == "" and e["GIT_NO_LAZY_FETCH"] == "1" for e in reads)
    assert all("GIT_CONFIG_COUNT" not in e for e in reads), "reads carry no token"


async def test_an_omitted_blob_is_absent_after_fetch_and_goes_to_rest_never_oversized(rig: Rig, tmp_path: Path) -> None:
    """(iii): a host that leaves out one wanted object (the wrapper drops the first want before the fetch)."""
    wrapper = tmp_path / "git-omit"
    wrapper.write_text(
        '#!/bin/sh\ncase " $* " in *" fetch "*) tail -n +2 | /usr/bin/git "$@";; *) exec /usr/bin/git "$@";; esac\n'
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    cache = rig.cache(git_bin=str(wrapper))
    plan = rig.plan("a.txt", "b.txt", "c.bin")
    steps = [s async for s in cache.fetch_plan(KEY, plan, stop=Never(), budget=BUDGET)]
    by = {s.disposition: s for s in steps}
    assert by["rest"].shas == (rig.sha["a.txt"],) and by["rest"].reason == "absent_after_fetch"
    assert set(by["present"].shas) == {rig.sha["b.txt"], rig.sha["c.bin"]}
    assert all(s.sizes == {} or s.disposition == "present" for s in steps)


async def test_an_unknown_sha_mid_list_goes_to_rest_and_the_rest_of_the_chunk_is_retried_once(rig: Rig) -> None:
    ghost = "ab" * 20
    plan = ChunkPlan(0, (rig.sha["a.txt"], ghost, rig.sha["b.txt"]), 0)
    cache = rig.cache()
    steps = [s async for s in cache.fetch_plan(KEY, plan, stop=Never(), budget=BUDGET)]
    kinds = {s.disposition: s for s in steps}
    assert kinds["rest"].shas == (ghost,) and kinds["rest"].reason == "not_our_ref"
    assert set(kinds["present"].shas) == {rig.sha["a.txt"], rig.sha["b.txt"]}
    assert rig.uploads == 2, "the first request is refused as a whole, then the rest is asked for once"


async def test_a_second_not_our_ref_defers_the_remaining_members(rig: Rig) -> None:
    g1, g2 = "ab" * 20, "cd" * 20
    plan = ChunkPlan(0, (g1, rig.sha["a.txt"], g2), 0)
    steps = [s async for s in rig.cache().fetch_plan(KEY, plan, stop=Never(), budget=BUDGET)]
    assert [s.disposition for s in steps if s.disposition == "present"] == []
    deferred = [s for s in steps if s.disposition == "deferred"]
    assert deferred and set(deferred[0].shas) == {rig.sha["a.txt"], g2}
    assert any(s.disposition == "rest" and s.shas == (g1,) for s in steps)


async def test_a_disk_breach_halves_the_chunk_and_a_single_member_above_the_budget_goes_to_rest(rig: Rig) -> None:
    """(ii): an RLIMIT_FSIZE of 400 KB holds one 300 KB blob per pack, never two; the 600 KB pair is halved."""
    names = ("d.bin", "e.bin")
    cache = rig.cache()
    plan = rig.plan(*names, fsize=400_000)
    steps = [s async for s in cache.fetch_plan(KEY, plan, stop=Never(), budget=BUDGET)]
    present = [sha for s in steps if s.disposition == "present" for sha in s.shas]
    assert set(present) == {rig.sha[n] for n in names}
    assert not [s for s in steps if s.disposition == "rest"]
    assert rig.uploads >= 3, "one failed whole, then each half"
    tiny = rig.plan("d.bin", "e.bin", fsize=100_000)
    steps = [s async for s in rig.cache().fetch_plan(RepoKey("o", "c", "r2"), tiny, stop=Never(), budget=BUDGET)]
    assert {s.disposition for s in steps} == {"rest"}
    assert {sha for s in steps for sha in s.shas} == {rig.sha["d.bin"], rig.sha["e.bin"]}
    assert all(s.reason == "disk_singleton" and s.failure and s.failure.kind == "disk" for s in steps)


async def test_a_plan_below_the_floor_makes_no_request(rig: Rig) -> None:
    plan = ChunkPlan(0, (rig.sha["a.txt"],), 0, 0, True)
    steps = [s async for s in rig.cache().fetch_plan(KEY, plan, stop=Never(), budget=BUDGET)]
    assert [(s.disposition, s.reason) for s in steps] == [("rest", "below_floor")]
    assert rig.host.paths == []


class Limited(GitHttpHost):
    """A host that refuses (413) an upload request body larger than ``limit`` bytes."""

    limit: int = 200

    async def _handle(self, request: object) -> object:
        from aiohttp import web

        if request.method == "POST" and (request.content_length or 0) > self.limit:
            self.paths.append(request.path_qs)
            return web.Response(status=413)
        return await super()._handle(request)


async def test_a_refused_want_list_is_halved_until_the_host_accepts_it(rig: Rig) -> None:
    ca, cert, key = https_pki(["localhost"])
    del ca
    (rig.tmp / "cert2.pem").write_text(cert)
    (rig.tmp / "key2.pem").write_text(key)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(rig.tmp / "cert.pem"), str(rig.tmp / "key.pem"))
    limited = Limited(rig.tmp / "srv")
    await limited.start("127.0.0.1", tls=tls)
    try:
        names = ("a.txt", "b.txt", "c.bin", "d.bin")
        rig.url = f"https://localhost:{limited.port}/acme/widgets.git"
        steps = [s async for s in rig.cache().fetch_plan(KEY, rig.plan(*names), stop=Never(), budget=BUDGET)]
    finally:
        await limited.stop()
    present = {sha for s in steps if s.disposition == "present" for sha in s.shas}
    assert present == {rig.sha[n] for n in names}
    assert sum(p.endswith("git-upload-pack") for p in limited.paths) > 3


async def test_read_blob_serves_blob_bytes_misses_for_absent_objects_and_picks_up_later_packs(rig: Rig) -> None:
    cache = rig.cache()
    try:
        await cache.fetch_chunk(KEY, rig.plan("a.txt", "b.txt"), stop=Never(), budget=BUDGET)
        assert await cache.read_blob(KEY, rig.sha["b.txt"]) == rig.blobs["b.txt"], "CRLF bytes as stored, not checkout"
        assert await cache.read_blob(KEY, rig.sha["c.bin"]) is None
        assert await cache.read_blob(KEY, "zz") is None and await cache.read_blob(KEY, "ab" * 20) is None
        await cache.fetch_chunk(KEY, rig.plan("c.bin", index=1), stop=Never(), budget=BUDGET)
        assert await cache.read_blob(KEY, rig.sha["c.bin"]) == rig.blobs["c.bin"], "a pack moved in under a live server"
        assert cache.server_restarts == 0
    finally:
        await cache.close()


async def test_a_corrupt_pack_is_a_miss_never_wrong_bytes_and_a_dead_server_restarts_on_the_next_read(rig: Rig) -> None:
    cache = rig.cache()
    try:
        await cache.fetch_chunk(KEY, rig.plan("a.txt", "c.bin"), stop=Never(), budget=BUDGET)
        assert await cache.read_blob(KEY, rig.sha["a.txt"]) == rig.blobs["a.txt"]
        server = cache._servers[KEY]
        os.kill(server.process.pid, 9)
        assert await cache.read_blob(KEY, rig.sha["a.txt"]) is None, "a server that exits is a miss"
        assert await cache.read_blob(KEY, rig.sha["a.txt"]) == rig.blobs["a.txt"], "and the next read starts a new one"
        await cache.restart_server(KEY)
        pack = next(p for p in (cache.content_dir(KEY) / "objects" / "pack").iterdir() if p.suffix == ".pack")
        data = bytearray(pack.read_bytes())
        data[len(data) // 2] ^= 0xFF
        pack.unlink()
        pack.write_bytes(bytes(data))
        got = await cache.read_blob(KEY, rig.sha["c.bin"])
        assert got is None or got == rig.blobs["c.bin"]
    finally:
        await cache.close()


async def test_eviction_restarts_the_server_so_the_unlinked_pack_is_unmapped(rig: Rig) -> None:
    """an unlinked pack stays mapped (and its disk in use) until the reader closes it."""
    cache = rig.cache()
    try:
        await cache.fetch_chunk(KEY, rig.plan("d.bin", "e.bin", index=7), stop=Never(), budget=BUDGET)
        assert await cache.read_blob(KEY, rig.sha["d.bin"]) == rig.blobs["d.bin"]
        pack_dir = cache.content_dir(KEY) / "objects" / "pack"
        for p in pack_dir.iterdir():  # what an eviction without the restart does
            p.unlink()
        assert cache.unlinked_mapped_bytes(KEY) >= 300_000, "control: the server still maps the deleted pack"
        await cache.restart_server(KEY)
        assert cache.unlinked_mapped_bytes(KEY) == 0
        await cache.fetch_chunk(KEY, rig.plan("f.bin", "g.bin", index=8), stop=Never(), budget=BUDGET)
        assert await cache.read_blob(KEY, rig.sha["f.bin"]) == rig.blobs["f.bin"]
        before = cache.server_restarts
        await cache.evict(KEY, 8)
        assert cache.server_restarts == before + 1
        assert cache.unlinked_mapped_bytes(KEY) == 0
        assert [p for p in pack_dir.iterdir() if p.suffix in {".pack", ".idx", ".members"}] == []
        assert await cache.read_blob(KEY, rig.sha["f.bin"]) is None
    finally:
        await cache.close()


async def test_a_trim_cancelled_while_a_read_holds_the_lock_leaves_the_server_for_close(rig: Rig) -> None:
    cache = rig.cache()
    await cache.fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)
    assert await cache.read_blob(KEY, rig.sha["a.txt"]) == rig.blobs["a.txt"]
    server = cache._servers[KEY]
    try:
        async with cache._locks[KEY]:  # a read of this repository is in progress
            trim = asyncio.ensure_future(cache.trim_servers(0))
            for _ in range(5):
                await asyncio.sleep(0)
            trim.cancel()
            with pytest.raises(asyncio.CancelledError):
                await trim
        await cache.close()
        assert server.process.returncode is not None, "the server left the registry alive: nothing stops it any more"
    finally:
        if server.process.returncode is None:
            server.process.kill()
            await server.process.wait()
        await cache.close()


async def test_every_pack_carries_a_members_manifest_a_later_run_can_evict_from(rig: Rig) -> None:
    """at the cache: a new process (no RepoIndex, no chunk map) evicts earlier chunks from their manifests."""
    first = rig.cache()
    members = {rig.sha["d.bin"]: ["rec-1", "rec-2"], rig.sha["e.bin"]: ["rec-3"]}
    await first.fetch_chunk(KEY, rig.plan("d.bin", "e.bin", index=0), stop=Never(), budget=BUDGET, members=members)
    await first.fetch_chunk(KEY, rig.plan("f.bin", index=1), stop=Never(), budget=BUDGET, members={rig.sha["f.bin"]: ["rec-4"]})
    await first.close()
    second = rig.cache()
    try:
        found = second.pack_members(KEY)
        assert len(found) == 2
        by_records = {m.record_ids: m for m in found}
        assert set(by_records) == {("rec-1", "rec-2", "rec-3"), ("rec-4",)}
        terminal = {"rec-1", "rec-2", "rec-3"}
        for m in found:
            if set(m.record_ids) <= terminal:
                await second.evict_packs(KEY, [m.pack])
        assert [m.record_ids for m in second.pack_members(KEY)] == [("rec-4",)]
        assert await second.read_blob(KEY, rig.sha["d.bin"]) is None
        assert await second.read_blob(KEY, rig.sha["f.bin"]) == rig.blobs["f.bin"]
        with pytest.raises(ValueError, match="not a pack name"):
            await second.evict_packs(KEY, ["../../etc"])
    finally:
        await second.close()


async def test_a_promisor_content_repository_is_never_read(rig: Rig) -> None:
    """a read there could lazily fetch or die at the first missing object (exit 128)."""
    cache = rig.cache()
    await cache.fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)
    pack_dir = cache.content_dir(KEY) / "objects" / "pack"
    (pack_dir / "pack-0000.promisor").write_text("")
    try:
        assert await cache.read_blob(KEY, rig.sha["a.txt"]) is None
        with pytest.raises(git_spawn.UnsafeRepository):
            await cache._read(cache.content_dir(KEY), ["cat-file", "--batch-check"], stdin=b"x\n")
    finally:
        await cache.close()


async def test_stop_kills_the_fetch_leaves_no_staging_dir_and_no_process(rig: Rig) -> None:
    rig.host.delay_s = 4
    flag = Flag()
    cache = rig.cache()
    time.monotonic()
    task = asyncio.ensure_future(cache.fetch_chunk(KEY, rig.plan("a.txt"), stop=flag, budget=BUDGET))
    await asyncio.sleep(1.0)
    flag.on = True
    result = await asyncio.wait_for(task, 10)
    assert result.failure is not None and result.failure.kind == "stopped"
    staging = cache.cache_dir / "org1" / "conn1" / "repo1" / "staging"
    assert not staging.exists() or os.listdir(staging) == []
    steps = [s async for s in cache.fetch_plan(KEY, rig.plan("a.txt"), stop=flag, budget=BUDGET)]
    assert [s.disposition for s in steps] == ["deferred"]


async def test_a_fetch_that_receives_no_byte_in_time_is_killed_at_the_first_byte_limit(rig: Rig) -> None:
    rig.host.delay_s = 4
    result = await rig.cache().fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET, limits=(1.0, 30.0))
    assert result.failure is not None and result.failure.kind == "stalled" and result.failure.detail == "first_byte"


async def test_a_chunk_killed_at_its_first_byte_limit_is_fetched_once_more_with_the_limit_the_kill_taught(rig: Rig) -> None:
    """Refetch once before the members go to REST. The host answers after a delay, the first attempt's limit is
    below it and ``on_stall`` (what a caller learns from the kill) lifts the second above it. The three figures are scaled
    from the first byte this host showed in a run with no delay, so a loaded machine moves them together."""
    seen: list[git_spawn.FetchObservation] = []
    probe = rig.cache(observer=seen.append, liveness=lambda _plan: (600.0, 600.0))
    parts = [s async for s in probe.fetch_plan(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)]
    assert [p.disposition for p in parts] == ["present"], parts
    answer = max(o.first_progress_s or 0.0 for o in seen if not o.killed)  # what this host, at this load, takes to say a first byte
    rig.host.delay_s = 8 * answer + 1.0
    first = 4 * answer + 0.5  # below the delay; the retry's limit is above it
    asked: list[float] = []
    factor = {"v": 1.0}

    def liveness(_plan: object) -> tuple[float, float]:
        asked.append(first * factor["v"])
        return asked[-1], 600.0

    def learn(_plan: object) -> None:
        factor["v"] *= 8

    cache = rig.cache(liveness=liveness, on_stall=learn)
    other = RepoKey(KEY.org_id, KEY.connector_id, "repo-2")  # its own content.git: the probe's blob is not there
    parts = [s async for s in cache.fetch_plan(other, rig.plan("a.txt"), stop=Never(), budget=BUDGET)]
    assert [p.disposition for p in parts] == ["present"], parts
    assert asked == [first, 8 * first], asked


async def test_the_retry_of_a_killed_chunk_reports_its_end_even_when_it_is_killed_too(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """whatever the first kill taught is spent when the retry ends; a retry killed too must not leave it for the next chunk. A
    chunk killed at its deadline twice is deferred to the next sync, not sent to per-file REST."""
    events: list[str] = []

    async def stalled(self: object, key: object, plan: object, **kw: object) -> ChunkResult:
        return ChunkResult(0, (), 0, GitFailure("stalled", "deadline"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", stalled)
    cache = rig.cache(on_stall=lambda _p: events.append("stall"), on_retry_end=lambda _p: events.append("end"))
    parts = [s async for s in cache.fetch_plan(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)]
    assert [p.disposition for p in parts] == ["deferred"] and events == ["stall", "end"], (parts, events)


def _fake_plan(n: int) -> ChunkPlan:
    shas = tuple(f"{i:040x}" for i in range(n))
    return ChunkPlan(0, shas, 0, unknown=n)


def _late_first_byte_above(wants: int, calls: list[int]):  # noqa: ANN202
    """A host whose pack build outlasts the first-byte limit for any chunk of more than ``wants`` wants."""

    async def fetch(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        calls.append(len(plan.shas))
        if len(plan.shas) > wants:
            return ChunkResult(0, (), 0, GitFailure("stalled", "first_byte"))
        return ChunkResult(len(plan.shas), (), 1, None, sizes=dict.fromkeys(plan.shas, 1))

    return fetch


async def test_a_chunk_whose_first_byte_is_late_in_proportion_to_its_wants_is_halved_not_sent_to_rest(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(ContentCache, "fetch_chunk", _late_first_byte_above(2, calls))
    parts = [s async for s in rig.cache().fetch_plan(KEY, _fake_plan(4), stop=Never(), budget=BUDGET)]
    assert [p.disposition for p in parts] == ["present", "present"], parts
    assert sum(len(p.shas) for p in parts) == 4 and calls == [4, 4, 2, 2], calls


async def test_a_silent_host_is_given_up_after_four_first_byte_kills_and_nothing_goes_to_rest(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(ContentCache, "fetch_chunk", _late_first_byte_above(0, calls))
    parts = [s async for s in rig.cache().fetch_plan(KEY, _fake_plan(8), stop=Never(), budget=BUDGET)]
    assert len(calls) == 4, calls
    assert {p.disposition for p in parts} == {"deferred"} and {p.reason for p in parts} == {"silent"}, parts
    assert sorted(s for p in parts for s in p.shas) == sorted(_fake_plan(8).shas), "every want is deferred, none dropped"


async def test_a_memory_refusal_never_contacts_the_host_so_it_keeps_the_first_byte_kill_count(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a fetch the host answered ends a run of first-byte kills: a part refused for memory before any request leaves the
    count as it was, so its retry after the wait still stops at the sync's fourth kill."""
    from app.connectors.core.base.content_cache.content_fetch import (
        MAX_FIRST_BYTE_KILLS,
        FirstByteKills,
    )

    async def refused(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        return ChunkResult(0, (), 0, GitFailure("admission", "busy"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", refused)
    kills = FirstByteKills(MAX_FIRST_BYTE_KILLS - 1)
    parts = [s async for s in rig.cache().fetch_plan(KEY, _fake_plan(2), stop=Never(), budget=BUDGET, kills=kills)]
    assert [p.disposition for p in parts] == ["admission"] and kills.count == MAX_FIRST_BYTE_KILLS - 1, (parts, kills)
    calls: list[int] = []
    monkeypatch.setattr(ContentCache, "fetch_chunk", _late_first_byte_above(0, calls))
    parts = [s async for s in rig.cache().fetch_plan(KEY, _fake_plan(2), stop=Never(), budget=BUDGET, kills=kills)]
    assert calls == [2] and {(p.disposition, p.reason) for p in parts} == {("deferred", "silent")}, (calls, parts)


async def test_a_single_blob_that_stalls_is_deferred_not_sent_to_rest(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(ContentCache, "fetch_chunk", _late_first_byte_above(0, calls))
    parts = [s async for s in rig.cache().fetch_plan(KEY, _fake_plan(1), stop=Never(), budget=BUDGET)]
    assert [(p.disposition, p.reason) for p in parts] == [("deferred", "stalled")] and calls == [1, 1], (parts, calls)


async def test_a_finished_chunk_is_observed_with_its_wants(rig: Rig) -> None:
    """The per-want first-byte wait is learned from finished chunks, so the observation carries how many wants it had."""
    seen: list[git_spawn.FetchObservation] = []
    parts = [s async for s in rig.cache(observer=seen.append).fetch_plan(KEY, rig.plan("a.txt", "b.txt"), stop=Never(), budget=BUDGET)]
    assert [p.disposition for p in parts] == ["present"], parts
    assert [o.units for o in seen if o.kind == "chunk" and not o.killed] == [2], seen


async def test_memory_not_admitted_by_the_container_ledger_makes_no_request(rig: Rig) -> None:
    class Full:
        def committed(self) -> int:
            return 0

        def admit(self, expected: int, *, available: int, reserve: int = 0) -> str | None:
            return None

        def release(self, ticket: str) -> None: ...

        def attach(self, ticket: str, group: int) -> None: ...

    class Open(Full):
        released: list[str] = []

        def admit(self, expected: int, *, available: int, reserve: int = 0) -> str | None:
            return "t1"

        def release(self, ticket: str) -> None:
            self.released.append(ticket)

        def attach(self, ticket: str, group: int) -> None: ...

    refused = await rig.cache(ledger=Full()).fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)
    assert refused.failure is not None and refused.failure.kind == "admission" and rig.host.paths == []
    ledger = Open()
    ok = await rig.cache(ledger=ledger).fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)
    assert ok.failure is None and ledger.released == ["t1"]


async def test_a_want_that_is_not_a_sha_is_refused_before_anything_runs(rig: Rig) -> None:
    bad = ChunkPlan(0, (rig.sha["a.txt"], "HEAD\nrefs/heads/*:refs/x"), 0)
    with pytest.raises(ValueError, match="40-hex"):
        await rig.cache().fetch_chunk(KEY, bad, stop=Never(), budget=BUDGET)
    assert rig.host.paths == []


async def test_a_hostile_blob_the_host_serves_is_stored_by_its_hash_so_reads_are_verified(rig: Rig) -> None:
    cache = rig.cache()
    await cache.fetch_chunk(KEY, rig.plan("c.bin"), stop=Never(), budget=BUDGET)
    out = subprocess.run(
        ["git", f"--git-dir={cache.content_dir(KEY)}", "fsck", "--no-dangling"],
        capture_output=True, text=True, check=False, env={"PATH": "/usr/bin:/bin"},
    )
    assert out.returncode == 0, out.stderr
    assert stat.S_IMODE(os.stat(cache.cache_dir / ".git-home").st_mode) == 0o700


async def test_a_server_that_answers_with_other_bytes_than_the_sha_names_is_a_miss(tmp_path: Path) -> None:
    """the bytes are hashed against the sha before they are returned. The ``cat-file`` here is a stand-in that
    answers every request with a well-formed blob whose bytes do not hash to the sha asked for (what a corrupted or
    swapped object file would look like); the reader must report a miss, so per-file REST serves it."""
    fake = tmp_path / "fake-git"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "for line in sys.stdin:\n"
        "    sha = line.strip()\n"
        "    sys.stdout.write(f'{sha} blob 3\\nbad\\n')\n"
        "    sys.stdout.flush()\n"
    )
    fake.chmod(0o755)

    async def remote(_key: RepoKey) -> GitRemote:
        return GitRemote("https://localhost:1/x.git", None)

    cache = ContentCache(tmp_path / "cache", remote, git_bin=str(fake), tick_s=0.05)
    try:
        content = cache.content_dir(KEY)
        (content / "objects" / "pack").mkdir(parents=True)
        (content / "HEAD").write_text("ref: refs/heads/main\n")
        asked = blob_sha(b"what was asked for")
        assert await cache.read_blob(KEY, asked) is None
        right = blob_sha(b"bad")
        assert await cache.read_blob(KEY, right) == b"bad", "the control: bytes that do hash to the sha are served"
    finally:
        await cache.close()


async def test_a_blob_over_the_readers_limit_is_refused_from_its_header_and_the_server_stays_in_step(rig: Rig) -> None:
    """the size is known from the header; a blob over the limit is read past in blocks and never held."""
    from app.connectors.core.base.content_cache.content_fetch import BlobTooLarge

    cache = rig.cache()
    try:
        await cache.fetch_chunk(KEY, rig.plan("a.txt", "d.bin"), stop=Never(), budget=BUDGET)
        with pytest.raises(BlobTooLarge) as large:
            await cache.read_blob(KEY, rig.sha["d.bin"], max_bytes=1000)
        assert large.value.size == len(rig.blobs["d.bin"])
        assert await cache.read_blob(KEY, rig.sha["a.txt"], max_bytes=1000) == rig.blobs["a.txt"], "the next read is in step"
        assert await cache.read_blob(KEY, rig.sha["d.bin"]) == rig.blobs["d.bin"], "no limit, the whole blob"
    finally:
        await cache.close()


async def test_an_object_that_is_not_a_blob_is_never_read_into_memory_whatever_its_size() -> None:
    """M2: a host names sha X as a file and serves X as a huge, highly compressible commit. ``cat-file`` reports its size in the
    header; the reader reads past it in blocks (no read larger than a block) and answers None, with or without a limit."""
    from types import SimpleNamespace

    from app.connectors.core.base.content_cache.content_fetch import _Server

    sha = "ab" * 20
    reads: list[int] = []

    class Out:
        def __init__(self) -> None:
            self.header = f"{sha} commit 150000000\n".encode()

        async def readline(self) -> bytes:
            header, self.header = self.header, b""
            return header

        async def readexactly(self, count: int) -> bytes:
            reads.append(count)
            return b"\0" * count

    class In:
        def write(self, _data: bytes) -> None: ...

        async def drain(self) -> None: ...

    server = _Server(SimpleNamespace(stdin=In(), stdout=Out()))  # type: ignore[arg-type]
    assert await server.read(sha, max_bytes=1 << 20) is None
    assert sum(reads) == 150_000_001 and max(reads) <= 1 << 16, f"the largest single read was {max(reads)} bytes"
    reads.clear()
    server.process.stdout.header = f"{sha} commit 150000000\n".encode()
    assert await server.read(sha) is None and max(reads) <= 1 << 16


async def test_admission_admits_the_chunk_the_cursor_sized_for_the_same_memory(tmp_path: Path) -> None:
    """/ P1: the cursor sizes a chunk of unknown-size blobs against the memory budget, pricing its largest object at the
    floor; the fetch must price the same chunk the same way, else a chunk sized to fit is refused (and the splitting that
    rescues it hides the defect from an end-to-end test)."""
    from app.connectors.core.base.content_cache.rss_ledger import RssLedger
    from app.connectors.core.base.content_cache.size_budget import (
        PLATFORM_MAX_BLOB,
        BootstrapRss,
        ChunkCursor,
    )
    from app.connectors.core.base.content_cache.types import HeldBlob

    budget = Budget(8 * 1024**3, 1024**3, 0, 10**6)
    held = [HeldBlob(f"f{i}".encode(), f"{i:040x}", None, None) for i in range(3000)]
    plan = ChunkCursor(held, blob_cap=PLATFORM_MAX_BLOB, model=BootstrapRss()).next(budget)
    assert plan is not None and not plan.below_floor and len(plan.shas) > 1
    assert BootstrapRss().expected(len(plan.shas), PLATFORM_MAX_BLOB) <= budget.mem_anon_bytes

    async def remote(_k: RepoKey) -> GitRemote:
        return GitRemote("https://127.0.0.1:9/none.git", None)

    cache = ContentCache(tmp_path / "cache", remote, ledger=RssLedger(tmp_path / "ledger"), rss=BootstrapRss())
    try:
        result = await cache.fetch_chunk(KEY, plan, stop=Never(), budget=budget)
    finally:
        await cache.close()
    assert result.failure is None or result.failure.kind != "admission", (
        f"a {len(plan.shas)}-blob chunk the cursor sized under {budget.mem_anon_bytes} B was refused admission"
    )


async def test_admission_asks_the_ledger_about_the_memory_before_its_commitments(tmp_path: Path) -> None:
    """/ C2: the budget (``mem_anon_bytes``) is net of the commitments it saw (``mem_committed``); the ledger takes the
    live ones off itself, so it is asked about the gross figure. Asked about the net one, a chunk that fits beside a running
    fetch is refused (the commitments counted twice)."""
    from app.connectors.core.base.content_cache.rss_ledger import RssLedger
    from app.connectors.core.base.content_cache.size_budget import BootstrapRss

    ledger = RssLedger(tmp_path / "ledger")
    assert ledger.admit(600 * 1024**2, available=10**15) is not None  # another fetch holds 600 MiB
    budget = Budget(8 * 1024**3, 500 * 1024**2, 0, 10**6, 600 * 1024**2)  # 1.1 GiB before it, 500 MiB after

    async def remote(_k: RepoKey) -> GitRemote:
        return GitRemote("https://127.0.0.1:9/none.git", None)

    cache = ContentCache(tmp_path / "cache", remote, ledger=ledger, rss=BootstrapRss())
    sha = "ab" * 20
    try:
        result = await cache.fetch_chunk(KEY, ChunkPlan(0, (sha,), 10, 0, False, 0, ((sha, 10),)), stop=Never(), budget=budget)
    finally:
        await cache.close()
    assert result.failure is None or result.failure.kind != "admission", result.failure


async def test_the_refetch_after_a_kill_uses_the_limits_the_kill_taught_not_the_ones_just_hit(rig: Rig) -> None:
    """C2: the caller passed explicit limits for the first attempt; once ``on_stall`` has learned, the second attempt asks the
    liveness rule again and is given the longer one."""
    rig.host.delay_s = 1.5
    asked: list[float] = []
    state = {"v": 1.0}

    def liveness(_plan: object) -> tuple[float, float]:
        asked.append(0.5 * state["v"])
        return (asked[-1], 60.0)

    def learn(_plan: object) -> None:
        state["v"] *= 8

    cache = rig.cache(liveness=liveness, on_stall=learn)
    parts = [s async for s in cache.fetch_plan(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET, limits=(0.5, 60.0))]
    assert [p.disposition for p in parts] == ["present"], parts
    assert asked == [4.0], "the refetch must derive its limits again after the kill"


async def test_a_fetchs_own_git_group_is_attached_to_its_ledger_row(rig: Rig) -> None:
    """the memory ledger counts as 'already taken' only the resident memory of the git groups the fetch started: the
    runner tells it which (``attach``), once per command."""

    class Recording:
        attached: list[tuple[str, int]] = []

        def committed(self) -> int:
            return 0

        def admit(self, expected: int, *, available: int, reserve: int = 0) -> str | None:
            return "t1"

        def release(self, ticket: str) -> None: ...

        def attach(self, ticket: str, group: int) -> None:
            self.attached.append((ticket, group))

    ledger = Recording()
    ok = await rig.cache(ledger=ledger).fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)
    assert ok.failure is None
    assert ledger.attached and all(t == "t1" and pid > 0 for t, pid in ledger.attached), ledger.attached


def test_a_pack_fetched_again_keeps_the_record_ids_outstanding_for_it(tmp_path: Path) -> None:
    """Review thread: the same pack for a second record must not replace the first record's id: an eviction pass would then treat
    the pack as unused while rec-old still has to read it."""
    import json

    from app.connectors.core.base.content_cache.content_fetch import (
        _write_json,
        merged_members,
    )

    manifest = tmp_path / "pack-x.members.json"
    _write_json(manifest, {"version": 1, "members": merged_members(manifest, {"a" * 40: ["rec-old"]})})
    again = merged_members(manifest, {"a" * 40: ["rec-new"], "b" * 40: ["rec-b"]})
    assert again == {"a" * 40: ["rec-new", "rec-old"], "b" * 40: ["rec-b"]}
    manifest.write_text("not json")
    assert merged_members(manifest, {"a" * 40: ["r"]}) == {"a" * 40: ["r"]}, "an unreadable manifest is replaced, not trusted"
    assert json.loads(json.dumps(again))


async def test_a_cancel_in_the_middle_of_a_read_drops_the_server_and_a_stale_missing_answer_is_refused(rig: Rig) -> None:
    """An outer cancel leaves an unread answer in the pipe, so the server is dropped (the next read starts a fresh one); a
    ``missing`` line for another sha is out of step, not an answer."""
    cache = rig.cache()
    try:
        await cache.fetch_chunk(KEY, rig.plan("a.txt"), stop=Never(), budget=BUDGET)
        assert await cache.read_blob(KEY, rig.sha["a.txt"]) == rig.blobs["a.txt"]
        first = cache._servers[KEY]

        async def hang(self: object, sha: str, max_bytes: int | None = None) -> bytes | None:
            await asyncio.sleep(3600)

        original = type(first).read
        type(first).read = hang  # type: ignore[method-assign]
        task = asyncio.ensure_future(cache.read_blob(KEY, rig.sha["a.txt"]))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        type(first).read = original  # type: ignore[method-assign]
        assert KEY not in cache._servers, "the server stayed registered after a cancel in the middle of a read"
        assert await cache.read_blob(KEY, rig.sha["a.txt"]) == rig.blobs["a.txt"], "the next read starts a fresh server"
    finally:
        await cache.close()


async def test_a_missing_answer_for_another_sha_is_out_of_step() -> None:
    from types import SimpleNamespace

    from app.connectors.core.base.content_cache.content_fetch import _Server

    wanted, other = "ab" * 20, "cd" * 20

    class Out:
        async def readline(self) -> bytes:
            return f"{other} missing\n".encode()

    class In:
        def write(self, _d: bytes) -> None: ...

        async def drain(self) -> None: ...

    with pytest.raises(ValueError):
        await _Server(SimpleNamespace(stdin=In(), stdout=Out())).read(wanted)  # type: ignore[arg-type]
