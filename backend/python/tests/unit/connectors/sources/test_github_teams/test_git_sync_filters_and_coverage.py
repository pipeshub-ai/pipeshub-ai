"""The empty-listing rule against the filter rules it must defer to, and the full-sync coverage invariant over generated worlds.

A repository whose files are all excluded is a complete listing (the prune runs, no gap); only a listing with nothing in it
while the stored records say there should be content is suspect. A full sync that ends False tells the platform runner, so the
unlink after it takes nothing it did not note."""
from __future__ import annotations

import os
import random
import shutil
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.modules.parsers.code_parser.path_policy import PathPolicy
from tests.support.git_host import git
from tests.support.git_sync_rig import SyncRig, blobs_of, make_rig
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [needs_setpriv, pytest.mark.timeout(300)]


def tree(n: int) -> dict[str, bytes]:
    return {f"d{i % 5}/f{i}.py": f"f {i}\n".encode() * (1 + i % 4) for i in range(n)}


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[SyncRig]:
    r = await make_rig(tmp_path, {1: tree(40)})
    try:
        yield r
    finally:
        try:
            await r.close()
        finally:
            await r.host.stop()


def _replace_tree(rig: SyncRig, files: dict[str, bytes]) -> str:
    seed = rig.source.seed
    for child in seed.iterdir():
        if child.name != ".git":
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    rig.source.write(files)
    return rig.source.commit("replace")


# -- "the built-in rules alone leave nothing ... the prune runs (a repository that now holds only lock
# files must not fail on every run)" and "an Exclude that covers a whole repository empties it ... a refusal would also block
# the connector-wide full sync's unlink" (github_teams/prune_guard.py docstring).
async def test_a_branch_left_with_only_builtin_excluded_files_converges(rig: SyncRig) -> None:
    repos, c = rig.repos()
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True
    assert len(blobs_of(rig.proc, 1)) == 40
    new = _replace_tree(rig, {"node_modules/x/index.js": b"x\n", "package-lock.json": b"{}\n"})
    assert git("ls-tree", "-r", new, cwd=rig.source.seed), "the control: the head tree is not empty"
    assert not any(repos._keeps_file(p) for p in ("node_modules/x/index.js", "package-lock.json")), "control: both built-in excluded"
    results = [await repos._full_sync(repo, new) for _ in range(3)]
    gaps = rig.proc.gaps
    assert results == [True, True, True] and gaps == 0, (
        f"every full sync of this repository returns {results} and notes {gaps} connector-wide gaps: the platform full "
        "sync's unlink never runs again for this connector, and the checkpoint never advances"
    )


async def test_a_branch_left_with_one_root_level_excluded_file_converges(rig: SyncRig) -> None:
    """No folder in the listing at all: the one excluded entry still counts as a listing, so the prune runs and no gap is noted."""
    repos, _c = rig.repos()
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True
    new = _replace_tree(rig, {"package-lock.json": b"{}\n"})
    results = [await repos._full_sync(repo, new) for _ in range(2)]
    assert results == [True, True] and rig.proc.gaps == 0, (results, rig.proc.gaps)
    assert not blobs_of(rig.proc, 1), "the files the branch no longer has were not pruned"


async def test_an_exclude_that_covers_the_whole_repository_does_not_block_the_unlink(rig: SyncRig) -> None:
    repos, c = rig.repos()
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True
    c.record_sync_point = SimpleNamespace(update_sync_point=AsyncMock(), read_sync_point=AsyncMock(return_value=None))
    repos._policy = PathPolicy(exclude_globs=("*.py",))
    out = await repos._full_sync(repo, rig.source.head())
    assert rig.proc.gaps == 0 and out is True, f"an Exclude-only filter that empties a repository returned {out}, gaps={rig.proc.gaps}"


# -- Coverage over generated worlds: after a second full sync every record stored before it is written, noted kept or deleted, or
# the sync reported a gap. Seeds are fixed here; set W4_COVERAGE_SEED to run another.
@pytest.mark.parametrize("seed", [918273, 5550123, int(os.environ.get("W4_COVERAGE_SEED", "20261217"))])
@pytest.mark.parametrize("source", ["git", "api"])
async def test_coverage_invariant_generated(tmp_path: Path, seed: int, source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(seed)
    files = {f"p{rng.randrange(6)}/q{rng.randrange(4)}/f{i}.{rng.choice(['py', 'md', 'ts', 'json', 'lock'])}": (f"{i}\n" * rng.randrange(1, 50)).encode() for i in range(rng.randrange(30, 120))}
    rig = await make_rig(tmp_path, {1: files})
    try:
        repos = rig.repos()[0]
        repo = rig.source.repo()
        assert await repos._full_sync(repo, rig.source.head()) is True
        for rec in rig.proc.records.values():
            rec.indexing_status = rng.choice(["COMPLETED", "QUEUED", "AUTO_INDEX_OFF", "NOT_STARTED", "FAILED"])
        # change the world: edit, delete, add, oversize, empty, untouched
        seed_dir = rig.source.seed
        paths = sorted(files)
        for p in rng.sample(paths, k=len(paths) // 5):
            (seed_dir / p).unlink()
        for p in rng.sample(paths, k=len(paths) // 5):
            if (seed_dir / p).exists():
                (seed_dir / p).write_bytes(b"edited\n")
        rig.source.write({"new/added.py": b"a\n", "empty.py": b"", "big/huge.py": b"x" * (5 * 1024 * 1024 + 1)})
        head = rig.source.commit("change")
        if source == "api":
            async def api(*_a: object, **_k: object) -> str:
                return "api"
            monkeypatch.setattr(repos.git, "_choose", api)
        before = {r.id for r in rig.proc.records.values()}
        rig.proc.kept.clear()
        log_at = len(rig.proc.log)
        gaps_at = rig.proc.gaps
        out = await repos._full_sync(repo, head)
        written = {rig.proc.records[e].id for e, _ in rig.proc.log[log_at:] if e in rig.proc.records}
        deleted_ids = before - {r.id for r in rig.proc.records.values()}
        uncovered = before - written - rig.proc.kept - deleted_ids
        assert out is True
        assert not uncovered or rig.proc.gaps > gaps_at, f"seed {seed}: {len(uncovered)} stored records neither written, kept nor pruned"
        # and no record of a file still at the head is deleted
        live_paths = set(git("ls-tree", "-r", "--name-only", head, cwd=seed_dir).splitlines())
        kept_paths = {p for p in live_paths if repos._keeps_file(p)}
        assert kept_paths <= set(blobs_of(rig.proc, 1)), f"seed {seed}: a kept file lost its record"
    finally:
        try:
            await rig.close()
        finally:
            await rig.host.stop()


# -- A full sync that ends False must tell the runner (note_full_sync_gap), or the unlink takes what it did not note.
async def test_a_refused_full_sync_notes_a_gap(rig: SyncRig) -> None:
    repos, c = rig.repos()
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True
    c.record_sync_point = SimpleNamespace(update_sync_point=AsyncMock(), read_sync_point=AsyncMock(return_value=None))
    repos._policy = PathPolicy(include_specs=("nothing/",))
    gaps = rig.proc.gaps
    assert await repos._full_sync(repo, rig.source.head()) is False
    assert rig.proc.gaps == gaps + 1, "a full sync that ended False noted no gap"


async def test_a_failed_folder_write_notes_a_gap(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, _c = rig.repos()
    repo = rig.source.repo()
    assert await repos._full_sync(repo, rig.source.head()) is True

    async def refuse(_records: object) -> bool:
        return False

    monkeypatch.setattr(repos, "_process_records", refuse)
    gaps = rig.proc.gaps
    assert await repos._full_sync(repo, rig.source.head()) is False
    assert rig.proc.gaps == gaps + 1
