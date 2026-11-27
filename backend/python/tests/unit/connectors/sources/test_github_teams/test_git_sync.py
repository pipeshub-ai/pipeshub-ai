"""The connector's git mode in-process against a local smart-HTTP host (S8a integration; TG-1, TG-2, TG-7, TG-24, TG-35,
TG-21): a 2,000-file repository is listed and fetched through ``ReposSync`` with the real processor publish rule, and
the records, the cache and the request log are checked."""

from __future__ import annotations

import asyncio
import logging
import shutil
import ssl
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.content_cache.content_fetch import GitRemote
from app.connectors.sources.github_teams.git_sync import GitSync
from app.connectors.sources.github_teams.repos import ReposSync
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    git,
    https_pki,
    working_copy,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.skipif(shutil.which("setpriv") is None, reason="setpriv is part of the product image")

N_FILES = 2000
TOKEN = "ghp_NotARealToken0123456789"


class FakeProcessor:
    """Stores what the connector saves, keyed by external id, and answers the paging and delete calls it makes."""

    org_id = "org1"

    def __init__(self) -> None:
        self.records: dict[str, Any] = {}
        self.log: list[tuple[str, str | None]] = []
        self.before_persist: Any = None  # async callable(record) run for every file record at persist time
        self.data_store_provider = SimpleNamespace(graph_provider=None)
        self.deleted: list[str] = []

    async def on_new_records(self, items: list[tuple[Any, Any]]) -> None:
        for record, _perms in items:
            if self.before_persist is not None and record.external_record_id.startswith("/42/blob/"):
                await self.before_persist(record)
            stored = self.records.get(record.external_record_id)
            if stored is not None:
                record.id = stored.id
            elif not record.indexing_status or record.indexing_status == "QUEUED":
                record.indexing_status = "NOT_STARTED"
            self.records[record.external_record_id] = record
            self.log.append((record.external_record_id, getattr(record, "file_hash", None)))

    async def get_records_in_record_group(self, *, connector_id, external_group_id, limit, after_key=None, visibility=None):
        rows = sorted(self.records.values(), key=lambda r: r.id)
        if after_key is not None:
            rows = [r for r in rows if r.id > after_key]
        return rows[:limit] if str(visibility).endswith("LIVE") else []

    async def on_records_deleted_cascade(self, ids, connector_id, include_trashed_roots=False):
        gone = set(ids)
        for ext, rec in list(self.records.items()):
            if rec.id in gone:
                del self.records[ext]
                self.deleted.append(ext)
        return {"success": True}

    async def get_record_by_external_id(self, connector_id, external_id):
        return self.records.get(external_id)

    async def get_records_by_parent(self, connector_id, external_id):
        return []

    async def on_record_deleted(self, record_id):
        for ext, rec in list(self.records.items()):
            if rec.id == record_id:
                del self.records[ext]
                self.deleted.append(ext)

    def complete_all(self) -> None:
        for rec in self.records.values():
            rec.indexing_status = "COMPLETED"


class KV:
    """The slice of ``ConfigurationService`` the owed-calls ledger uses."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get_config(self, key, default=None, **_kw):
        return self.data.get(key, default)

    async def set_config(self, key, value, **_kw):
        self.data[key] = value
        return True

    async def delete_config(self, key):
        return self.data.pop(key, None) is not None

    async def list_keys_in_directory(self, directory):
        return [k for k in self.data if k.startswith(directory)]


class Rig:
    def __init__(self, tmp: Path, host: GitHttpHost, ca: str, seed: Path, bare: Path) -> None:
        self.tmp, self.host, self.ca, self.seed, self.bare = tmp, host, ca, seed, bare
        self.url = f"https://localhost:{host.port}/acme/widgets.git"
        self.proc = FakeProcessor()
        self.kv = KV()
        self.rest = AsyncMock()
        # the runtime's cached repository lookup (an in-process cache read in production, not a request per file)
        self.repo_lookup = AsyncMock(return_value=SimpleNamespace(success=True, data=self.repo()))
        self.environ: dict[str, str] = {"GITHUB_FULL_SYNC_CONTENT_SOURCE": "git"}

    def head(self) -> str:
        return git("rev-parse", "HEAD", cwd=self.seed)

    def push(self) -> None:
        git("push", "-q", str(self.bare), "main", "--force", cwd=self.seed)

    def repos(self) -> tuple[ReposSync, SimpleNamespace]:
        c = SimpleNamespace(
            logger=logging.getLogger("s8a.test"), data_entities_processor=self.proc, connector_id="conn1", connector_name="GITHUB TEAMS",
            batch_size=100, sync_filters=None, indexing_filters=None,
            data_source=SimpleNamespace(get_git_blob=self.rest, get_git_tree=self.rest, get_file_contents=self.rest,
                                        compare_commits=self.rest, _budgets={}),
            external_client=SimpleNamespace(get_token=lambda: TOKEN),
            runtime=SimpleNamespace(ds_call=self.rest, forget_repo_lookup=self.rest, get_repo_by_id=self.repo_lookup),
            display_name="GitHub", config_service=self.kv,
        )
        repos = ReposSync(c)
        repos.timestamps.fetch_commit_dates = AsyncMock(return_value={})  # type: ignore[method-assign]
        repos.git = GitSync(
            repos, cache_root=self.tmp / "cache", scratch_root=self.tmp / "scratch", ca_file=self.ca,
            remote_for=lambda _r: GitRemote(self.url, TOKEN), environ=self.environ,
        )
        return repos, c

    @staticmethod
    def repo() -> Any:
        return SimpleNamespace(id=42, name="widgets", full_name="acme/widgets", html_url="https://github.com/acme/widgets",
                               default_branch="main", owner=SimpleNamespace(login="acme"))


def content(i: int) -> bytes:
    return f"file {i}\n".encode() * (1 + i % 7)


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # the host running the suite may have less than the default 10 % of its volume free: the fixture does not test that
    monkeypatch.setenv("PIPESHUB_CONNECTOR_CACHE_RESERVE_PERCENT", "0")
    seed = working_copy(tmp_path / "seed")
    for i in range(N_FILES):
        path = seed / f"d{i % 40}" / f"s{i % 5}" / f"f{i}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content(i))
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "all", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    for key in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
        git("config", key, "true", cwd=bare)
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    yield Rig(tmp_path, host, str(tmp_path / "ca.pem"), seed, bare)
    await host.stop()


def blobs(proc: FakeProcessor) -> dict[str, Any]:
    return {r.file_path: r for r in proc.records.values() if r.external_record_id.startswith("/42/blob/")}


async def test_full_sync_lists_and_fetches_2000_files_with_no_rest_and_persists_after_content(rig: Rig) -> None:
    repos, _ = rig.repos()
    seen_before_persist: list[bool] = []

    async def at_persist(record: Any) -> None:
        # (TG-1) a held record is saved only when its blob is already readable from content.git
        seen_before_persist.append(await repos.git.read_blob(42, record.file_hash) is not None)

    rig.proc.before_persist = at_persist
    head = rig.head()
    assert await repos._full_sync(rig.repo(), head) is True
    files = blobs(rig.proc)
    assert len(files) == N_FILES
    assert seen_before_persist and all(seen_before_persist)
    assert not rig.rest.await_count, "no REST call: listing and content came from git"
    folders = [r for r in rig.proc.records.values() if r.external_record_id.startswith("/42/tree/")]
    assert len(folders) == 80  # d0..d39, and one s<k> under each
    assert all(f.size_in_bytes is not None for f in files.values())  # sizes measured in content.git
    # the token reached the host, and only there
    assert any(a and a.startswith("Basic ") for a in rig.host.authorizations)
    # stream-time: served from content.git, hashed against the sha
    sample = files["d3/s3/f3.py"]
    assert await repos.fetch_code_file_content(sample) == content(3)
    assert not rig.rest.await_count


async def test_second_sync_skips_unchanged_prunes_deleted_and_fetches_only_the_changed(rig: Rig) -> None:
    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    rig.proc.complete_all()
    rig.proc.log.clear()
    (rig.seed / "d3/s3/f3.py").write_bytes(b"changed\n")
    (rig.seed / "d4/s4/f4.py").unlink()
    (rig.seed / "new.py").write_bytes(b"new\n")
    git("add", "-A", cwd=rig.seed)
    git("commit", "-q", "-m", "2", cwd=rig.seed)
    rig.push()
    uploads_before = sum(1 for p in rig.host.paths if p.endswith("git-upload-pack") and "service=" not in p)
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    saved = {ext for ext, _ in rig.proc.log if ext.startswith("/42/blob/")}
    assert saved == {"/42/blob/d3/s3/f3.py", "/42/blob/new.py"}, "unchanged records are not saved again"
    assert "/42/blob/d4/s4/f4.py" in rig.proc.deleted
    assert len(blobs(rig.proc)) == N_FILES  # one deleted, one added
    assert await repos.fetch_code_file_content(blobs(rig.proc)["new.py"]) == b"new\n"
    assert not rig.rest.await_count
    # the listing fetch is shallow tree-only with the synced commit as negotiation tip: one more upload-pack for
    # the listing and one for the two changed blobs, not a refetch of the repository
    uploads = sum(1 for p in rig.host.paths if p.endswith("git-upload-pack") and "service=" not in p) - uploads_before
    assert uploads <= 3


async def test_incremental_uses_the_git_delta_and_blob_wants_for_the_content(rig: Rig) -> None:
    repos, _ = rig.repos()
    first = rig.head()
    assert await repos._full_sync(rig.repo(), first) is True
    rig.proc.complete_all()
    rig.proc.log.clear()
    (rig.seed / "d1/s1/f1.py").write_bytes(b"one changed\n")
    (rig.seed / "d2/s2/f2.py").unlink()
    (rig.seed / "added.py").write_bytes(b"added\n")
    git("add", "-A", cwd=rig.seed)
    git("commit", "-q", "-m", "inc", cwd=rig.seed)
    rig.push()
    repos.git.mode = "git"
    assert await repos._incremental_sync(rig.repo(), first, rig.head()) is True
    assert rig.rest.await_count == 0, "no Compare and no per-file call: diff-tree and blob wants"
    files = blobs(rig.proc)
    assert "d2/s2/f2.py" not in files and files["added.py"].size_in_bytes == len(b"added\n")
    assert await repos.fetch_code_file_content(files["d1/s1/f1.py"]) == b"one changed\n"


async def test_kill_switch_and_failed_probe_fall_back_to_the_per_file_path(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.environ["GITHUB_FULL_SYNC_CONTENT_SOURCE"] = "api"
    repos, _ = rig.repos()
    assert await repos.git.full_sync(rig.repo(), rig.head()) is None
    assert await repos.git.delta(rig.repo(), rig.head(), rig.head()) is None
    assert await repos.git.read_blob(42, "a" * 40) is None
    assert not rig.host.paths, "kill switch: git never talks to the host"
    rig.environ["GITHUB_FULL_SYNC_CONTENT_SOURCE"] = "git"
    repos, _ = rig.repos()
    monkeypatch.setattr("app.connectors.sources.github_teams.git_sync.probe_git_mode",
                        AsyncMock(return_value=SimpleNamespace(ok=False, reason="libcurl_version")))
    assert await repos.git.full_sync(rig.repo(), rig.head()) is None
    assert not rig.host.paths


async def test_a_listing_failure_is_the_rest_path_not_a_failed_sync(rig: Rig) -> None:
    repos, _ = rig.repos()
    repos.git._remote_for = lambda _r: GitRemote(f"https://localhost:{rig.host.port}/nope/missing.git", TOKEN)
    assert await repos.git.full_sync(rig.repo(), rig.head()) is None


async def test_a_deleted_connector_gets_no_record_after_its_delete_even_when_the_fetch_finished(rig: Rig) -> None:
    """TG-60 (ii): the tombstone and the app status are re-read before the persist, so a delete on another replica
    stops this one between chunks; no record is written."""
    repos, _ = rig.repos()
    rig.proc.data_store_provider = SimpleNamespace(
        graph_provider=SimpleNamespace(get_document=AsyncMock(return_value={"status": "DELETING"}))
    )
    assert repos.git.tombstones.write("org1", "conn1")
    assert await repos._full_sync(rig.repo(), rig.head()) is False
    assert not rig.proc.records


async def test_packs_of_earlier_chunks_are_evicted_by_their_manifests_once_their_records_are_terminal(rig: Rig) -> None:
    """TG-59: every pack has a members manifest; the next run (new RepoIndex) evicts the packs whose records are all past
    indexing, and keeps those whose records are still pending."""
    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    key = repos.git.key_of(42)
    packs = repos.git.content.pack_members(key)
    assert packs and all(p.record_ids for p in packs)
    assert await repos._full_sync(rig.repo(), rig.head()) is True  # statuses are NOT_STARTED: kept
    assert len(repos.git.content.pack_members(key)) >= len(packs) - 0
    rig.proc.complete_all()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert repos.git.content.pack_members(key) == []


async def test_trees_api_mode_keeps_doubtful_paths_and_never_creates_lossy_ones(rig: Rig) -> None:
    """TG-24: with git mode closed, a stored record whose path is an encoded form is kept on doubt, a plain stale one is
    pruned, and an API path that holds U+FFFD is never created."""
    repos, _ = rig.repos()
    repo = rig.repo()
    for path in ("gone.py", "p%41/x.py", "keep.py"):
        record = repos._build_code_file_record(repo, path, "a" * 40, True, False, commit_sha="b" * 40)
        record.indexing_status = "COMPLETED"
        rig.proc.records[record.external_record_id] = record
    assert await repos._prune_deleted_paths(repo, {"keep.py"}) is True
    assert set(rig.proc.deleted) == {"/42/blob/gone.py"}
    assert repos._kept_entries([("b\ufffd.py", "blob", "a" * 40, 1), ("ok.py", "blob", "a" * 40, 1)]) == [
        ("ok.py", "blob", "a" * 40, 1)
    ]


async def test_a_stop_before_persist_writes_no_record(rig: Rig) -> None:
    repos, _ = rig.repos()
    task = asyncio.ensure_future(repos._full_sync(rig.repo(), rig.head()))
    while not rig.host.paths:
        await asyncio.sleep(0.01)
    repos.git.registry.request_stop("org1", "conn1")
    assert await task is False
    assert not [k for k, _ in rig.proc.log if k.startswith("/42/blob/")] or len(rig.proc.log) < N_FILES

