"""A file whose content chunk the full sync could not bring is still read from git at index time, not from the REST API.

In the torvalds/linux run every file the clone did not hold cost one REST call (``get_file_contents``) at index time, and
the 5,000-an-hour quota stalled indexing for 15-20 minutes each hour. A chunk that ends as ``StepKind.REST`` (here: the host
answers 500 to the content fetch) persists its records with no size and no content in ``content.git``; once the host
answers again, the content must come from git by its sha (``GitSync.fetch_blobs``). That fetch is in a request path, so it
is bounded, shared by concurrent misses, safe to cancel, stopped by a connector delete, and teaches the cost model
nothing. The rig is ``tests/support/git_sync_rig``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import os
import shutil
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.connectors.core.base.content_cache.content_fetch import ChunkResult
from app.connectors.core.base.error.stream_errors import SOURCE_REFUSAL_HEADER
from app.connectors.sources.github_teams import git_sync
from app.connectors.sources.github_teams.constants import CODE_FILE_MAX_SIZE_BYTES
from harness_core.repos.git_cli import GitFailure
from tests.support.eventually import done_without_waiting, until
from tests.support.git_sync_rig import SyncRig, blobs_of, make_rig
from tests.support.log_capture import logged_line
from tests.support.loop_clock import virtual_loop_time
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from app.connectors.sources.github_teams.repos import ReposSync

pytestmark = [needs_setpriv, pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")]

BIG = "drivers/gpu/drm/amd/include/asic_reg/nbio/nbio_7_11_0_sh_mask.h"
FILES = {
    "src/a.c": b"int a;\n",
    "src/b.c": b"int b;\n" * 40,
    BIG: b"#define REG_MASK 0x1\n" * (CODE_FILE_MAX_SIZE_BYTES // 21 + 10),
}


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[SyncRig]:
    r = await make_rig(tmp_path, {1: FILES})
    try:
        yield r
    finally:
        try:
            await r.close()
        finally:
            await r.host.stop()


async def _sync_with_content_fetch_failing(rig: SyncRig, *, stall: bool = False, files: dict[str, bytes] = FILES) -> ReposSync:
    """A full sync whose listing succeeds and whose content fetch the host refuses (500), or (``stall``) answers too slowly
    for the fetch's limits, so the fetch and its retry are killed: either way the chunk goes to REST."""
    repos = rig.repos()[0]
    choose = repos.git._choose
    if stall:
        repos.git._chunk_limits = lambda _plan: (0.2, 0.2)  # type: ignore[method-assign]

    async def choose_then_fail(*args, **kwargs):  # noqa: ANN202
        source = await choose(*args, **kwargs)
        if stall:
            rig.host.delay_s = 1.0
        else:
            rig.host.faults[f"/{rig.source.full_name}.git"] = (500, b"unavailable")
        return source

    repos.git._choose = choose_then_fail  # type: ignore[method-assign]
    rig.rest.side_effect = AssertionError("a REST call: the content was not read from git")
    synced = await repos._full_sync(rig.source.repo(), rig.source.head())
    if stall:
        # A stall says nothing about any one file: the chunk is left to the next sync, never sent to per-file REST.
        assert synced is False and repos.git.stats.rest == 0 and repos.git.stats.deferred >= len(files)
    else:
        assert synced is True
        assert repos.git.stats.rest == len(files), "precondition: every held blob ended as a REST step"
    rig.host.faults.clear()  # the host answers again, as GitHub does after a transient failure
    rig.host.delay_s = 0.0
    vars(repos.git).pop("_chunk_limits", None)
    return repos


def _rest_serves(rig: SyncRig, content: bytes) -> None:
    """The Contents API answers with ``content``: the REST path a read takes when git cannot serve it."""
    rig.rest.side_effect = None
    rig.rest.return_value = SimpleNamespace(
        success=True, status_code=200, retry_after_seconds=None, error=None,
        data=SimpleNamespace(size=len(content), decoded_content=content),
    )


def _wants(rig: SyncRig) -> int:
    return len(rig.uploads(listing=False))


def _gate_fetches(repos: ReposSync) -> tuple[asyncio.Event, asyncio.Event, list[dict[str, Any]]]:
    """Holds every content fetch until ``release`` is set; ``entered`` is set when one is held. Returns their arguments."""
    content = repos.git.content
    real = content.fetch_chunk
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []

    async def held(*args, **kwargs):  # noqa: ANN202
        calls.append(kwargs)
        entered.set()
        await release.wait()
        return await real(*args, **kwargs)

    content.fetch_chunk = held  # type: ignore[method-assign]
    return entered, release, calls


async def test_a_file_whose_chunk_went_to_rest_is_read_from_git_at_index_time(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    files = blobs_of(rig.proc, 1)
    assert files["src/b.c"].size_in_bytes is None, "precondition: a REST step records no size"
    for path in ("src/a.c", "src/b.c"):
        assert await repos.fetch_code_file_content(files[path]) == FILES[path]
    assert not rig.rest.await_count


async def test_an_oversized_file_whose_chunk_went_to_rest_is_refused_from_its_git_size(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    record = blobs_of(rig.proc, 1)[BIG]
    assert record.size_in_bytes is None and record.indexing_status != "AUTO_INDEX_OFF", "precondition: size unknown"
    with pytest.raises(HTTPException) as refused:
        await repos.fetch_code_file_content(record)
    assert refused.value.status_code == 413
    assert not rig.rest.await_count
    # the reason a sync would have stored, marked as the source's refusal for indexing to store; shown to people, so no path
    size = len(FILES[BIG])
    assert refused.value.detail == (
        f"File is {size} bytes, above the {CODE_FILE_MAX_SIZE_BYTES}-byte content-indexing limit; metadata synced, content not indexed"
    )
    assert (refused.value.headers or {}).get(SOURCE_REFUSAL_HEADER) == "1"
    assert "nbio" not in refused.value.detail and rig.source.full_name not in refused.value.detail


async def test_a_git_fetch_that_fails_too_goes_to_rest_once(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    rig.host.faults[f"/{rig.source.full_name}.git"] = (500, b"still unavailable")
    _rest_serves(rig, FILES["src/b.c"])
    assert await repos.fetch_code_file_content(blobs_of(rig.proc, 1)["src/b.c"]) == FILES["src/b.c"]
    assert rig.rest.await_count == 1


async def test_with_git_mode_off_a_miss_is_not_fetched_from_git(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    repos.git.mode = "api"  # the kill switch
    before = _wants(rig)
    _rest_serves(rig, FILES["src/a.c"])
    assert await repos.fetch_code_file_content(blobs_of(rig.proc, 1)["src/a.c"]) == FILES["src/a.c"]
    assert _wants(rig) == before
    assert rig.rest.await_count == 1


async def test_a_connector_being_deleted_gets_no_fetch(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    key = repos.git.key_of(1)
    assert repos.git.tombstones.write(key.org_id, key.connector_id)
    before = _wants(rig)
    _rest_serves(rig, FILES["src/a.c"])
    assert await repos.fetch_code_file_content(blobs_of(rig.proc, 1)["src/a.c"]) == FILES["src/a.c"]
    assert _wants(rig) == before


async def test_a_host_marked_dead_gets_no_fetch_and_keeps_its_mark(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    key = repos.git.key_of(1)
    repos.git._dead[key] = [3, 2]
    record = blobs_of(rig.proc, 1)["src/a.c"]
    assert await repos.git.fetch_blobs(rig.source.repo(), {record.file_hash: [record.file_path]}) is False
    assert repos.git._dead[key] == [3, 2], "a read does not spend the syncs a dead host is skipped for"


async def test_concurrent_misses_share_one_fetch(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    files = blobs_of(rig.proc, 1)
    before = _wants(rig)
    repo = rig.source.repo()
    got = await asyncio.gather(
        *(repos.git.fetch_blobs(repo, {files[p].file_hash: [p]}) for p in ("src/a.c", "src/b.c"))
    )
    assert got == [True, True]
    fetches = rig.uploads(listing=False)[before:]
    assert len(fetches) == 1
    assert all(files[p].file_hash.encode() in fetches[0] for p in ("src/a.c", "src/b.c"))
    for path in ("src/a.c", "src/b.c"):
        assert await repos.fetch_code_file_content(files[path]) == FILES[path]
    assert not rig.rest.await_count


async def test_a_read_fetch_teaches_the_cost_model_nothing(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    rates, stalls = copy.deepcopy(repos.git.rates.to_dict()), dict(repos.git._stall_factor)
    record = blobs_of(rig.proc, 1)["src/b.c"]
    assert await repos.fetch_code_file_content(record) == FILES["src/b.c"]
    assert repos.git.rates.to_dict() == rates
    assert repos.git._stall_factor == stalls


async def test_a_slow_fetch_sends_the_read_to_rest_within_its_cap(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    monkeypatch.setattr(git_sync, "READ_FETCH_S", 0.05)
    entered, _release, calls = _gate_fetches(repos)  # the fetch never ends on its own
    _rest_serves(rig, FILES["src/b.c"])
    assert await repos.fetch_code_file_content(blobs_of(rig.proc, 1)["src/b.c"]) == FILES["src/b.c"]
    assert entered.is_set() and rig.rest.await_count == 1
    # the fetch has fixed limits of its own (not the sync's learned ones) and is not observed
    assert calls[0]["limits"] == (0.05, 0.05) and calls[0]["observe"] is False
    assert repos.git._reading, "the fetch is still running: only the read gave up on it"


async def test_a_cancelled_read_leaves_the_fetch_to_the_others(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    files = blobs_of(rig.proc, 1)
    entered, release, _calls = _gate_fetches(repos)
    repo = rig.source.repo()
    first = asyncio.ensure_future(repos.git.fetch_blobs(repo, {files["src/a.c"].file_hash: ["src/a.c"]}))
    second = asyncio.ensure_future(repos.git.fetch_blobs(repo, {files["src/b.c"].file_hash: ["src/b.c"]}))
    await entered.wait()
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    release.set()
    assert await second is True
    assert await repos.fetch_code_file_content(files["src/b.c"]) == FILES["src/b.c"]
    assert await until(lambda: not repos.git._reading), "the batch task ends once no read waits"
    assert not rig.rest.await_count


async def test_close_ends_a_fetch_in_flight_and_answers_its_reads(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    record = blobs_of(rig.proc, 1)["src/b.c"]
    pids: list[int] = []
    spawned = asyncio.Event()
    hook = repos.git._spawn_hook

    def on_spawn(directory: Path, pid: int) -> None:
        hook(directory, pid)
        pids.append(pid)
        spawned.set()

    # the content cache was built with the hook already bound: rebind its own reference
    repos.git.content._on_spawn = on_spawn
    rig.host.delay_s = 0.5  # the host is slow to answer: the fetch is still running when the connector closes
    read = asyncio.ensure_future(repos.git.fetch_blobs(rig.source.repo(), {record.file_hash: [record.file_path]}))
    await spawned.wait()
    await repos.git.close()
    assert await read is False
    assert not repos.git._reading
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


async def test_a_sync_running_on_the_repository_keeps_its_run(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    git = repos.git
    key = git.key_of(1)
    run, _watchdog = git._start(key)  # a sync of the same repository is under way
    try:
        record = blobs_of(rig.proc, 1)["src/a.c"]
        assert await git.fetch_blobs(rig.source.repo(), {record.file_hash: [record.file_path]}) is True
        assert git._runs.get(key) is run, "a read's fetch must not take over or end the sync's run"
        assert not run.owners.files, "the read's git group is its own (the run can end before the read's fetch does)"
    finally:
        git._finish(run)


async def test_a_read_fetch_beats_its_owner_file_until_it_ends(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A replica on another host sharing the cache volume calls a staging dir's owner dead once its heartbeat stands still
    for four ticks, and its sweep then removes the dir under the fetch. A read's fetch, which no sync run beats, beats its
    own owner file for as long as it runs."""
    from app.connectors.core.base.content_cache import layout
    from app.connectors.core.base.content_cache import owner as owner_mod

    repos = await _sync_with_content_fetch_failing(rig)
    git = repos.git
    monkeypatch.setattr(git_sync, "WATCH_TICK_S", 0.02)
    record = blobs_of(rig.proc, 1)["src/a.c"]
    owners: list[Path] = []
    hook = git.content._on_spawn

    def on_spawn(directory: Path, pid: int) -> None:
        if hook is not None:
            hook(directory, pid)
        owners.append(layout.owner_file(directory))

    def beats() -> int:
        held = owner_mod.read_owner(owners[0]) if owners else None
        return held.heartbeat if held is not None else 0

    git.content._on_spawn = on_spawn
    rig.host.delay_s = 1.0  # the fetch runs for many ticks
    read = asyncio.ensure_future(git.fetch_blobs(rig.source.repo(), {record.file_hash: [record.file_path]}))
    assert await until(lambda: beats() >= 3), "the read fetch's owner file is never beaten"
    assert not git._runs, "precondition: no sync run beats it"
    rig.host.delay_s = 0.0
    assert await read is True
    assert not owners[0].parent.exists(), "the heartbeat did not make the ended fetch's dir again"


async def test_a_read_fetch_counts_its_packs_against_the_cache_cap(rig: SyncRig) -> None:
    """One drain measures the cache once and may fetch many batches: each batch's budget must see the packs the batches
    before it added, or the drain admits past ``cap_bytes``."""
    from app.connectors.core.base.content_cache import layout

    repos = await _sync_with_content_fetch_failing(rig)
    git = repos.git
    key = git.key_of(1)
    packs = layout.content_dir(git.cache_root, key) / "objects" / "pack"
    git._own = await git._footprint()
    git.cap_bytes = git._own[0] + 64 * 2**20  # the cap, not free disk, sets the budget
    before_budget, before_files = git._measure().disk_bytes, git._own[1]
    before = {p.name: p.stat().st_size for p in packs.iterdir()}
    record = blobs_of(rig.proc, 1)["src/b.c"]
    assert await git._read_fetch(key, {record.file_hash: [record.file_path]}) is True
    after = {p.name: p.stat().st_size for p in packs.iterdir()}
    new = sorted(set(after) - set(before))
    assert {name.rsplit(".", 1)[-1] for name in new} >= {"pack", "idx", "members"}, new
    added = sum(after.values()) - sum(before.values())  # every file the admission added, net of any it replaced
    assert added > sum(after[name] for name in new if name.endswith(".pack")), "the .idx and members count too"
    assert git._measure().disk_bytes == before_budget - added
    assert git._own[1] - before_files == len(after) - len(before)


async def test_a_sync_runs_stop_also_stops_a_read_fetch_of_its_repository(rig: SyncRig) -> None:
    """The run's watchdog sees a delete as DELETING before any mark is written: a read fetch of the same repository stops
    with it and admits nothing."""
    from app.connectors.core.base.content_cache.types import StopReason

    repos = await _sync_with_content_fetch_failing(rig)
    git = repos.git
    key = git.key_of(1)
    record = blobs_of(rig.proc, 1)["src/a.c"]
    run, _watchdog = git._start(key)
    try:
        run.verdict = StopReason.DELETING
        assert not git.tombstones.exists(key.org_id, key.connector_id), "precondition: no delete mark"
        assert await git._read_fetch(key, {record.file_hash: [record.file_path]}) is False
        assert await git.read_blob(1, record.file_hash) is None, "nothing was admitted into content.git"
    finally:
        git._finish(run)


async def test_a_read_fetch_stops_beating_a_folder_before_it_is_removed(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A beat that wrote owner.json while ``_fetch_once`` removed the folder left it naming this live process, so this
    host's sweep kept it for good. ``release`` waits for a beat in flight; after it no beat touches the folder."""
    import threading

    from app.connectors.core.base.content_cache import layout
    from app.connectors.core.base.content_cache import owner as owner_mod

    git = rig.repos()[0].git
    staging = layout.staging_dir(git.cache_root, git.key_of(1), "b" * 32)
    staging.mkdir(parents=True)
    owner = layout.owner_file(staging)
    reading = git_sync._OwnerFiles()
    reading.files[owner] = git_sync.lifecycle.record_group(staging, os.getpid(), tick_s=0.01)
    real_beat = owner_mod.beat
    in_beat, finish = threading.Event(), threading.Event()
    calls: list[Path] = []

    def held_beat(path: Path, held: owner_mod.OwnerFile) -> owner_mod.OwnerFile:
        calls.append(path)
        in_beat.set()
        finish.wait(10)
        return real_beat(path, held)

    monkeypatch.setattr(owner_mod, "beat", held_beat)
    monkeypatch.setattr(git_sync, "WATCH_TICK_S", 0.01)
    beating = asyncio.ensure_future(reading.beat_forever())
    try:
        assert await until(in_beat.is_set)
        with pytest.raises(AssertionError, match="it waited"):
            done_without_waiting(reading.release(owner))  # a beat is in flight: the release waits for it
        finish.set()
        await reading.release(owner)
        assert not reading.files, "a released folder is never beaten again"
        shutil.rmtree(staging)  # what ``_fetch_once`` does once the release returns
        assert not staging.exists(), "no owner.json was written back into it"
        assert calls == [owner]
    finally:
        finish.set()
        beating.cancel()
        await asyncio.gather(beating, return_exceptions=True)


@pytest.mark.parametrize("cancelled", [False, True], ids=["ends", "cancelled"])
@pytest.mark.parametrize("holder", ["sync_run", "read"])
async def test_a_beat_in_flight_never_keeps_a_removed_staging_folder(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch, holder: str, cancelled: bool,
) -> None:
    """``_fetch_once`` calls ``on_end``, then removes its staging folder. A beat of the folder's owner file still in flight then
    (in a worker thread) writes owner.json after the removal has listed the folder: the last rmdir fails, the folder stays
    naming this live process, and ``judge_dir`` calls it live on this host until a restart, which holds back the connector's
    removal and the repository's idle removal. Whoever beats the file (the sync run, or a read's own fetch) must let that beat
    finish before the removal starts, also when the fetch is cancelled while it waits (``close``)."""
    import threading

    from app.connectors.core.base.content_cache import layout
    from app.connectors.core.base.content_cache import owner as owner_mod

    monkeypatch.setattr(git_sync, "WATCH_TICK_S", 0.01)
    git = rig.repos()[0].git
    key = git.key_of(1)
    staging = layout.staging_dir(git.cache_root, key, "c" * 32)
    staging.mkdir(parents=True)
    real_beat = owner_mod.beat
    in_beat, may_write, wrote, removed = (threading.Event() for _ in range(4))
    removing = asyncio.Event()
    beats: list[Path] = []

    def held_beat(path: Path, held: owner_mod.OwnerFile) -> owner_mod.OwnerFile:
        beats.append(path)
        if len(beats) > 1:
            return real_beat(path, held)
        in_beat.set()
        may_write.wait(10)
        try:
            return real_beat(path, held)
        finally:
            wrote.set()

    def remove() -> None:
        """``shutil.rmtree(staging, True)`` in its own order: list and unlink the entries, then rmdir (ENOTEMPTY ignored)."""
        for name in os.listdir(staging):
            os.unlink(staging / name)
        may_write.set()  # a beat still in flight lands here, after the listing
        wrote.wait(10)
        with contextlib.suppress(OSError):
            staging.rmdir()
        removed.set()

    async def fetch_ends() -> None:
        """What ``_fetch_once``'s ``finally`` does."""
        try:
            await git._end_hook(staging)
        finally:
            removing.set()
            await asyncio.to_thread(remove)

    release = git_sync._OwnerFiles.release
    releasing = asyncio.Event()

    async def observed_release(self: git_sync._OwnerFiles, path: Path) -> None:
        releasing.set()
        await release(self, path)

    monkeypatch.setattr(owner_mod, "beat", held_beat)
    monkeypatch.setattr(git_sync._OwnerFiles, "release", observed_release)
    run = beating = token = None
    if holder == "sync_run":
        run, _watchdog = git._start(key)
        holding = run.owners.files
    else:
        reading = git_sync._OwnerFiles()
        holding = reading.files
        token = git_sync._READ_OWNERS.set(reading)
        beating = asyncio.ensure_future(reading.beat_forever())
    try:
        git._spawn_hook(staging, os.getpid())  # the fetch's git group, recorded in the folder's owner file
        owner = layout.owner_file(staging)
        assert await until(in_beat.is_set), "precondition: a beat of the folder is in flight"
        ending = asyncio.ensure_future(fetch_ends())
        # the end hook has entered release(), or (with nothing to release) begun the removal
        assert await until(lambda: releasing.is_set() or removing.is_set())
        if cancelled:
            ending.cancel()  # the task waits in release(): the cancel is committed at once
            # the removal began, or release() has dropped the file and still waits for the beat in flight
            assert await until(lambda: removing.is_set() or owner not in holding)
        if not removing.is_set():
            may_write.set()  # the removal waits for the beat in flight: let it finish
        assert await until(removed.is_set)
        await asyncio.gather(ending, return_exceptions=True)
        left = sorted(os.listdir(staging)) if staging.exists() else []
        assert not staging.exists(), (
            f"a beat landed during the removal: the folder stayed with {left}, "
            f"live on this host: {owner_mod.judge_dir(staging, owner_mod.HeartbeatWatcher()).live}"
        )
    finally:
        may_write.set()
        if run is not None:
            git._finish(run)
        if beating is not None:
            beating.cancel()
            await asyncio.gather(beating, return_exceptions=True)
        if token is not None:
            git_sync._READ_OWNERS.reset(token)


async def test_a_listing_stage_is_released_by_the_run_before_it_is_removed(rig: SyncRig) -> None:
    """A listing fetch runs in ``<stage>/repo`` and the run holds the stage's owner file; the listing's ``on_end`` (the sync's
    end hook) makes the run let go of it before the stage is removed."""
    from app.connectors.core.base.content_cache import layout

    git = rig.repos()[0].git
    key = git.key_of(1)
    stage = layout.staging_dir(git.cache_root, key, "e" * 32)
    (stage / "repo").mkdir(parents=True)
    run, _watchdog = git._start(key)
    try:
        git._spawn_hook(stage / "repo", os.getpid())
        assert layout.owner_file(stage) in run.owners.files, "precondition: the run beats the stage's owner file"
        listing = git._listing(rig.source.repo())
        assert listing.on_end is not None
        await listing.on_end(stage)
        assert layout.owner_file(stage) not in run.owners.files
    finally:
        git._finish(run)


async def test_a_read_is_served_from_git_while_a_full_sync_runs(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    record = blobs_of(rig.proc, 1)["src/a.c"]
    del repos.git._choose  # this sync's content fetch is not refused
    rig.source.write({"src/c.c": b"int c;\n"})
    head = rig.source.commit()
    content = repos.git.content
    real = content.fetch_chunk
    sync_fetching, sync_may_go = asyncio.Event(), asyncio.Event()

    async def sync_held(key, plan, **kwargs):  # noqa: ANN202
        if plan.index >= 0:  # the sync's chunk waits; a read's own fetch (index -1) goes on
            sync_fetching.set()
            await sync_may_go.wait()
        return await real(key, plan, **kwargs)

    content.fetch_chunk = sync_held  # type: ignore[method-assign]
    sync = asyncio.ensure_future(repos._full_sync(rig.source.repo(), head))
    await sync_fetching.wait()
    assert not sync.done() and repos.git._runs, "precondition: the sync is running"
    assert await repos.fetch_code_file_content(record) == FILES["src/a.c"]
    assert not rig.rest.await_count, "the read was served from git, not REST, while the sync ran"
    sync_may_go.set()
    assert await sync is True
    assert not repos.git._runs
    assert await until(lambda: not repos.git._reading)
    new = blobs_of(rig.proc, 1)["src/c.c"]
    assert await repos.git.read_blob(1, new.file_hash) == b"int c;\n"


READ_FETCH_LIMIT_S = git_sync.READ_FETCH_S


async def test_after_a_read_fetch_stalls_reads_go_to_rest_at_once_while_it_backs_off(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    git = repos.git
    key = git.key_of(1)
    files = blobs_of(rig.proc, 1)
    repo = rig.source.repo()
    real_limit = git_sync.READ_FETCH_S
    monkeypatch.setattr(git_sync, "READ_FETCH_S", 0.2)
    rig.host.delay_s = 1.0  # slower than the read fetch's limits: the fetch is killed
    assert await git.fetch_blobs(repo, {files["src/a.c"].file_hash: ["src/a.c"]}) is False
    assert await until(lambda: key in git._read_backoff)
    assert git._read_backoff[key][1] == 1
    before = _wants(rig)
    # while it backs off, a read is answered at once (no wait on git) and reads go to REST
    assert done_without_waiting(git.fetch_blobs(repo, {files["src/b.c"].file_hash: ["src/b.c"]})) is False
    _rest_serves(rig, FILES["src/b.c"])
    got = await asyncio.gather(*(repos.fetch_code_file_content(files["src/b.c"]) for _ in range(4)))
    assert got == [FILES["src/b.c"]] * 4
    assert rig.rest.await_count == 4
    assert _wants(rig) == before, "no git fetch while backing off"
    # the window passes and the host answers again: a fetch that succeeds ends the back-off. It runs under the real limit:
    # held to 0.2 s, a git fetch on a busy runner stalls out, and the back-off rightly stays.
    monkeypatch.setattr(git_sync, "READ_FETCH_S", real_limit)
    rig.host.delay_s = 0.0
    # a real git fetch can take longer than 0.2 s on a loaded runner, so it gets the normal limit again
    monkeypatch.setattr(git_sync, "READ_FETCH_S", READ_FETCH_LIMIT_S)
    git._read_backoff[key] = (0.0, 1)
    assert await git.fetch_blobs(repo, {files["src/b.c"].file_hash: ["src/b.c"]}) is True
    assert key not in git._read_backoff


async def test_a_delete_during_a_read_fetch_admits_nothing(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    git = repos.git
    key = git.key_of(1)
    record = blobs_of(rig.proc, 1)["src/a.c"]
    hook = git.content._on_spawn

    def on_spawn(directory: Path, pid: int) -> None:
        if hook is not None:
            hook(directory, pid)
        git.tombstones.write(key.org_id, key.connector_id)  # the connector is deleted while git runs

    git.content._on_spawn = on_spawn
    assert await git.fetch_blobs(rig.source.repo(), {record.file_hash: [record.file_path]}) is False
    assert await git.read_blob(1, record.file_hash) is None, "nothing was admitted into content.git"


async def test_a_content_dir_removed_during_a_read_fetch_is_not_made_again(rig: SyncRig) -> None:
    from app.connectors.core.base.content_cache import layout

    repos = await _sync_with_content_fetch_failing(rig)
    git = repos.git
    content_dir = layout.content_dir(git.cache_root, git.key_of(1))
    record = blobs_of(rig.proc, 1)["src/a.c"]
    hook = git.content._on_spawn

    def on_spawn(directory: Path, pid: int) -> None:
        if hook is not None:
            hook(directory, pid)
        shutil.rmtree(content_dir)  # a sweep removed it while git ran

    git.content._on_spawn = on_spawn
    assert await git.fetch_blobs(rig.source.repo(), {record.file_hash: [record.file_path]}) is False
    assert not content_dir.exists()


async def test_a_closed_sync_or_a_want_that_is_not_a_sha_starts_no_fetch(rig: SyncRig) -> None:
    repos = await _sync_with_content_fetch_failing(rig)
    record = blobs_of(rig.proc, 1)["src/a.c"]
    before = _wants(rig)
    assert await repos.git.fetch_blobs(rig.source.repo(), {"../../etc/passwd": [record.file_path]}) is False
    await repos.git.close()
    assert await repos.git.fetch_blobs(rig.source.repo(), {record.file_hash: [record.file_path]}) is False
    assert _wants(rig) == before and not repos.git._reading


async def test_a_file_whose_fetch_stalled_at_sync_is_read_from_git_by_the_next_sync(rig: SyncRig) -> None:
    """The linux run's shape: content fetches that stalled (killed at their limits, then their retry and halves too) are left
    to the next sync, not sent to per-file REST; once the host answers in time, that sync and index time read them from git."""
    repos = await _sync_with_content_fetch_failing(rig, stall=True)
    vars(repos.git).pop("_choose", None)  # the host answers again
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is True
    files = blobs_of(rig.proc, 1)
    for path in ("src/a.c", "src/b.c"):
        assert await repos.fetch_code_file_content(files[path]) == FILES[path]
    assert not rig.rest.await_count


async def test_a_staging_dir_removed_by_its_fetch_is_not_made_again_by_the_heartbeat(rig: SyncRig) -> None:
    """The watchdog beats the owner file of every git group the run started; ``write_owner`` creates the parent, so beating
    the file of a fetch that has ended put its removed staging dir back, empty, until the sync ended (five such dirs were
    left in the linux run and read as abandoned fetches)."""
    from app.connectors.core.base.content_cache import layout
    from app.connectors.core.base.content_cache import owner as owner_mod

    git = rig.repos()[0].git
    key = git.key_of(1)
    run, _watchdog = git._start(key)
    try:
        staging = layout.staging_dir(git.cache_root, key, "a" * 32)
        staging.mkdir(parents=True)
        run.on_spawn(staging, os.getpid())
        owner = layout.owner_file(staging)
        assert owner in run.owners.files
        held = run.owners.files[owner]
        owner.unlink()
        staging.rmdir()  # what ``_fetch_once`` does when its fetch ends
        with pytest.raises(FileNotFoundError):
            owner_mod.beat(owner, held)  # a heartbeat never makes the directory again
        assert not staging.exists()
        assert await until(lambda: owner not in run.owners.files)
        assert not staging.exists()
    finally:
        git._finish(run)


# What a read fetch costs in the batching tests: about what one of a few blobs takes from a local host.
_READ_FETCH_COST_S = 0.05


async def _batch_sizes(
    tmp_path: Path, *, workers: int, rounds: int, read_cost_s: float = 0.0, fetch_cost_s: float = _READ_FETCH_COST_S,
) -> list[int]:
    """The wants of each read fetch when ``workers`` indexing workers out of step (one ahead of the others, as they are once
    their parse times differ) each read ``rounds`` missed files. ``read_cost_s``: each cache read takes that long, one at a
    time, as reads of one repository queue on its cat-file server (about 7 ms each at 3,000 packs in QA).

    Which misses share a fetch is a matter of timing (``READ_LINGER_S``), so the cache reads and the read fetches here are
    stand-ins that take loop time (``read_cost_s`` a read, ``fetch_cost_s`` a fetch), on a loop clock that moves only by the
    waits the code makes (``tests/support/loop_clock``): the batches follow from the linger rule alone, not from how busy
    the runner is. With real git on a loaded CI runner the misses spread past the linger ([1, 8, 5, 3, 5, 3, ...]). The real
    fetch and read paths are the other tests' subject; the full sync before this is real."""
    many = {f"src/w{w}/f{r}.c": f"int w{w}f{r};\n".encode() for w in range(workers) for r in range(rounds)}
    rig = await make_rig(tmp_path, {1: many})
    try:
        repos = await _sync_with_content_fetch_failing(rig, files=many)
        files = blobs_of(rig.proc, 1)
        git = repos.git
        body_of = {files[path].file_hash: body for path, body in many.items()}
        cached: dict[str, bytes] = {}
        sizes: list[int] = []
        first_fetch, one_reader = asyncio.Event(), asyncio.Lock()

        async def fetch(_key, plan, **_kwargs):  # noqa: ANN202
            sizes.append(len(plan.shas))
            first_fetch.set()
            await asyncio.sleep(fetch_cost_s)  # the fetch's own cost
            cached.update((sha, body_of[sha]) for sha in plan.shas)
            return ChunkResult(len(plan.shas), (), 0, None)

        async def read(_repo_id, sha, **_kwargs):  # noqa: ANN202
            async with one_reader:
                if read_cost_s:
                    await asyncio.sleep(read_cost_s)  # the read's own cost, not a wait for a condition
                return cached.get(sha)

        git.content.fetch_chunk = fetch  # type: ignore[method-assign]
        git.read_blob = read  # type: ignore[method-assign]
        # the footprint is walked in a thread, which a clock that jumps to its next timer would outrun
        git._footprint = AsyncMock(return_value=git._own)  # type: ignore[method-assign]

        async def worker(w: int) -> list[bytes]:
            if w:
                await first_fetch.wait()  # the others start while the first worker's fetch runs
            return [await repos.fetch_code_file_content(files[f"src/w{w}/f{r}.c"]) for r in range(rounds)]

        with pytest.MonkeyPatch.context() as clock:  # undone before the rig closes its real git servers
            virtual_loop_time(clock)
            got = await asyncio.gather(*(worker(w) for w in range(workers)))
            assert await until(lambda: not git._reading)
        assert got == [[many[f"src/w{w}/f{r}.c"] for r in range(rounds)] for w in range(workers)]
        assert not rig.rest.await_count
        assert sum(sizes) == workers * rounds
        return sizes
    finally:
        try:
            await rig.close()
        finally:
            await rig.host.stop()


async def test_misses_at_indexing_concurrency_are_fetched_in_batches_of_about_that_size(tmp_path: Path) -> None:
    """Each read fetch is one pack in content.git until the next full sync. Taken at once, the batch after a fetch held only
    the misses that came while it ran: [1, 7, 1, 7, 1, 7]."""
    sizes = await _batch_sizes(tmp_path, workers=8, rounds=3)
    assert sizes == [1, 8, 8, 7], sizes  # the first worker's own miss, then one fetch per round of the eight


async def test_misses_that_trickle_in_over_a_slow_cache_still_form_one_batch(tmp_path: Path) -> None:
    """QA at 3,000 packs: the eight readers a fetch releases queue on the cache (about 7 ms a read), so their next misses
    arrive spread over about 50-100 ms; a fixed 25 ms pause took them two or three at a time. The batch is taken once no
    miss has joined for 25 ms (at most 150 ms)."""
    sizes = await _batch_sizes(tmp_path, workers=8, rounds=4, read_cost_s=0.007)
    # one fetch per round of eight misses (plus the first worker's own); a fixed 25 ms pause makes eight to ten
    assert sizes == [1, 8, 8, 8, 7], sizes


async def test_the_back_off_doubles_up_to_its_cap(rig: SyncRig) -> None:
    git = rig.repos()[0].git
    key = git.key_of(1)
    for failures, wait in [(1, 60), (2, 120), (3, 240), (4, 480), (5, 960), (6, 1800), (7, 1800), (30, 1800)]:
        while git._read_backoff.get(key, (0.0, 0))[1] < failures:
            before = time.monotonic()
            git._back_off(key)
        until_at, count = git._read_backoff[key]
        assert count == failures
        assert before + wait <= until_at <= time.monotonic() + wait


@pytest.mark.parametrize(
    ("failure", "backs_off", "shown"),
    [
        (GitFailure("auth"), True, "failure=auth "),
        (GitFailure("stalled", "first_byte"), True, "failure=stalled:first_byte "),
        (GitFailure("http_status", "500"), True, "failure=http_status:500 "),
        (GitFailure("transport"), True, "failure=transport "),
        (GitFailure("admission", "busy"), False, "failure=admission:busy "),
        (GitFailure("stopped"), False, "failure=stopped "),
        (GitFailure("not_our_ref"), False, "failure=not_our_ref "),
        (GitFailure("disk"), False, "failure=disk "),
        (GitFailure("other", "loose_objects"), False, "failure=other:loose_objects "),
    ],
)
async def test_only_a_host_failure_backs_reads_off(
    rig: SyncRig, caplog: pytest.LogCaptureFixture, failure: GitFailure, backs_off: bool, shown: str,
) -> None:
    git = rig.repos()[0].git
    key = git.key_of(1)
    git.content.fetch_chunk = AsyncMock(return_value=ChunkResult(0, (), 0, failure))  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger=git_sync.logger.name):
        assert await git._read_fetch(key, {"a" * 40: ["src/a.c"]}) is False
    assert (key in git._read_backoff) is backs_off
    logged_line(caplog.records, logging.DEBUG, "github.git_sync.read_fetch", shown)


async def test_a_full_sync_that_lists_the_repository_ends_the_back_off(rig: SyncRig) -> None:
    repos = rig.repos()[0]
    key = repos.git.key_of(1)
    repos.git._read_backoff[key] = (time.monotonic() + 3600, 3)
    rig.rest.side_effect = AssertionError("a REST call")
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is True
    assert key not in repos.git._read_backoff
