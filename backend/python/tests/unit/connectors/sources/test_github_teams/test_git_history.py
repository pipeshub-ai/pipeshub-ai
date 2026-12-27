"""File dates from a repository's own history (``git_history``): the walk's parser, the walk over real git, and the fetch
through the loopback smart-HTTP host of ``tests/support/git_sync_rig``."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import shutil
import signal
import threading
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.content_cache import layout, lifecycle
from app.connectors.core.base.content_cache import owner as owner_mod
from app.connectors.core.base.content_cache.types import StopReason
from app.connectors.sources.github_teams import git_history
from app.connectors.sources.github_teams import git_sync as git_sync_mod
from app.connectors.sources.github_teams.git_history import (
    fold_dates,
    iter_log_paths,
    log_args,
)
from app.connectors.sources.github_teams.git_source import (
    FetchResult,
    GitStreams,
    ListingError,
)
from app.connectors.sources.github_teams.models import GitHubLiterals
from tests.support.eventually import until
from tests.support.git_host import git, working_copy
from tests.support.git_sync_rig import SyncRig, make_rig
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Iterator
    from pathlib import Path

# -- the parser --------------------------------------------------------------------------------------------------------
def test_paths_are_read_by_position_so_a_hostile_name_stays_a_name() -> None:
    """One commit changing a file named like a header and one starting with a line feed; a merge (empty token before its
    status); an empty commit (header, then the next header)."""
    out = (
        b"\x01300\x00"  # an empty commit
        b"\x01200\x00\x00AA\x00merged\x00"  # a merge: no line feed, an empty token
        b"\x01100\x00\nA\x00\x011700000000\x00M\x00\nlead\x00D\x00plain name\x00"
    )
    chunks = [out[i : i + 7] for i in range(0, len(out), 7)]  # tokens split across reads

    assert list(iter_log_paths(chunks)) == [
        (200, b"merged"), (100, b"\x011700000000"), (100, b"\nlead"), (100, b"plain name"),
    ]


@pytest.mark.parametrize("out", [b"\x01100\x00\nA\x00", b"\x01100\x00garbage\x00", b"\x01100\x00\nA\x00x"])
def test_output_that_is_not_the_expected_shape_fails_the_walk(out: bytes) -> None:
    with pytest.raises(ListingError):
        list(iter_log_paths([out]))


def test_the_newest_sighting_is_the_last_change_and_the_oldest_the_creation() -> None:
    sightings = [(300, b"a"), (200, b"b"), (None, b"a"), (100, b"a"), (50, b"bad\xff"), (40, b"other")]

    assert fold_dates(sightings, ["a", "b", "never"]) == {"a": (100_000, 300_000), "b": (200_000, 200_000)}


# -- the walk over real git --------------------------------------------------------------------------------------------
def _commit(work: Path, when: int, message: str, *, merge: str | None = None) -> None:
    env = {"GIT_AUTHOR_DATE": f"{when} +0000", "GIT_COMMITTER_DATE": f"{when} +0000"}
    if merge:
        git("merge", "-q", "--no-ff", "--no-commit", merge, cwd=work, env=env)
    git("add", "-A", cwd=work)
    git("commit", "-q", "--allow-empty", "-m", message, cwd=work, env=env)


def _walk(git_dir: Path, head: str, wanted: Iterable[str], home: Path) -> dict[str, tuple[int, int]]:
    return fold_dates(GitStreams("git", home).stream(git_dir, log_args(head), iter_log_paths), list(wanted))


@needs_setpriv
def test_the_walk_dates_every_file_as_its_history_has_it(tmp_path: Path) -> None:
    """Explicit author dates; a file only a merge's resolution added; a rename (the file starts again at its new name, as
    in GitHub's ``history(path:)``); names with a space, a leading line feed, a header-like start and non-UTF-8 bytes."""
    work = working_copy(tmp_path / "w")
    for name in ("a.py", "with space.py", "\nlead", "\x011700000000", "old.py"):
        (work / name).write_text(name)
    (work / os.fsdecode(b"bad\xff.py")).write_text("x")
    _commit(work, 1_000_000_000, "first")
    (work / "a.py").write_text("changed")
    _commit(work, 1_100_000_000, "change a")
    git("checkout", "-q", "-b", "side", cwd=work)
    (work / "side.py").write_text("s")
    _commit(work, 1_200_000_000, "side")
    git("checkout", "-q", "main", cwd=work)
    (work / "main.py").write_text("m")
    _commit(work, 1_300_000_000, "main")
    (work / "merge_only.py").write_text("only in the merge")
    _commit(work, 1_400_000_000, "merge", merge="side")
    git("mv", "old.py", "renamed.py", cwd=work)
    _commit(work, 1_500_000_000, "rename")
    head = git("rev-parse", "HEAD", cwd=work)

    dates = _walk(work / ".git", head, [*git("ls-files", cwd=work).splitlines(), "\nlead", "\x011700000000"], tmp_path)

    ms = 1000
    assert dates == {
        "a.py": (1_000_000_000 * ms, 1_100_000_000 * ms),
        "with space.py": (1_000_000_000 * ms, 1_000_000_000 * ms),
        "\nlead": (1_000_000_000 * ms, 1_000_000_000 * ms),
        "\x011700000000": (1_000_000_000 * ms, 1_000_000_000 * ms),
        "side.py": (1_200_000_000 * ms, 1_200_000_000 * ms),
        "main.py": (1_300_000_000 * ms, 1_300_000_000 * ms),
        "merge_only.py": (1_400_000_000 * ms, 1_400_000_000 * ms),
        "renamed.py": (1_500_000_000 * ms, 1_500_000_000 * ms),
    }


# -- the fetch, through the loopback host --------------------------------------------------------------------------------
@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[SyncRig]:
    files = {f"src/f{i}.py": f"{i}\n".encode() for i in range(5)}
    files[".mailmap"] = b"New Name <new@example.test> <t@example.test>\n"  # a blobless history cannot read it
    r = await make_rig(tmp_path, {1: files})
    try:
        yield r
    finally:
        try:
            await r.close()
        finally:
            await r.host.stop()


def _repo(rig: SyncRig, size_kb: int = 100):  # noqa: ANN202
    repo = rig.source.repo()
    repo.size = size_kb
    return repo


def _dates_in(work: Path, paths: Iterable[str]) -> dict[str, tuple[int, int]]:
    out = {}
    for path in paths:
        times = [int(t) * 1000 for t in git("log", "--no-renames", "--format=%at", "--", path, cwd=work).split()]
        out[path] = (times[-1], times[0])
    return out


def _fetches(rig: SyncRig) -> list[bytes]:
    return [b for b in rig.uploads(listing=True) if b"deepen" not in b]


@needs_setpriv
async def test_dates_come_from_one_fetch_and_the_next_fetch_brings_only_new_commits(rig: SyncRig) -> None:
    src = rig.source
    repos, _c = rig.repos()
    history = repos.git.history
    paths = [f"src/f{i}.py" for i in range(5)]
    first = src.head()

    dates = await history.commit_dates(_repo(rig), first, paths)

    assert dates == _dates_in(src.seed, paths)
    assert len(_fetches(rig)) == 1
    key = repos.git.key_of(1)
    assert not list((layout.repo_dir(repos.git.cache_root, key) / "staging").iterdir())  # the staging copy is gone

    walks = 0
    walk = history._walk

    async def counted(*args, **kwargs):  # noqa: ANN202
        nonlocal walks
        walks += 1
        return await walk(*args, **kwargs)

    history._walk = counted  # type: ignore[method-assign]
    history.mark_walked(_repo(rig), first)  # the backfill wrote its dates
    assert await history.commit_dates(_repo(rig), first, paths) is None  # this head was walked: the API dates the rest
    assert len(_fetches(rig)) == 1 and walks == 0

    src.write({"src/f1.py": b"changed\n", "src/new.py": b"new\n"})
    second = src.commit("change")
    dates = await history.commit_dates(_repo(rig), second, [*paths, "src/new.py"])

    assert dates == _dates_in(src.seed, [*paths, "src/new.py"]) and walks == 1
    assert dates["src/f1.py"][1] >= dates["src/f1.py"][0]
    again = _fetches(rig)[-1]
    assert len(_fetches(rig)) == 2 and f"have {first}".encode() in again  # only what the history lacks was asked for


@needs_setpriv
async def test_a_fetch_and_walk_leave_nothing_in_staging(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's watch loop beats every owner file the run holds. The fetch's staging owner leaves with the staging copy,
    or a beat during the walk writes it back (an ``owner.json`` in a fresh ``staging/<uuid>``)."""
    repos, _c = rig.repos()
    key = repos.git.key_of(1)
    walk_owner = layout.owner_file(layout.history_dir(repos.git.cache_root, key))
    beaten = threading.Event()
    beat = owner_mod.beat

    def watched(path: Path, owner: owner_mod.OwnerFile) -> owner_mod.OwnerFile:
        written = beat(path, owner)
        if path == walk_owner:
            beaten.set()  # a whole tick ran during the walk: every owner the run still held was beaten
        return written

    def after_a_beat(chunks: Iterable[bytes]) -> Iterator[tuple[int | None, bytes]]:
        assert beaten.wait(30)
        yield from iter_log_paths(chunks)

    monkeypatch.setattr(owner_mod, "beat", watched)
    monkeypatch.setattr(git_sync_mod, "WATCH_TICK_S", 0.05)
    monkeypatch.setattr(git_history, "iter_log_paths", after_a_beat)

    assert await repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is not None
    assert list((layout.repo_dir(repos.git.cache_root, key) / "staging").iterdir()) == []


def _released(git: git_sync_mod.GitSync, path: Path) -> bool:
    """The run no longer holds ``path`` (or has ended): the fetch or walk that recorded it has ended."""
    run = git._runs.get(git.key_of(1))
    return run is None or path not in run.owners.files


@needs_setpriv
async def test_a_beat_in_flight_when_the_walk_ends_leaves_no_owner_file_on_the_history(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk records its git group from the worker thread that streams ``git log``, and the run beats
    ``history.git/owner.json`` until the walk ends. A beat still writing when the walk took the file away put it back, naming
    this live process: every sweep on this host then kept the history until a restart. The walk's end waits for that beat."""
    repos, _c = rig.repos()
    owner = layout.owner_file(layout.history_dir(repos.git.cache_root, repos.git.key_of(1)))
    in_beat, may_write, wrote = threading.Event(), threading.Event(), threading.Event()
    beat = owner_mod.beat
    held: list[Path] = []

    def held_beat(path: Path, owned: owner_mod.OwnerFile) -> owner_mod.OwnerFile:
        if path != owner or held:
            return beat(path, owned)
        held.append(path)
        in_beat.set()
        may_write.wait(30)
        try:
            return beat(path, owned)
        finally:
            wrote.set()

    def after_a_held_beat(chunks: Iterable[bytes]) -> Iterator[tuple[int | None, bytes]]:
        assert in_beat.wait(30)  # the walk ends only once a beat of its owner file is in flight
        yield from iter_log_paths(chunks)

    monkeypatch.setattr(owner_mod, "beat", held_beat)
    monkeypatch.setattr(git_sync_mod, "WATCH_TICK_S", 0.01)
    monkeypatch.setattr(git_history, "iter_log_paths", after_a_held_beat)
    dating = asyncio.ensure_future(repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]))
    try:
        assert await until(lambda: in_beat.is_set() and _released(repos.git, owner))
        may_write.set()  # the beat in flight writes now, after the walk's end began
        assert await dating is not None
        assert await until(wrote.is_set)
    finally:
        may_write.set()
        await asyncio.gather(dating, return_exceptions=True)
    assert not owner.exists(), "a beat landed after the walk's end: history.git names this live process"


@needs_setpriv
async def test_a_beat_in_flight_when_the_fetch_ends_never_keeps_its_staging_dir(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The history fetch's staging dir is removed once its packs are adopted. A run beat still writing its owner file during
    that removal put the file back after the removal had listed the dir: the dir stayed, naming this live process."""
    repos, _c = rig.repos()
    staging = layout.repo_dir(repos.git.cache_root, repos.git.key_of(1)) / "staging"
    in_beat, may_write, wrote = threading.Event(), threading.Event(), threading.Event()
    removing = asyncio.Event()
    beat, adopt, to_thread, rmtree = owner_mod.beat, git_history._adopt, asyncio.to_thread, shutil.rmtree
    held: list[Path] = []

    def held_beat(path: Path, owned: owner_mod.OwnerFile) -> owner_mod.OwnerFile:
        if path.parent.parent != staging or held:
            return beat(path, owned)
        held.append(path)
        in_beat.set()
        may_write.wait(30)
        try:
            return beat(path, owned)
        finally:
            wrote.set()

    def adopt_after_a_held_beat(work: Path, history: Path, head_sha: str) -> None:
        assert in_beat.wait(30)  # the fetch ends only once a beat of its owner file is in flight
        adopt(work, history, head_sha)

    def remove(stage: Path) -> None:
        """``rmtree(stage, True)`` in its own order: every entry, then the dir itself (ENOTEMPTY ignored)."""
        for entry in os.listdir(stage):
            target = stage / entry
            rmtree(target) if target.is_dir() and not target.is_symlink() else target.unlink()
        may_write.set()  # a beat still in flight lands here, after the listing
        wrote.wait(30)
        with contextlib.suppress(OSError):
            stage.rmdir()

    def to_thread_seen(func, *args, **kwargs):  # noqa: ANN202
        if func is shutil.rmtree and args and args[0].parent == staging:
            removing.set()  # on the loop, in the step that starts the removal
            return to_thread(remove, args[0])
        return to_thread(func, *args, **kwargs)

    monkeypatch.setattr(owner_mod, "beat", held_beat)
    monkeypatch.setattr(git_sync_mod, "WATCH_TICK_S", 0.01)
    monkeypatch.setattr(git_history, "_adopt", adopt_after_a_held_beat)
    monkeypatch.setattr(asyncio, "to_thread", to_thread_seen)
    dating = asyncio.ensure_future(repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]))
    try:
        assert await until(lambda: removing.is_set() or (in_beat.is_set() and _released(repos.git, held[0])))
        if not removing.is_set():
            may_write.set()  # the removal waits for the beat in flight: let it finish
        assert await dating is not None
    finally:
        may_write.set()
        await asyncio.gather(dating, return_exceptions=True)
    assert list(staging.iterdir()) == [], "a beat landed during the removal: the staging dir names this live process"


@needs_setpriv
@pytest.mark.parametrize("where", ["fetch", "walk"])
async def test_a_backfill_cancelled_while_its_end_waits_for_a_beat_still_removes_what_it_held(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch, where: str,
) -> None:
    """A new sync cancels the backfill. A cancel that lands while the fetch's or the walk's end waits for a beat in flight
    must not skip the removal after it: the staging dir, or history.git's owner file, would stay naming this live process."""
    repos, _c = rig.repos()
    key = repos.git.key_of(1)
    staging = layout.repo_dir(repos.git.cache_root, key) / "staging"
    history_owner = layout.owner_file(layout.history_dir(repos.git.cache_root, key))
    in_beat, may_write = threading.Event(), threading.Event()
    beat, adopt = owner_mod.beat, git_history._adopt
    held: list[Path] = []

    def ours(path: Path) -> bool:
        return path.parent.parent == staging if where == "fetch" else path == history_owner

    def held_beat(path: Path, owned: owner_mod.OwnerFile) -> owner_mod.OwnerFile:
        if ours(path) and not held:
            held.append(path)
            in_beat.set()
            may_write.wait(30)
        return beat(path, owned)

    def adopt_after_a_held_beat(work: Path, history: Path, head_sha: str) -> None:
        if where == "fetch":
            assert in_beat.wait(30)  # the fetch ends only once a beat of its owner file is in flight
        adopt(work, history, head_sha)

    def walk_after_a_held_beat(chunks: Iterable[bytes]) -> Iterator[tuple[int | None, bytes]]:
        if where == "walk":
            assert in_beat.wait(30)  # the walk ends only once a beat of its owner file is in flight
        yield from iter_log_paths(chunks)

    monkeypatch.setattr(owner_mod, "beat", held_beat)
    monkeypatch.setattr(git_sync_mod, "WATCH_TICK_S", 0.01)
    monkeypatch.setattr(git_history, "_adopt", adopt_after_a_held_beat)
    monkeypatch.setattr(git_history, "iter_log_paths", walk_after_a_held_beat)
    dating = asyncio.ensure_future(repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]))
    try:
        assert await until(lambda: in_beat.is_set() and _released(repos.git, held[0]))
        # release() has dropped the file and waits for the beat in flight: a cancel of the waiting task is committed at once
        dating.cancel()
        may_write.set()
        with pytest.raises(asyncio.CancelledError):
            await dating
    finally:
        may_write.set()
        await asyncio.gather(dating, return_exceptions=True)
    assert list(staging.iterdir()) == [], "the cancel skipped the staging dir's removal"
    assert not history_owner.exists(), "the cancel skipped the removal of history.git's owner file"


@needs_setpriv
async def test_an_incremental_sync_dates_its_changes_over_the_api_and_never_touches_the_history(rig: SyncRig) -> None:
    """Only the backfill reads history.git: an incremental sync stamps its changed files with the API dates
    (``fetch_commit_dates`` in ``_upsert_code_files``), as before, and fetches no history."""
    src = rig.source
    repos, _c = rig.repos()
    first = src.head()
    assert await repos._full_sync(src.repo(), first) is True
    src.write({"src/f1.py": b"changed\n", "src/added.py": b"added\n"})
    second = src.commit("inc")

    assert await repos._incremental_sync(src.repo(), first, second) is True

    stamped = {p for call in repos.timestamps.fetch_commit_dates.await_args_list for p in call.args[2]}
    assert stamped == {"src/f1.py", "src/added.py"}
    assert _fetches(rig) == []  # every fetch was a depth-1 listing or a blob want
    assert not layout.history_dir(repos.git.cache_root, repos.git.key_of(1)).exists()


@needs_setpriv
async def test_a_history_larger_than_the_disk_budget_is_not_fetched(rig: SyncRig) -> None:
    repos, _c = rig.repos()
    repos.git.cap_bytes = 1

    assert await repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is None
    assert _fetches(rig) == []


@needs_setpriv
async def test_a_failed_fetch_backs_off_and_leaves_nothing_behind(rig: SyncRig) -> None:
    repos, _c = rig.repos()
    rig.renamed[1] = "acme/missing"  # the host answers 404
    history, key = repos.git.history, repos.git.key_of(1)

    assert await history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is None
    assert not (layout.history_dir(repos.git.cache_root, key)).exists()
    assert not list((layout.repo_dir(repos.git.cache_root, key) / "staging").iterdir())
    tries = len(rig.host.paths)
    assert tries

    assert await history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is None
    assert len(rig.host.paths) == tries  # skipped: the API dates its files until the next try

    del rig.renamed[1]
    assert await history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is not None


@needs_setpriv
async def test_a_cancelled_walk_kills_git_and_takes_its_owner_mark_with_it(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, _c = rig.repos()
    history = repos.git.history
    reading, release = threading.Event(), threading.Event()
    pids: list[int] = []
    attach = repos.git.ledger.attach
    monkeypatch.setattr(repos.git.ledger, "attach", lambda ticket, pid: (pids.append(pid), attach(ticket, pid)))
    kill = history._reads.kill
    monkeypatch.setattr(history._reads, "kill", lambda: (kill(), release.set()))

    def stalled(chunks: Iterable[bytes]) -> Iterator[tuple[int | None, bytes]]:
        reading.set()
        release.wait()
        yield from iter_log_paths(chunks)

    monkeypatch.setattr(git_history, "iter_log_paths", stalled)
    walk = asyncio.ensure_future(history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]))
    assert await asyncio.to_thread(reading.wait, 30)
    owner = layout.owner_file(layout.history_dir(repos.git.cache_root, repos.git.key_of(1)))
    assert owner.exists()  # the sweeper sees the history in use while git reads it

    walk.cancel()
    with pytest.raises(asyncio.CancelledError):
        await walk

    walker = pids[-1]
    with pytest.raises(ProcessLookupError):
        os.kill(walker, 0)
    assert not owner.exists()


@needs_setpriv
async def test_histories_go_first_when_space_is_short_unless_in_use(rig: SyncRig) -> None:
    repos, _c = rig.repos()
    git_sync, key = repos.git, repos.git.key_of(1)
    assert await git_sync.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is not None
    path = layout.history_dir(git_sync.cache_root, key)

    assert not await git_sync.history.yield_space(key, lambda: 1 << 40)  # room enough: kept
    assert not await git_sync.history.yield_space(key, lambda: 1)  # little room (already net of the coming work), no shortfall
    lifecycle.claim(path)  # a live process reads it
    assert not await git_sync.history.yield_space(key, lambda: 0)
    assert path.is_dir()
    layout.owner_file(path).unlink()
    assert await git_sync.history.yield_space(key, lambda: 0)
    assert not path.exists()


@needs_setpriv
async def test_the_history_being_read_is_never_yielded_for_space(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, _c = rig.repos()
    git_sync = repos.git
    head = rig.source.head()
    assert await git_sync.history.commit_dates(_repo(rig), head, ["src/f0.py"]) is not None
    measure = git_sync._measure
    monkeypatch.setattr(git_sync, "_measure", lambda **kw: dataclasses.replace(measure(**kw), disk_bytes=0))  # no room at all

    dates = await git_sync.history.commit_dates(_repo(rig), head, ["src/f0.py"])  # not marked walked: walks again

    assert dates is not None and "src/f0.py" in dates
    assert layout.history_dir(git_sync.cache_root, git_sync.key_of(1)).is_dir()


class _Runner:
    """Stands in for GitFetchRunner: a fetch that never ends."""

    calls = 0
    started: asyncio.Event

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    async def __call__(self, repo: Path, sha: str, *, stop: object) -> FetchResult:
        type(self).calls += 1
        type(self).started.set()
        await asyncio.Event().wait()
        raise AssertionError("never answers")


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> type[_Runner]:
    monkeypatch.setattr(_Runner, "calls", 0)
    monkeypatch.setattr(_Runner, "started", asyncio.Event(), raising=False)
    monkeypatch.setattr(git_history, "GitFetchRunner", _Runner)
    return _Runner


@needs_setpriv
@pytest.mark.parametrize("ours", [True, False])
async def test_only_our_own_stop_spares_the_backoff(rig: SyncRig, monkeypatch: pytest.MonkeyPatch, ours: bool) -> None:
    """Our watchdog's stop and an OOM kill both end git with SIGKILL: the run, not the signal, tells them apart."""
    repos, _c = rig.repos()
    key, head = repos.git.key_of(1), rig.source.head()
    pids: list[int] = []
    attach = repos.git.ledger.attach
    monkeypatch.setattr(repos.git.ledger, "attach", lambda ticket, pid: (pids.append(pid), attach(ticket, pid))[1])
    rig.host.delay_s = 3600.0  # the host never answers: the fetch sleeps until it is killed
    fetch = asyncio.ensure_future(repos.git.history.commit_dates(_repo(rig), head, ["src/f0.py"]))
    assert await until(lambda: bool(pids), timeout=30)
    if ours:
        run = repos.git._runs[key]
        run.verdict = StopReason.TOMBSTONE  # what the watch loop records before it kills the run's groups
        run.kill_groups()
    else:
        os.killpg(pids[0], signal.SIGKILL)  # the OOM killer
    assert await fetch is None
    rig.host.delay_s = 0.0
    asked = len(rig.host.paths)

    again = await repos.git.history.commit_dates(_repo(rig), head, ["src/f0.py"])

    if ours:
        assert again is not None and len(rig.host.paths) > asked
    else:
        assert again is None and len(rig.host.paths) == asked  # backing off: the API dates the files this time


@needs_setpriv
async def test_a_local_failure_of_the_fetch_backs_off_too(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, _c = rig.repos()

    def full_disk(*_args: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(git_history, "_adopt", full_disk)
    assert await repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is None
    asked = len(rig.host.paths)

    assert await repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is None
    assert len(rig.host.paths) == asked


@needs_setpriv
async def test_a_fetch_cancelled_by_the_next_sync_backs_off(rig: SyncRig, runner: type[_Runner]) -> None:
    repos, _c = rig.repos()
    key = repos.git.key_of(1)
    fetch = asyncio.ensure_future(repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]))
    await runner.started.wait()

    fetch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fetch

    assert not list((layout.repo_dir(repos.git.cache_root, key) / "staging").iterdir())
    assert await repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is None
    assert runner.calls == 1  # skipped once: a fetch longer than the sync interval is not restarted every time


@needs_setpriv
async def test_only_a_first_fetch_is_admitted_at_the_full_fetch_memory_prior(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    src = rig.source
    repos, _c = rig.repos()
    admitted: list[int] = []
    admit = repos.git.ledger.admit
    monkeypatch.setattr(repos.git.ledger, "admit", lambda expected, **kw: (admitted.append(expected), admit(expected, **kw))[1])
    assert await repos.git.history.commit_dates(_repo(rig, 1000), src.head(), ["src/f0.py"]) is not None
    src.write({"src/f0.py": b"again\n"})
    assert await repos.git.history.commit_dates(_repo(rig, 1000), src.commit("c"), ["src/f0.py"]) is not None

    assert admitted == [1000 * 338, 1000 * 63]  # the second fetch brings only the new commits


@needs_setpriv
async def test_a_backfill_cut_short_before_its_writes_dates_from_the_history_next_time(tmp_path: Path) -> None:
    """Cancelled while it wrote the walk's dates: the next backfill at the same head walks again (no new fetch) and writes
    the rest from the history, with no GraphQL call."""
    files = {f"src/f{i}.py": f"{i}\n".encode() for i in range(120)}
    rig = await make_rig(tmp_path, {1: files})
    try:
        repos, c = rig.repos()
        repo, head = _repo(rig), rig.source.head()
        repos._get_checkpoint = AsyncMock(return_value={GitHubLiterals.LAST_COMMIT_SHA.value: head})  # type: ignore[method-assign]
        nodes = [
            {"id": f"n-{p}", "externalRecordId": f"/1/blob/{p}", "sourceCreatedAtTimestamp": None, "sourceLastModifiedTimestamp": None}
            for p in files
        ]
        written: list[dict] = []

        async def write(patches: list[dict], _collection: str) -> None:
            if not written:
                written.append({})
                raise asyncio.CancelledError  # a new sync cancels the backfill mid-write
            written.extend(patches)

        c.data_entities_processor.get_nodes_by_filters = AsyncMock(return_value=nodes)
        c.data_entities_processor.batch_update_nodes = write
        c.repos = repos

        with pytest.raises(asyncio.CancelledError):
            await repos.timestamps._backfill_file_timestamps(repo, "1-code-repository")
        await repos.timestamps._backfill_file_timestamps(repo, "1-code-repository")

        assert {p["id"] for p in written[1:]} == {f"n-{p}" for p in files}
        assert rig.rest.await_count == 0  # no GraphQL (nor any other API) call
        assert len(_fetches(rig)) == 1
    finally:
        try:
            await rig.close()
        finally:
            await rig.host.stop()


@needs_setpriv
async def test_discard_removes_an_idle_history(rig: SyncRig) -> None:
    repos, _c = rig.repos()
    assert await repos.git.history.commit_dates(_repo(rig), rig.source.head(), ["src/f0.py"]) is not None
    path = layout.history_dir(repos.git.cache_root, repos.git.key_of(1))

    await repos.git.history.discard(_repo(rig))

    assert not path.exists()
