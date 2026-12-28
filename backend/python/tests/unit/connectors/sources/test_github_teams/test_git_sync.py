"""The connector's git mode in-process against a local smart-HTTP host: a 2,000-file repository is listed and fetched through ``ReposSync`` with the real processor publish rule, and
the records, the cache and the request log are checked."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import ssl
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.content_cache.content_fetch import GitRemote
from app.connectors.core.base.content_cache.git_host import GitHubHost
from app.connectors.core.sync.sync_progress import NO_PROGRESS
from app.connectors.sources.github_teams.git_sync import GitSync
from app.connectors.sources.github_teams.repos import ReposSync
from tests.support.config_double import bridge_cas_class
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    git,
    https_pki,
    working_copy,
)
from tests.support.log_capture import logged_line
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from pathlib import Path

    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

# a subprocess transport that outlives its loop is a failure here, not a warning
pytestmark = [needs_setpriv, pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")]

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
        self.kept: set[str] = set()
        self.gaps = 0

    def note_kept_records(self, connector_id: str, record_ids: list[str], *, access_read: bool = False) -> None:
        self.kept.update(record_ids)

    def note_full_sync_gap(self, connector_id: str) -> None:
        self.gaps += 1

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

    async def get_records_in_record_group(self, *, connector_id, external_group_id, limit, after_key=None, visibility=None) -> list[Any]:
        rows = sorted(self.records.values(), key=lambda r: r.id)
        if after_key is not None:
            rows = [r for r in rows if r.id > after_key]
        return rows[:limit] if str(visibility).endswith("LIVE") else []

    async def on_records_deleted_cascade(self, ids, connector_id, include_trashed_roots=False) -> dict[str, bool]:
        gone = set(ids)
        for ext, rec in list(self.records.items()):
            if rec.id in gone:
                del self.records[ext]
                self.deleted.append(ext)
        return {"success": True}

    async def get_record_by_external_id(self, connector_id, external_id) -> object:
        return self.records.get(external_id)

    async def get_records_by_external_ids(self, connector_id, external_ids) -> dict[str, Any]:
        return {e: self.records[e] for e in external_ids if e in self.records}

    async def get_records_by_parent(self, connector_id, external_id) -> list[Any]:
        return []

    async def on_record_deleted(self, record_id) -> None:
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

    async def get_config(self, key, default=None, **_kw) -> object:
        return self.data.get(key, default)

    async def set_config(self, key, value, **_kw) -> bool:
        self.data[key] = value
        return True

    async def delete_config(self, key) -> bool:
        return self.data.pop(key, None) is not None

    async def list_keys_in_directory(self, directory) -> list[str]:
        return [k for k in self.data if k.startswith(directory)]


bridge_cas_class(KV)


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
        self.syncs: list[GitSync] = []  # closed at teardown: a cat-file server left running outlives the test's loop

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
            display_name="GitHub", config_service=self.kv, _github_login="rig-user", progress=NO_PROGRESS,
        )
        repos = ReposSync(c)
        repos.timestamps.fetch_commit_dates = AsyncMock(return_value={})  # type: ignore[method-assign]
        repos.git = GitSync(
            repos, cache_root=self.tmp / "cache", scratch_root=self.tmp / "scratch", ca_file=self.ca,
            remote_for=lambda _r: GitRemote(self.url, TOKEN), environ=self.environ,
        )
        self.syncs.append(repos.git)
        return repos, c

    @staticmethod
    def repo() -> object:
        return SimpleNamespace(id=42, name="widgets", full_name="acme/widgets", html_url="https://github.com/acme/widgets",
                               default_branch="main", owner=SimpleNamespace(login="acme"))


def content(i: int) -> bytes:
    return f"file {i}\n".encode() * (1 + i % 7)


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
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
    built = Rig(tmp_path, host, str(tmp_path / "ca.pem"), seed, bare)
    yield built
    for sync in built.syncs:
        await sync.close()
    await host.stop()


def blobs(proc: FakeProcessor) -> dict[str, Any]:
    return {r.file_path: r for r in proc.records.values() if r.external_record_id.startswith("/42/blob/")}


async def test_full_sync_lists_and_fetches_2000_files_with_no_rest_and_persists_after_content(rig: Rig) -> None:
    repos, _ = rig.repos()
    seen_before_persist: list[bool] = []

    async def at_persist(record: object) -> None:
        # a held record is saved only when its blob is already readable from content.git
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
    real_price = repos.git._price

    async def git_is_cheaper(*args: object, **kwargs: object) -> object:
        # this test is about the wiring of the delta and the blob wants; which source the cost rule picks depends on timings it
        # observed (a loaded machine can make REST look cheaper), and has its own tests
        decision = await real_price(*args, **kwargs)
        from app.connectors.core.base.content_cache.types import ContentSource

        return dataclasses.replace(decision, source=ContentSource.GIT)

    repos.git._price = git_is_cheaper  # type: ignore[method-assign]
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
    """(ii): the tombstone and the app status are re-read before the persist, so a delete on another replica
    stops this one between chunks; no record is written."""
    repos, _ = rig.repos()
    rig.proc.data_store_provider = SimpleNamespace(
        graph_provider=SimpleNamespace(get_document=AsyncMock(return_value={"status": "DELETING"}))
    )
    assert repos.git.tombstones.write("org1", "conn1")
    assert await repos._full_sync(rig.repo(), rig.head()) is False
    assert not rig.proc.records


async def test_packs_of_earlier_chunks_are_evicted_by_their_manifests_once_their_records_are_terminal(rig: Rig) -> None:
    """every pack has a members manifest; the next run (new RepoIndex) evicts the packs whose records are all past
    indexing, and keeps those whose records are still pending."""
    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    key = repos.git.key_of(42)
    packs = repos.git.content.pack_members(key)
    assert packs and all(p.record_ids for p in packs)
    evicted: list[str] = []
    real_evict = repos.git.content.evict_packs

    async def recording(k: object, names: object) -> None:
        evicted.extend(names)  # type: ignore[arg-type]
        await real_evict(k, names)  # type: ignore[arg-type]

    repos.git.content.evict_packs = recording  # type: ignore[method-assign]
    assert await repos._full_sync(rig.repo(), rig.head()) is True  # statuses are NOT_STARTED: kept
    assert not set(evicted) & {p.pack for p in packs}, "a pack with a pending record was evicted"
    assert {p.pack for p in packs} <= {p.pack for p in repos.git.content.pack_members(key)}, "an original pack did not survive"
    rig.proc.complete_all()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert {p.pack for p in packs} <= set(evicted), "the packs were not evicted once their records were terminal"
    assert repos.git.content.pack_members(key) == []


async def test_trees_api_mode_prunes_a_percent_name_like_any_other_and_never_creates_lossy_ones(rig: Rig) -> None:
    """/ M1: with git mode closed, a stored record under a name with a literal ``%XX`` is pruned like any other when the
    listing no longer has it (one stored form in both modes), and an API path that holds U+FFFD is never created."""
    repos, _ = rig.repos()
    repo = rig.repo()
    for path in ("gone.py", "p%41/x.py", "keep.py"):
        record = repos._build_code_file_record(repo, path, "a" * 40, True, False, commit_sha="b" * 40)
        record.indexing_status = "COMPLETED"
        rig.proc.records[record.external_record_id] = record
    assert await repos._prune_deleted_paths(repo, {"keep.py"}) is True
    assert set(rig.proc.deleted) == {"/42/blob/gone.py", "/42/blob/p%41/x.py"}
    assert repos._kept_entries([("b\ufffd.py", "blob", "a" * 40, 1), ("ok.py", "blob", "a" * 40, 1)]) == [
        ("ok.py", "blob", "a" * 40, 1)
    ]


async def test_a_stop_before_persist_writes_no_record(rig: Rig) -> None:
    repos, _ = rig.repos()
    task = asyncio.ensure_future(repos._full_sync(rig.repo(), rig.head()))
    try:
        for _ in range(3000):  # bounded: the sync must still be running when its first request reaches the host
            if rig.host.paths or task.done():
                break
            await asyncio.sleep(0.01)
        assert rig.host.paths and not task.done(), "the sync ended before it reached the host: the stop proves nothing"
        repos.git.registry.request_stop("org1", "conn1")
        assert await asyncio.wait_for(task, 120) is False
    finally:
        task.cancel()
    assert not [k for k, _ in rig.proc.log if k.startswith("/42/blob/")], "a record was written after the stop"



# --- gates, derived rates, admission, the owed ledger ------------------------------------------------------------


def _graph_with_status(state: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        graph_provider=SimpleNamespace(get_document=AsyncMock(side_effect=lambda *a, **k: {"status": state["status"]}))
    )


async def test_every_chunk_is_gated_again_just_before_its_persist(rig: Rig) -> None:
    """B-3: the connector is deleted (on another replica) after a chunk was fetched and before its records were saved:
    the three stop signals are read again at that point, so not one record of that chunk is written. The watchdog's
    own tick cannot have seen it: the status changes inside the observer, between the fetch and the persist."""
    repos, _ = rig.repos()
    state = {"status": "ACTIVE"}
    rig.proc.data_store_provider = _graph_with_status(state)
    real = repos.git._observe

    def observe(fetch: FetchObservation) -> None:
        real(fetch)
        if fetch.kind == "chunk":
            state["status"] = "DELETING"

    repos.git._observe = observe  # type: ignore[method-assign]
    # The gate is under test, not the stall limit: one derived from this sync's own fast listing can kill the
    # 2,000-want chunk on a loaded runner, and the REST fallback it takes then never reaches the observer.
    repos.git._chunk_limits = lambda _plan: None  # type: ignore[method-assign]
    assert await repos._full_sync(rig.repo(), rig.head()) is False
    assert not blobs(rig.proc), "records of a chunk were written after the connector's delete"
    assert not rig.rest.await_count


SLICE = 400  # batch_size (100 in the rig) * 4: what the REST full sync and the no-content path persist per call


async def test_a_content_step_is_saved_in_gated_slices_not_in_one_call(rig: Rig) -> None:
    """Item 12: one content step can hold the whole repository (here a 2,000-blob chunk). Its records are built and saved
    a slice at a time, each slice behind the stop gate, so the heap never holds a Record per file of the step."""
    repos, _ = rig.repos()
    events: list[str | int] = []
    real_gate, real_save = repos.git._gate, rig.proc.on_new_records

    async def gate(*args: Any) -> None:  # noqa: ANN401
        events.append("gate")
        await real_gate(*args)

    async def save(items: list[tuple[Any, Any]]) -> None:
        events.append(sum(1 for record, _ in items if record.external_record_id.startswith("/42/blob/")))
        await real_save(items)

    repos.git._gate = gate  # type: ignore[method-assign]
    rig.proc.on_new_records = save  # type: ignore[method-assign]
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert len(blobs(rig.proc)) == N_FILES
    saves = [(i, n) for i, n in enumerate(events) if isinstance(n, int) and n]
    assert max(n for _, n in saves) <= SLICE, f"one persist call took {max(n for _, n in saves)} file records"
    assert all(events[i - 1] == "gate" for i, _ in saves), "a slice of file records was saved without the gate before it"


async def test_a_delete_between_slices_keeps_the_slices_before_it_and_writes_nothing_after(rig: Rig) -> None:
    """The connector is deleted while the first slice of a step is being saved: that slice completes, the gate before the
    next slice stops the sync, and not one record is written after the delete."""
    repos, _ = rig.repos()
    state = {"status": "ACTIVE"}
    rig.proc.data_store_provider = _graph_with_status(state)

    async def delete_now(_record: object) -> None:
        state["status"] = "DELETING"

    rig.proc.before_persist = delete_now
    repos.git._chunk_limits = lambda _plan: None  # type: ignore[method-assign]  # the gate is under test, not the stall limit
    assert await repos._full_sync(rig.repo(), rig.head()) is False
    assert len(blobs(rig.proc)) == SLICE, "records were written after the delete, or the first slice was cut short"


async def test_a_branch_emptied_by_a_commit_prunes_what_is_stored(rig: Rig) -> None:
    """The head's tree is the empty tree: git proves the branch has no file, so the records go and the sync is complete. An
    empty answer that git does not prove (a failed or truncated read that looked complete) is
    ``test_git_sync_cases.py::test_empty_listing_rule``."""
    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    rig.proc.complete_all()
    git("rm", "-rq", ".", cwd=rig.seed)
    git("commit", "-q", "--allow-empty", "-m", "empty", cwd=rig.seed)
    rig.push()
    assert await repos._full_sync(rig.repo(), rig.head()) is True, "the empty commit was not listed"
    assert not blobs(rig.proc), "the emptied branch left its records"


async def test_the_path_policy_sees_the_decoded_path_not_the_stored_encoding(rig: Rig) -> None:
    """D0/``p%41/x.py`` is stored as it is and the policy judges the name as git has it."""
    for raw in (b"p%41/x.py", b"bad\xff.py"):
        full = os.path.join(bytes(rig.seed), raw)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as handle:
            handle.write(b"x = 1\n")
    git("add", "-A", cwd=rig.seed)
    git("commit", "-q", "-m", "odd names", cwd=rig.seed)
    rig.push()
    repos, _ = rig.repos()
    seen: list[str] = []
    real = repos._keeps_file
    repos._keeps_file = lambda path: (seen.append(path), real(path))[1]  # type: ignore[method-assign]
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert "p%41/x.py" in seen and "p%2541/x.py" not in seen
    assert not [p for p in seen if p.startswith("bad")], "a non-UTF-8 name has no stored form: it is left out, not judged"


async def test_the_fetches_teach_the_cost_model_and_it_is_saved_per_account(rig: Rig) -> None:
    """The source choice learns from real fetches: the want factor, the time to first byte, the throughput and the gap between signs of
    life are observed, saved under the account, and a fresh process starts from them. The stall limit is derived from
    them, not a fixed 120 s."""
    repos, c = rig.repos()
    c._github_login = "Octo-Cat"
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    rates = repos.git.rates
    for kind in ("connect_s", "want_factor", "chunk_s", "listing_s", "paths_total", "first_byte_per_unit_s", "listing_bytes_per_unit", "after_first_byte_s"):
        assert rates.to_dict().get(kind), f"{kind} was never observed"
    assert 0 < rates.estimate("want_factor", -1) < 3
    saved = [k for k in rig.kv.data if k.startswith("/services/connectors/github/learned/")]
    assert len(saved) == 1 and saved[0].endswith(repos.git._account_key())

    fresh, c2 = rig.repos()
    c2._github_login = "octo-cat"  # the same account (a login is case-insensitive)
    await fresh.git._ensure_learned()
    assert fresh.git.rates.estimate("want_factor", -1) == rates.estimate("want_factor", -1)
    plan = SimpleNamespace(shas=("a" * 40,), known=(("a" * 40, 10_000_000),), unknown=0)
    huge = SimpleNamespace(shas=("a" * 40,), known=(("a" * 40, 10**12),), unknown=0)
    first, total = fresh.git._chunk_limits(plan)[:2]
    assert 0 < first <= total < 600.0, "derived limits: the first byte then the whole fetch, from this account's history"
    assert fresh.git._chunk_limits(huge)[1] > total, "a bigger chunk is allowed longer"


async def test_the_delta_path_prices_content_with_the_same_observations(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, _ = rig.repos()
    called: list[tuple[int, int, int]] = []
    real = repos.git._price

    async def price(n_need: int, n_known: int, known_bytes: int) -> object:
        called.append((n_need, n_known, known_bytes))
        return await real(n_need, n_known, known_bytes)

    monkeypatch.setattr(repos.git, "_price", price)
    await repos.git.delta_content(rig.repo(), {"a.py": "a" * 40, "b.py": "b" * 40}, rig.head())
    assert called == [(2, 0, 0)]


class _Ledger:
    """Admits only after ``refusals`` refusals (memory held by another process of the container)."""

    def __init__(self, refusals: float, held: int = 1) -> None:
        self.refusals, self.asked, self.held = refusals, 0, held

    def committed(self) -> int:
        return self.held

    def admit(self, expected: int, *, available: int, reserve: int = 0) -> str | None:
        self.asked += 1
        return None if self.asked <= self.refusals else f"t{self.asked}"

    def release(self, ticket: str) -> None: ...

    def attach(self, ticket: str, group: int) -> None: ...


async def test_a_memory_admission_refusal_waits_and_then_fetches_it_does_not_send_the_chunk_to_rest(rig: Rig) -> None:
    repos, _ = rig.repos()
    repos.git._ledger = _Ledger(refusals=2)  # type: ignore[assignment]
    repos.git.rates.observe("chunk_s", 0.05)
    repos.git.rates.observe("sync_s", 100.0)
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert repos.git._ledger.asked >= 3
    assert repos.git.stats.rest == 0 and repos.git.stats.deferred == 0
    assert len(blobs(rig.proc)) == N_FILES and not rig.rest.await_count


async def test_a_memory_that_never_frees_defers_the_chunk_to_the_next_sync_not_to_rest(rig: Rig) -> None:
    repos, _ = rig.repos()
    repos.git._ledger = _Ledger(refusals=float("inf"))  # type: ignore[assignment]
    repos.git.rates.observe("chunk_s", 0.05)
    repos.git.rates.observe("sync_s", 0.3)
    repos.git.rates.observe("listing_s", 0.3)
    assert await repos._full_sync(rig.repo(), rig.head()) is False, "a deferred chunk holds the checkpoint back"
    assert repos.git.stats.rest == 0 and repos.git.stats.deferred == N_FILES
    assert not blobs(rig.proc) and not rig.rest.await_count


async def test_deferred_chunks_are_summed_in_one_info_line(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="app.connectors.sources.github_teams.git_sync")
    repos, _ = rig.repos()
    repos.git._ledger = _Ledger(refusals=float("inf"))  # type: ignore[assignment]
    repos.git.rates.observe("chunk_s", 0.05)
    repos.git.rates.observe("sync_s", 0.3)
    repos.git.rates.observe("listing_s", 0.3)
    assert await repos._full_sync(rig.repo(), rig.head()) is False
    logged_line(caplog.records, logging.INFO, "github.git_sync.deferred", f"blobs={N_FILES}", "reasons=")
    chunks = [r.levelno for r in caplog.records if r.getMessage().startswith("github.git_sync.chunk ")]
    assert chunks and set(chunks) == {logging.DEBUG}


async def test_the_owed_ledger_key_survives_a_token_refresh_and_old_keys_are_removed(rig: Rig) -> None:
    repos, c = rig.repos()
    c._github_login = "octo"
    tokens = iter(["tok-1", "tok-2", "tok-3"])
    c.external_client = SimpleNamespace(get_token=lambda: next(tokens))
    first = repos.git._account_key()
    assert repos.git._account_key() == first == repos.git._account_key(), "the key follows the token"
    assert "tok" not in first
    old = "/services/connectors/github/owed/0123456789abcdef/org1/conn1/42"
    other = "/services/connectors/github/owed/0123456789abcdef/org1/someone-else/7"
    rig.kv.data[old] = {"snapshot": 5, "persisted": False}
    rig.kv.data[other] = {"snapshot": 9, "persisted": False}
    window = repos.git._account_window()
    await repos.git._outstanding(window)
    assert old not in rig.kv.data, "a key of the old token-hash scheme was left behind"
    assert other in rig.kv.data, "another connector's key is not ours to remove"


async def test_the_owed_sum_is_not_read_again_for_every_repository(rig: Rig) -> None:
    """a decision per repository used to read every key of the account each time (repositories times keys)."""
    repos, c = rig.repos()
    c._github_login = "octo"
    reads = 0
    real_get = rig.kv.get_config

    async def get(key, default=None, **kw) -> object:
        nonlocal reads
        reads += 1
        await asyncio.sleep(0.002)  # a store that is not in this process
        return await real_get(key, default, **kw)

    rig.kv.get_config = get  # type: ignore[method-assign]
    account = repos.git._account_key()
    for repo_id in range(20):
        rig.kv.data[f"/services/connectors/github/owed/{account}/org1/conn1/{repo_id}"] = {"snapshot": 3, "persisted": False}
    window = repos.git._account_window()
    for _ in range(50):  # fifty repositories deciding one after another
        assert await repos.git._outstanding(window) == 60
    assert reads <= 2 * 20, f"{reads} store reads for 50 decisions over 20 keys"


async def test_the_sweeper_is_built_with_the_owed_ledger_and_the_process_wide_heartbeat_watcher(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.connectors.core.base.content_cache import sweeper as sweeper_mod
    from app.connectors.sources.github_teams import git_sync

    built: list[dict[str, Any]] = []

    class Spy:
        def __init__(self, cache: object, **kw: object) -> None:
            built.append(kw)

        async def run_once(self, now: float, live: object) -> None: ...

    monkeypatch.setattr(sweeper_mod, "Sweeper", Spy)
    repos, _ = rig.repos()
    await repos.git.sweep()
    await repos.git.sweep()
    assert all(kw["owed"] is rig.kv for kw in built), "the owed sweep never runs without owed="
    assert all(kw["watcher"] is git_sync._HEARTBEATS for kw in built), "a watcher per sweep never sees a second sighting"
    assert len(built) == 2


async def test_a_dead_dir_of_another_host_is_reclaimed_by_the_second_sweep_of_one_process(rig: Rig) -> None:
    """a replica that crashed leaves a staging dir; its counter stands still. The first sighting only starts
    the clock, so the dir goes on a later sweep of the same process (a watcher per sweep never got there)."""
    from dataclasses import replace

    from app.connectors.core.base.content_cache import owner as owner_mod

    repos, _ = rig.repos()
    staging = repos.git.cache_root / "org1" / "conn1" / "42" / "staging" / ("a" * 32)
    staging.mkdir(parents=True)
    dead = replace(owner_mod.new_owner(tick_s=0.05), hostname="another-host", heartbeat=7)
    owner_mod.write_owner(staging / "owner.json", dead)
    old = staging.stat().st_mtime - 10**6
    os.utime(staging, (old, old))
    assert await repos.git.enabled()
    await repos.git.sweep()
    assert staging.exists(), "the first sighting must not call anyone dead"
    await asyncio.sleep(0.5)
    await repos.git.sweep()
    assert not staging.exists(), "the dir of a host whose counter stood still was not reclaimed"


def _api_tree(rig: Rig, sha: str = "HEAD", *, recursive: bool = True) -> SimpleNamespace:
    """The Trees API answer for the seed's head (or one of its trees): every path with its blob size."""
    listing = git("ls-tree", *(["-r"] if recursive else []), "-l", sha, cwd=rig.seed)
    tree = []
    for line in listing.splitlines():
        meta, path = line.split("\t", 1)
        _mode, kind, entry, size = meta.split()
        tree.append(SimpleNamespace(path=path, type=kind, sha=entry, size=None if size == "-" else int(size)))
    return SimpleNamespace(success=True, data=SimpleNamespace(truncated=False, tree=tree), error=None)


async def test_the_size_walk_runs_only_when_the_sizes_it_gives_save_more_than_its_calls_cost(rig: Rig) -> None:
    """The source choice prices the Trees API size walk (``use_size_walk``). Nothing observed: no saving, no walk (the other tests of
    this file assert no REST call at all). With the account's blobs seen to be small and a small disk, the chunks that
    measured sizes save outweigh the walk's calls: it runs once, and the held blobs get their sizes."""
    repos, _ = rig.repos()
    rig.rest.return_value = _api_tree(rig)
    repos.git.cap_bytes = 3 * 1024 * 1024  # a small volume: unmeasured blobs (1 MiB each) would make hundreds of chunks
    repos.git.rates.observe("blob_mean_bytes", 100.0)
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert rig.rest.await_count == 1, "one recursive Trees call gives every size and nothing else was asked of REST"
    assert len(blobs(rig.proc)) == N_FILES and repos.git.stats.rest == 0
    assert all(f.size_in_bytes is not None for f in blobs(rig.proc).values())


def _sizes(rig: Rig) -> dict[str, int | None]:
    return {path: record.size_in_bytes for path, record in blobs(rig.proc).items()}


async def test_files_read_one_by_one_are_stored_with_their_sizes(rig: Rig) -> None:
    """The account has a call for each of these files, so the cost rule leaves each to one REST read at index time and nothing is
    fetched that would measure it. One Trees call does: a file without a size has a blank Size and no size filter finds it."""
    rig.environ["GITHUB_FULL_SYNC_CONTENT_SOURCE"] = "auto"
    rig.rest.return_value = _api_tree(rig)
    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert repos.git.stats.source == "api", "the scenario did not happen: the content came from git"
    assert _sizes(rig) == {el.path: el.size for el in _api_tree(rig).data.tree}
    assert rig.rest.await_count == 1, "one recursive Trees call gives every size and nothing else was asked of REST"


async def test_a_tree_too_large_for_one_call_gives_every_size_from_its_folders(rig: Rig) -> None:
    """GitHub cuts a large recursive answer short: the top level is then listed on its own, and each folder recursively."""
    rig.environ["GITHUB_FULL_SYNC_CONTENT_SOURCE"] = "auto"
    head = rig.head()

    async def trees(_method: object, _owner: str, _name: str, sha: str, recursive: bool) -> SimpleNamespace:
        if sha == head and recursive:
            return SimpleNamespace(success=True, data=SimpleNamespace(truncated=True, tree=[]), error=None)
        return _api_tree(rig, sha, recursive=recursive)

    rig.rest.side_effect = trees
    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), head) is True
    assert _sizes(rig) == {el.path: el.size for el in _api_tree(rig).data.tree}
    assert rig.rest.await_count == 1 + 1 + 40, "the answer cut short, the top level, and its 40 folders"


async def test_files_no_indexing_was_asked_for_are_stored_with_their_sizes(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Automatic indexing of code files off: they are saved at once and no content is ever fetched for them."""
    rig.rest.return_value = _api_tree(rig)
    repos, _ = rig.repos()
    monkeypatch.setattr(repos, "_code_files_indexing_enabled", lambda: False)
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert repos.git.stats.source == "none", "the scenario did not happen: files were held for their content"
    assert _sizes(rig) == {el.path: el.size for el in _api_tree(rig).data.tree}
    assert rig.rest.await_count == 1, "the sizes are asked for once, not once per saved batch"


async def test_a_full_sync_fills_in_the_size_of_a_file_stored_without_one(rig: Rig) -> None:
    """An unchanged file is not saved again, so a size it was stored without stayed missing for good. The next full sync saves such
    a file once, with its size and without asking for its content (nothing is indexed again), and the one after saves nothing."""
    rig.environ["GITHUB_FULL_SYNC_CONTENT_SOURCE"] = "auto"
    rig.rest.return_value = SimpleNamespace(success=False, data=None, error="502")
    assert await rig.repos()[0]._full_sync(rig.repo(), rig.head()) is True, "sizes GitHub does not give must not fail the sync"
    assert set(_sizes(rig).values()) == {None} and len(_sizes(rig)) == N_FILES
    rig.proc.complete_all()
    rig.proc.log.clear()

    rig.rest.return_value = _api_tree(rig)
    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert _sizes(rig) == {el.path: el.size for el in _api_tree(rig).data.tree}
    assert repos.git.stats.source == "none", "an unchanged file was held for its content: it would be indexed again"
    rig.proc.complete_all()
    rig.proc.log.clear()
    calls = rig.rest.await_count
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert not [ext for ext, _ in rig.proc.log if ext.startswith("/42/blob/")], "files that have their size are saved again"
    assert rig.rest.await_count == calls, "and no size was asked for again"


async def test_unknown_size_content_is_fetched_when_disk_exceeds_memory(rig: Rig) -> None:
    """a host with a lot of free disk and little free memory. The chunk the cursor sizes is the chunk the fetch is
    admitted for (one pricing), so the files are stored, not deferred for ever."""
    from app.connectors.core.base.content_cache.types import Budget

    repos, _ = rig.repos()
    measured = Budget(8 * 1024**3, 400 * 1024**2, 0, 10**6)
    repos.git._measure = lambda *, sample=False: measured  # type: ignore[method-assign]
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert len(blobs(rig.proc)) == N_FILES
    assert repos.git.stats.deferred == 0 and repos.git.stats.rest == 0


async def test_a_chunk_nothing_can_admit_is_split_and_then_goes_to_rest_never_deferred_for_ever(rig: Rig) -> None:
    """An admission refused while nothing else holds memory is permanent for that size: halve, then REST for a single
    member. (A refusal while others hold memory is the wait/defer case above.)"""
    repos, _ = rig.repos()
    repos.git._ledger = _Ledger(refusals=float("inf"), held=0)  # type: ignore[assignment]
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert repos.git.stats.deferred == 0 and repos.git.stats.rest == N_FILES
    assert len(blobs(rig.proc)) == N_FILES


async def test_a_deferred_chunk_is_planned_smaller_at_the_next_sync(rig: Rig) -> None:
    repos, _ = rig.repos()
    key = repos.git.key_of(42)
    assert repos.git._chunk_wants(key) == 50_000
    repos.git._deferrals[key] = 3
    assert repos.git._chunk_wants(key) == 50_000 >> 3
    repos.git._deferrals[key] = 40
    assert repos.git._chunk_wants(key) == 1


async def test_the_sync_gives_every_fetch_the_measured_disk_bound_and_a_derived_stall_limit(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """the listing fetch gets the measured disk budget as its file-size limit and a derived stall limit, and each
    chunk gets its derived limit; none of them is unbounded or a fixed 120 s."""
    from app.connectors.core.base.content_cache import content_fetch
    from app.connectors.sources.github_teams import git_source

    seen: list[tuple[str, int | None, float | None, float | None]] = []
    progress: dict[str, bool] = {}

    def spy(module: object, name: str) -> None:
        real = module.run_git  # type: ignore[attr-defined]

        async def run_git(args: Sequence[str], **kw: object) -> object:
            if "fetch" in list(args):
                seen.append((name, kw.get("fsize_bytes"), kw.get("first_byte_s"), kw.get("deadline_s")))
                progress[name] = "--progress" in args  # the server's build lines are a sign of life: both fetches ask for them
            return await real(args, **kw)

        monkeypatch.setattr(module, "run_git", run_git)

    spy(git_source, "listing")
    spy(content_fetch, "chunk")
    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    listing = [s for s in seen if s[0] == "listing"]
    chunks = [s for s in seen if s[0] == "chunk"]
    assert listing and chunks
    assert progress == {"listing": True, "chunk": True}, progress
    for _, fsize, first, deadline in listing:
        assert fsize is not None and fsize > 0, "the listing fetch has no disk bound"
        assert first is not None and deadline is not None and 0 < first <= deadline, "the listing has no derived limits"
    for _, _fsize, first, deadline in chunks:
        assert first is not None and deadline is not None and 0 < first <= deadline, "a chunk has no derived limits"


async def test_the_first_chunk_is_measured_after_an_observation_already_exists(rig: Rig) -> None:
    """the budget is sampled before the listing and again before each chunk, so the first chunk's reserve already
    rests on the drain observed over the listing, not on a single reading of all the free space."""
    repos, _ = rig.repos()
    samples: list[int] = []
    real = repos.git.watch.observe

    def observe(**kw: float) -> None:
        real(**kw)
        samples.append(len(repos.git.watch._drops["disk"]))

    repos.git.watch.observe = observe  # type: ignore[method-assign]
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert len(samples) >= 2 and samples[-1] >= 1, "the first chunk was planned from a single reading"


async def test_one_busy_sync_halves_the_next_syncs_chunks_once_not_once_per_deferred_chunk(rig: Rig) -> None:
    """a sync that had to defer is counted once, however many chunks it deferred; a second busy sync is the second
    count. (Counted per chunk, a 2,000-file sync took the next one to a single want per chunk: 631 s instead of 1.5 s.)"""
    repos, _ = rig.repos()
    key = repos.git.key_of(42)
    repos.git._ledger = _Ledger(refusals=float("inf"))  # type: ignore[assignment]  # busy: someone else holds the memory
    repos.git.rates.observe("chunk_s", 0.01)
    repos.git.rates.observe("sync_s", 0.05)
    repos.git.rates.observe("listing_s", 0.05)
    assert await repos._full_sync(rig.repo(), rig.head()) is False
    assert repos.git.stats.deferred == N_FILES
    assert repos.git._deferrals[key] == 1, "counted per deferred chunk, not per sync"
    assert repos.git._chunk_wants(key) == 25_000
    assert await repos._full_sync(rig.repo(), rig.head()) is False
    assert repos.git._deferrals[key] == 2 and repos.git._chunk_wants(key) == 12_500


async def test_a_sync_that_fetched_everything_restores_the_chunk_size_and_costs_one_chunk(rig: Rig) -> None:
    repos, _ = rig.repos()
    key = repos.git.key_of(42)
    repos.git._deferrals[key] = 3  # earlier busy syncs
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    assert key not in repos.git._deferrals and repos.git._chunk_wants(key) == 50_000
    assert repos.git.stats.chunks <= 2, "one chunk for the whole 2,000-file repository"


async def test_the_derived_read_timeout_follows_the_rates_and_a_bad_cap_closes_git_mode(rig: Rig) -> None:
    """the read timeout is the callable the cache is given (not a constant) and moves with what was observed; an
    unreadable ``PIPESHUB_CONNECTOR_CACHE_MAX_BYTES`` ("10G") closes git mode and says so, it is not dropped."""
    repos, _ = rig.repos()
    timeout = repos.git.content._server_timeout
    assert callable(timeout)
    before = timeout()
    repos.git.rates.observe("connect_s", 50.0)
    assert timeout() > before
    rig.environ["PIPESHUB_CONNECTOR_CACHE_MAX_BYTES"] = "10G"
    bad, _ = rig.repos()
    assert bad.git.mode == "api" and await bad.git.enabled() is False
    rig.environ["PIPESHUB_CONNECTOR_CACHE_MAX_BYTES"] = "10000000000"
    fine, _ = rig.repos()
    assert fine.git.cap_bytes == 10_000_000_000 and fine.git.mode == "git"


async def test_a_renamed_repository_is_fetched_under_its_new_name_by_every_later_fetch(rig: Rig) -> None:
    """the new name is remembered, and the remote of any later fetch (the changed blobs, a delta) is built from it."""
    repos, _ = rig.repos()
    asked: list[str] = []
    repos.git._remote_for = lambda r: (asked.append(r.full_name), GitRemote(rig.url, TOKEN))[1]  # type: ignore[assignment]
    repo = rig.repo()
    repos.git._remote(repo)
    repos.git._names[repo.id] = "acme/renamed"
    repos.git._remote(repo)
    assert asked == ["acme/widgets", "acme/renamed"]
    plain = SimpleNamespace(
        c=SimpleNamespace(external_client=SimpleNamespace(get_token=lambda: "t", client=SimpleNamespace(get_base_url=lambda: "https://api.github.com"))),
        _remote_for=None, _names={42: "acme/renamed"}, _web_base=lambda: "https://github.com",
        host=GitHubHost(lambda: "https://github.com"),
    )
    from app.connectors.sources.github_teams.git_sync import GitSync

    assert GitSync._remote(plain, repo).url == "https://github.com/acme/renamed.git"  # type: ignore[arg-type]


async def test_a_killed_process_leaves_no_transport_open_and_a_dropped_server_closes_its_pipes(rig: Rig) -> None:
    """(CL1): the cat-file server's restart closes its stdin pipe (a destructor that runs after the event loop is gone is
    what that prevents). The runner itself needs no close of a killed command's transport: ``kill_group`` ends the group and
    its stragglers, so every pipe reaches EOF and asyncio closes the transport; this module runs with
    ``error::PytestUnraisableExceptionWarning``, which is the guard for that claim."""
    from app.connectors.core.base.content_cache import git_spawn
    from harness_core.repos.git_cli import git_env

    transports: list[object] = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv: str, **kw: object) -> object:
        process = await real(*argv, **kw)
        transports.append(process._transport)  # type: ignore[attr-defined]
        return process

    hung = rig.tmp / "hung-git"
    hung.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
    hung.chmod(0o755)
    original_exec = git_spawn.asyncio.create_subprocess_exec
    git_spawn.asyncio.create_subprocess_exec = spy  # type: ignore[assignment]
    try:
        result = await git_spawn.run_git(["x"], env=git_env(rig.tmp), git_bin=str(hung), tick_s=0.05, first_byte_s=0.5, progress_of=lambda: 0)
    finally:
        git_spawn.asyncio.create_subprocess_exec = original_exec  # type: ignore[assignment]
    assert result.stalled and transports
    await asyncio.sleep(0.3)
    assert all(t.is_closing() for t in transports), "a killed command's transport was left open"  # type: ignore[attr-defined]

    repos, _ = rig.repos()
    assert await repos._full_sync(rig.repo(), rig.head()) is True
    key = repos.git.key_of(42)
    sha = next(iter(blobs(rig.proc).values())).file_hash
    assert await repos.git.read_blob(42, sha) is not None
    server = repos.git.content._servers[key]
    stdin = server.process.stdin
    pipe_closes: list[int] = []
    real_close = stdin.close
    stdin.close = lambda: (pipe_closes.append(1), real_close())[1]  # type: ignore[method-assign]
    await repos.git.content.restart_server(key)
    assert pipe_closes, "the server's stdin pipe was left open"
    assert server.process._transport.is_closing(), "the server's transport was left to its destructor"  # type: ignore[attr-defined]


async def test_a_repository_listed_for_the_first_time_is_priced_as_the_largest_the_account_has(rig: Rig) -> None:
    """nothing is known of a repository this process has not listed: its work is the largest the account has shown (the
    median would price Chromium like a small repository and kill its listing at the first-byte limit)."""
    repos, _ = rig.repos()
    for total in (100, 150, 100_000):
        repos.git.rates.observe("paths_total", float(total))
    seen = repos.git.key_of(42)
    repos.git._last_paths[seen] = 7
    assert repos.git._units(seen) == 7
    assert repos.git._units(repos.git.key_of(99)) == 100_000


async def test_a_repository_listed_for_the_first_time_is_not_priced_as_small_because_the_account_has_only_small_ones(rig: Rig) -> None:
    """after only a 1-entry and a 287-entry repository, a repository this process has not listed is priced at the prior
    (large), not at 287: its first listing is not killed at a limit that only a small repository fits."""
    repos, _ = rig.repos()
    for total in (1.0, 287.0):
        repos.git.rates.observe("paths_total", total)
    assert repos.git._units(repos.git.key_of(99)) >= 100_000  # git_sync._TERMINAL_UNKNOWN_TOTAL
    assert repos.git._units(repos.git.key_of(99)) == repos.git._units(repos.git.key_of(100))


async def test_a_chunk_killed_at_its_deadline_prices_its_own_retry_and_is_not_learned(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """the killed fetch's bytes over its run are a real rate. It lengthens the retry of that chunk (the second
    fetch is given the time the rate needs) and is not a sample of the account's history (nothing else is learned from a
    kill either: no ease-back, no first byte)."""
    from app.connectors.core.base.content_cache import content_fetch
    from app.connectors.core.base.content_cache.git_spawn import RunResult

    real = content_fetch.run_git
    deadlines: list[float] = []

    async def killed(args: Sequence[str], **kw: object) -> RunResult:
        if "fetch" not in args:  # ``init`` and the reads are real; only the transport is killed
            return await real(args, **kw)  # type: ignore[arg-type]
        deadlines.append(float(kw["deadline_s"]))  # type: ignore[arg-type]
        return RunResult(1, b"", "", False, True, 0, "deadline", 10_000_000, elapsed_s=60.0, first_progress_s=0.5)

    monkeypatch.setattr(content_fetch, "run_git", killed)
    repos, _ = rig.repos()
    repos.git.rates.observe("blob_mean_bytes", 1000.0)  # 2,000 files of ~1 kB: expected about 2 MB, the kill had 10 MB
    await repos._full_sync(rig.repo(), rig.head())
    assert len(deadlines) >= 2 and deadlines[1] > deadlines[0], f"the retry was not given the time the kill's rate needs: {deadlines}"
    assert "run_bps" not in repos.git.rates.to_dict(), "a kill reached the account's history"


async def test_a_repository_listed_for_the_first_time_is_priced_from_its_own_size(rig: Rig) -> None:
    """The API reports a repository's size: with the entries per KB of the repositories this account has listed, a very large
    repository is priced as large without a constant, a small one as small."""
    repos, _ = rig.repos()
    g = repos.git
    small, huge = g.key_of(98), g.key_of(99)
    g._size_kb[small], g._size_kb[huge] = 100.0, 30_000_000.0
    for ratio in (0.02, 0.02, 0.5):
        g.rates.observe("paths_per_kb", ratio)
    assert g._units(small) == 2 and g._units(huge) == 600_000
    g._last_paths[huge] = 103_723
    assert g._units(huge) == 103_723, "the last listing's count outranks the estimate"
    g._size_kb.clear()
    assert g._units(small) >= 100_000, "no size known: the largest seen or the prior"


async def test_a_listing_settled_with_its_entries_teaches_entries_per_kb(rig: Rig) -> None:
    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

    repos, _ = rig.repos()
    g = repos.git
    key = g.key_of(7)
    g._size_kb[key] = 14_000.0
    g._hold_listing(key, FetchObservation("listing", 14_035, 0, 0.5, 0.2))
    g._settle_listing(key, 287)
    assert g.rates.to_dict()["paths_per_kb"] == [pytest.approx(287 / 14_000.0)]


async def test_the_per_file_path_gives_the_builder_the_size_the_walk_measured(rig: Rig) -> None:
    """Review thread: when the chooser picks per-file REST, a held blob measured over the limit is stored AUTO_INDEX_OFF with its
    reason (as the REST full sync stores it), not NOT_STARTED with an indexing event the content read will refuse."""
    from app.connectors.core.base.content_cache.types import HeldBlob
    from app.connectors.sources.github_teams.constants import CODE_FILE_MAX_SIZE_BYTES

    repos, _ = rig.repos()
    build = repos.git._incoming(rig.repo(), rig.head(), code_on=True, tests_on=False)
    big, small, unknown = (
        HeldBlob(b"big.py", "a" * 40, CODE_FILE_MAX_SIZE_BYTES + 1, None),
        HeldBlob(b"small.py", "b" * 40, 10, None),
        HeldBlob(b"unknown.py", "c" * 40, None, None),
    )
    records = {r.record_name: r for r in repos.git._held_records(build, [big, small, unknown])}
    assert records["big.py"].indexing_status == "AUTO_INDEX_OFF"
    assert records["small.py"].indexing_status != "AUTO_INDEX_OFF" and records["unknown.py"].indexing_status != "AUTO_INDEX_OFF"
