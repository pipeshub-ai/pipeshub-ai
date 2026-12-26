"""Code file contents through git: the rules that decide a blob's size and where its bytes come from, and the index-time read.

No network and no git process: the pure rules are called directly; the read path runs over a fake cache and a fake data source.
"""
from __future__ import annotations

# ruff: noqa: ANN201, ANN202, ANN204, ANN205
import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.content_cache.access import access_stamp
from app.connectors.core.base.content_cache.content_fetch import BlobTooLarge
from app.connectors.core.base.content_cache.types import RepoKey
from app.connectors.core.code_file_limits import (
    CODE_FILE_MAX_SIZE_BYTES,
    too_large_reason,
)
from app.connectors.sources.gitlab import git_content as gc
from app.connectors.sources.gitlab.git_sync import (
    EMPTY_BLOB,
    GitLabGit,
    GitReady,
    account_key,
)
from app.connectors.sources.gitlab.repos import KEEP_SETTLED_PACKS, BlobFact, ReposSync
from app.models.entities import CodeFileRecord
from harness_core.repos import git_cli

from .conftest import make_mock_connector

pytestmark = pytest.mark.anyio

LIMIT = CODE_FILE_MAX_SIZE_BYTES
A, B, C, D = "a" * 40, "b" * 40, "c" * 40, "d" * 40


# --------------------------------------------------------------------------------------------------------------------
# The rules
# --------------------------------------------------------------------------------------------------------------------
class TestClassify:
    def test_after_a_fetch_with_no_tip_absent_means_over_the_limit(self) -> None:
        got = gc.classify_blobs([A, B], present={A: 10}, tip_tree=None, holders={})
        assert got.sizes == {A: 10} and got.over == {B} and not got.unknown

    def test_absent_and_not_in_the_tips_tree_is_over_the_limit(self) -> None:
        got = gc.classify_blobs([A, B], present={A: 10}, tip_tree={C}, holders={})
        assert got.over == {B}

    def test_absent_and_in_the_tips_tree_is_not_over_the_limit(self) -> None:
        """A copy of a file and an empty ``__init__.py``: the host left them out because the tip has them, not because they are large."""
        got = gc.classify_blobs([A, B, C], present={}, tip_tree={A, B, C}, holders={A: gc.Holder(size=7), B: gc.Holder(over=True)})
        assert got.sizes == {A: 7} and got.uncached == {A} and got.over == {B} and got.unknown == {C}
        assert got.lacking == 2, "a holder whose bytes are not cached counts, like no holder"

    def test_a_blob_the_cache_holds_is_sized_from_it_even_when_the_tip_has_it(self) -> None:
        got = gc.classify_blobs([A], present={A: 5}, tip_tree={A}, holders={})
        assert got.sizes == {A: 5} and got.lacking == 0

    def test_the_empty_blob_needs_no_fetch(self) -> None:
        assert gc.classify_blobs([EMPTY_BLOB], present={}, tip_tree={EMPTY_BLOB}, holders={}).sizes == {EMPTY_BLOB: 0}

    def test_a_held_blob_over_the_limit_is_over(self) -> None:
        assert gc.classify_blobs([A], present={A: LIMIT + 1}, tip_tree=None, holders={}).over == {A}
        assert gc.classify_blobs([A], present={A: LIMIT}, tip_tree=None, holders={}).sizes == {A: LIMIT}

    def test_a_holder_with_a_size_above_the_limit_is_unknown_not_trusted(self) -> None:
        got = gc.classify_blobs([A], present={}, tip_tree={A}, holders={A: gc.Holder(size=LIMIT + 1)})
        assert got.unknown == {A}

    def test_tip_candidates_are_the_absences_the_filter_does_not_explain(self) -> None:
        assert gc.tip_candidates([A, B, C, EMPTY_BLOB], {A: 1}, {A, B, EMPTY_BLOB}) == {B}
        assert gc.tip_candidates([A], {}, None) == set()


class TestBound:
    @pytest.mark.parametrize(("total", "bound"), [(0, 0), (50, 0.5), (1_000, 10), (5_000, 50), (100_000, 50)])
    def test_min_of_fifty_and_one_percent(self, total: int, bound: float) -> None:
        assert gc.refetch_bound(total) == bound


class TestTip:
    scheme = {gc.FIELD_TIP: A, gc.FIELD_TIP_DIGEST: "dg"}

    def test_usable_when_the_settings_match(self) -> None:
        assert gc.usable_tip(self.scheme, "dg") == A

    @pytest.mark.parametrize("scheme", [{}, {gc.FIELD_TIP: ""}, {gc.FIELD_TIP: "short", gc.FIELD_TIP_DIGEST: "dg"},
                                        {gc.FIELD_TIP: A, gc.FIELD_TIP_DIGEST: "other"}, {gc.FIELD_TIP: A}])
    def test_dropped_when_missing_malformed_or_made_under_other_settings(self, scheme: dict) -> None:
        assert gc.usable_tip(scheme, "dg") is None

    def test_digest_follows_every_setting_that_changes_what_is_kept(self) -> None:
        base = {"excludes": ["a/"], "branch": None, "code_files": True, "test_files": False}
        digest = gc.filter_digest(**base)
        assert gc.filter_digest(**{**base, "excludes": ["a/"]}) == digest
        for change in ({"excludes": []}, {"excludes": ["a/", "b/"]}, {"branch": "dev"}, {"code_files": False}, {"test_files": True}):
            assert gc.filter_digest(**{**base, **change}) != digest, change
        assert gc.filter_digest(**{**base, "excludes": ["b", "a"]}) == gc.filter_digest(**{**base, "excludes": ["a", "b"]})

    def test_clearing_names_no_tip(self) -> None:
        assert gc.usable_tip(gc.clear_tip(), "dg") is None


# --------------------------------------------------------------------------------------------------------------------
# What the record stores
# --------------------------------------------------------------------------------------------------------------------
def _repos() -> ReposSync:
    c = make_mock_connector()
    c.data_entities_processor.org_id = "org-1"
    return ReposSync(c)


def _built(repos: ReposSync, sha: str, *, code_files: bool = True) -> CodeFileRecord:
    return repos._build_blob_record(
        file_name="big.txt", file_path="big.txt", external_record_id="/g/p/-/blob/HEAD/big.txt", weburl=None, blob_sha=sha,
        external_group_id="7-code-repository", parent_external_record_id=None, code_files_enabled=code_files, test_files_enabled=False,
    )


class TestRecordFields:
    def test_a_size_is_stored_with_the_marker_off(self) -> None:
        repos = _repos()
        repos._facts[A] = BlobFact(size=120)
        record = _built(repos, A)
        assert record.size_in_bytes == 120 and record.source_over_size_limit is False
        assert record.to_arango_record()["sourceOverSizeLimit"] is False

    def test_over_the_limit_stores_the_marker_and_the_reason_and_no_size(self) -> None:
        repos = _repos()
        repos._facts[A] = BlobFact(over=True)
        record = _built(repos, A)
        assert record.source_over_size_limit is True and record.size_in_bytes is None
        assert record.indexing_status == "AUTO_INDEX_OFF" and record.reason == too_large_reason()
        assert record.to_arango_record()["sourceOverSizeLimit"] is True

    def test_the_marker_is_kept_whatever_the_status(self) -> None:
        """Code indexing off, or a type indexing refuses, and over 5 MiB at once: the marker is independent of the status."""
        repos = _repos()
        repos._facts[A] = BlobFact(over=True)
        off = _built(repos, A, code_files=False)
        assert off.indexing_status == "AUTO_INDEX_OFF" and off.source_over_size_limit is True and off.reason is None
        refused = repos._build_blob_record(
            file_name="data.asn", file_path="data.asn", external_record_id="/g/p/-/blob/HEAD/data.asn", weburl=None, blob_sha=A,
            external_group_id="7-code-repository", parent_external_record_id=None, code_files_enabled=True, test_files_enabled=False,
        )
        assert refused.source_over_size_limit is True
        assert refused.indexing_status == "FILE_TYPE_NOT_SUPPORTED", "the refusal by type keeps its own outcome"

    def test_a_blob_nothing_is_known_of_gets_no_size_and_no_marker(self) -> None:
        record = _built(_repos(), A)
        assert record.size_in_bytes is None and record.source_over_size_limit is None
        doc = record.to_arango_record()
        assert "sourceOverSizeLimit" in doc and doc["sourceOverSizeLimit"] is None, "written as null: the stores merge, a missing key keeps an old marker"

    def test_marker_cleared_on_change(self) -> None:
        """A file over the limit that is edited down to a small one is built with the marker off and a size: the write replaces the
        stored marker, and the file is indexed (it is not left AUTO_INDEX_OFF)."""
        repos = _repos()
        repos._facts[A] = BlobFact(over=True)
        before = _built(repos, A)
        repos._facts[B] = BlobFact(size=900)
        after = _built(repos, B)
        assert before.source_over_size_limit is True and before.indexing_status == "AUTO_INDEX_OFF"
        assert after.source_over_size_limit is False and after.size_in_bytes == 900
        assert after.indexing_status != "AUTO_INDEX_OFF" and after.reason is None
        assert after.to_arango_record()["sourceOverSizeLimit"] is False


# --------------------------------------------------------------------------------------------------------------------
# The index-time read
# --------------------------------------------------------------------------------------------------------------------
def _record(sha: str | None = A, *, size: int | None = None, over: bool | None = None) -> CodeFileRecord:
    return MagicMock(
        spec=CodeFileRecord, file_hash=sha, size_in_bytes=size, source_over_size_limit=over, file_path="src/a.py",
        external_record_group_id="7-code-repository", commit_sha="c" * 40, weburl=None, id="rec-1",
    )


class _FakeLease:
    """A lease that records when it was given back."""

    def __init__(self) -> None:
        self.released = False

    def release(self) -> None:
        self.released = True


@pytest.fixture(autouse=True)
def _no_claim_outlives_its_test():
    """A lease is a process-wide count: one a test never gives back is still held for every test after it on the same worker."""
    from app.connectors.core.base.content_cache import access as cache_access

    yield
    leaked = {path: count for path, count in cache_access._LEASES.items() if count}
    cache_access._LEASES.clear()
    assert not leaked, f"a test left claims held: {leaked}"


async def _allowed(git, key=None) -> bool:
    """Whether the gate gives a lease for the repository (the lease is given back at once)."""
    lease = await git.lease(key if key is not None else git.key_of(7))
    if lease is None:
        return False
    lease.release()
    return True


class _Cache:
    """The cache and the batcher as the read path sees them."""

    def __init__(self, held: dict[str, bytes] | None = None, fetch_ok: bool = True) -> None:
        self.held = dict(held or {})
        self.wanted: list[tuple[str, int]] = []
        self.fetch_ok = fetch_ok
        self.failures: dict[RepoKey, git_cli.GitFailure] = {}
        self.batcher = SimpleNamespace(want=self.want, failures=self.failures)
        self.too_large: int | None = None
        self.reads = 0

    async def read(self, key: RepoKey, path: str, sha: str) -> bytes | None:
        self.reads += 1
        if self.too_large is not None:
            raise BlobTooLarge(self.too_large)
        return self.held.get(sha)

    async def want(self, key: RepoKey, path: str, sha: str, *, size: int, synced, lease=None) -> bool:
        if lease is not None:
            lease.release()
        self.wanted.append((sha, size))
        if self.fetch_ok:
            self.held[sha] = b"by id"
        return self.fetch_ok


async def test_no_content_is_fetched_into_a_repository_the_gate_refuses() -> None:
    repos, _sp = _with_sync_point()
    repos.content = SimpleNamespace(get=AsyncMock())  # type: ignore[assignment]
    repos.git.mode = "auto"
    repos.git.lease = AsyncMock(return_value=None)  # type: ignore[method-assign]
    await repos._content_step(SimpleNamespace(head_sha="h" * 40), 7, "g/p", {A}, total=1)
    repos.content.get.assert_not_awaited()


def _world(cache: _Cache, *, mode: str = "auto", raw: bytes | None = b"raw bytes", raw_status: int = 200) -> tuple[ReposSync, AsyncMock]:
    repos = _repos()
    git = SimpleNamespace(
        mode=mode, enabled=AsyncMock(return_value=True), key_of=lambda pid: RepoKey("org-1", "conn", str(pid)), path_of=lambda key: "g/p",
        lease=AsyncMock(side_effect=lambda key: _FakeLease()), rate_limit_wait=lambda: 0.0, drop_if_refused=AsyncMock(), stats={},
        destination=SimpleNamespace(check=AsyncMock(return_value=()), pinned=lambda: ()),
    )
    repos.git, repos.content = git, cache  # type: ignore[assignment]
    repos._synced_info = AsyncMock(return_value=("c" * 40, 1000))  # type: ignore[method-assign]
    call = AsyncMock(return_value=SimpleNamespace(success=raw_status == 200, status_code=raw_status, data=raw, error=None, headers={}))
    repos.c.runtime.ds_call_async = call
    repos.c.display_name = "GitLab"
    return repos, call


async def _read(repos: ReposSync, record: CodeFileRecord, *, for_indexing: bool = True) -> bytes:
    if not for_indexing:
        return b"".join([chunk async for chunk in repos._fetch_code_file_content(record)])
    with streaming_for_indexing():
        return b"".join([chunk async for chunk in repos._fetch_code_file_content(record)])


async def test_cache_hit_makes_no_call() -> None:
    repos, raw = _world(_Cache({A: b"cached"}))
    assert await _read(repos, _record(size=6)) == b"cached"
    raw.assert_not_awaited()


async def test_evicted_refetch_by_id() -> None:
    """The bytes are gone from the cache: one fetch by id, sized from the stored size, and no API call."""
    cache = _Cache()
    repos, raw = _world(cache)
    assert await _read(repos, _record(size=1234)) == b"by id"
    assert cache.wanted == [(A, 1234)]
    raw.assert_not_awaited()


async def test_unknown_size_goes_raw() -> None:
    """No stored size and no marker: never an explicit git want (it could be any size); one raw read, which checks the size header."""
    cache = _Cache()
    repos, raw = _world(cache)
    assert await _read(repos, _record(size=None)) == b"raw bytes"
    assert cache.wanted == []
    raw.assert_awaited_once()
    assert raw.await_args.kwargs["max_bytes"] == LIMIT


async def test_a_person_opening_a_file_gets_it_whole_from_the_raw_read() -> None:
    """Only indexing is held to the size limit: a file marked over it, or one the cache holds, is read raw and whole."""
    cache = _Cache({A: b"cached"})
    repos, raw = _world(cache)
    assert await _read(repos, _record(size=6), for_indexing=False) == b"raw bytes"
    marked = _record(size=None)
    marked.source_over_size_limit = True
    assert await _read(repos, marked, for_indexing=False) == b"raw bytes"
    assert [call.kwargs["max_bytes"] for call in raw.await_args_list] == [None, None]
    assert cache.wanted == []


async def test_raw_read_stopped_at_the_header_is_the_over_limit_answer() -> None:
    repos, raw = _world(_Cache(), raw=LIMIT + 7, raw_status=413)
    with pytest.raises(HTTPException) as refused:
        await _read(repos, _record(size=None))
    assert refused.value.status_code == 413 and str(LIMIT + 7) in refused.value.detail


async def test_size_fields_drive_fetch() -> None:
    """The marker, not the status, decides: a file found over the limit while its indexing was off is never wanted when indexing is
    turned on. A size above the limit is never wanted by id either."""
    cache = _Cache()
    repos, raw = _world(cache)
    with pytest.raises(HTTPException) as refused:
        await _read(repos, _record(over=True))
    assert refused.value.status_code == 413 and refused.value.detail == too_large_reason()
    assert cache.wanted == [] and cache.reads == 0
    raw.assert_not_awaited()
    cache2 = _Cache()
    repos2, raw2 = _world(cache2)
    assert await _read(repos2, _record(size=LIMIT + 1)) == b"raw bytes"
    assert cache2.wanted == []


async def test_a_cached_blob_over_the_limit_is_refused_without_reading_it() -> None:
    cache = _Cache()
    cache.too_large = LIMIT + 5
    repos, _ = _world(cache)
    with pytest.raises(HTTPException) as refused:
        await _read(repos, _record(size=10))
    assert refused.value.status_code == 413


async def test_git_off_reads_raw_as_before() -> None:
    cache = _Cache({A: b"cached"})
    repos, raw = _world(cache, mode="api")
    assert await _read(repos, _record(size=6)) == b"raw bytes"
    assert cache.reads == 0
    raw.assert_awaited_once()


async def test_a_rate_limited_batch_pauses_every_waiter_and_blocks_the_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two index misses of one project share a batch whose git answers 429: both pause the connector for the account block, and
    neither falls back to the API."""
    import time as _time

    monkeypatch.setattr(gc, "READ_LINGER_S", 0.05)
    monkeypatch.setattr(gc, "READ_LINGER_MAX_S", 0.2)
    cache = _Cache(fetch_ok=False)
    repos, raw = _world(cache)
    blocked_until = [0.0]
    repos.git.rate_limit_wait = lambda: max(0.0, blocked_until[0] - _time.monotonic())  # type: ignore[attr-defined]
    repos.git.block_after_rate_limit = lambda: blocked_until.__setitem__(0, _time.monotonic() + 60)  # type: ignore[attr-defined]
    batcher = gc.MissBatcher(SimpleNamespace(git=repos.git))
    fetches: list[list[str]] = []

    async def fetch(key, path, shas, sizes, synced):
        fetches.append(sorted(shas))
        return set(), git_cli.GitFailure("http_status", "429")

    batcher._fetch = fetch  # type: ignore[method-assign]
    cache.batcher = batcher
    results = await asyncio.gather(
        _read(repos, _record(A, size=10)), _read(repos, _record(_sha(2), size=10)), return_exceptions=True,
    )

    assert fetches == [sorted([A, _sha(2)])], "the two misses were one batch"
    for paused in results:
        assert isinstance(paused, HTTPException) and paused.status_code == 429, paused
        assert paused.headers["X-Source-Paused-Scope"] == "connector"
        assert int(paused.headers["Retry-After"]) >= 59, "the pause follows the account block, not a one-second retry"
    raw.assert_not_awaited()


async def test_a_failed_batch_falls_to_the_raw_read() -> None:
    cache = _Cache(fetch_ok=False)
    key = RepoKey("org-1", "conn", "7")
    cache.failures[key] = git_cli.GitFailure("not_found")
    repos, raw = _world(cache)
    assert await _read(repos, _record(size=10)) == b"raw bytes"
    raw.assert_awaited_once()


async def test_a_git_rate_limit_pauses_the_connector_and_never_reads_raw() -> None:
    cache = _Cache(fetch_ok=False)
    cache.failures[RepoKey("org-1", "conn", "7")] = git_cli.GitFailure("http_status", "429")
    repos, raw = _world(cache)
    repos.git.rate_limit_wait = lambda: 30.0  # type: ignore[attr-defined]
    with pytest.raises(HTTPException) as paused:
        await _read(repos, _record(size=10))
    assert paused.value.status_code == 429 and paused.value.headers["Retry-After"] == "30"
    assert paused.value.headers["X-Source-Paused-Scope"] == "connector"
    raw.assert_not_awaited()
    assert cache.wanted == [], "no fetch is tried while the limit holds"


# --------------------------------------------------------------------------------------------------------------------
# Whose cache it is
# --------------------------------------------------------------------------------------------------------------------
def _fetched_as(git: GitLabGit, cache, account: str) -> None:
    """Records whose the cached copies are, as the run that fetched them did: a copy of nobody's is dropped at the first look."""
    stamp = access_stamp(account_key(git._base(), account, "conn1"), "OAUTH")
    (cache / "org1" / "conn1" / ".access").write_text(f"{stamp} settled", "ascii")


class TestCacheAccess:
    def _git(self, tmp_path, account: str | None = "42", token: str = "tok-1") -> tuple[GitLabGit, RepoKey]:
        c = make_mock_connector()
        c.data_entities_processor.org_id = "org1"
        c.connector_id = "conn1"
        c._token_account_id = account
        c.config_service.get_config = AsyncMock(return_value={"auth": {"authType": "OAUTH"}})
        git = GitLabGit(_repos_for(c), cache_root=tmp_path)
        git._token = lambda: token  # type: ignore[method-assign]
        key = git.key_of(7)
        (tmp_path / "org1" / "conn1" / "7" / "content.git").mkdir(parents=True, exist_ok=True)
        if account is not None and not (tmp_path / "org1" / "conn1" / ".access").exists():
            _fetched_as(git, tmp_path, account)
        return git, key

    def _held(self, tmp_path) -> bool:
        return (tmp_path / "org1" / "conn1" / "7" / "content.git").exists()

    async def test_an_oauth_refresh_keeps_the_cache(self, tmp_path) -> None:
        git, _ = self._git(tmp_path)
        await _allowed(git, git.key_of(7))
        git._token = lambda: "tok-2-after-refresh"  # type: ignore[method-assign]
        await _allowed(git, git.key_of(7))
        assert self._held(tmp_path)

    async def test_another_account_drops_it(self, tmp_path) -> None:
        git, _ = self._git(tmp_path)
        await _allowed(git, git.key_of(7))
        git.c._token_account_id = "43"
        await _allowed(git, git.key_of(7))
        assert not self._held(tmp_path)

    async def test_another_auth_configuration_drops_it(self, tmp_path) -> None:
        git, _ = self._git(tmp_path)
        await _allowed(git, git.key_of(7))
        git.c.config_service.get_config = AsyncMock(return_value={"auth": {"authType": "API_TOKEN"}})
        git._auth_memo = None  # the auth type is read again at most every recheck window
        await _allowed(git, git.key_of(7))
        assert not self._held(tmp_path)

    @pytest.mark.parametrize(("failure", "dropped"), [
        (git_cli.GitFailure("auth", "403"), True), (git_cli.GitFailure("not_found"), True), (git_cli.GitFailure("auth", "401"), True),
        (git_cli.GitFailure("http_status", "429"), False), (git_cli.GitFailure("other", "x"), False), (None, False),
    ])
    async def test_a_refusal_for_the_project_drops_only_that_project(self, tmp_path, failure, dropped: bool) -> None:
        git, key = self._git(tmp_path)
        other = tmp_path / "org1" / "conn1" / "8" / "content.git"
        other.mkdir(parents=True)
        await git.drop_if_refused(key, failure)
        assert self._held(tmp_path) is not dropped
        assert other.exists(), "another project's cache stays"


def _repos_for(c: MagicMock) -> ReposSync:
    return ReposSync(c)


# --------------------------------------------------------------------------------------------------------------------
# The tip is written last, and dropped with the records it described
# --------------------------------------------------------------------------------------------------------------------
class _SyncPoint:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}
        self.writes: list[str] = []

    async def read_sync_point(self, key: str) -> dict | None:
        return self.data.get(key)

    async def update_sync_point(self, key: str, value: dict) -> None:
        self.writes.append(key)
        self.data.setdefault(key, {}).update(value)

    async def delete_sync_point(self, key: str) -> None:
        self.data.pop(key, None)


def _with_sync_point() -> tuple[ReposSync, _SyncPoint]:
    repos = _repos()
    sp = _SyncPoint()
    repos.c.record_sync_point = sp
    repos._record_synced_commit = AsyncMock()  # type: ignore[method-assign]
    return repos, sp


async def test_the_tip_is_written_after_the_checkpoint_and_only_for_its_own_commit() -> None:
    repos, sp = _with_sync_point()
    repos._content_done[7] = (A, 1000, "dg")
    await repos._write_tip(7, B)
    assert not [k for k in sp.data if k.startswith("gitlab-code-scheme")], "a checkpoint at another commit does not make this the tip"
    await repos._update_code_repo_checkpoint(7, A, "g/p", "main")
    assert sp.writes[0].endswith("-code-repository") or "code" in sp.writes[0], "the checkpoint is written first"
    scheme = sp.data["gitlab-code-scheme/7"]
    assert scheme[gc.FIELD_TIP] == A and scheme[gc.FIELD_TIP_DIGEST] == "dg" and scheme["contentTotal"] == 1000
    assert sp.writes.index("gitlab-code-scheme/7") > 0


async def test_a_checkpoint_that_was_not_written_leaves_the_older_tip() -> None:
    repos, sp = _with_sync_point()
    sp.data["gitlab-code-scheme/7"] = {gc.FIELD_TIP: B, gc.FIELD_TIP_DIGEST: "dg", "keepOnFullSync": True}
    repos._content_done[7] = (A, 1000, "dg")
    sp.update_sync_point = AsyncMock(side_effect=RuntimeError("store down"))  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await repos._update_code_repo_checkpoint(7, A, "g/p", "main")
    assert sp.data["gitlab-code-scheme/7"][gc.FIELD_TIP] == B


async def test_removing_the_code_or_renaming_the_project_drops_the_tip() -> None:
    repos, sp = _with_sync_point()
    sp.data["gitlab-code-scheme/7"] = {gc.FIELD_TIP: A, gc.FIELD_TIP_DIGEST: "dg", "keepOnFullSync": True}
    await repos._drop_tip(7)
    assert gc.usable_tip(sp.data["gitlab-code-scheme/7"], "dg") is None
    assert sp.data["gitlab-code-scheme/7"]["keepOnFullSync"] is True, "the keep-point stays for what else it holds"


def _store(by_collection: dict[str, list[dict]], *, fail: bool = False) -> MagicMock:
    tx = MagicMock()

    async def nodes(collection: str, field: str, values: list[str], fields: list[str], **kw: object) -> list[dict]:
        if fail:
            raise RuntimeError("store down")
        return [n for n in by_collection.get(collection, []) if n.get(field) in values]

    tx.get_nodes_by_field_in = nodes
    provider = MagicMock()
    provider.transaction.return_value.__aenter__ = AsyncMock(return_value=tx)
    provider.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    return provider


async def test_holders_are_the_stored_sizes_and_markers_of_this_connector_only() -> None:
    repos = _repos()
    cid = repos.c.connector_id
    repos.c.data_store_provider = _store({
        "records": [
            {"externalRevisionId": "a" * 40, "sizeInBytes": 12, "connectorId": cid},
            {"externalRevisionId": "b" * 40, "sizeInBytes": 9, "connectorId": "other"},
            {"externalRevisionId": "c" * 40, "sizeInBytes": None, "connectorId": cid},
        ],
        "codeFiles": [{"fileHash": "d" * 40, "sourceOverSizeLimit": True, "connectorId": cid}],
    })
    got = await repos._holders({"a" * 40, "b" * 40, "c" * 40, "d" * 40})
    assert got == {"a" * 40: gc.Holder(size=12), "d" * 40: gc.Holder(over=True)}


async def test_a_failed_holder_read_answers_nothing_so_blobs_are_fetched_not_guessed() -> None:
    repos = _repos()
    repos.c.data_store_provider = _store({}, fail=True)
    assert await repos._holders({"a" * 40}) == {}


# --------------------------------------------------------------------------------------------------------------------
# More cases of whose cache it is
# --------------------------------------------------------------------------------------------------------------------
class TestCacheAccessMore(TestCacheAccess):
    async def test_a_busy_repository_is_dropped_once_free(self, tmp_path) -> None:
        import shutil

        from app.connectors.core.base.content_cache import layout, lifecycle

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, git.key_of(7))
        stage = layout.staging_dir(tmp_path, key, "x")
        stage.mkdir(parents=True)
        lifecycle.claim(stage)  # a fetch of project 7 is running in this process
        git.c._token_account_id = "43"
        assert not await _allowed(git, git.key_of(7)), "another account's repository is in use: not usable, and not remembered as settled"
        assert self._held(tmp_path), "busy: kept for now"
        shutil.rmtree(stage)
        assert await _allowed(git, git.key_of(7))
        assert not self._held(tmp_path), "account 42's bytes are still served to account 43"

    async def test_an_account_that_changes_inside_the_recheck_window_is_judged_at_once(self, tmp_path) -> None:
        git, _ = self._git(tmp_path, "42")
        assert await _allowed(git, git.key_of(7))
        git.c._token_account_id = "43"  # no reset of the window: the account itself is part of the answer
        assert await _allowed(git, git.key_of(7))
        assert not self._held(tmp_path)

    async def test_an_unresolved_account_keeps_the_cache_and_is_not_usable(self, tmp_path) -> None:
        git, _ = self._git(tmp_path, "42")
        await _allowed(git, git.key_of(7))  # the sync filled the cache as account 42
        fresh, _ = self._git(tmp_path, None)  # a restart: nothing has read the account yet
        assert not await _allowed(fresh, fresh.key_of(7))
        assert self._held(tmp_path), "no account is not another account"

    async def test_an_unresolved_account_is_read_once_before_it_is_judged(self, tmp_path) -> None:
        git, _ = self._git(tmp_path, "42")
        await _allowed(git, git.key_of(7))
        fresh, _ = self._git(tmp_path, None)
        reads = []

        async def read() -> None:
            reads.append(1)
            fresh.c._token_account_id, fresh.c._token_account_read = "42", True

        fresh.c._read_token_account = read
        assert await _allowed(fresh, fresh.key_of(7)) and await _allowed(fresh, fresh.key_of(7))
        assert reads == [1] and self._held(tmp_path)

    async def test_a_refusal_that_lands_while_the_gate_checks_refuses_the_lease(self, tmp_path) -> None:
        git, key = self._git(tmp_path, "42")
        real = git._lease

        async def lease_then_refused(k: RepoKey) -> object:
            got = await real(k)
            git._drop_pending.add(k)  # a concurrent fetch was refused and could not remove the copy yet
            return got

        git._lease = lease_then_refused  # type: ignore[method-assign]
        assert await git.lease(key) is None, "a copy pending removal after a refusal must not be leased"

    async def test_a_listing_refused_with_403_drops_the_cache_of_the_project(self, tmp_path) -> None:
        from app.connectors.sources.gitlab.git_sync import ListingError

        git, _ = self._git(tmp_path, "42")
        git._enabled = True
        git.mode = "auto"
        git._scheme = AsyncMock(return_value={})  # type: ignore[method-assign]
        git._refresh = AsyncMock(side_effect=ListingError(git_cli.GitFailure("auth", "403")))  # type: ignore[method-assign]
        result = await git.open(7, "g/p", "a" * 40)
        assert not self._held(tmp_path), "the account cannot read the project now; its copy must not outlive that"
        assert result is not None


async def test_an_unsettled_cache_is_never_read_for_index_time_content() -> None:
    cache = _Cache({A: b"cached"})
    repos, call = _world(cache)
    repos.git.lease = AsyncMock(return_value=None)  # type: ignore[attr-defined]
    assert await _read(repos, _record(A, size=6)) == b"raw bytes"
    assert cache.reads == 0 and cache.wanted == [], "the cache of another account (or an unknown one) was read"
    repos.git.lease.assert_awaited()  # type: ignore[attr-defined]


# --------------------------------------------------------------------------------------------------------------------
# The fetch policy, the tip attempt, and the batcher's storm rule
# --------------------------------------------------------------------------------------------------------------------
class _Held:
    def __init__(self, present: dict[str, int] | None = None) -> None:
        self.present = present or {}

    async def present_sizes(self, key, shas):
        return {s: n for s, n in self.present.items() if s in set(shas)}


def _content(present: dict[str, int] | None = None) -> tuple[gc.GitContent, list[str | None], SimpleNamespace]:
    git = SimpleNamespace(content=_Held(present), stats={}, remember_path=lambda *a: None)
    content = gc.GitContent(git)  # type: ignore[arg-type]
    return content, [], git


def _sha(i: int) -> str:
    return f"{i:040x}"


async def test_many_blobs_the_tip_cannot_explain_are_one_fetch_with_no_tip() -> None:
    """More unexplained absences than min(50, 1 %) is a fetch into a fresh staging repository with no tip, whose absences mean over."""
    content, tips, _ = _content()
    needed = frozenset(_sha(i) for i in range(1, 201))

    async def fetch(req, tip):
        tips.append(tip)
        return gc._Fetched(tip_tree=needed if tip else None, bytes_received=10, fetches=1)

    content._fetch_waiting = fetch  # type: ignore[method-assign]
    result = await content.get(gc.ContentRequest(RepoKey("o", "c", "1"), "g/p", "h" * 40, needed, 1000, tip="t" * 40))
    assert tips == ["t" * 40, None], "the tip attempt, then the whole head"
    assert result.full and not result.tip_used and result.fetches == 2 and result.bytes_received == 20


async def test_few_unexplained_blobs_stay_with_the_tip() -> None:
    content, tips, _ = _content()
    needed = frozenset(_sha(i) for i in range(1, 6))

    async def fetch(req, tip):
        tips.append(tip)
        return gc._Fetched(tip_tree=needed, fetches=1)

    content._fetch_waiting = fetch  # type: ignore[method-assign]
    result = await content.get(gc.ContentRequest(RepoKey("o", "c", "1"), "g/p", "h" * 40, needed, 1000, tip="t" * 40))
    assert tips == ["t" * 40] and result.tip_used and not result.full


async def test_a_failed_tip_attempt_is_counted_and_the_head_is_fetched_with_no_tip() -> None:
    content, tips, git = _content()
    needed = frozenset({_sha(1)})

    async def fetch(req, tip):
        tips.append(tip)
        if tip:
            return gc._Fetched(failure=git_cli.GitFailure("other", "x"), tip_failed=True, bytes_received=500, fetches=2)
        return gc._Fetched(bytes_received=70, fetches=1)

    content._fetch_waiting = fetch  # type: ignore[method-assign]
    result = await content.get(gc.ContentRequest(RepoKey("o", "c", "1"), "g/p", "h" * 40, needed, 10, tip="t" * 40))
    assert tips == ["t" * 40, None] and result.full and result.tip_failure == "other"
    assert result.fetches == 3 and result.bytes_received == 570, "the attempt's fetches and bytes are part of the cost"
    assert git.stats["tip_fallbacks"] == 1


async def test_a_head_fetch_that_cannot_complete_its_thin_pack_is_not_retried(monkeypatch) -> None:
    content, _, _ = _content()
    calls: list[str | None] = []
    waits: list[float] = []

    async def fetch(req, tip):
        calls.append(tip)
        return gc._Fetched(failure=git_cli.GitFailure("other", "x"), bytes_received=5, fetches=1)

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(gc.git_sync, "_sleep", sleep)
    content._fetch = fetch  # type: ignore[method-assign]
    req = gc.ContentRequest(RepoKey("o", "c", "1"), "g/p", "h" * 40, frozenset({_sha(1)}), 10)
    assert (await content._fetch_waiting(req, "t" * 40)).failure is not None
    assert calls == ["t" * 40] and waits == [], "the same base is missing next time"
    calls.clear()
    got = await content._fetch_waiting(req, None)
    assert len(calls) == 3 and waits == [1.0, 3.0] and got.fetches == 3 and got.bytes_received == 15, "a fetch with no tip keeps its waits"


async def test_a_second_batch_inside_the_storm_window_is_one_fetch_of_the_whole_commit() -> None:
    """Reads that miss one after another must not each cost a fetch: the second batch within the window is the commit's one fetch."""
    content, _, git = _content()
    fetched: list[ContentRequestLike] = []

    class ContentRequestLike(SimpleNamespace):
        pass

    async def fetch_waiting(req, tip):
        fetched.append(req)
        return gc._Fetched(fetches=1)

    async def plan(*a, **k):
        return
        yield

    git.content = SimpleNamespace(present_sizes=_Held().present_sizes, fetch_plan=plan)
    git.stats = {"fetches": 0, "bytes": 0}
    git.tombstones = {}
    content._fetch_waiting = fetch_waiting  # type: ignore[method-assign]

    async def synced():
        return "h" * 40, 1000

    key = RepoKey("o", "c", "1")
    batcher = content.batcher
    await batcher._fetch(key, "g/p", [_sha(1), _sha(2)], {_sha(1): 5, _sha(2): 5}, synced)
    assert fetched == [], "the first small batch is by id"
    await batcher._fetch(key, "g/p", [_sha(3), _sha(4)], {_sha(3): 5, _sha(4): 5}, synced)
    assert len(fetched) == 1, "the second batch inside the window is one filtered fetch of the commit"


# --------------------------------------------------------------------------------------------------------------------
# Raw reads of files with no size are calls owed on the account
# --------------------------------------------------------------------------------------------------------------------
class _Ledger:
    writes: list[tuple[str, int, bool]] = []
    deletes: list[str] = []

    def __init__(self, *a, **k) -> None:
        pass

    async def write(self, account, key, snapshot, *, persisted) -> None:
        _Ledger.writes.append((key.repo_id, snapshot, persisted))

    async def delete(self, account, key) -> None:
        _Ledger.deletes.append(key.repo_id)


@pytest.fixture
def ledger(monkeypatch):
    from app.connectors.core.base.content_cache import source_choice

    _Ledger.writes, _Ledger.deletes = [], []
    monkeypatch.setattr(source_choice, "OwedLedger", _Ledger)
    return _Ledger


def _owing(unsized: int) -> ReposSync:
    repos = _repos()
    repos.c._gitlab_base_url, repos.c._token_account_id = "https://gitlab.com", "42"
    repos.git.mode = "auto"
    repos._unsized[7] = unsized
    return repos


async def test_a_file_queued_with_no_size_is_a_call_owed_and_a_sized_one_is_not() -> None:
    repos = _repos()
    repos.git.mode = "auto"
    _built(repos, A)
    assert repos._unsized == {7: 1}
    repos._facts[B] = BlobFact(size=10)
    _built(repos, B)
    repos._facts[C] = BlobFact(over=True)
    _built(repos, C)
    assert repos._unsized == {7: 1}, "a file with a size or the marker is not read raw"


async def test_a_full_sync_by_git_writes_the_files_it_could_not_size_and_clears_when_none(ledger) -> None:
    await _owing(3)._note_owed_calls(7, git=True, authoritative=True)
    assert ledger.writes == [("7", 3, True)] and ledger.deletes == []
    await _owing(0)._note_owed_calls(7, git=True, authoritative=True)
    assert ledger.deletes == ["7"]


async def test_an_incremental_run_that_queued_none_leaves_the_snapshot_alone(ledger) -> None:
    await _owing(0)._note_owed_calls(7, git=True, authoritative=False)
    assert ledger.writes == [] and ledger.deletes == []


# --------------------------------------------------------------------------------------------------------------------
# A check that errors fails closed, the content step's refusal, and the pack rules
# --------------------------------------------------------------------------------------------------------------------
class TestAnErrorInTheCheckFailsClosed(TestCacheAccess):
    async def test_a_failed_user_read_keeps_the_cache_and_skips_it_for_the_run(self, tmp_path, caplog) -> None:
        git, _ = self._git(tmp_path, "42")
        assert await _allowed(git, git.key_of(7))
        git.c._token_account_id = None  # the next run's GET /user answered 503: no id
        git.c._token_account_read = True
        with caplog.at_level("WARNING"):
            assert not await _allowed(git, git.key_of(7)) and not await _allowed(git, git.key_of(7))
        assert self._held(tmp_path), "a failed GET /user dropped the whole cache"
        assert [r for r in caplog.records if "cache_unchecked" in r.getMessage()].__len__() == 1, "one warning per run"
        git.c._token_account_id = "42"  # the next run reads it again
        assert await _allowed(git, git.key_of(7)) and self._held(tmp_path)

    async def test_a_failed_config_read_keeps_the_cache_and_skips_it_for_the_run(self, tmp_path) -> None:
        git, _ = self._git(tmp_path, "42")
        assert await _allowed(git, git.key_of(7))
        git.c.config_service.get_config = AsyncMock(side_effect=RuntimeError("store down"))
        git._auth_memo = None  # the auth type is read again at most every recheck window
        assert not await _allowed(git, git.key_of(7))
        assert self._held(tmp_path), "one config-store error dropped every repository"
        git.c.config_service.get_config = AsyncMock(return_value={"auth": {"authType": "OAUTH"}})
        git._auth_memo = None  # the auth type is read again at most every recheck window
        assert await _allowed(git, git.key_of(7)) and self._held(tmp_path)

    async def test_a_repository_the_check_left_busy_is_not_read_or_fetched_into(self, tmp_path, monkeypatch) -> None:
        """The answer type of the access check: ``busy`` names the repository directories a live process uses. They are not read or fetched into."""
        from dataclasses import dataclass, field

        from app.connectors.core.base.content_cache import layout
        from app.connectors.core.base.content_cache.access import CacheAccess
        from app.connectors.sources.gitlab.git_sync import GitApi

        @dataclass(frozen=True, slots=True)
        class AccessCheck:
            settled: bool
            busy: frozenset[str] = field(default_factory=frozenset)
            contended: bool = False

            def __bool__(self) -> bool:
                return self.settled

        git, key = self._git(tmp_path, "42")
        busy = frozenset({layout.repo_dir(tmp_path, key).name})
        real_check, real_owns = CacheAccess.check, CacheAccess.owns
        checked: list[bool] = []

        def check(self, org, connector, stamp):
            real_check(self, org, connector, stamp)  # the state is written as the shared module does
            checked.append(True)
            return AccessCheck(False, busy)  # ... and a live process is said to use project 7

        def owns(self, org, connector, stamp):  # the question before the check says no, so every lease takes the check
            return bool(checked) and checked.pop() and real_owns(self, org, connector, stamp)

        monkeypatch.setattr(CacheAccess, "check", check)
        monkeypatch.setattr(CacheAccess, "owns", owns)
        assert not await _allowed(git, key)
        assert await _allowed(git, git.key_of(8)), "another repository is free"
        git._enabled = True
        git.mode = "auto"
        opened = await git.open(7, "g/p", "a" * 40)
        assert isinstance(opened, GitApi) and opened.cause == "access_unsettled", "a busy repository is served by the API this run"
        repos, _ = _world(_Cache({A: b"cached"}))
        repos.git.lease = AsyncMock(return_value=None)
        assert await _read(repos, _record(A, size=6)) == b"raw bytes"

    async def test_the_answer_is_asked_of_the_disk_at_each_use(self, tmp_path, monkeypatch) -> None:
        """Nothing is remembered per instance: a stamp another process changed is seen on the next use."""
        from app.connectors.core.base.content_cache.access import CacheAccess

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)
        owned = {"v": True}
        monkeypatch.setattr(CacheAccess, "owns", lambda self, org, connector, stamp: owned["v"])
        monkeypatch.setattr(CacheAccess, "check", lambda self, org, connector, stamp: False)
        assert await _allowed(git, key)
        owned["v"] = False  # another process settled the cache for another account
        assert not await _allowed(git, key)


class TestTheCheckFailsClosedWhateverWentWrong(TestCacheAccess):
    """The cache is skipped for the run, the API path serves it, one warning, nothing dropped, whatever the failure was."""

    def _new_process(self, tmp_path, ds_call):
        from app.connectors.sources.gitlab.connector import GitLabConnector

        git, _ = self._git(tmp_path, None)
        c = git.c
        c._token_account_read = False
        c.data_source = MagicMock()
        c.runtime.ds_call = ds_call
        c._read_token_account = GitLabConnector._read_token_account.__get__(c)
        return git

    @staticmethod
    def _down(kind):
        if kind == "503":
            return AsyncMock(return_value=SimpleNamespace(success=False, data=None, status_code=503, error="x"))
        if kind == "429":
            return AsyncMock(return_value=SimpleNamespace(success=False, data=None, status_code=429, error="x"))
        if kind == "timeout":
            return AsyncMock(side_effect=asyncio.TimeoutError())
        return AsyncMock(side_effect=RuntimeError("boom"))

    @pytest.mark.parametrize("kind", ["503", "429", "timeout", "raises"])
    async def test_a_failed_user_read_is_one_read_one_warning_and_nothing_dropped(self, tmp_path, caplog, kind) -> None:
        git = self._new_process(tmp_path, self._down(kind))
        with caplog.at_level("WARNING"):
            results = [await _allowed(git, git.key_of(7)) for _ in range(20)]
        assert not any(results)
        assert self._held(tmp_path)
        assert git.c.runtime.ds_call.await_count == 1, "GET /user is read once per recheck window, not on every read"
        assert sum("cache_unchecked" in r.getMessage() for r in caplog.records) == 1

    async def test_the_listing_goes_to_the_api_when_the_account_cannot_be_read(self, tmp_path) -> None:
        from app.connectors.sources.gitlab.git_sync import GitApi

        git = self._new_process(tmp_path, self._down("503"))
        git._enabled = True
        git.mode = "auto"
        opened = await git.open(7, "g/p", "a" * 40)
        assert isinstance(opened, GitApi) and opened.cause == "access_unsettled", "the listing must be gated on the access check"
        assert self._held(tmp_path)

    async def test_a_second_failing_run_warns_again(self, tmp_path, caplog) -> None:
        git = self._new_process(tmp_path, self._down("503"))
        with caplog.at_level("WARNING"):
            await _allowed(git, git.key_of(7))
            git.start_run()
            await _allowed(git, git.key_of(7))
        assert sum("cache_unchecked" in r.getMessage() for r in caplog.records) == 2, "one warning per run"

    @pytest.mark.parametrize("config", [None, {}, {"auth": None}, {"auth": {}}, {"auth": {"authType": ""}}, {"auth": {"authType": "  "}}, "text"])
    async def test_a_config_that_does_not_name_the_auth_type_is_unresolved(self, tmp_path, config) -> None:
        git, _ = self._git(tmp_path, "42")
        assert await _allowed(git, git.key_of(7))
        git.c.config_service.get_config = AsyncMock(return_value=config)
        git._auth_memo = None  # the auth type is read again at most every recheck window
        assert not await _allowed(git, git.key_of(7))
        assert self._held(tmp_path), "an unreadable auth configuration dropped the cache"
        assert git.c.config_service.get_config.await_args.kwargs.get("raise_on_error") is True, "the read must ask to raise on a store error"

    async def test_a_config_store_that_is_down_drops_nothing_through_the_real_service(self, tmp_path) -> None:
        """The real service answers None for a store failure unless asked to raise: the check must ask."""
        import threading

        from app.config.configuration_service import ConfigurationService

        git, _ = self._git(tmp_path, "42")
        assert await _allowed(git, git.key_of(7))

        class _Down:
            async def get_key(self, key, **kw):
                raise ConnectionError("store down")

            def __getattr__(self, name):
                return MagicMock()

        service = object.__new__(ConfigurationService)
        service.logger = MagicMock()
        service.store = _Down()
        service._component_keys = None
        service._cache_lock = threading.Lock()
        service.cache = {}
        git.c.config_service = service
        git._auth_memo = None  # the auth type is read again at most every recheck window
        assert not await _allowed(git, git.key_of(7))
        assert self._held(tmp_path), "a config-store outage dropped every repository"

    @pytest.mark.parametrize("method", ["check", "owns"])
    @pytest.mark.parametrize("exc", [RuntimeError("x"), ValueError("unsafe cache path component"), PermissionError("x"), OSError("x")])
    async def test_any_error_in_the_check_fails_closed(self, tmp_path, monkeypatch, caplog, exc, method) -> None:
        from app.connectors.core.base.content_cache.access import CacheAccess

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)

        def boom(self, *a):
            raise exc

        monkeypatch.setattr(CacheAccess, method, boom)
        if method == "check":
            monkeypatch.setattr(CacheAccess, "owns", lambda self, *a: False)
        with caplog.at_level("WARNING"):
            assert await _allowed(git, key) is False
        assert self._held(tmp_path)
        assert sum("cache_unchecked" in r.getMessage() for r in caplog.records) == 1

    async def test_an_error_building_the_stamp_fails_closed(self, tmp_path, monkeypatch) -> None:
        from app.connectors.sources.gitlab import git_sync

        git, _ = self._git(tmp_path, "42")
        monkeypatch.setattr(git_sync, "access_stamp", lambda *a: (_ for _ in ()).throw(ValueError("bad")))
        assert await _allowed(git, git.key_of(7)) is False

    async def test_an_index_time_read_goes_raw_when_the_check_raises(self, tmp_path, monkeypatch) -> None:
        from app.connectors.core.base.content_cache.access import CacheAccess

        git, _ = self._git(tmp_path, "42")
        git.c._token_account_id = "43"  # not the account of the state: the check is needed
        monkeypatch.setattr(CacheAccess, "check", lambda self, *a: (_ for _ in ()).throw(RuntimeError("x")))
        repos, _raw = _world(_Cache({A: b"cached"}))
        repos.git.lease = git.lease
        assert await _read(repos, _record(size=6)) == b"raw bytes"


async def test_a_pack_is_not_evicted_in_a_repository_the_run_left_alone(tmp_path) -> None:
    packs = [_Pack("pack-1", (_sha(1),))]
    for n, (usable, busy) in enumerate(((False, False), (True, True), (False, True))):
        repos, evicted = _evicting(tmp_path / str(n), packs, [])
        repos.git.lease = AsyncMock(return_value=_FakeLease() if usable and not busy else None)
        await repos._evict_settled_packs(7)
        assert evicted == [], f"packs evicted from a repository left alone (usable={usable}, busy={busy})"


async def test_a_pack_whose_current_blobs_are_all_held_by_a_kept_pack_goes(tmp_path) -> None:
    """After a fetch of the whole head the older whole-head pack holds nothing the newer one does not: it goes, though the disk bound
    (set here by a large dead pack) would have room for it."""
    cid = repos_cid()
    old_full = _Pack("pack-oldfull", tuple(_sha(i) for i in range(100, 160)))
    new_full = _Pack("pack-newfull", tuple(_sha(i) for i in range(100, 160)))
    edit = _Pack("pack-edit", (_sha(7),))
    dead = _Pack("pack-dead", (_sha(901),))
    nodes = [_node(sha, "COMPLETED", cid) for pack in (new_full, edit) for sha in pack.record_ids]
    repos, evicted = _evicting(
        tmp_path, [old_full, new_full, edit, dead], nodes, ages={"pack-oldfull": 0, "pack-newfull": 10, "pack-edit": 20},
        sizes={"pack-oldfull": 100, "pack-newfull": 100, "pack-edit": 10, "pack-dead": 10000},
    )
    await repos._evict_settled_packs(7)
    assert sorted(evicted) == ["pack-dead", "pack-oldfull"]


async def test_include_paths_fetch_no_head() -> None:
    """Include paths select part of a repository: the whole-head fetch would bring all of it, so nothing is fetched at sync."""
    repos, _sp = _with_sync_point()
    repos.content = SimpleNamespace(get=AsyncMock())  # type: ignore[assignment]
    repos.git.mode = "auto"
    repos.git.lease = AsyncMock(return_value=_FakeLease())  # type: ignore[method-assign]
    repos._run_include = ("src/**",)
    await repos._content_step(SimpleNamespace(head_sha="h" * 40), 7, "g/p", {A}, total=1)
    repos.content.get.assert_not_awaited()
    assert 7 not in repos._content_done, "no step ran: no tip"


async def test_a_refusal_on_the_content_fetch_drops_the_cache_of_the_project() -> None:
    """Access lost between the listing and the content fetch: the project's local copy goes, the files are read when indexed."""
    repos, _sp = _with_sync_point()
    refusal = git_cli.GitFailure("auth", "403")
    repos.content = SimpleNamespace(get=AsyncMock(return_value=gc.ContentResult(failure=refusal)))  # type: ignore[assignment]
    repos.git.mode = "auto"
    repos.git.drop_if_refused = AsyncMock()  # type: ignore[method-assign]
    repos.git.lease = AsyncMock(return_value=_FakeLease())  # type: ignore[method-assign]
    await repos._content_step(SimpleNamespace(head_sha="h" * 40), 7, "g/p", {A}, total=1)
    repos.git.drop_if_refused.assert_awaited_once_with(repos.git.key_of(7), refusal)
    assert 7 not in repos._content_done, "the step did not finish: no tip"


class _Pack:
    def __init__(self, name: str, ids: tuple[str, ...]) -> None:
        self.pack, self.record_ids = name, ids


def _evicting(tmp_path, packs: list[_Pack], nodes: list[dict], *, fail: bool = False, ages: dict[str, float] | None = None, sizes: dict[str, int] | None = None):
    import os

    repos = _repos()
    repos.git.mode = "auto"
    pack_dir = tmp_path / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    for pack in packs:
        path = pack_dir / f"{pack.pack}.pack"
        path.write_bytes(b"x" * (sizes or {}).get(pack.pack, 10))
        os.utime(path, (1000 + (ages or {}).get(pack.pack, 0), 1000 + (ages or {}).get(pack.pack, 0)))
    evicted: list[str] = []

    async def evict_packs(key, names) -> None:
        evicted.extend(names)

    cache = SimpleNamespace(pack_members=lambda key: packs, content_dir=lambda key: tmp_path, evict_packs=evict_packs)
    repos.git = SimpleNamespace(mode="auto", content=cache, key_of=lambda pid: RepoKey("o", "c", str(pid)), stats={})
    repos.git.lease = AsyncMock(return_value=_FakeLease())
    repos.c.data_store_provider = _store({"records": nodes}, fail=fail)
    return repos, evicted


def _node(sha: str, status: str, connector: str | None = None, deleted: bool = False) -> dict:
    return {"externalRevisionId": sha, "indexingStatus": status, "connectorId": connector, "isDeleted": deleted}


async def test_a_pack_holding_a_blob_of_a_queued_record_is_never_evicted(tmp_path) -> None:
    packs = [_Pack(f"pack-{i}", (_sha(i),)) for i in range(1, 9)]
    repos, evicted = _evicting(tmp_path, packs, [_node(_sha(i), "QUEUED", repos_cid()) for i in range(1, 9)])
    await repos._evict_settled_packs(7)
    assert evicted == [], "eight packs, each holding a blob a queued record still needs, are all kept (more than the bound)"


def repos_cid() -> str:
    return _repos().c.connector_id


async def test_nothing_is_evicted_when_the_store_cannot_be_read(tmp_path) -> None:
    packs = [_Pack("pack-1", (_sha(1),))]
    repos, evicted = _evicting(tmp_path, packs, [], fail=True)
    await repos._evict_settled_packs(7)
    assert evicted == []


async def test_only_this_connectors_queued_records_keep_a_pack(tmp_path) -> None:
    packs = [_Pack("pack-1", (_sha(1),))]
    repos, evicted = _evicting(tmp_path, packs, [_node(_sha(1), "QUEUED", "another-connector")])
    await repos._evict_settled_packs(7)
    assert evicted == ["pack-1"], "another connector's queued record does not hold this connector's pack"


async def test_a_superseded_pack_goes_and_the_packs_of_the_most_current_blobs_stay(tmp_path) -> None:
    """The pack of the whole head outranks the small packs of later runs, whatever their age, when more than the bound are held."""
    cid = repos_cid()
    full = _Pack("pack-full", tuple(_sha(i) for i in range(100, 160)))
    small = [_Pack(f"pack-s{i}", (_sha(i),)) for i in range(1, 11)]
    superseded = _Pack("pack-old", (_sha(900),))
    nodes = [_node(sha, "COMPLETED", cid) for pack in (full, *small) for sha in pack.record_ids]
    ages = {"pack-full": 0, **{p.pack: 10 + i for i, p in enumerate(small)}, "pack-old": 5}
    repos, evicted = _evicting(tmp_path, [full, *small, superseded], nodes, ages=ages, sizes={"pack-full": 1000})
    await repos._evict_settled_packs(7)
    assert "pack-old" in evicted, "no record has its blob as content"
    assert "pack-full" not in evicted, "the oldest pack holds the most current blobs: it is the delta base of nearly every edit"
    assert len(evicted) == 1 + (len(small) + 1 - KEEP_SETTLED_PACKS), "the bound of kept packs holds"
    assert "pack-s1" in evicted, "the smallest, oldest of the small packs goes first"


async def test_the_packs_kept_stay_within_the_disk_bound(tmp_path) -> None:
    """Packs of current blobs are kept while together they stay within SETTLED_DISK_FACTOR of the largest pack: the others go."""
    cid = repos_cid()
    full = _Pack("pack-full", tuple(_sha(i) for i in range(100, 160)))
    small = [_Pack(f"pack-s{i}", (_sha(i),)) for i in range(1, 5)]
    nodes = [_node(sha, "COMPLETED", cid) for pack in (full, *small) for sha in pack.record_ids]
    ages = {p.pack: 10 + i for i, p in enumerate(small)}
    sizes = {"pack-full": 1000, **{p.pack: 200 for p in small}}  # 1.5 x 1000 leaves room for two of them beside the full pack
    repos, evicted = _evicting(tmp_path, [full, *small], nodes, ages=ages, sizes=sizes)
    await repos._evict_settled_packs(7)
    assert sorted(evicted) == ["pack-s1", "pack-s2"], f"kept the newest two that fit beside the whole-head pack, not {evicted}"


# --------------------------------------------------------------------------------------------------------------------
# The lease: claimed before the question, held until the git operation (a queued fetch included) has ended
# --------------------------------------------------------------------------------------------------------------------
def _other_account_checks(tmp_path) -> bool:
    """Another account's check of the connector's cache runs now; True when the repository of project 7 is still there after it."""
    from app.connectors.core.base.content_cache import access as cache_access

    cache_access.CacheAccess(tmp_path).check("org1", "conn1", cache_access.access_stamp("another-account", "OAUTH"))
    return (tmp_path / "org1" / "conn1" / "7" / "content.git").exists()


class TestTheLeaseIsHeldWhileGitIsUsed(TestCacheAccess):
    """Deterministic interleavings against the shared cache-access module itself: another account's check runs at the moment the
    connector is between asking and using, and must find the repository in use (and so leave it)."""

    def _leased_repos(self, tmp_path):
        git, key = self._git(tmp_path, "42")
        repos = _repos_for(git.c)
        repos.git = GitLabGit(repos, cache_root=tmp_path)
        repos.git._token = lambda: "tok-1"  # type: ignore[method-assign]
        repos.git._enabled = True
        repos.git.mode = "auto"
        repos.git.remember_path(key, "g/p")
        return repos, key

    async def test_the_claim_is_made_before_the_question_is_asked(self, tmp_path, monkeypatch) -> None:
        from app.connectors.core.base.content_cache import access as cache_access

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)  # filled and settled for account 42
        seen: list[bool] = []
        real_owns = cache_access.CacheAccess.owns

        def owns(self, org, connector, stamp):
            if not seen:  # another account asks while this one is between its first claim and question
                seen.append(_other_account_checks(tmp_path))
            return real_owns(self, org, connector, stamp)

        monkeypatch.setattr(cache_access.CacheAccess, "owns", owns)
        lease = await git.lease(key)
        assert lease is not None
        lease.release()
        assert seen == [True], "another account's check dropped the repository of a claim made after the question"

    async def test_the_listing_holds_the_lease_until_the_project_is_done(self, tmp_path) -> None:
        repos, key = self._leased_repos(tmp_path)
        git = repos.git
        seen: list[bool] = []

        async def refresh(k, path, head, keep=()):
            seen.append(_other_account_checks(tmp_path))  # while the listing is being made
            return SimpleNamespace(key=k)

        git._refresh = refresh  # type: ignore[method-assign]
        opened = await git.open(7, "g/p", "a" * 40)
        assert isinstance(opened, GitReady), opened
        seen.append(_other_account_checks(tmp_path))  # while the run reads the listing
        git.release_held(key)
        seen.append(_other_account_checks(tmp_path))  # the run is done with it
        assert seen == [True, True, False]

    @pytest.mark.parametrize("how", ["returns", "raises", "is cancelled"])
    async def test_a_project_run_gives_the_listing_lease_back_however_it_ends(self, tmp_path, how) -> None:
        repos, key = self._leased_repos(tmp_path)
        git = repos.git

        async def refresh(k, path, head, keep=()):
            return SimpleNamespace(key=k)

        async def project(project_id, project_path, default_branch):
            assert isinstance(await git.open(7, "g/p", "a" * 40), GitReady)
            assert _other_account_checks(tmp_path), "the listing did not hold the repository"
            if how == "raises":
                raise RuntimeError("the walk failed")
            if how == "is cancelled":
                raise asyncio.CancelledError

        git._refresh = refresh  # type: ignore[method-assign]
        repos._run_project_leased = project  # type: ignore[method-assign]
        with contextlib.suppress(RuntimeError, asyncio.CancelledError):
            await repos._run_project(7, "g/p", "main")
        assert not _other_account_checks(tmp_path), f"a project run that {how} kept its listing lease"

    async def test_a_second_open_of_a_project_leaves_the_lease_of_the_first(self, tmp_path) -> None:
        from app.connectors.core.base.content_cache import access as cache_access

        def claims() -> int:
            return cache_access._LEASES.get(str(tmp_path / "org1" / "conn1" / "7"), 0)

        repos, key = self._leased_repos(tmp_path)
        git = repos.git
        failing = False

        async def refresh(k, path, head, keep=()):
            if failing:
                raise RuntimeError("the second listing failed")
            return SimpleNamespace(key=k)

        git._refresh = refresh  # type: ignore[method-assign]
        assert isinstance(await git.open(7, "g/p", "a" * 40), GitReady)
        assert claims() == 1
        failing = True
        with pytest.raises(RuntimeError):
            await git.open(7, "g/p", "b" * 40)
        assert claims() == 1, "a failed second open gave back the lease of the first"
        failing = False
        assert isinstance(await git.open(7, "g/p", "c" * 40), GitReady)
        assert claims() == 2, "a second open replaced the lease of the first"
        git.release_held(key)  # the project is done: every open's lease goes
        assert claims() == 0

    async def test_a_close_while_the_gate_checks_gives_no_lease_and_keeps_no_claim(self, tmp_path, monkeypatch) -> None:
        from app.connectors.core.base.content_cache import access as cache_access

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)
        real_owns = cache_access.CacheAccess.owns

        def owns(self, org, connector, stamp):
            git._closed = True  # close() runs while the gate is between its claim and its answer
            return real_owns(self, org, connector, stamp)

        monkeypatch.setattr(cache_access.CacheAccess, "owns", owns)
        assert await git.lease(key) is None, "a lease was granted after close()"
        assert cache_access._LEASES.get(str(tmp_path / "org1" / "conn1" / "7"), 0) == 0
        monkeypatch.setattr(cache_access.CacheAccess, "owns", real_owns)
        assert await git.lease(key) is None, "a closed instance granted a lease"

    async def test_a_failing_run_start_means_no_git_for_the_run_and_the_next_run_starts_again(self, tmp_path, monkeypatch) -> None:
        from app.connectors.core.base.content_cache import access as cache_access

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)

        def broken() -> None:
            raise OSError("no")

        real = cache_access.CacheAccess.start_run
        monkeypatch.setattr(cache_access.CacheAccess, "start_run", staticmethod(broken))
        git.start_run()  # does not raise
        assert await git.lease(key) is None, "git was used in a run whose start failed"
        monkeypatch.setattr(cache_access.CacheAccess, "start_run", real)
        git.start_run()
        assert await _allowed(git, key)

    async def test_the_content_fetch_holds_the_lease(self, tmp_path) -> None:
        repos, key = self._leased_repos(tmp_path)
        seen: list[bool] = []

        async def get(request):
            seen.append(_other_account_checks(tmp_path))
            return gc.ContentResult()

        repos.content = SimpleNamespace(get=get)  # type: ignore[assignment]
        repos.c.record_sync_point = _SyncPoint()
        await repos._content_step(SimpleNamespace(head_sha="h" * 40), 7, "g/p", {A}, total=1)
        assert seen == [True]
        assert not _other_account_checks(tmp_path), "the lease was not given back after the fetch"

    async def test_the_eviction_holds_the_lease_until_the_packs_are_gone(self, tmp_path) -> None:
        packs = [_Pack("pack-1", (_sha(1),))]
        seen: list[bool] = []
        git_dir = tmp_path / "org1" / "conn1" / "7" / "content.git"
        repos, evicted = _evicting(git_dir, packs, [])
        real = GitLabGit(repos, cache_root=tmp_path)
        real._token = lambda: "tok-1"  # type: ignore[method-assign]
        repos.c.config_service.get_config = AsyncMock(return_value={"auth": {"authType": "OAUTH"}})
        repos.c.data_entities_processor.org_id = "org1"
        repos.c.connector_id = "conn1"
        repos.c._token_account_id = "42"
        _fetched_as(real, tmp_path, "42")
        stub = repos.git.content

        async def evict_packs(k, names) -> None:
            seen.append(_other_account_checks(tmp_path))
            evicted.extend(names)

        stub.evict_packs = evict_packs
        real._content = stub
        real.mode = "auto"
        repos.git = real
        await repos._evict_settled_packs(7)
        assert evicted == ["pack-1"] and seen == [True]
        assert not _other_account_checks(tmp_path)

    async def test_the_index_time_read_holds_the_lease(self, tmp_path) -> None:
        repos, key = self._leased_repos(tmp_path)
        seen: list[bool] = []

        class Cache(_Cache):
            async def read(self, k, path, sha):
                seen.append(_other_account_checks(tmp_path))
                return b"cached"

        repos.content = Cache({A: b"cached"})  # type: ignore[assignment]
        assert await repos._code_from_git(_record(A, size=6), "7") == b"cached"
        assert seen == [True]
        assert not _other_account_checks(tmp_path)

    async def _batcher(self, tmp_path, monkeypatch):
        repos, key = self._leased_repos(tmp_path)
        monkeypatch.setattr(gc, "READ_LINGER_S", 0.0)
        monkeypatch.setattr(gc, "READ_LINGER_MAX_S", 0.0)
        batcher = gc.MissBatcher(SimpleNamespace(git=repos.git))
        return repos, key, batcher

    async def test_a_later_batch_of_the_same_blob_keeps_its_size_when_the_earlier_one_ends(self, tmp_path, monkeypatch) -> None:
        repos, key, batcher = await self._batcher(tmp_path, monkeypatch)
        gate, fetching = asyncio.Event(), asyncio.Event()
        seen: list[dict[str, int]] = []

        async def fetch(k, path, shas, sizes, synced):
            seen.append(dict(sizes))
            if len(seen) == 1:
                fetching.set()
                await gate.wait()
            return set(shas), None

        batcher._fetch = fetch  # type: ignore[method-assign]
        synced = AsyncMock(return_value=("h" * 40, 1))
        first = asyncio.ensure_future(batcher.want(key, "g/p", A, size=7, synced=synced, lease=await repos.git.lease(key)))
        await fetching.wait()
        second = asyncio.ensure_future(batcher.want(key, "g/p", A, size=9, synced=synced, lease=await repos.git.lease(key)))
        for _ in range(5):
            await asyncio.sleep(0)  # the second batch has started and waits for the first one's lock
        gate.set()
        assert await first and await second
        assert seen == [{A: 7}, {A: 9}], "the earlier batch's clean-up took the later batch's size"

    async def test_a_queued_fetch_holds_the_lease_until_its_last_batch_is_fetched(self, tmp_path, monkeypatch) -> None:
        repos, key, batcher = await self._batcher(tmp_path, monkeypatch)
        seen: list[bool] = []

        async def fetch(k, path, shas, sizes, synced):
            seen.append(_other_account_checks(tmp_path))
            return set(shas), None

        batcher._fetch = fetch  # type: ignore[method-assign]
        lease = await repos.git.lease(key)
        assert await batcher.want(key, "g/p", A, size=1, synced=AsyncMock(return_value=("h" * 40, 1)), lease=lease)
        assert seen == [True]
        assert not _other_account_checks(tmp_path), "the lease was not given back when the batch ended"

    async def test_a_queued_fetch_keeps_the_lease_when_its_caller_gives_up(self, tmp_path, monkeypatch) -> None:
        repos, key, batcher = await self._batcher(tmp_path, monkeypatch)
        started, go = asyncio.Event(), asyncio.Event()
        seen: list[bool] = []

        async def fetch(k, path, shas, sizes, synced):
            started.set()
            await go.wait()
            seen.append(_other_account_checks(tmp_path))
            return set(shas), None

        batcher._fetch = fetch  # type: ignore[method-assign]
        lease = await repos.git.lease(key)
        caller = asyncio.ensure_future(batcher.want(key, "g/p", A, size=1, synced=AsyncMock(return_value=("h" * 40, 1)), lease=lease))
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        await asyncio.sleep(0)
        go.set()
        await asyncio.gather(*list(batcher._tasks))
        assert seen == [True], "the batch fetched without a lease once its caller was gone"
        assert not _other_account_checks(tmp_path)

    async def test_a_batch_refused_after_its_caller_gave_up_still_drops_the_copy(self, tmp_path, monkeypatch) -> None:
        """Nobody waits for the answer any more: the batch itself applies the refusal, so a later cache hit cannot serve the bytes."""
        repos, key, batcher = await self._batcher(tmp_path, monkeypatch)
        started, go = asyncio.Event(), asyncio.Event()

        async def fetch(k, path, shas, sizes, synced):
            started.set()
            await go.wait()
            return set(), git_cli.GitFailure("auth", "403")

        batcher._fetch = fetch  # type: ignore[method-assign]
        lease = await repos.git.lease(key)
        caller = asyncio.ensure_future(batcher.want(key, "g/p", A, size=1, synced=AsyncMock(return_value=("h" * 40, 1)), lease=lease))
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        go.set()
        await asyncio.gather(*list(batcher._tasks))
        assert not (tmp_path / "org1" / "conn1" / "7" / "content.git").exists(), "the refused copy outlived a batch nobody waited for"

    async def test_a_cancelled_read_does_not_cancel_another_read_of_the_same_blob(self, tmp_path, monkeypatch) -> None:
        """Two files with the same content wait on one blob: the first read is cancelled while the batch still takes callers, and
        the second still gets the blob."""
        repos, key, batcher = await self._batcher(tmp_path, monkeypatch)
        monkeypatch.setattr(gc, "READ_LINGER_S", 0.05)
        monkeypatch.setattr(gc, "READ_LINGER_MAX_S", 0.2)
        fetched: list[list[str]] = []

        async def fetch(k, path, shas, sizes, synced):
            fetched.append(list(shas))
            return set(shas), None

        batcher._fetch = fetch  # type: ignore[method-assign]
        synced = AsyncMock(return_value=("h" * 40, 1))
        first = asyncio.ensure_future(batcher.want(key, "g/p", A, size=1, synced=synced, lease=await repos.git.lease(key)))
        second = asyncio.ensure_future(batcher.want(key, "g/p", A, size=1, synced=synced, lease=await repos.git.lease(key)))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await second is True
        assert fetched == [[A]]

    async def test_a_caller_that_joins_a_batch_gives_its_own_lease_back(self, tmp_path, monkeypatch) -> None:
        repos, key, batcher = await self._batcher(tmp_path, monkeypatch)
        gate = asyncio.Event()

        async def fetch(k, path, shas, sizes, synced):
            await gate.wait()
            return set(shas), None

        batcher._fetch = fetch  # type: ignore[method-assign]
        monkeypatch.setattr(gc, "READ_LINGER_S", 0.05)
        monkeypatch.setattr(gc, "READ_LINGER_MAX_S", 0.2)
        synced = AsyncMock(return_value=("h" * 40, 1))
        first = asyncio.ensure_future(batcher.want(key, "g/p", A, size=1, synced=synced, lease=await repos.git.lease(key)))
        second = asyncio.ensure_future(batcher.want(key, "g/p", _sha(2), size=1, synced=synced, lease=await repos.git.lease(key)))
        gate.set()
        assert await first and await second
        assert not _other_account_checks(tmp_path), "a lease of a joining caller was never given back"

    async def test_a_refusal_drops_the_copy_even_though_the_run_holds_a_lease_on_it(self, tmp_path) -> None:
        repos, key = self._leased_repos(tmp_path)
        git = repos.git

        async def refresh(k, path, head, keep=()):
            return SimpleNamespace(key=k)

        git._refresh = refresh  # type: ignore[method-assign]
        assert isinstance(await git.open(7, "g/p", "a" * 40), GitReady)
        await git.drop_if_refused(key, git_cli.GitFailure("auth", "403"))
        assert not (tmp_path / "org1" / "conn1" / "7" / "content.git").exists(), "a copy the run itself held was kept"

    async def test_a_new_run_lets_a_repository_that_cannot_be_removed_be_named_again(self, tmp_path, monkeypatch) -> None:
        from app.connectors.core.base.content_cache import access as cache_access

        git, _ = self._git(tmp_path, "42")
        runs: list[int] = []
        monkeypatch.setattr(cache_access.CacheAccess, "start_run", staticmethod(lambda: runs.append(1)))
        git.start_run()
        assert runs == [1]

    async def test_a_queued_fetch_cancelled_before_its_first_step_gives_the_lease_back(self, tmp_path, monkeypatch) -> None:
        repos, key, batcher = await self._batcher(tmp_path, monkeypatch)
        lease = await repos.git.lease(key)
        caller = asyncio.ensure_future(batcher.want(key, "g/p", A, size=1, synced=AsyncMock(return_value=("h" * 40, 1)), lease=lease))
        await asyncio.sleep(0)  # the caller has handed the lease to the batch and started its task, which has not run yet
        tasks = list(batcher._tasks)
        assert tasks
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        assert not _other_account_checks(tmp_path), "a drain cancelled before it started kept the repository busy"


class TestARefusedGateLeavesNothingClaimed(TestCacheAccess):
    """The gate turns a caller away (another check running, a live process using the repository, another account in charge) and gives
    its claim back: the repository is not left busy for this process."""

    @staticmethod
    def _claims_held(tmp_path) -> int:
        from app.connectors.core.base.content_cache import access as cache_access

        return cache_access._LEASES.get(str(tmp_path / "org1" / "conn1" / "7"), 0)

    async def test_a_check_running_elsewhere_means_no_git(self, tmp_path) -> None:
        import fcntl

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)  # settled for account 42
        git.c._token_account_id = "43"  # not the account of the state: the check is needed
        with open(tmp_path / "org1" / "conn1" / ".access.lock", "w") as other_check:  # another check of the connector is running
            fcntl.flock(other_check, fcntl.LOCK_EX)
            assert await git.lease(key) is None
        assert self._held(tmp_path), "a contended check dropped the cache"
        assert self._claims_held(tmp_path) == 0, "the refused gate kept its claim"

    async def test_a_contended_answer_is_refused_even_for_the_state_of_this_account(self, tmp_path, monkeypatch) -> None:
        from app.connectors.core.base.content_cache.access import (
            AccessCheck,
            CacheAccess,
        )

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)
        monkeypatch.setattr(CacheAccess, "owns", lambda self, org, connector, stamp: False)
        monkeypatch.setattr(CacheAccess, "check", lambda self, org, connector, stamp: AccessCheck(False, contended=True))
        assert await git.lease(key) is None
        assert self._claims_held(tmp_path) == 0

    async def test_a_repository_in_use_by_another_process_means_no_git_and_no_claim_kept(self, tmp_path, monkeypatch) -> None:
        from app.connectors.core.base.content_cache import access as cache_access
        from app.connectors.core.base.content_cache.access import (
            AccessCheck,
            CacheAccess,
        )

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)
        monkeypatch.setattr(CacheAccess, "owns", lambda self, org, connector, stamp: False)
        monkeypatch.setattr(CacheAccess, "check", lambda self, org, connector, stamp: AccessCheck(False, frozenset({cache_access.layout.repo_dir(tmp_path, key).name})))
        assert await git.lease(key) is None
        assert self._claims_held(tmp_path) == 0

    async def test_another_account_taking_over_after_the_check_means_no_git_and_no_claim_kept(self, tmp_path, monkeypatch) -> None:
        from app.connectors.core.base.content_cache.access import CacheAccess

        git, key = self._git(tmp_path, "42")
        assert await _allowed(git, key)
        monkeypatch.setattr(CacheAccess, "owns", lambda self, org, connector, stamp: False)
        monkeypatch.setattr(CacheAccess, "current", lambda self, org, connector, stamp: False)
        assert await git.lease(key) is None
        assert self._claims_held(tmp_path) == 0


async def test_index_reads_keep_a_bounded_number_of_git_processes(tmp_path) -> None:
    """One object server per repository read: past the bound the oldest stop (the one just read stays), whatever the number of projects."""
    from app.connectors.core.base.content_cache.content_fetch import ContentCache

    cache = ContentCache(tmp_path, lambda _r: None)
    stopped: list[RepoKey] = []

    async def restart(key: RepoKey) -> None:
        cache._servers.pop(key, None)
        stopped.append(key)

    cache.restart_server = restart  # type: ignore[method-assign]
    keys = [RepoKey("org-1", "conn", str(i)) for i in range(12)]
    for key in keys:
        cache._servers[key] = object()  # type: ignore[assignment]
    await cache.trim_servers(8, keep=keys[0])
    assert stopped == keys[1:5] and len(cache._servers) == 8 and keys[0] in cache._servers


class _DiffSession:
    """A git session at ``head_sha`` whose difference between any two commits is one added file with blob ``B``."""

    def __init__(self, head_sha: str) -> None:
        self.head_sha = head_sha

    def has_commit(self, sha: str) -> bool:
        return True

    async def diff(self, from_sha: str, to_sha: str):
        from app.connectors.sources.github_teams.git_source import DiffEntry

        yield DiffEntry(b"A", 0, 0o100644, "0" * 40, B, b"new.py")


@pytest.mark.parametrize(("to_sha", "sized"), [(C, True), (D, False)])
async def test_a_move_to_an_older_commit_than_the_head_sizes_nothing(to_sha: str, sized: bool) -> None:
    """The content step fetches the head: a replayed move to an older commit would read its own blobs as over the limit."""
    repos = _repos()
    repos._content_step = AsyncMock()  # type: ignore[method-assign]
    repos._upsert_code_files_by_paths = AsyncMock(return_value=True)  # type: ignore[method-assign]
    assert await repos._sync_repo_incremental_git(_DiffSession(C), 7, "g/p", A, to_sha, within=lambda p: True)  # type: ignore[arg-type]
    assert repos._content_step.await_count == (1 if sized else 0)
    repos._upsert_code_files_by_paths.assert_awaited_once()
