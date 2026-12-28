"""The connector's git mode in-process against a local smart-HTTP host: the scenarios of the test plan that need several
repositories, stored statuses, a rewritten history or a lost cache (and the
empty-listing prune guard).

The rig is ``tests/support/git_sync_rig`` (``ReposSync`` with a real ``GitSync``, the real publish rule, a loopback git host).
"""

from __future__ import annotations

import asyncio
import random
import shutil
import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.content_cache import layout, size_budget, sweeper
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.types import RepoKey
from app.connectors.core.sync.sync_progress import SyncProgress
from app.connectors.sources.github_teams import git_source, git_sync
from app.connectors.sources.github_teams.git_source import map_diff
from app.modules.parsers.code_parser.path_policy import PathPolicy
from tests.support.git_host import git
from tests.support.git_sync_rig import SyncRig, blobs_of, make_rig
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

# a subprocess transport that outlives its loop is a failure here, not a warning
pytestmark = [needs_setpriv, pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")]


def tree(n: int, prefix: str = "f") -> dict[str, bytes]:
    return {f"d{i % 7}/s{i % 3}/{prefix}{i}.py": f"{prefix} {i}\n".encode() * (1 + i % 5) for i in range(n)}


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[SyncRig]:
    r = await make_rig(tmp_path, {1: tree(150)})
    try:
        yield r
    finally:
        try:
            await r.close()
        finally:
            await r.host.stop()  # the host stops whatever happened to the rig's own cleanup


# -- ------------------------------------------------------------------------------------------------------------------
async def test_held_records_are_published_only_after_their_chunk_is_in_place_over_pre_seeded_statuses(rig: SyncRig) -> None:
    """Seed 20261128: stored records in every status a sync meets, over an unchanged and a changed file. The ones the
    processor would publish are saved, each only when its blob is already readable from content.git; the rest are left."""
    src, repos = rig.source, rig.repos()[0]
    repo = src.repo()
    rng = random.Random(20261128)
    seeded: dict[str, tuple[str, bool]] = {}  # path -> (status, content changed since)
    head = src.head()
    listing = {line.split("\t")[1]: line.split()[2] for line in git("ls-tree", "-r", head, cwd=src.seed).splitlines()}
    contents = tree(150)
    for path, sha in listing.items():
        status = rng.choice(["COMPLETED", "QUEUED", "AUTO_INDEX_OFF", "NOT_STARTED", None, None])
        if status is None:
            continue  # not stored at all
        changed = rng.random() < 0.3
        rec = repos._build_code_file_record(repo, path, "e" * 40 if changed else sha, True, False, size=len(contents[path]), commit_sha=head)
        rec.indexing_status = status
        rig.proc.records[rec.external_record_id] = rec
        seeded[path] = (status, changed)
    assert len({s for s, _ in seeded.values()}) == 4 and any(c for _, c in seeded.values()), "the seed covers the states"
    # what the processor's rule gives, from the cases test_classify_with_dsep pins: unchanged + done or queued is left,
    # unchanged + indexing off or never started is published again, a changed file is published again, an absent one is new
    left = {p for p, (s, changed) in seeded.items() if not changed and s in {"COMPLETED", "QUEUED"}}
    saved_before = len(rig.proc.log)
    readable_at_persist: list[bool] = []

    async def at_persist(record: object) -> None:
        readable_at_persist.append(await repos.git.read_blob(1, record.file_hash) is not None)

    rig.proc.before_persist = at_persist
    assert await repos._full_sync(repo, head) is True
    saved = {ext.removeprefix("/1/blob/") for ext, _ in rig.proc.log[saved_before:] if "/blob/" in ext}
    assert saved == set(listing) - left
    assert len(readable_at_persist) == len(saved) and all(readable_at_persist), "a record was saved before its content was in place"
    assert not rig.rest.await_count
    stored = blobs_of(rig.proc, 1)
    for path in left:
        assert stored[path].file_hash == listing[path], "a record that needed nothing was rewritten"


# -- -----------------------------------------------------------------------------------------------------------------
async def test_the_listing_is_fetched_before_any_content_and_the_counters_equal_the_sources_counts(rig: SyncRig) -> None:
    repos = rig.repos()[0]
    head = rig.source.head()
    assert await repos._full_sync(rig.source.repo(), head) is True
    bodies = rig.uploads()
    kinds = [b"filter blob:none" in b for b in bodies]
    assert kinds and kinds[0] is True, "the first fetch is the tree-only listing"
    first_content = kinds.index(False)
    assert all(kinds[:first_content]) and not any(kinds[first_content:]), "listing fetches and content fetches interleave"
    files = git("ls-tree", "-r", head, cwd=rig.source.seed).splitlines()
    stats = repos.git.stats
    assert stats.source == "git" and stats.rest == 0 and stats.deferred == 0
    assert stats.persisted == len(files) == len(blobs_of(rig.proc, 1))
    assert stats.chunks == len([k for k in kinds if not k]) >= 1, "one chunk, one content request"
    folders = [r for r in rig.proc.records.values() if r.external_record_id.startswith("/1/tree/")]
    paths = [line.split("\t")[1] for line in files]
    ancestors = {"/".join(p.split("/")[:i]) for p in paths for i in range(1, p.count("/") + 1)}
    assert len(folders) == len(ancestors) == 7 * 3 + 7


# -- -----------------------------------------------------------------------------------------------------------------
async def test_eight_repositories_sync_at_once_each_with_its_own_bytes_and_nothing_left_held(tmp_path: Path) -> None:
    rig = await make_rig(tmp_path, {n: tree(120, prefix=f"r{n}f") for n in range(1, 9)})
    try:
        repos = rig.repos()[0]
        # The cache is this account's before the eight start, as it is after any earlier sync. The very first claim runs a check
        # that turns away whoever asks meanwhile (they use REST that once); the connector syncs one repository at a time.
        settled = await repos.git._lease(repos.git.key_of(1))
        assert settled is not None
        settled.release()
        peak = [0]
        admit = repos.git.ledger.admit

        def watched_admit(expected: int, **kw: object) -> str | None:
            ticket = admit(expected, **kw)
            peak[0] = max(peak[0], repos.git.ledger.committed())
            return ticket

        repos.git.ledger.admit = watched_admit  # type: ignore[method-assign]
        async with asyncio.TaskGroup() as group:  # one failing sync cancels and joins the others before the rig is closed
            tasks = [group.create_task(repos._full_sync(s.repo(), s.head())) for s in rig.sources.values()]
        results = [t.result() for t in tasks]
        assert results == [True] * 8
        assert not rig.rest.await_count
        for n, src in rig.sources.items():
            files = blobs_of(rig.proc, n)
            assert len(files) == 120, f"repository {n}"
            for path in list(files)[:5]:
                want = (src.seed / path).read_bytes()
                assert await repos.fetch_code_file_content(files[path]) == want, f"repository {n} served another's bytes"
        assert not [k for k, v in rig.kv.data.items() if isinstance(v, dict) and v.get("persisted") is False], "an owed-calls key was left unpersisted"
        assert repos.git.ledger.rows() == [] and repos.git.ledger.committed() == 0, "a memory admission was left held"
        assert 0 < peak[0] <= size_budget.memory_limit(), "the ledger admitted more than the container's memory"
        stats = repos.git.stats
        assert stats.persisted == 8 * 120 and stats.rest == 0
    finally:
        await rig.close()
        await rig.host.stop()


# -- -----------------------------------------------------------------------------------------------------------------
def _expected_delta(seed: Path, old: str, new: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Ground truth from ``git diff --raw`` on the working copy, parsed here: deletes, adds, modifies as {path: blob sha}."""
    out = git("diff", "--raw", "--no-renames", "--no-abbrev", old, new, cwd=seed)
    deletes: dict[str, str] = {}
    adds: dict[str, str] = {}
    modifies: dict[str, str] = {}
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        _om, _nm, osha, nsha, status = meta.lstrip(":").split(" ")
        if status == "D":
            deletes[path] = osha
        elif status == "A":
            adds[path] = nsha
        else:
            modifies[path] = nsha
    return deletes, adds, modifies


async def _synced(rig: SyncRig) -> tuple[Any, str]:
    repos = rig.repos()[0]
    head = rig.source.head()
    assert await repos._full_sync(rig.source.repo(), head) is True
    rig.proc.complete_all()
    repos.git._last_paths[repos.git.key_of(1)] = 1_000_000  # the process has seen a large repository: the source choice prices a delta cheaper
    return repos, head


async def test_a_force_pushed_history_gives_the_exact_delta_from_the_trees_not_from_the_commit_chain(rig: SyncRig) -> None:
    repos, first = await _synced(rig)
    seed = rig.source.seed
    (seed / "d0/s0/f0.py").write_bytes(b"rewritten\n")
    (seed / "d1/s1/f1.py").unlink()
    (seed / "added.py").write_bytes(b"added\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "--amend", "-m", "rewritten history", cwd=seed)  # the first commit is replaced: no ancestor relation
    new = rig.source.push()
    assert new != first
    assert subprocess.run(["git", "merge-base", "--is-ancestor", first, new], cwd=seed, check=False).returncode == 1
    posted = len(rig.host.bodies)
    got = await repos.git.delta(rig.source.repo(), first, new)
    assert got is not None
    assert got == _expected_delta(seed, first, new)
    assert set(got[1]) == {"added.py"} and set(got[0]) == {"d1/s1/f1.py"} and "d0/s0/f0.py" in got[2]
    # the delta read trees only: every request since is a tree-only listing fetch, none asks for a blob
    new_posts = [b for b in rig.host.bodies[posted:] if b"want " in b]
    assert new_posts and all(b"filter blob:none" in b for b in new_posts)


async def test_more_than_300_changed_files_and_250_commits_still_give_the_exact_delta(rig: SyncRig) -> None:
    repos, first = await _synced(rig)
    seed = rig.source.seed
    for i in range(260):
        git("commit", "-q", "--allow-empty", "-m", f"empty {i}", cwd=seed)
    for i in range(320):
        (seed / f"bulk/b{i}.txt").parent.mkdir(exist_ok=True)
        (seed / f"bulk/b{i}.txt").write_bytes(f"bulk {i}\n".encode())
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "bulk", cwd=seed)
    new = rig.source.push()
    got = await repos.git.delta(rig.source.repo(), first, new)
    assert got is not None and len(got[1]) == 320 and not got[0]
    assert got == _expected_delta(seed, first, new)


def test_the_diff_mapping_is_golden_for_gitlinks_mode_changes_symlinks_and_file_directory_swaps(tmp_path: Path) -> None:
    """Every hostile change shape on a real repository, mapped through ``iter_diff_tree`` and ``map_diff``."""
    from app.connectors.sources.github_teams.git_source import (
        ListingRepo,
        ListingResult,
    )

    repo = tmp_path / "r.git"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)

    def g(*args: str, data: bytes | None = None) -> str:
        return subprocess.run(["git", f"--git-dir={repo}", *args], input=data, capture_output=True, check=True).stdout.decode().strip()

    b1, b2 = g("hash-object", "-w", "--stdin", data=b"one\n"), g("hash-object", "-w", "--stdin", data=b"two\n")
    link = g("hash-object", "-w", "--stdin", data=b"one")
    sub = "1" * 40

    def commit(lines: list[str], parent: str | None = None) -> str:
        stream = "commit refs/heads/main\ncommitter q <q@q> 0 +0000\ndata 1\nx\n" + (f"from {parent}\n" if parent else "") + "deleteall\n"
        g("fast-import", "--quiet", "--force", data=(stream + "".join(f"{line}\n" for line in lines) + "\n").encode())
        return g("rev-parse", "refs/heads/main")

    old = commit([f"M 100644 {b1} modeonly", f"M 100644 {b1} tolink", f"M 120000 {link} tofile", f"M 160000 {sub} gl_removed",
                  f"M 100644 {b1} file_to_gl", f"M 160000 {sub} gl_to_file", f"M 100644 {b1} f2d", f"M 100644 {b1} d2f/inner",
                  f"M 100644 {b1} same", f"M 100644 {b1} edited"])
    new = commit([f"M 100755 {b1} modeonly", f"M 120000 {b1} tolink", f"M 100644 {link} tofile", f"M 160000 {sub} gl_added",
                  f"M 160000 {sub} file_to_gl", f"M 100644 {b2} gl_to_file", f"M 100644 {b1} f2d/child", f"M 100644 {b1} d2f",
                  f"M 100644 {b1} same", f"M 100644 {b2} edited"], old)
    lr = ListingRepo(tmp_path, None, git_bin="/usr/bin/git", home=tmp_path)  # type: ignore[arg-type]
    deletes, adds, modifies = map_diff(lr.diff_tree(ListingResult(repo, new, False, 0), old))
    assert set(deletes) == {"file_to_gl", "f2d", "d2f/inner"}, "a file turned gitlink or directory is a delete"
    assert set(adds) == {"gl_to_file", "f2d/child", "d2f"}, "a gitlink turned file, a new path under a directory and a directory turned file are adds"
    assert set(modifies) == {"tolink", "tofile", "edited"}, "symlink<->file is a modify even with the same blob"
    assert not {"modeonly", "gl_added", "gl_removed", "same"} & (set(deletes) | set(adds) | set(modifies)), \
        "a mode-only change, an added or removed gitlink and an unchanged file are no record changes"
    assert modifies["edited"] == b2.strip() and adds["gl_to_file"] == b2


# -- -----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("loss", ["version_dir_only_pointer_dangles", "whole_listing_dir"])
async def test_a_missing_listing_repository_is_rebuilt_by_one_tree_only_fetch_and_the_scratch_index_is_gone(rig: SyncRig, loss: str) -> None:
    repos = rig.repos()[0]
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True
    rig.proc.complete_all()
    key = RepoKey("org1", "conn1", "1")
    listing_dir = layout.listing_dir(repos.git.cache_root, key)
    assert listing_dir.is_dir()
    if loss == "whole_listing_dir":
        shutil.rmtree(listing_dir)
    else:
        current = repos.git._listing(repo).current(key)
        assert current is not None
        shutil.rmtree(current)  # the pointer still names it
        assert layout.listing_pointer(repos.git.cache_root, key).exists()
    scratch = rig.tmp / "scratch"
    assert not any(scratch.rglob("*.sqlite")), "a run's index is removed when the run ends"
    before = len(rig.uploads(listing=True))
    # This test counts fetches, so no fetch may be killed for time (the retry would count too): a busy host's slower first
    # byte is part of the account's history, as it would be after a few syncs.
    repos.git.rates.observe("connect_s", 120.0)
    assert await repos._full_sync(repo, rig.source.head()) is True
    assert len(rig.uploads(listing=True)) - before == 1, "exactly one tree-only fetch rebuilt it"
    assert repos.git._listing(repo).current(key) is not None
    assert not rig.proc.deleted, "a lost cache is no reason to prune a record"


# -- the empty-listing guard ------------------------------------------------------------------------------------------------
async def test_empty_listing_rule(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """One rule for an empty listing. Git proves an empty branch only when the head's tree is the empty tree: then the records
    go. An empty answer for a branch that is not empty keeps every record and withholds the checkpoint (False)."""
    repos = rig.repos()[0]
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True
    stored = dict(rig.proc.records)
    # (a) the listing comes back empty although the head has files: nothing is pruned and the checkpoint is withheld
    real = git_source.ListingRepo.list_tree
    monkeypatch.setattr(git_source.ListingRepo, "list_tree", lambda self, listing: iter(()))
    assert await repos._full_sync(repo, rig.source.head()) is False, "an unproved empty listing advanced the checkpoint"
    assert rig.proc.deleted == [] and set(rig.proc.records) == set(stored), "an unproved empty listing pruned records"
    assert rig.proc.kept >= {r.id for r in stored.values() if "/blob/" in r.external_record_id}, "the kept records were not noted"
    monkeypatch.setattr(git_source.ListingRepo, "list_tree", real)
    # (b) the branch is emptied by a commit: its head tree is the empty tree, so the records go
    seed = rig.source.seed
    for child in seed.iterdir():
        if child.name != ".git":
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    new = rig.source.commit("everything removed")
    assert not git("ls-tree", "-r", new, cwd=seed)
    assert await repos._full_sync(repo, new) is True
    assert not blobs_of(rig.proc, 1), "the emptied branch kept its records"


# -- the filter guard (the REST walk's FilterTally, applied to a git listing) -------------------------------------------------
async def test_filters_that_leave_no_file_refuse_and_prune_nothing_as_the_rest_walk_does(rig: SyncRig) -> None:
    repos, c = rig.repos()
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True
    stored = dict(rig.proc.records)
    c.record_sync_point = SimpleNamespace(update_sync_point=AsyncMock(), read_sync_point=AsyncMock(return_value=None))
    repos._policy = PathPolicy(include_specs=("nothing/",))  # an entry that selects no file of the repository
    assert await repos._full_sync(repo, rig.source.head()) is False  # the checkpoint must not advance
    assert rig.proc.deleted == [], "a refused filter change pruned records"
    assert set(rig.proc.records) == set(stored)
    written = [call.args[0] for call in c.record_sync_point.update_sync_point.await_args_list]
    assert any("code-refusal" in key for key in written), "the refusal is remembered for this commit and these filters"


# -- -----------------------------------------------------------------------------------------------------------------
async def test_a_renamed_repository_refreshes_its_lookup_and_retries_under_the_new_name(rig: SyncRig) -> None:
    repos, _ = rig.repos()
    src = rig.source
    old_name = src.full_name
    new_name = "acme/renamed"
    shutil.move(str(rig.tmp / "srv" / f"{old_name}.git"), str(rig.tmp / "srv" / f"{new_name}.git"))
    rig.host.redirects[f"/{old_name}.git"] = f"https://localhost:{rig.host.port}/{new_name}.git/info/refs?service=git-upload-pack"
    forgotten: list[int] = []

    async def forget(repo_id: int) -> None:
        forgotten.append(repo_id)
        src.full_name = new_name  # the next lookup answers with the new name

    repos.c.runtime.forget_repo_lookup = forget
    repo = src.repo()
    assert await repos._full_sync(repo, src.head()) is True
    assert forgotten == [1], "the cached repository lookup was not refreshed"
    assert len(blobs_of(rig.proc, 1)) == 150


async def test_a_renamed_repository_is_retried_on_the_incremental_path_too(rig: SyncRig) -> None:
    """the delta path drops the cached lookup and retries under the new name, as the full sync does; later fetches of
    that repository (the changed blobs) use the new name without another redirect."""
    repos, _ = rig.repos()
    src = rig.source
    first = src.head()
    assert await repos._full_sync(src.repo(), first) is True
    old_name, new_name = src.full_name, "acme/renamed"
    old_repo = src.repo()
    src.commit("after")
    shutil.move(str(rig.tmp / "srv" / f"{old_name}.git"), str(rig.tmp / "srv" / f"{new_name}.git"))
    rig.host.redirects[f"/{old_name}.git"] = f"https://localhost:{rig.host.port}/{new_name}.git/info/refs?service=git-upload-pack"

    async def forget(repo_id: int) -> None:
        src.full_name = new_name

    repos.c.runtime.forget_repo_lookup = forget
    delta = await repos.git.delta(old_repo, first, src.head())
    assert delta is not None, "the incremental path gave up on a redirect instead of retrying under the new name"
    assert repos.git._names[old_repo.id] == new_name, "the new name was not remembered for the later fetches of this repository"


async def test_a_stalled_listing_is_retried_in_the_same_sync_with_the_limit_the_kill_taught(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """a listing killed for silence does not send the sync to REST: git is tried once more with the raised limit."""
    from app.connectors.sources.github_teams import git_source
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    repos.git._last_paths[repos.git.key_of(rig.source.repo().id)] = 5  # listed before: a repository never listed is not retried
    real = git_source.GitFetchRunner.__call__
    calls: list[float | None] = []

    async def stall_first(self: object, repo: object, sha: str, *, stop: object) -> object:
        calls.append(self.limits()[0])  # type: ignore[attr-defined]
        if len(calls) == 1:
            return git_source.FetchResult(0, git_cli.GitFailure("stalled", "first_byte"))
        return await real(self, repo, sha, stop=stop)  # type: ignore[arg-type]

    monkeypatch.setattr(git_source.GitFetchRunner, "__call__", stall_first)
    real_sweep = sweeper.Sweeper.run_once

    async def sweep_late(self: sweeper.Sweeper, now: float, live: Any) -> Any:  # noqa: ANN401
        # a loaded host: the sweep runs a second after the retry published its listing
        return await real_sweep(self, now + 1.0, live)

    monkeypatch.setattr(sweeper.Sweeper, "run_once", sweep_late)
    assert await repos.git.full_sync(rig.source.repo(), rig.source.head()) is True
    assert len(calls) == 2 and calls[1] > calls[0], calls
    assert not rig.rest.await_count, "the sync fell back to REST"
    assert "sync_gap_s" not in repos.git.rates.to_dict(), "the retry was counted as a second sync of the repository"


async def test_a_listing_that_stalls_twice_falls_back_and_the_delta_path_learns_too(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.github_teams import git_source
    from app.connectors.sources.github_teams.git_source import ListingError
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    sync = repos.git

    async def stall(*_a: object, **_k: object) -> None:
        raise ListingError(git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(sync, "_full_sync", stall)
    assert await sync.full_sync(rig.source.repo(), rig.source.head()) is None
    assert sync._stall_factor["listing"] == 2.0 and sync._dead, "a never-listed repository: one kill, marked, no retry"
    sync._stall_factor.clear()
    sync._last_paths[sync.key_of(rig.source.repo().id)] = 5
    sync._dead.clear()
    assert await sync.full_sync(rig.source.repo(), rig.source.head()) is None
    assert sync._stall_factor["listing"] == 4.0, "one doubling per kill, two kills in the sync"
    monkeypatch.undo()
    fresh, _ = rig.repos()  # the delta path on its own: its listing fetch stalls twice too
    monkeypatch.setattr(git_source.ListingRepo, "refresh", lambda self, key, sha, *, stop: stall())
    assert await fresh.git.delta(rig.source.repo(), "a" * 40, rig.source.head()) is None
    assert fresh.git._stall_factor["listing"] == 2.0 and fresh.git._dead, "never listed: one kill, marked, no retry"
    fresh.git._stall_factor.clear()
    fresh.git._dead.clear()
    fresh.git._last_paths[fresh.git.key_of(rig.source.repo().id)] = 5
    assert await fresh.git.delta(rig.source.repo(), "a" * 40, rig.source.head()) is None
    assert fresh.git._stall_factor["listing"] == 4.0, "the delta path does not learn from a stall"


async def test_a_chunk_killed_for_silence_is_learned_from(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """K3: a chunk that stalled raises the limit of the chunk fetches after it in the same plan (not the listing's); a plan that
    ends deferred leaves the next one at its own price."""
    from app.connectors.core.base.content_cache.content_fetch import (
        ChunkResult,
        ContentCache,
    )
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    factors: list[float] = []

    async def stalled(self: object, key: object, plan: object, **kw: object) -> ChunkResult:
        factors.append(repos.git._stall_factor.get("chunk", 1.0))
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", stalled)
    await repos._full_sync(rig.source.repo(), rig.source.head())
    assert factors == [1.0, 2.0, 2.0, 4.0], factors
    assert repos.git._stall_factor.get("chunk", 1.0) == 1.0, "a plan that ended deferred kept its grown limit"
    assert repos.git._stall_factor.get("listing", 1.0) == 1.0, "a chunk's stall raised the listing's limit"


async def test_a_silent_host_costs_bounded_seconds_across_syncs_then_its_files_are_read_per_file(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each sync gives a silent host four first-byte waits that grow to at most four times the chunk's price; after three such
    syncs running the repository's held files are read per file (persisted, so they leave the held set)."""
    from app.connectors.core.base.content_cache.content_fetch import (
        ChunkResult,
        ContentCache,
    )
    from app.connectors.core.base.content_cache.source_choice import (
        SLACK,
        first_byte_limit_s,
    )
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    waits: list[list[float]] = []

    async def silent(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        waits[-1].append(repos.git._chunk_limits(plan).first_byte_s)
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    for _ in range(git_sync.STALLED_SYNCS_TO_REST):
        waits.append([])
        assert await repos._full_sync(rig.source.repo(), rig.source.head()) is False
        assert repos.git.stats.source == "git" and repos.git.stats.rest == 0
    price = first_byte_limit_s(repos.git.rates, 150, kind="chunk")
    for sync in waits:
        assert len(sync) == 4 and max(sync) <= SLACK * SLACK * price, waits
        assert sum(sync) <= (1 + 2 + 2 + 4) * price, waits
    assert waits[0] == waits[-1], "a later sync waited longer than the first"
    waits.append([])
    await repos._full_sync(rig.source.repo(), rig.source.head())
    assert waits[-1] == [] and repos.git.stats.source == "api", "the fourth sync still fetched by git"
    assert repos.git.key_of(rig.source.repo().id) not in repos.git._stalled_syncs


async def test_the_stall_streak_outlives_a_rebuilt_connector_and_the_switch_to_rest_backs_off_index_time_git_reads(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An evicted or replaced connector instance (or a restart) builds a new ``GitSync``: the streak is kept with what the
    account learned, so the fourth sync still reads the held files per file. That switch also backs off index-time git
    reads of the repository, so a held file's read goes straight to REST instead of waiting on the silent host first."""
    from app.connectors.core.base.content_cache.content_fetch import (
        ChunkResult,
        ContentCache,
    )
    from harness_core.repos import git_cli
    from tests.support.config_double import bridge_cas

    bridge_cas(rig.kv)  # a store that saves, as the configuration service does
    fetches = [0]

    async def silent(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        fetches[0] += 1
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    repo = rig.source.repo()
    for _ in range(git_sync.STALLED_SYNCS_TO_REST):
        repos, _ = rig.repos()  # a fresh connector for every sync
        assert await repos._full_sync(repo, rig.source.head()) is False
        assert repos.git.stats.source == "git" and repos.git.stats.rest == 0
    repos, _ = rig.repos()
    await repos._full_sync(repo, rig.source.head())
    g = repos.git
    assert g.stats.source == "api", "the streak started again on a rebuilt connector"
    assert g.key_of(repo.id) not in g._stalled_syncs
    meta, path = git("ls-tree", "-r", rig.source.head(), cwd=rig.source.seed).splitlines()[0].split("\t")
    before = fetches[0]
    assert await g.fetch_blobs(repo, {meta.split()[2]: [path]}) is False
    assert fetches[0] == before, "an index-time read tried git first after the switch to per-file reads"
    again, _ = rig.repos()
    again.git._stalled_syncs[g.key_of(repo.id)] = 1  # what a worker that last loaded before the switch still holds
    await again.git._ensure_learned()
    await again.git._load_stalled(g.key_of(repo.id))
    assert not again.git._stalled_syncs, "the cleared streak was not saved"


async def test_a_worker_reads_the_stall_count_another_worker_saved_and_saves_only_its_own_repository(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two workers hold the same connector: each sync starts from the repository's count as stored, not the copy its worker
    loaded earlier, and its save writes that repository's count alone, never an older copy of another repository's."""
    from app.connectors.core.base.content_cache import learned
    from app.connectors.core.base.content_cache.content_fetch import (
        ChunkResult,
        ContentCache,
    )
    from harness_core.repos import git_cli
    from tests.support.config_double import bridge_cas

    bridge_cas(rig.kv)  # a store that saves, as the configuration service does
    real = ContentCache.fetch_chunk

    async def silent(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    repo = rig.source.repo()
    first, _ = rig.repos()
    second, _ = rig.repos()
    key = first.git.key_of(repo.id)
    other = first.git.key_of("other-repo")
    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    for _ in range(git_sync.STALLED_SYNCS_TO_REST - 1):
        assert await first._full_sync(repo, rig.source.head()) is False
    await second.git._ensure_learned()  # the second worker has loaded the account before the host recovers
    monkeypatch.setattr(ContentCache, "fetch_chunk", real)
    assert await second._full_sync(repo, rig.source.head()) is True  # the host recovered: the streak ends
    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    first.git._stalled_syncs[other] = 0
    await first.git._save_learned(other)  # the first worker's sync of another repository saves
    stored = await learned.stalled_syncs(
        rig.kv, str(first.git.c.data_entities_processor.org_id), first.git._learned_for, first.git.host.connector_type,
        connector_id=str(first.git.c.connector_id), repo_id=key.repo_id,
    )
    assert stored == 0, "a save of another repository wrote back an older copy of this repository's count"
    assert await first._full_sync(repo, rig.source.head()) is False
    assert first.git.stats.source == "git" and first.git._stalled_syncs.get(key) == 1, "the sync counted from a stale copy"


async def test_a_silent_host_costs_four_waits_per_sync_however_many_chunks_the_repository_has(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The four first-byte kills that give up on a silent host bound the whole sync of a repository, not each chunk plan: the
    plans after it are deferred to the next sync without a fetch."""
    from app.connectors.core.base.content_cache.content_fetch import (
        MAX_FIRST_BYTE_KILLS,
        ChunkResult,
        ContentCache,
    )
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    fetches = [0]

    async def silent(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        fetches[0] += 1
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    monkeypatch.setattr(repos.git, "_chunk_wants", lambda _key: 50)  # the 150 held files are three plans
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is False
    assert fetches[0] == MAX_FIRST_BYTE_KILLS, fetches
    assert repos.git.stats.deferred == 150 and repos.git.stats.rest == 0


async def test_a_silent_host_costs_four_waits_per_sync_when_every_plan_is_one_file(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plan of one file cannot halve, so it stops after its retry: the kills must count across plans, or each of the
    repository's one-file plans would wait twice on a silent host."""
    from app.connectors.core.base.content_cache.content_fetch import (
        MAX_FIRST_BYTE_KILLS,
        ChunkResult,
        ContentCache,
    )
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    fetches = [0]

    async def silent(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        fetches[0] += 1
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    monkeypatch.setattr(repos.git, "_chunk_wants", lambda _key: 1)  # the 150 held files are 150 one-file plans
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is False
    assert fetches[0] == MAX_FIRST_BYTE_KILLS, fetches
    assert repos.git.stats.deferred == 150 and repos.git.stats.rest == 0


async def test_a_per_file_read_that_did_not_finish_keeps_the_stall_streak(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The switch to per-file reads after a streak of stalled syncs holds until those reads are saved: a sync that chose them and
    could not save them all reads per file again next time, instead of going back to the silent host."""
    from app.connectors.core.base.content_cache.content_fetch import (
        ChunkResult,
        ContentCache,
    )
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    g = repos.git
    key = g.key_of(rig.source.repo().id)
    fetches = [0]

    async def silent(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        fetches[0] += 1
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    g._stalled_syncs[key] = git_sync.STALLED_SYNCS_TO_REST
    saved = repos._process_records

    async def unsaved_per_file(records: object) -> bool:
        return False if g.stats.source == "api" else await saved(records)

    monkeypatch.setattr(repos, "_process_records", unsaved_per_file)
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is False
    assert g.stats.source == "api" and g._stalled_syncs.get(key) == git_sync.STALLED_SYNCS_TO_REST
    monkeypatch.setattr(repos, "_process_records", saved)
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is True
    assert g.stats.source == "api" and fetches[0] == 0, "the unfinished per-file read went back to the silent host"
    assert key not in g._stalled_syncs


async def test_a_sync_whose_chunks_stalled_is_recovered_by_git_at_the_next_sync_with_no_rest(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.connectors.core.base.content_cache.content_fetch import (
        ChunkResult,
        ContentCache,
    )
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    real = ContentCache.fetch_chunk

    async def silent(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is False
    assert repos.git.stats.deferred == 150 and repos.git.stats.persisted == 0
    monkeypatch.setattr(ContentCache, "fetch_chunk", real)
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is True
    assert repos.git.stats.source == "git" and repos.git.stats.rest == 0 and repos.git.stats.persisted == 150
    assert not repos.git._stalled_syncs


async def test_a_full_sync_that_reads_per_file_or_holds_nothing_ends_the_stall_streak(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stalls must be consecutive to switch a repository to per-file reads: a full sync that chose the API, or had no held
    file to fetch, did not stall."""
    repos, _ = rig.repos()
    g = repos.git
    key = g.key_of(rig.source.repo().id)

    async def api(*_a: object, **_k: object) -> str:
        return "api"

    monkeypatch.setattr(g, "_choose", api)
    g._stalled_syncs[key] = git_sync.STALLED_SYNCS_TO_REST - 1
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is True
    assert g.stats.source == "api" and key not in g._stalled_syncs
    from app.connectors.core.base.content_cache.repo_index import RepoIndex

    monkeypatch.setattr(RepoIndex, "held_stats", lambda _self: (0, 0, 0))
    g._stalled_syncs[key] = git_sync.STALLED_SYNCS_TO_REST - 1
    assert await repos._full_sync(rig.source.repo(), rig.source.head()) is True
    assert key not in g._stalled_syncs, "a sync with nothing held kept the streak"


async def test_a_silent_delta_fetch_leaves_the_next_plan_at_its_own_price(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The delta path defers a stalled chunk too (REST reads its files at index time); its kills must not leave the next full
    sync's chunks starting at four times their price."""
    from app.connectors.core.base.content_cache.content_fetch import (
        ChunkResult,
        ContentCache,
    )
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    g = repos.git

    async def git_is_cheaper(*_a: object, **_k: object) -> object:
        return SimpleNamespace(source=SimpleNamespace(value="git"))

    async def silent(self: object, key: object, plan: ChunkPlan, **kw: object) -> ChunkResult:
        return ChunkResult(0, (), 0, git_cli.GitFailure("stalled", "first_byte"))

    monkeypatch.setattr(g, "_price", git_is_cheaper)
    monkeypatch.setattr(ContentCache, "fetch_chunk", silent)
    assert await g.delta_content(rig.source.repo(), {"a.py": "a" * 40, "b.py": "b" * 40}, rig.source.head()) == {}
    assert g._stall_factor.get("chunk", 1.0) == 1.0


@pytest.mark.parametrize("failure", ["admission:", "stopped:", "not_our_ref:again"])
async def test_memory_or_stop_deferrals_never_switch_a_repository_to_rest(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from app.connectors.sources.github_teams.git_source import ContentStep, StepKind

    repos, _ = rig.repos()

    async def deferring(_cache: object, _key: object, held: object, **_kw: object):  # noqa: ANN202
        shas = tuple(h.sha for h in held)  # type: ignore[attr-defined]
        yield ContentStep(StepKind.DEFERRED, shas, {}, ChunkPlan(0, shas, 0), "x", failure)

    monkeypatch.setattr(git_sync, "content_steps", deferring)
    for _ in range(git_sync.STALLED_SYNCS_TO_REST + 1):
        assert await repos._full_sync(rig.source.repo(), rig.source.head()) is False
        assert repos.git.stats.source == "git"
    assert not repos.git._stalled_syncs


async def test_a_finished_fetch_eases_a_raised_limit_back_through_the_observer(rig: SyncRig) -> None:
    """SF4: the ease-back is wired to the observer the fetches report to, not only callable."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    repos, _ = rig.repos()
    repos.git._stall_factor["listing"] = 4.0
    repos.git._observe(FetchObservation("chunk", 10, 10, 1.0, 0.1))
    assert repos.git._stall_factor["listing"] == 4.0, "a chunk's success eased the listing's limit"
    repos.git._observe(FetchObservation("listing", 10, 0, 1.0, 0.1, units=10))
    assert repos.git._stall_factor["listing"] == 2.0


KEY0 = RepoKey("org1", "conn1", "1")
_SHA = "ab" * 20
_PLAN = ChunkPlan(0, (_SHA,), 4_000_000, 0, False, 0, ((_SHA, 4_000_000),), 0)


def _kill(g: object, kind: str, share: float) -> object:
    """One attempt by a host that delivers ``share`` of the expected bytes and then holds the fetch to its deadline, reported as
    the runner reports it and followed by the stall learning ``_with_retries`` does. Returns the limits that attempt had."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    limits = g._listing_limits(KEY0) if kind == "listing" else g._chunk_limits(_PLAN)  # type: ignore[attr-defined]
    g._observe(  # type: ignore[attr-defined]
        FetchObservation(kind, int(limits.expected_bytes * share) + 1, 0, limits.deadline_s, 0.05, killed=True, expected_bytes=limits.expected_bytes)
    )
    g._learn_from_stall(kind)  # type: ignore[attr-defined]
    return limits


async def test_a_quarter_drip_host_lengthens_only_the_retry_of_its_own_fetch_across_eight_syncs(rig: SyncRig) -> None:
    """a host that sends 30 % of the expected bytes and holds makes each kill look like a slow link. That rate lengthens
    the retry of that fetch once; it is never learned into the history, so the next sync's first attempt has the limit the
    priors give, and a retry that is killed too teaches nothing. Eight syncs: no growth from one attempt to the next."""
    repos, _ = rig.repos()
    g = repos.git
    g._last_paths[KEY0] = 5_000
    for kind in ("listing", "chunk"):
        firsts, retries = [], []
        for _sync in range(8):
            firsts.append(_kill(g, kind, 0.3).deadline_s)
            retries.append(_kill(g, kind, 0.3).deadline_s)
            assert g._kill_bps.get(kind) is None and g._retry_bps.get(kind) is None, "the second kill left a rate behind"
        assert retries[0] > firsts[0], "the premise: the retry of a slow link is given the time it needs"
        # the first attempts plateau (the shared stall factor is bounded) at no more than one doubling of the control (the first)
        assert len(set(firsts[1:])) == 1 and firsts[1] <= 2.0 * firsts[0], f"{kind} first attempts grew: {firsts}"
        # a retry is priced at the rate its own kill showed (at least a quarter of the bytes): about SLACK**2 x 2 of the first deadline
        assert max(retries) <= 20 * max(firsts) and retries[-1] == retries[-2], f"{kind} retries compounded: {retries}"
        assert not {"run_bps", "listing_bps"} & set(g.rates.to_dict()), "a kill reached the history"


async def test_the_rate_of_a_kill_prices_its_retry_and_nothing_after_a_fetch_finished(rig: SyncRig) -> None:
    """once a fetch of that kind has finished, the next fetch is priced from the history again."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    repos, _ = rig.repos()
    g = repos.git
    g._last_paths[KEY0] = 5_000
    before = g._listing_limits(KEY0).deadline_s
    _kill(g, "listing", 0.3)
    retry = g._listing_limits(KEY0).deadline_s
    assert retry > before, "the premise: the retry is given the time the kill's rate needs"
    g._stall_factor.clear()
    g._observe(FetchObservation("listing", 5_000_000, 0, 2.0, 0.1))  # a fast listing finished
    assert g._listing_limits(KEY0).deadline_s < retry / 2, "a finished fetch left the kill's rate in force"


async def test_a_listing_is_observed_with_the_entries_it_really_had(rig: SyncRig) -> None:
    """per-entry quantities divide by the count read after the fetch, not by the estimate it was priced with. After a
    one-entry listing and a 287-entry one, a very large repository's first-byte wait is priced from what those showed."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation
    from app.connectors.core.base.content_cache.source_choice import SLACK

    repos, _ = rig.repos()
    g = repos.git
    g._hold_listing(KEY0, FetchObservation("listing", 300, 0, 0.5, 0.06))
    assert "listing_bytes_per_unit" not in g.rates.to_dict(), "observed before the entries were counted"
    g._settle_listing(KEY0, 1)
    g._hold_listing(KEY0, FetchObservation("listing", 14_035, 0, 0.5, 0.2))
    g._settle_listing(KEY0, 287)
    assert g.rates.to_dict()["listing_bytes_per_unit"] == pytest.approx([300.0, 14_035 / 287])
    g._last_paths[KEY0] = 103_723
    assert g._listing_limits(KEY0).first_byte_s <= SLACK * (0.2 + 103_723 * (0.14 / 287) * 1.0001)


async def test_a_delta_listing_teaches_no_per_entry_rate(rig: SyncRig) -> None:
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    repos, _ = rig.repos()
    g = repos.git
    g._hold_listing(KEY0, FetchObservation("listing", 300, 0, 0.5, 0.06))
    g._settle_listing(KEY0, 0)
    assert "listing_bytes_per_unit" not in g.rates.to_dict() and "first_byte_per_unit_s" not in g.rates.to_dict()
    assert "connect_s" in g.rates.to_dict()


async def test_a_redirect_then_a_stall_then_success_is_one_sync_not_a_fallback(rig: SyncRig) -> None:
    """The rename flake, root-caused (seen at load ~100): the first attempt is redirected, the retry under the new name was
    killed at a first-byte limit learned on an idle host, and the stall retry was only owed before the redirect, so the sync
    gave up. Each retry is owed once, in whatever order they come."""
    repos, _ = rig.repos()
    outcomes: list[object] = [git_sync._Redirected(), git_sync._Stalled(), True]
    seen: list[object] = []

    async def once(repo: object) -> object:
        seen.append(repo)
        return outcomes.pop(0)

    async def renamed(repo: object) -> object:
        return SimpleNamespace(id=1, full_name="acme/renamed")

    repos.git._note_rename = renamed  # type: ignore[method-assign]
    original = rig.source.repo()
    assert await repos.git._with_retries(once, original) is True
    assert len(seen) == 3 and seen[0] is original and seen[1] is not original and seen[2] is seen[1], "the stall retry must run under the new name"
    outcomes[:] = [git_sync._Stalled(), git_sync._Redirected(), True]
    seen.clear()
    assert await repos.git._with_retries(once, original) is True, "a stall then a redirect: the rename retry is still owed"
    assert seen[0] is original and seen[1] is original and seen[2] is not original, "the rename retry runs under the new name"
    outcomes[:] = [git_sync._Stalled(), git_sync._Stalled()]
    assert await repos.git._with_retries(once, original) is None, "one stall retry only: then the REST path"


async def test_a_one_entry_listing_does_not_price_the_deadline_of_a_huge_first_listing(rig: SyncRig) -> None:
    """Live: Hello-World's one entry cost 1,678 B (fixed overhead); priced at the p99 per entry, Chromium's first listing got a
    deadline of days. The expected bytes use the median per entry."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    repos, _ = rig.repos()
    g = repos.git
    for entries, received in ((1, 1_678), (287, 14_035), (153, 8_798)):
        g._hold_listing(KEY0, FetchObservation("listing", received, 0, 0.5, 0.2))
        g._settle_listing(KEY0, entries)
    g._size_kb[KEY0] = 69_102_618.0
    g.rates.observe("paths_per_kb", 0.02)
    assert g._listing_limits(KEY0).deadline_s < 3600, g._listing_limits(KEY0)


def _chromium_sized_account(g: object) -> object:
    """An account that has listed three small repositories (their first bytes carry ordinary noise) and now meets a never-listed
    repository of Chromium's size (69 GB as the API reports it)."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    for i, (first, kb) in enumerate(((0.26, 1.0), (0.35, 12_227.0), (0.28, 13_640.0))):
        key = RepoKey("org1", "conn1", f"small{i}")
        g._size_kb[key] = kb  # type: ignore[attr-defined]
        g._hold_listing(key, FetchObservation("listing", 5_000, 0, 0.6, first))  # type: ignore[attr-defined]
        g._settle_listing(key, 300)  # type: ignore[attr-defined]
    huge = RepoKey("org1", "conn1", "huge")
    g._size_kb[huge] = 69_102_618.0  # type: ignore[attr-defined]
    return huge


async def test_a_dead_host_on_a_never_listed_huge_repository_costs_minutes_once_and_nothing_on_the_next_syncs(rig: SyncRig) -> None:
    """the first-byte wait of a repository never listed is priced from its own size, not from an entry count; a first-byte
    kill marks it; the next syncs go straight to REST (no fetch, no retry) and git is tried again on exponential spacing."""
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    g = repos.git
    huge = _chromium_sized_account(g)
    limits = g._listing_limits(huge)
    assert 25.0 <= limits.first_byte_s < 300.0, f"a never-listed huge repository's first byte wait: {limits}"
    failure = git_cli.GitFailure("stalled", "first_byte")
    assert g._dead_on_first_listing(huge, failure), "the first kill of a never-listed repository marks it"
    skipped = [g._skipped_as_dead(huge) for _ in range(4)]
    assert skipped == [True, False, False, False], "after the first kill exactly one sync is skipped, then git is eligible again"
    # the spacing doubles: after the second kill three syncs are skipped, after the third seven
    for kills, expected in ((2, 3), (3, 7)):
        g._dead[huge][0] = 0
        assert g._dead_on_first_listing(huge, failure) and g._dead[huge] == [expected, kills]
    assert not g._dead_on_first_listing(huge, git_cli.GitFailure("stalled", "deadline")), "only a first-byte kill marks it"
    g._last_paths[huge] = 1_600_000
    assert not g._dead_on_first_listing(huge, failure), "a repository that has been listed is not marked"


async def test_a_marked_repository_is_not_fetched_and_a_listed_one_clears_its_mark(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, _ = rig.repos()
    g = repos.git
    key = g.key_of(rig.source.repo().id)
    g._dead[key] = [2, 1]
    calls: list[int] = []

    async def spawn(*a: object, **k: object) -> object:
        calls.append(1)
        raise AssertionError("a marked repository was fetched")

    monkeypatch.setattr(g, "_listing", spawn)
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is None
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is None
    assert not calls and g._dead[key][0] == 0
    # after the skip window git is tried again, and a listing that completes clears the mark
    monkeypatch.undo()
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is True
    assert key not in g._dead, "a successful listing left the dead mark in place"


async def test_the_retry_rate_of_a_kill_is_spent_when_the_retry_ends_killed_too(rig: SyncRig) -> None:
    """the stall retry ends killed; the next fetch of that kind is priced from the history, not the first kill's rate."""
    repos, _ = rig.repos()
    g = repos.git
    g._last_paths[KEY0] = 5_000
    before = g._listing_limits(KEY0).deadline_s
    _kill(g, "listing", 0.3)
    assert g._retry_bps.get("listing") is not None
    outcomes: list[object] = [git_sync._Stalled(), git_sync._Stalled()]

    async def once(repo: object) -> object:
        return outcomes.pop(0)

    assert await g._with_retries(once, rig.source.repo()) is None
    g._stall_factor.clear()
    assert g._retry_bps.get("listing") is None and g._listing_limits(KEY0).deadline_s <= before * 1.01


_CHROMIUM_KB = 69_102_722.0


def _first_listing_account(g: object, *, per_kb_history: bool, sized: bool = True) -> RepoKey:
    """An account of small repositories that list fine (latency history), meeting a repository never listed."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    for first in (0.25, 0.3, 0.26, 0.28):
        g._observe(FetchObservation("listing", 9_000, 0, 0.6, first))  # type: ignore[attr-defined]
    if per_kb_history:
        for _ in range(4):
            g.rates.observe("first_byte_per_kb_s", 0.0)  # type: ignore[attr-defined]
    key = RepoKey("org1", "conn1", "huge")
    if sized:
        g._size_kb[key] = _CHROMIUM_KB  # type: ignore[attr-defined]
    return key


def _syncs_until_git(g: object, key: RepoKey, first_byte_needed_s: float, *, others: bool, syncs: int = 24) -> list[str]:
    """Each sync: other repositories finish listings (easing the shared factor); the never-listed one is skipped, or fetched with
    the limits ``GitSync`` gives it, and killed when its honest first byte comes later than that."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation
    from harness_core.repos import git_cli

    out: list[str] = []
    for _ in range(syncs):
        if others:
            g._observe(FetchObservation("listing", 9_000, 0, 0.4, 0.25))  # type: ignore[attr-defined]
        if g._skipped_as_dead(key):  # type: ignore[attr-defined]
            out.append("skipped")
            continue
        limit = g._listing_limits(key).first_byte_s  # type: ignore[attr-defined]
        if limit >= first_byte_needed_s:
            out.append(f"ok@{limit:.0f}")
            break
        g._learn_listing_stall()  # type: ignore[attr-defined]
        g._dead_on_first_listing(key, git_cli.GitFailure("stalled", "first_byte"))  # type: ignore[attr-defined]
        out.append(f"killed@{limit:.0f}")
    return out


@pytest.mark.parametrize("others", [False, True])
async def test_a_slow_honest_host_for_a_huge_never_listed_repository_gets_git_by_a_bounded_try(rig: SyncRig, others: bool) -> None:
    """40 s to enumerate a 69 GB repository. Each first-byte kill of that repository doubles its own budget (not the shared
    factor other repositories' finished listings ease back), so the third try is given 100 s and the sync lists by git."""
    repos, _ = rig.repos()
    g = repos.git
    key = _first_listing_account(g, per_kb_history=True)
    out = _syncs_until_git(g, key, 40.0, others=others)
    assert out[-1].startswith("ok") and len([o for o in out if o.startswith("killed")]) <= 2, out


async def test_a_kill_teaches_the_shared_history_nothing_and_a_dead_host_stays_bounded_beside_a_healthy_repository(rig: SyncRig) -> None:
    """a first-byte kill grows only that repository's own wait, up to the slowest honest first listing the priors measure
    for its size. It adds nothing to the history every other never-listed repository is priced from, so a dead host on a
    69 GB repository neither grows without bound over 200 syncs nor raises a healthy repository's limit."""
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    g = repos.git
    dead = _first_listing_account(g, per_kb_history=False)
    healthy = RepoKey("org1", "conn1", "healthy")
    g._size_kb[healthy] = 100_000.0
    healthy_before = g._listing_limits(healthy).first_byte_s
    history_before = {k: list(v) for k, v in g.rates.to_dict().items()}
    waits: list[float] = []
    for _ in range(200):
        if g._skipped_as_dead(dead):
            continue
        waits.append(g._listing_limits(dead).first_byte_s)
        g._learn_listing_stall()
        g._dead_on_first_listing(dead, git_cli.GitFailure("stalled", "first_byte"))
    assert {k: list(v) for k, v in g.rates.to_dict().items()} == history_before, "a kill taught the shared history"
    g._stall_factor.clear()  # the factor every listing shares is not the history: it is eased by any finished listing
    assert g._listing_limits(healthy).first_byte_s == pytest.approx(healthy_before), "a dead host raised another repository's limit"
    expected = g._listing_limits(dead).expected_bytes
    from_size = _CHROMIUM_KB * g.rates.estimate("listing_bytes_per_kb", 2.0, 0.5)  # the listing's bytes the repository's size implies
    worst = 2 * (max(expected, from_size) / 1e6 + 12.5)
    assert max(waits) <= max(25.0, worst) + 1e-6 and waits[-1] == waits[-2], f"the dead host's wait is unbounded: {waits}"


@pytest.mark.parametrize("per_kb_history", [False, True])
@pytest.mark.parametrize("sized", [False, True])
async def test_every_never_listed_repository_gets_the_floor_with_or_without_a_per_kb_history_or_a_size(
    rig: SyncRig, per_kb_history: bool, sized: bool
) -> None:
    """rates saved by an earlier build, or a repository the API gave no size, are not priced as a small repository."""
    repos, _ = rig.repos()
    g = repos.git
    key = _first_listing_account(g, per_kb_history=per_kb_history, sized=sized)
    assert g._listing_limits(key).first_byte_s >= 25.0
    out = _syncs_until_git(g, key, 10.0, others=True)
    assert out[0].startswith("ok"), out
    g._last_paths[key] = 5
    assert g._listing_limits(key).first_byte_s < 25.0, "a repository listed before keeps its own derived limit"


async def test_a_slow_honest_host_gets_git_for_a_repository_without_a_size_by_its_own_growth(rig: SyncRig) -> None:
    """without the size (so nothing is learned per KB): the repository's own kills double its budget while the finished
    listings of other repositories ease the shared factor back."""
    repos, _ = rig.repos()
    g = repos.git
    key = _first_listing_account(g, per_kb_history=False, sized=False)
    out = _syncs_until_git(g, key, 40.0, others=True)
    assert out[-1].startswith("ok") and len([o for o in out if o.startswith("killed")]) <= 2, out


async def test_a_first_listings_wait_never_exceeds_the_priors_slowest_honest_case_for_its_size(rig: SyncRig) -> None:
    """even when the history's seconds per KB would price a 69 GB repository at hours, the first listing's wait stops at the
    slowest honest first listing the priors measure for that size."""
    repos, _ = rig.repos()
    g = repos.git
    key = _first_listing_account(g, per_kb_history=False)
    for _ in range(4):
        g.rates.observe("first_byte_per_kb_s", 1e-5)  # a slow server at small sizes: 690 s priced for this repository
    expected = g._listing_limits(key).expected_bytes
    from_size = _CHROMIUM_KB * g.rates.estimate("listing_bytes_per_kb", 2.0, 0.5)
    assert g._listing_limits(key).first_byte_s <= 2 * (max(expected, from_size) / 1e6 + 12.5) + 1e-6


async def test_a_200_second_honest_host_gets_git_for_a_69_gb_repository_and_a_dead_one_plateaus_at_the_size_cap(rig: SyncRig) -> None:
    """The per-repository growth may reach the size cap (the slowest honest first listing the priors measure for the
    repository's size): that cap, not the data deadline of the small listing, governs the first-byte wait. A host that needs
    200 s gets git within a few tries; a dead host's wait stops at the cap."""
    from harness_core.repos import git_cli

    repos, _ = rig.repos()
    g = repos.git
    key = _first_listing_account(g, per_kb_history=False)
    for _ in range(5):
        g.rates.observe("listing_bytes_per_kb", 3.0)  # this account's listings: 3 bytes per KB of repository
    cap = 2 * (_CHROMIUM_KB * 3.0 / 1e6 + 12.5)
    assert cap > 200
    out = _syncs_until_git(g, key, 200.0, others=False)
    assert out[-1].startswith("ok") and len([o for o in out if o.startswith("killed")]) <= 4, out
    dead = RepoKey("org1", "conn1", "dead")
    g._size_kb[dead] = _CHROMIUM_KB
    waits: list[float] = []
    for _ in range(300):
        if g._skipped_as_dead(dead):
            continue
        waits.append(g._listing_limits(dead).first_byte_s)
        g._learn_listing_stall()
        g._dead_on_first_listing(dead, git_cli.GitFailure("stalled", "first_byte"))
    assert max(waits) == pytest.approx(cap) and waits[-1] == pytest.approx(cap), waits


async def test_an_oserror_on_the_incremental_git_path_falls_back_instead_of_escaping(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """M3: a full disk (ENOSPC) while the delta listing is refreshed must not escape: the answer is None (Compare decides)."""
    import errno

    from app.connectors.sources.github_teams import git_source

    repos, _ = rig.repos()

    async def full_disk(self: object, key: object, sha: str, *, stop: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(git_source.ListingRepo, "refresh", full_disk)
    assert await repos.git.delta(rig.source.repo(), "a" * 40, rig.source.head()) is None


async def test_the_cache_sweeps_on_an_incremental_sync_and_ages_out_a_repository_no_longer_synced(rig: SyncRig) -> None:
    """M4: the private-source cache is cleaned by its own bounded sweep, not only when another full sync happens: an incremental
    sync sweeps (throttled by what the sweep costs) and a repository untouched for four times the longest gap this account
    showed between two syncs is removed, with its ``content.git``."""
    import os
    import time

    repos, _ = rig.repos()
    g = repos.git
    gone = g.cache_root / "org1" / "conn1" / "99"
    (gone / "content.git" / "objects" / "pack").mkdir(parents=True)
    (gone / "listing").mkdir()
    long_ago = time.time() - 10_000.0
    for path in (gone, gone / "content.git", gone / "content.git" / "objects" / "pack", gone / "listing"):
        os.utime(path, (long_ago, long_ago))
    assert g._idle_repo_s() is None, "nothing is aged out before the account has shown a gap between two syncs"
    g.rates.observe("sync_gap_s", 100.0)
    assert g._idle_repo_s() == 400.0
    assert g._last_sweep is None
    await g.maybe_sweep()
    assert g._last_sweep is not None and not gone.exists(), "the idle repository's cache was kept"
    g._last_sweep = (time.monotonic(), 1000.0)
    again = g.cache_root / "org1" / "conn1" / "98" / "content.git"
    again.mkdir(parents=True)
    os.utime(again.parent, (long_ago, long_ago))
    os.utime(again, (long_ago, long_ago))
    await g.maybe_sweep()
    assert again.exists(), "a second sweep ran inside the throttle"


# --- review threads (PR #6901) ------------------------------------------------------------------------------------------


async def test_a_cache_cap_that_is_not_a_byte_count_closes_git_mode_instead_of_raising(rig: SyncRig) -> None:
    """A value like ``²`` is ``isdigit()`` but not an int: it must route to the REST fallback, not raise at construction."""
    from app.connectors.sources.github_teams.git_sync import MAX_BYTES_ENV, GitSync

    repos, _ = rig.repos()
    for raw, mode in (("²", "api"), ("10G", "api"), ("", None), ("1048576", None)):
        sync = GitSync(repos, environ={MAX_BYTES_ENV: raw, "PIPESHUB_CONNECTOR_CACHE_DIR": str(rig.tmp / "c")}, scratch_root=rig.tmp / "s")
        assert (sync.mode == "api") == (mode == "api") and (sync.cap_bytes == 1048576) == (raw == "1048576"), raw


async def test_saved_measurements_are_marked_loaded_only_after_the_load_succeeds(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.github_teams import git_sync as module

    repos, _ = rig.repos()
    g = repos.git
    g.c.config_service = object()

    async def cancelled(*_a: object, **_k: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(module.learned, "load", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await g._ensure_learned()
    assert g._learned_for is None, "a cancelled load was marked as done: the next sync would save bootstrap over the history"


async def test_a_stop_raised_during_the_status_read_stops_the_gate(rig: SyncRig) -> None:
    repos, _ = rig.repos()
    g = repos.git
    key = g.key_of(1)
    run, watchdog = g._start(key)
    try:
        async def check() -> None:
            g.registry.request_stop(key.org_id, key.connector_id)  # the stop lands while the status read is awaited

        watchdog.check = check  # type: ignore[method-assign]
        with pytest.raises(git_sync.FetchStopped):
            await g._gate(run, watchdog)
    finally:
        g._finish(run)


async def test_a_cancelled_stall_retry_spends_its_kill_rate(rig: SyncRig) -> None:
    repos, _ = rig.repos()
    g = repos.git
    g._retry_bps["listing"] = 1234.0
    outcomes: list[object] = [git_sync._Stalled()]

    async def once(repo: object) -> object:
        if outcomes:
            return outcomes.pop(0)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await g._with_retries(once, rig.source.repo())
    assert "listing" not in g._retry_bps, "a retry that was cancelled left its kill rate for the next repository"


async def test_a_pricing_failure_in_delta_content_is_the_rest_fallback(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, _ = rig.repos()
    g = repos.git

    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("pricing")

    monkeypatch.setattr(g, "_price", boom)
    assert await g.delta_content(rig.source.repo(), {"a.py": "a" * 40}, rig.source.head()) is None


def test_a_failed_index_construction_leaves_no_file_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    from app.connectors.core.base.content_cache import owner as owner_mod
    from app.connectors.core.base.content_cache import repo_index as module

    def broken(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(module.sqlite3, "connect", broken)
    path = tmp_path / "scratch" / "index.x.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        module.RepoIndex(path)
    assert not path.exists() and not owner_mod.index_owner_file(path).exists()


def test_the_default_scratch_directory_is_a_private_child_of_the_temp_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A scratch directory that is the shared temp directory itself (mode 1777) is refused by the index: the default is private."""
    import os
    import tempfile

    from app.connectors.core.base.content_cache.repo_index import RepoIndex
    from app.connectors.sources.github_teams.git_sync import GitSync

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    tmp_path.chmod(0o1777)
    sync = GitSync.__new__(GitSync)
    sync.__init__(SimpleNamespace(c=SimpleNamespace()), environ={}, cache_root=tmp_path / "cache")  # type: ignore[misc]
    assert sync.scratch != tmp_path and sync.scratch.parent == tmp_path
    RepoIndex(sync.scratch / f"index.{os.getpid()}.sqlite").close()


async def test_a_rest_incremental_delta_never_creates_a_name_with_no_stored_form(rig: SyncRig) -> None:
    """The Trees fallback of an untrusted Compare can return a name the API degraded (U+FFFD): it is left out of the delta, as a
    git listing and the REST full walk leave it out, so switching modes cannot create it and prune it later."""
    repos, _ = rig.repos()
    r = repos
    deletes, adds, modifies, renames = r._drop_excluded_changes(
        {}, {"ok.py": "a" * 40, "bad�.py": "b" * 40}, {"m�.py": "c" * 40, "m.py": "d" * 40},
        [("old.py", "new�.py", "e" * 40), ("o2.py", "n2.py", "f" * 40)],
    )
    assert set(adds) == {"ok.py"} and set(modifies) == {"m.py"}
    assert renames == [("o2.py", "n2.py", "f" * 40)] and "old.py" in deletes


async def test_the_prune_passes_already_trashed_ids_and_checks_stop_before_each_batch(rig: SyncRig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Review threads: a record already in the trash that the cascade cannot find is not a prune failure (the REST prune says so
    too), and a stop that arrives between two batches submits no further delete."""
    from app.connectors.core.base.content_cache.repo_index import RepoIndex
    from app.connectors.core.base.content_cache.types import StoredRow

    repos, _ = rig.repos()
    g = repos.git
    monkeypatch.setattr(git_sync, "PRUNE_BATCH", 2)
    index = RepoIndex(tmp_path / "scratch" / "i.sqlite")
    index.add_stored([
        StoredRow(f"r{i}", f"gone{i}".encode(), "1" * 40, "COMPLETED", False, i == 0, "CONNECTOR", "CONNECTOR", "1" * 40, None, f"gone{i}")
        for i in range(5)
    ])
    index.mark_complete()
    calls: list[tuple[list[str], set[str]]] = []

    async def cascade(repo: object, ids: list[str], trashed: set[str]) -> bool:
        calls.append((ids, trashed))
        return True

    repos._cascade_delete = cascade  # type: ignore[method-assign]
    stops = {"n": 0}

    async def gate() -> None:
        stops["n"] += 1
        if stops["n"] == 2:
            raise git_sync.FetchStopped(git_sync.StopReason.EVENT)

    with pytest.raises(git_sync.FetchStopped):
        await g._prune(rig.source.repo(), index, kept=1, folders=set(), stored_folders={}, gate=gate)
    assert len(calls) == 1, "a delete was submitted after the stop"
    assert calls[0][1] == {"r0"}, "the trashed record was not passed as already trashed"
    index.close()


async def test_the_delta_stops_reading_the_diff_once_a_full_walk_is_cheaper(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review thread: a branch replacement is not read to its end and held in memory before the cutoff is applied: the diff is
    mapped in batches and reading stops at the batch where ``choose_delta`` says full sync."""
    from app.connectors.core.base.content_cache.source_choice import DeltaRates
    from app.connectors.sources.github_teams.git_source import DiffEntry

    repos, _ = rig.repos()
    g = repos.git
    monkeypatch.setattr(git_sync, "DELTA_BATCH", 10)
    read = {"n": 0}

    async def diff() -> AsyncIterator[DiffEntry]:
        for i in range(100_000):
            read["n"] += 1
            yield DiffEntry(b"A", 0, 0o100644, "0" * 40, f"{i:040x}", b"f%d" % i)

    g._delta_rates = lambda: DeltaRates(delta_per_path_s=1.0, full_listing_s=5.0, full_per_path_s=0.0)  # type: ignore[method-assign]
    assert await g._stream_delta(diff(), total=1000) is None
    assert read["n"] <= 20, f"{read['n']} entries were read after a full walk was already cheaper"
    g._delta_rates = lambda: DeltaRates(delta_per_path_s=0.001, full_listing_s=5.0, full_per_path_s=1.0)  # type: ignore[method-assign]
    got = await g._stream_delta(diff_n(25), total=1000)
    assert got is not None and len(got[1]) == 25, "a small delta is mapped whole"


async def diff_n(n: int) -> AsyncIterator[object]:
    from app.connectors.sources.github_teams.git_source import DiffEntry

    for i in range(n):
        yield DiffEntry(b"A", 0, 0o100644, "0" * 40, f"{i:040x}", b"f%d" % i)


async def test_a_stop_on_the_incremental_git_path_is_its_own_outcome_and_compare_is_not_used(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review thread: ``None`` from the git delta is the license to use Compare; a stop must not read as that. The delta answers
    ``STOPPED``, the incremental sync returns False (the checkpoint stays) and neither Compare nor any write follows."""
    from app.connectors.sources.github_teams import git_source

    repos, _ = rig.repos()

    async def stopped(self: object, key: object, sha: str, *, stop: object) -> None:
        raise git_sync.FetchStopped(git_sync.StopReason.EVENT)

    monkeypatch.setattr(git_source.ListingRepo, "refresh", stopped)
    assert await repos.git.delta(rig.source.repo(), "a" * 40, rig.source.head()) is git_sync.STOPPED
    assert await repos._incremental_sync(rig.source.repo(), "a" * 40, rig.source.head()) is False
    assert not rig.rest.await_count, "Compare (REST) was used after a stop"


async def test_a_renamed_repositorys_blob_fetches_and_its_listing_use_the_new_name(rig: SyncRig) -> None:
    """Review thread: the rename is remembered for every fetch of the repository, not only the listing: the content cache asks
    for its remote through the same name, so a blob fetch after the rename goes to the new address."""
    repos, _ = rig.repos()
    g = repos.git
    repo = rig.source.repo()
    key = g.key_of(repo.id)
    g._repos[key] = repo
    before = (await g.content._remote_for(key)).url
    g._names[repo.id] = "acme/renamed"
    after = (await g.content._remote_for(key)).url
    assert before.endswith(f"{repo.full_name}.git") and after.endswith("acme/renamed.git"), (before, after)
    assert g._remote(repo).url == after and g._listing(repo).runner.remote_url == after, "the listing runner uses another name"


async def test_the_fetches_report_to_the_sync_so_a_finished_fetch_eases_the_raised_limit(rig: SyncRig) -> None:
    """Review thread: wiring, not arithmetic: the observers the listing runner and the content cache report to are the sync's own,
    so removing either callback fails here (a listing is settled with its entry count, a chunk is observed at once)."""
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    repos, _ = rig.repos()
    g = repos.git
    repo = rig.source.repo()
    key = g.key_of(repo.id)
    runner = g._listing(repo).runner
    assert runner.observer is not None and g.content._observer == g._observe
    g._stall_factor["listing"] = 4.0
    runner.observer(FetchObservation("listing", 10, 0, 1.0, 0.1))
    g._settle_listing(key, 10)
    assert g._stall_factor["listing"] == 2.0, "a finished listing fetch did not reach the sync's learning"
    g._stall_factor["chunk"] = 4.0
    g.content._observer(FetchObservation("chunk", 10, 10, 1.0, 0.1))
    assert g._stall_factor["chunk"] == 2.0, "a finished chunk fetch did not reach the sync's learning"


async def test_a_small_delta_that_is_still_too_large_for_its_repository_falls_back_to_a_full_walk(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A delta smaller than one batch (250 changes in a 300-path repository) is judged too: the cutoff is also checked on the last,
    partial batch, not only when a batch fills."""
    from app.connectors.core.base.content_cache.source_choice import DeltaRates

    repos, _ = rig.repos()
    g = repos.git
    assert git_sync.DELTA_BATCH > 250
    g._delta_rates = lambda: DeltaRates(delta_per_path_s=2.0, full_listing_s=0.0, full_per_path_s=1.0)  # type: ignore[method-assign]
    assert await g._stream_delta(diff_n(250), total=300) is None, "250 changes of 300 paths were taken as a delta"
    assert await g._stream_delta(diff_n(100), total=300) is not None, "the control: 100 changes of 300 stay a delta"


async def test_a_stop_between_the_listing_and_the_content_fetch_applies_no_upsert(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """``delta_content`` answers STOPPED: ``_incremental_sync`` returns False and writes none of the changed files."""
    repos, _ = rig.repos()
    sha = "c" * 40

    async def delta(self: object, repo: object, a: str, b: str) -> object:
        return {}, {"new.py": sha}, {}

    async def content(self: object, repo: object, upserts: object, head: str) -> object:
        return git_sync.STOPPED

    upserted: list[object] = []

    async def upsert(*a: object, **k: object) -> bool:
        upserted.append(a)
        return True

    monkeypatch.setattr(git_sync.GitSync, "delta", delta)
    monkeypatch.setattr(git_sync.GitSync, "delta_content", content)
    monkeypatch.setattr(repos, "_upsert_code_files", upsert)
    assert await repos._incremental_sync(rig.source.repo(), "a" * 40, rig.source.head()) is False
    assert not upserted, "the changed files were applied after the stop"


async def test_delta_content_answers_stopped_when_the_stop_arrives_during_the_content_fetch(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """``delta_content`` itself: a stop raised while its steps are consumed is ``STOPPED``, not ``None`` (None is REST)."""
    repos, _ = rig.repos()
    g = repos.git

    async def git_is_cheaper(*_a: object, **_k: object) -> object:
        return SimpleNamespace(source=SimpleNamespace(value="git"))

    async def stopped(*_a: object, **_k: object) -> None:
        raise git_sync.FetchStopped(git_sync.StopReason.EVENT)

    monkeypatch.setattr(g, "_price", git_is_cheaper)
    monkeypatch.setattr(g, "_gate", stopped)
    blob = git("rev-parse", "HEAD:" + git("ls-tree", "-r", "--name-only", "HEAD", cwd=rig.source.seed).split("\n")[0], cwd=rig.source.seed).strip()
    assert await g.delta_content(rig.source.repo(), {"f.py": blob}, rig.source.head()) is git_sync.STOPPED


async def test_a_rename_with_an_edit_on_the_git_delta_path_keeps_the_record(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The listing holds no blobs, so a tree diff reports a move with an edit as a delete and an add and the record
    would get a new id. Compare's rename for that exact pair is applied as a rename (the id is kept); a delete and an add that
    Compare does not call a rename stay a delete and an add."""
    repos, _ = rig.repos()
    new_sha = "d" * 40

    async def git_delta(self: object, repo: object, a: str, b: str) -> object:
        return {"b.py": "e" * 40, "gone.py": "f" * 40}, {"b2.py": new_sha, "fresh.py": "1" * 40}, {}

    async def no_content(self: object, repo: object, upserts: object, head: str) -> None:
        return None

    renamed = SimpleNamespace(status="renamed", filename="b2.py", previous_filename="b.py", sha=new_sha)
    rig.rest.return_value = SimpleNamespace(success=True, error=None, data=SimpleNamespace(status="ahead", files=[renamed], total_commits=1))
    deleted: list[list[str]] = []
    moved: list[object] = []

    async def delete(repo: object, paths: list[str]) -> None:
        deleted.append(sorted(paths))

    async def apply_renames(repo: object, renames: list[tuple[str, str, str]], head: str) -> bool:
        moved.extend(renames)
        return True

    async def upsert(*a: object, **k: object) -> bool:
        return True

    async def reconcile(repo: object, deletes: dict[str, str], adds: dict[str, str]) -> tuple[dict[str, str], dict[str, str], list[object]]:
        return deletes, adds, []

    monkeypatch.setattr(git_sync.GitSync, "delta", git_delta)
    monkeypatch.setattr(git_sync.GitSync, "delta_content", no_content)
    for name, fn in (("_delete_code_files_by_paths", delete), ("_apply_code_renames", apply_renames), ("_upsert_code_files", upsert), ("_reconcile_sha_moves", reconcile)):
        monkeypatch.setattr(repos, name, fn)
    repos._cleanup_emptied_folders = AsyncMock()  # type: ignore[method-assign]
    repos._update_checkpoint = AsyncMock()  # type: ignore[method-assign]
    await repos._incremental_sync(rig.source.repo(), "a" * 40, rig.source.head())
    assert moved == [("b.py", "b2.py", new_sha)], moved
    assert deleted == [["gone.py"]], f"the renamed file's record was deleted: {deleted}"


@pytest.mark.parametrize(("api", "web"), [
    ("https://api.acme.ghe.com", "https://acme.ghe.com"),
    ("https://ghe.example.com/api/v3", "https://ghe.example.com"),
    ("https://api.github.com", "https://github.com"),
    # A server whose own name starts with ``api.`` is not a GHE.com API host: the token goes only where the admin pointed it.
    ("https://api.git.corp.example/api/v3", "https://api.git.corp.example"),
    ("https://api.corp.example", "https://api.corp.example"),
    # The host is compared as a host: a name that merely starts with api.github.com is another server, and spelling does not matter.
    ("https://api.github.com.evil.example", "https://api.github.com.evil.example"),
    ("https://API.GitHub.com./", "https://github.com"),
    ("https://API.Acme.GHE.com.", "https://acme.ghe.com"),
    ("https://user:secret@ghe.example.com/api/v3", "https://ghe.example.com"),
    # A base URL written without its scheme is still the admin's host, never the default one.
    ("ghe.example.com/api/v3", "https://ghe.example.com"),
    ("api.acme.ghe.com", "https://acme.ghe.com"),
    ("https://localhost:8443/api/v3", "https://localhost:8443"),
    ("https://10.0.0.5/api/v3", "https://10.0.0.5"),
    ("https://[::1]:8443/api/v3", "https://[::1]:8443"),
])
async def test_the_git_host_of_each_kind_of_github_base_url(rig: SyncRig, api: str, web: str) -> None:
    """A GHE.com data-residency API base maps to its git host, not to itself."""
    repos, _ = rig.repos()
    repos.git.c.external_client = SimpleNamespace(client=SimpleNamespace(get_base_url=lambda: api))
    assert repos.git._web_base() == web


def test_compare_is_asked_for_renames_only_when_a_delete_and_an_add_look_like_one_file() -> None:
    from app.connectors.sources.github_teams.repos import (
        _could_be_edited_renames as could,
    )

    assert could({"src/b.py": "1"}, {"src/b2.py": "2"}), "renamed in place"
    assert could({"old/b.py": "1"}, {"new/b.py": "2"}), "moved to another directory"
    assert not could({"d2/s2/f2.py": "1"}, {"added.py": "2"}), "unrelated: no extra call"
    assert not could({"src/m2.py": "1"}, {"src/new.py": "2"}), "a delete and an add in one directory are not a rename for that"
    assert not could({"src/a.py": "1"}, {"src/a.txt": "2"}), "another extension"
    assert not could({}, {"a.py": "1"}) and not could({"a.py": "1"}, {})


def test_the_rename_gate_spends_a_budget_of_comparisons_proportional_to_the_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """300 deletes and 300 adds that all sit in one directory with one extension and share no name: a pair-by-pair comparison is 90,000 name
    comparisons. The gate spends a few per path, and when that is spent it answers yes (one Compare call decides), never a long run on the loop."""
    import difflib

    from app.connectors.sources.github_teams import repos as repos_module

    compared = 0
    real = difflib.SequenceMatcher

    def counting(*args: object, **kwargs: object) -> difflib.SequenceMatcher:
        nonlocal compared
        compared += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(repos_module.difflib, "SequenceMatcher", counting)
    deletes = {f"src/aaaaaaaa{i:04d}.md": "a" for i in range(300)}
    adds = {f"src/bbbbbbbb{i:04d}.md": "b" for i in range(300)}
    assert repos_module._could_be_edited_renames(deletes, adds) is True
    assert compared <= 10 * (len(deletes) + len(adds)), f"{compared} comparisons for {len(deletes)} deletes and {len(adds)} adds"


def test_the_rename_gate_compares_only_names_that_could_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unrelated deletes and adds (one directory, different extensions) are decided with no name comparison at all."""
    import difflib

    from app.connectors.sources.github_teams import repos as repos_module

    compared = 0
    real = difflib.SequenceMatcher

    def counting(*args: object, **kwargs: object) -> difflib.SequenceMatcher:
        nonlocal compared
        compared += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(repos_module.difflib, "SequenceMatcher", counting)
    deletes = {f"src/old_{i}.txt": "a" for i in range(4000)}
    adds = {f"src/new_{i}.md": "b" for i in range(4000)}
    assert repos_module._could_be_edited_renames(deletes, adds) is False
    assert compared == 0
    assert repos_module._could_be_edited_renames({**deletes, "lib/readme.md": "c"}, {**adds, "doc/readme.md": "d"}) is True


async def test_a_base_url_that_names_no_host_sends_the_token_nowhere(rig: SyncRig) -> None:
    repos, _ = rig.repos()
    repos.git.c.external_client = SimpleNamespace(client=SimpleNamespace(get_base_url=lambda: "https:///api/v3"))
    with pytest.raises(ValueError, match="no host"):
        repos.git._web_base()


@pytest.mark.parametrize(("base", "why"), [
    ("/api/v3", "not a fully qualified name"),
    ("https://api/v3", "not a fully qualified name"),
    ("https://corp/api/v3", "not a fully qualified name"),
    ("https://ghe.example.com:abc/api/v3", "not a number"),
])
async def test_a_base_url_the_token_could_reach_the_wrong_host_through_is_refused_in_words(rig: SyncRig, base: str, why: str) -> None:
    repos, _ = rig.repos()
    repos.git.c.external_client = SimpleNamespace(client=SimpleNamespace(get_base_url=lambda: base))
    with pytest.raises(ValueError, match=why):
        repos.git._web_base()


# -- evicting packs on incremental runs -------------------------------------------------------------------------------
async def test_pack_eviction_on_delta(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every incremental run that fetches changed blobs adds one pack to ``content.git``. Once the records a pack served are
    past indexing it goes with the next run, so each run leaves only its own pack and the count stays bounded however many
    runs there are (each run is a real fetch from the local host, so a few runs prove it)."""
    repos, head = await _synced(rig)
    g = repos.git

    async def git_is_cheaper(*_a: object, **_k: object) -> object:
        return SimpleNamespace(source=SimpleNamespace(value="git"))

    monkeypatch.setattr(g, "_price", git_is_cheaper)
    roomy = size_budget.Budget(10**12, 10**12, 10**12, 10**9)  # the host's memory and disk are not what this test measures
    monkeypatch.setattr(g, "_measure", lambda sample=False: roomy)
    key = g.key_of(1)
    counts: list[int] = []
    for i in range(8):
        (rig.source.seed / "d0/s0/f0.py").write_bytes((f"change {i} " * 400).encode())
        new = rig.source.commit(f"c{i}")
        assert await repos._incremental_sync(rig.source.repo(), head, new) is True
        rig.proc.complete_all()
        head = new
        counts.append(len(g.content.pack_members(key)))
    assert counts[-1] >= 1, f"the control: the runs fetched blobs into content.git: {counts}"
    assert counts == [1] * len(counts), f"a run kept an earlier run's pack: {counts}"


# -- the coverage rule of a platform full sync -------------------------------------------------------------------------
async def test_full_sync_notes_every_stored_record_it_does_not_write(rig: SyncRig) -> None:
    """A second full sync with nothing changed writes no record (they are unchanged): each is noted kept, so the unlink after
    the sync leaves its links. Including a file over the size limit and one with an empty name part. Each is counted as found
    and unchanged, or the connector's page would say the sync found almost none of the repository."""
    big = b"x" * (5 * 1024 * 1024 + 1)
    rig.source.write({"big/huge.py": big, "empty.py": b""})
    rig.source.commit("big and empty")
    repos, c = rig.repos()
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True
    rig.proc.complete_all()
    stored = {r.id for r in rig.proc.records.values()}
    c.progress = SyncProgress(connector_id="conn1", run_id="run-1", full=True)
    rig.proc.kept.clear()
    log_before = len(rig.proc.log)
    assert await repos._full_sync(repo, rig.source.head()) is True
    assert not [e for e, _ in rig.proc.log[log_before:] if "/blob/" in e], "the control: nothing changed, so no file record was written"
    blobs = {r.id for r in rig.proc.records.values() if "/blob/" in r.external_record_id}
    assert blobs and blobs <= rig.proc.kept, f"unwritten records not noted kept: {len(blobs - rig.proc.kept)} of {len(blobs)}"
    assert rig.proc.kept <= stored
    assert c.progress.counts()["found"] == c.progress.counts()["unchanged"] == len(blobs)


async def test_a_pack_with_pending_records_is_kept(rig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, head = await _synced(rig)
    g = repos.git

    async def git_is_cheaper(*_a: object, **_k: object) -> object:
        return SimpleNamespace(source=SimpleNamespace(value="git"))

    monkeypatch.setattr(g, "_price", git_is_cheaper)
    roomy = size_budget.Budget(10**12, 10**12, 10**12, 10**9)
    monkeypatch.setattr(g, "_measure", lambda sample=False: roomy)
    key = g.key_of(1)
    counts: list[int] = []
    for i in range(4):
        (rig.source.seed / f"d0/s0/p{i}.py").write_bytes((f"pending {i} " * 400).encode())
        new = rig.source.commit(f"p{i}")
        assert await repos._incremental_sync(rig.source.repo(), head, new) is True
        head = new  # nothing is indexed: every record written stays QUEUED
        counts.append(len(g.content.pack_members(key)))
    assert counts[-1] >= 3, f"packs serving records still pending indexing were evicted: {counts}"
