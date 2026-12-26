"""The connector's git mode in-process against a local smart-HTTP host, for any number of repositories.

``ReposSync`` with a real ``GitSync`` runs against ``GitHttpHost`` (TLS, loopback); the processor and the key-value store are
the small in-memory stand-ins below, and the REST client is a mock that fails a test that calls it unexpectedly.
Repository ``n`` is ``acme/r<n>`` with id ``n``; its stored external ids are ``/<n>/blob/<path>``.
"""

from __future__ import annotations

import logging
import ssl
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from app.connectors.core.base.content_cache.content_fetch import GitRemote
from app.connectors.core.sync.sync_progress import NO_PROGRESS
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
        self.kept: set[str] = set()  # ids noted kept for the full sync in progress
        self.gaps = 0

    def note_kept_records(self, connector_id: str, record_ids: list[str], *, access_read: bool = False) -> None:
        self.kept.update(record_ids)

    def note_full_sync_gap(self, connector_id: str) -> None:
        self.gaps += 1

    async def on_new_records(self, items: list[tuple[Any, Any]]) -> None:
        for record, _perms in items:
            if self.before_persist is not None and "/blob/" in record.external_record_id:
                await self.before_persist(record)
            stored = self.records.get(record.external_record_id)
            if stored is not None:
                record.id = stored.id
            elif not record.indexing_status or record.indexing_status == "QUEUED":
                record.indexing_status = "NOT_STARTED"
            self.records[record.external_record_id] = record
            self.log.append((record.external_record_id, getattr(record, "file_hash", None)))

    async def get_records_in_record_group(self, *, connector_id: str, external_group_id: str, limit: int, after_key: str | None = None, visibility: object = None) -> list[Any]:
        rows = sorted(
            (r for r in self.records.values() if getattr(r, "external_record_group_id", None) == external_group_id), key=lambda r: r.id
        )
        if after_key is not None:
            rows = [r for r in rows if r.id > after_key]
        return rows[:limit] if str(visibility).endswith("LIVE") else []

    async def on_records_deleted_cascade(self, ids: list[str], connector_id: str, include_trashed_roots: bool = False) -> dict[str, bool]:
        gone = set(ids)
        for ext, rec in list(self.records.items()):
            if rec.id in gone:
                del self.records[ext]
                self.deleted.append(ext)
        return {"success": True}

    async def get_record_by_external_id(self, connector_id: str, external_id: str) -> Any:  # noqa: ANN401
        return self.records.get(external_id)

    async def get_records_by_external_ids(self, connector_id: str, external_ids: list[str]) -> dict[str, Any]:
        self.batched_reads = getattr(self, "batched_reads", 0) + 1
        return {e: self.records[e] for e in external_ids if e in self.records}

    async def get_records_by_parent(self, connector_id: str, external_id: str) -> list[Any]:
        return []

    async def on_record_deleted(self, record_id: str) -> None:
        for ext, rec in list(self.records.items()):
            if rec.id == record_id:
                del self.records[ext]
                self.deleted.append(ext)

    def complete_all(self) -> None:
        for rec in self.records.values():
            rec.indexing_status = "COMPLETED"

    def saved_blobs(self) -> set[str]:
        return {ext for ext, _ in self.log if "/blob/" in ext}


class KV:
    """The slice of ``ConfigurationService`` the owed-calls ledger uses."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get_config(self, key: str, default: Any = None, **_kw: Any) -> Any:  # noqa: ANN401
        return self.data.get(key, default)

    async def set_config(self, key: str, value: Any, **_kw: Any) -> bool:  # noqa: ANN401
        self.data[key] = value
        return True

    async def delete_config(self, key: str) -> bool:
        return self.data.pop(key, None) is not None

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in self.data if k.startswith(directory)]


class Source:
    """One repository on the host: a working copy to change and a bare repository the host serves."""

    def __init__(self, repo_id: int, host: GitHttpHost, seed: Path, bare: Path, name: str | None = None) -> None:
        self.id, self.host, self.seed, self.bare = repo_id, host, seed, bare
        self.name = name or f"r{repo_id}"
        self.full_name = f"acme/{self.name}"

    def head(self) -> str:
        return git("rev-parse", "HEAD", cwd=self.seed)

    def commit(self, message: str = "c") -> str:
        git("add", "-A", cwd=self.seed)
        git("commit", "-q", "--allow-empty", "-m", message, cwd=self.seed)
        return self.push()

    def push(self) -> str:
        git("push", "-q", str(self.bare), "main", "--force", cwd=self.seed)
        return self.head()

    def repo(self) -> Any:  # noqa: ANN401
        return SimpleNamespace(
            id=self.id, name=self.name, full_name=self.full_name, html_url=f"https://github.com/{self.full_name}",
            default_branch="main", owner=SimpleNamespace(login="acme"),
        )

    @property
    def group(self) -> str:
        return f"{self.id}-code-repository"

    def write(self, files: dict[str, bytes]) -> None:
        for path, data in files.items():
            full = self.seed / path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_bytes(data)


class SyncRig:
    def __init__(self, tmp: Path, host: GitHttpHost, ca: str, sources: dict[int, Source]) -> None:
        self.tmp, self.host, self.ca, self.sources = tmp, host, ca, sources
        self.proc = FakeProcessor()
        self.kv = KV()
        self.rest = AsyncMock()
        self.environ: dict[str, str] = {"GITHUB_FULL_SYNC_CONTENT_SOURCE": "git"}
        self.renamed: dict[int, str] = {}  # repo id -> the name the host now serves it under
        self.repo_lookup = AsyncMock(side_effect=self._lookup)
        self.syncs: list[GitSync] = []

    async def close(self) -> None:
        """Ends the cat-file servers the syncs started: one left running outlives the test's event loop."""
        for sync in self.syncs:
            await sync.close()

    @property
    def source(self) -> Source:
        return next(iter(self.sources.values()))

    async def _lookup(self, repo_id: int) -> Any:  # noqa: ANN401
        return SimpleNamespace(success=True, data=self.sources[repo_id].repo())

    def url_of(self, repo: Any) -> str:  # noqa: ANN401
        name = self.renamed.get(repo.id) or repo.full_name
        return f"https://localhost:{self.host.port}/{name}.git"

    def repos(self) -> tuple[ReposSync, SimpleNamespace]:
        c = SimpleNamespace(
            logger=logging.getLogger("s8a.test"), data_entities_processor=self.proc, connector_id="conn1", connector_name="GITHUB TEAMS",
            batch_size=100, sync_filters=None, indexing_filters=None,
            data_source=SimpleNamespace(get_git_blob=self.rest, get_git_tree=self.rest, get_file_contents=self.rest,
                                        compare_commits=self.rest, _budgets={}),
            external_client=SimpleNamespace(get_token=lambda: TOKEN),
            runtime=SimpleNamespace(ds_call=self.rest, forget_repo_lookup=self.rest, get_repo_by_id=self.repo_lookup),
            display_name="GitHub", config_service=self.kv, _github_login="rig-user", progress=NO_PROGRESS,
        )
        repos = ReposSync(c)
        repos.timestamps.fetch_commit_dates = AsyncMock(return_value={})  # type: ignore[method-assign]
        repos.git = GitSync(
            repos, cache_root=self.tmp / "cache", scratch_root=self.tmp / "scratch", ca_file=self.ca,
            remote_for=lambda r: GitRemote(self.url_of(r), TOKEN), environ=self.environ,
        )
        self.syncs.append(repos.git)
        return repos, c

    def uploads(self, *, listing: bool | None = None) -> list[bytes]:
        """The bodies of the upload-pack POSTs: all, only the tree-only listing fetches, or only the content ones."""
        out = [b for b in self.host.bodies if b"want " in b]
        if listing is None:
            return out
        return [b for b in out if (b"filter blob:none" in b) is listing]


def blobs_of(proc: FakeProcessor, repo_id: int | None = None) -> dict[str, Any]:
    prefix = "/" if repo_id is None else f"/{repo_id}/"
    return {r.file_path: r for r in proc.records.values() if r.external_record_id.startswith(prefix) and "/blob/" in r.external_record_id}


async def make_rig(tmp_path: Path, files: dict[int, dict[str, bytes]]) -> SyncRig:
    """A host serving ``acme/r<id>`` for each id in ``files``, with that repository's files committed on ``main``."""
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    sources: dict[int, Source] = {}
    for repo_id, tree in files.items():
        seed = working_copy(tmp_path / f"seed{repo_id}")
        src = Source(repo_id, None, seed, tmp_path / "unset")  # type: ignore[arg-type]
        src.write(tree)
        git("add", "-A", cwd=seed)
        git("commit", "-q", "--allow-empty", "-m", "all", cwd=seed)
        bare = bare_repository(tmp_path / "srv", src.full_name, seed)
        for k in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
            git("config", k, "true", cwd=bare)
        src.bare = bare
        sources[repo_id] = src
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    for src in sources.values():
        src.host = host
    return SyncRig(tmp_path, host, str(tmp_path / "ca.pem"), sources)
