"""Tests for app.sandbox.artifact_cleanup."""

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.sandbox.artifact_cleanup import (
    _cleanup_temp_directories,
    _get_interval_seconds,
    _get_ttl_seconds,
    reconcile_pending_artifacts,
    start_cleanup_task,
    stop_cleanup_task,
)
from app.sandbox.roots import BROKER, sandbox_root
from app.services.artifact_registry.versioning import PENDING_RECONCILE_REASON
from tests.support.eventually import until
from tests.support.settle import settle


class TestConfig:
    def test_default_ttl(self, monkeypatch):
        monkeypatch.delenv("ARTIFACT_TEMP_TTL_HOURS", raising=False)
        assert _get_ttl_seconds() == 3600  # 1 hour

    def test_custom_ttl(self, monkeypatch):
        monkeypatch.setenv("ARTIFACT_TEMP_TTL_HOURS", "2")
        assert _get_ttl_seconds() == 7200

    def test_fractional_ttl(self, monkeypatch):
        monkeypatch.setenv("ARTIFACT_TEMP_TTL_HOURS", "0.5")
        assert _get_ttl_seconds() == 1800

    def test_default_interval(self, monkeypatch):
        monkeypatch.delenv("ARTIFACT_CLEANUP_INTERVAL_MINUTES", raising=False)
        assert _get_interval_seconds() == 1800  # 30 min

    def test_custom_interval(self, monkeypatch):
        monkeypatch.setenv("ARTIFACT_CLEANUP_INTERVAL_MINUTES", "10")
        assert _get_interval_seconds() == 600


class TestConfigInvalidEnv:
    """Tests for invalid env variable handling."""

    def test_invalid_ttl_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("ARTIFACT_TEMP_TTL_HOURS", "not_a_number")
        assert _get_ttl_seconds() == 3600  # default 1 hour

    def test_invalid_interval_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("ARTIFACT_CLEANUP_INTERVAL_MINUTES", "abc")
        assert _get_interval_seconds() == 1800  # default 30 min

    def test_empty_string_ttl_falls_back(self, monkeypatch):
        monkeypatch.setenv("ARTIFACT_TEMP_TTL_HOURS", "")
        assert _get_ttl_seconds() == 3600

    def test_empty_string_interval_falls_back(self, monkeypatch):
        monkeypatch.setenv("ARTIFACT_CLEANUP_INTERVAL_MINUTES", "")
        assert _get_interval_seconds() == 1800


class TestCleanupTempDirectories:
    def test_nonexistent_root(self):
        removed = _cleanup_temp_directories("/nonexistent/path", 3600)
        assert removed == 0

    def test_empty_directory(self, tmp_path):
        removed = _cleanup_temp_directories(str(tmp_path), 3600)
        assert removed == 0

    def test_removes_old_dirs(self, tmp_path):
        old_dir = tmp_path / "old-exec"
        old_dir.mkdir()
        (old_dir / "file.txt").write_text("data")
        # Set mtime to 2 hours ago
        old_time = time.time() - 7200
        os.utime(str(old_dir), (old_time, old_time))

        removed = _cleanup_temp_directories(str(tmp_path), 3600)
        assert removed == 1
        assert not old_dir.exists()

    def test_keeps_recent_dirs(self, tmp_path):
        recent_dir = tmp_path / "recent-exec"
        recent_dir.mkdir()
        (recent_dir / "file.txt").write_text("data")

        removed = _cleanup_temp_directories(str(tmp_path), 3600)
        assert removed == 0
        assert recent_dir.exists()

    def test_ignores_files(self, tmp_path):
        (tmp_path / "stray_file.txt").write_text("data")
        old_time = time.time() - 7200
        os.utime(str(tmp_path / "stray_file.txt"), (old_time, old_time))

        removed = _cleanup_temp_directories(str(tmp_path), 3600)
        assert removed == 0

    def test_mixed_old_and_recent(self, tmp_path):
        old_dir = tmp_path / "old"
        old_dir.mkdir()
        old_time = time.time() - 7200
        os.utime(str(old_dir), (old_time, old_time))

        recent_dir = tmp_path / "recent"
        recent_dir.mkdir()

        removed = _cleanup_temp_directories(str(tmp_path), 3600)
        assert removed == 1
        assert not old_dir.exists()
        assert recent_dir.exists()


class TestCleanupEntryStatError:
    def test_skips_entry_when_stat_raises(self, tmp_path):
        """If os.scandir yields an entry whose stat() fails, the cleanup loop
        must move on without crashing."""
        good_old = tmp_path / "good_old"
        good_old.mkdir()
        old_time = time.time() - 7200
        os.utime(str(good_old), (old_time, old_time))

        bad_dir = tmp_path / "bad_dir"
        bad_dir.mkdir()

        real_scandir = os.scandir
        root = str(tmp_path)

        class _BrokenStatEntry:
            def __init__(self, entry):
                self._entry = entry
                self.path = entry.path
                self.name = entry.name

            def is_dir(self):
                return self._entry.is_dir()

            def stat(self):
                raise OSError("perm denied")

        def _wrapped_scandir(path):
            # Only intercept the top-level cleanup scan; defer to the real
            # os.scandir for everything else (including the fd-based calls
            # made by shutil.rmtree).
            if isinstance(path, str) and os.path.realpath(path) == os.path.realpath(root):
                return [
                    _BrokenStatEntry(e) if e.name == "bad_dir" else e
                    for e in real_scandir(path)
                ]
            return real_scandir(path)

        with patch("app.sandbox.artifact_cleanup.os.scandir", _wrapped_scandir):
            # Should not raise; only the good_old dir is removed.
            removed = _cleanup_temp_directories(root, 3600)

        assert removed == 1
        assert not good_old.exists()
        assert bad_dir.exists()


class TestCleanupLoop:
    """Cover the _cleanup_loop coroutine, including the docker-executor
    ImportError swallow branch."""

    @pytest.mark.asyncio
    async def test_loop_runs_one_tick_and_cancels(self, monkeypatch):
        import app.sandbox.artifact_cleanup as mod

        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 0)
        monkeypatch.setattr(mod, "_get_ttl_seconds", lambda: 0)

        call_roots: list[str] = []
        tick_event = asyncio.Event()

        def _fake_cleanup(root, ttl):
            call_roots.append(root)
            tick_event.set()
            return 2  # exercises the "total_removed > 0" log branch

        monkeypatch.setattr(mod, "_cleanup_temp_directories", _fake_cleanup)

        task = mod.start_cleanup_task()
        try:
            await settle(tick_event.wait())
        finally:
            mod.stop_cleanup_task()
            # give the task loop a chance to observe the cancellation
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass

        # The local sandbox root must always be visited; the docker root is
        # included when its module imports cleanly.
        assert any("pipeshub_sandbox" in root for root in call_roots)

    @pytest.mark.asyncio
    async def test_cleanup_2_the_loop_sweeps_the_broker_work_root(self, monkeypatch) -> None:
        """CLEANUP-2: a broker run's files (its output, kept for the upload) are swept like the other executors'."""
        import app.sandbox.artifact_cleanup as mod
        broker_root = sandbox_root(BROKER)

        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 0)
        monkeypatch.setattr(mod, "_get_ttl_seconds", lambda: 0)
        roots: list[str] = []
        swept = asyncio.Event()

        def _fake_cleanup(root: str, ttl: int) -> int:
            roots.append(root)
            if root == broker_root:
                swept.set()
            return 0

        monkeypatch.setattr(mod, "_cleanup_temp_directories", _fake_cleanup)
        task = mod.start_cleanup_task()
        try:
            await settle(swept.wait())
        finally:
            mod.stop_cleanup_task()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(task, timeout=1.0)
        assert broker_root in roots

    @pytest.mark.asyncio
    async def test_loop_swallows_docker_import_error(self, monkeypatch):
        """If ``from app.sandbox.docker_executor import _sandbox_root`` raises
        ImportError, the loop must swallow it and keep running."""
        import app.sandbox.artifact_cleanup as mod

        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 0)
        monkeypatch.setattr(mod, "_get_ttl_seconds", lambda: 0)

        local_calls: list[str] = []
        tick_event = asyncio.Event()

        def _fake_cleanup(root, ttl):
            local_calls.append(root)
            tick_event.set()
            return 0

        monkeypatch.setattr(mod, "_cleanup_temp_directories", _fake_cleanup)

        real_import = __import__

        def _patched_import(name, globals=None, locals=None, fromlist=(), level=0):
            # Only raise for the *docker_executor* import the loop does.
            # Do NOT pop the module from sys.modules -- doing so would leave
            # test_docker_executor.py holding a reference to a stale module
            # object and break its monkeypatching of _sandbox_root.
            if name == "app.sandbox.docker_executor" and fromlist and "_sandbox_root" in fromlist:
                raise ImportError("no docker")
            return real_import(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", side_effect=_patched_import):
            task = mod.start_cleanup_task()
            try:
                await settle(tick_event.wait())
            finally:
                mod.stop_cleanup_task()
                try:
                    await asyncio.wait_for(task, timeout=1.0)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass

        assert len(local_calls) >= 1

    @pytest.mark.asyncio
    async def test_first_sweep_runs_before_sleep(self, monkeypatch) -> None:
        """A restarted process clears what the previous one left without waiting an interval."""
        import app.sandbox.artifact_cleanup as mod

        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 3600)
        order: list[str] = []
        slept = asyncio.Event()

        def _sweep(ttl: int) -> int:
            order.append("sweep")
            return 0

        async def _sleep(seconds: float) -> None:
            order.append(f"sleep {seconds}")
            slept.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(mod, "_sweep_roots", _sweep)
        monkeypatch.setattr(mod, "asyncio", SimpleNamespace(sleep=_sleep, CancelledError=asyncio.CancelledError))
        task = asyncio.get_running_loop().create_task(mod._cleanup_loop())
        try:
            await settle(slept.wait())
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        assert order == ["sweep", "sleep 3600"]

    @pytest.mark.asyncio
    async def test_a_failed_pass_waits_an_interval_before_the_next(self, monkeypatch) -> None:
        import app.sandbox.artifact_cleanup as mod

        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 3600)
        slept = asyncio.Event()

        async def _sleep(seconds: float) -> None:
            slept.set()
            await asyncio.Event().wait()

        def _sweep(ttl: int) -> int:
            raise OSError("disk")

        monkeypatch.setattr(mod, "_sweep_roots", _sweep)
        monkeypatch.setattr(mod, "asyncio", SimpleNamespace(sleep=_sleep, CancelledError=asyncio.CancelledError))
        task = asyncio.get_running_loop().create_task(mod._cleanup_loop())
        try:
            await settle(slept.wait())
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


class TestSweepRoots:
    def test_sweep_removes_only_old_dirs(self, tmp_path, monkeypatch) -> None:
        import app.sandbox.artifact_cleanup as mod
        import app.sandbox.docker_executor as docker
        import app.sandbox.local_executor as local

        old_time = time.time() - 7200
        dirs = {}
        for kind in ("local", "docker", "broker"):
            root = tmp_path / kind
            (root / "old").mkdir(parents=True)
            (root / "new").mkdir()
            os.utime(str(root / "old"), (old_time, old_time))
            dirs[kind] = root
        monkeypatch.setattr(local, "_sandbox_root", lambda: str(dirs["local"]))
        monkeypatch.setattr(docker, "_sandbox_root", lambda: str(dirs["docker"]))
        monkeypatch.setattr(mod.roots, "sandbox_root", lambda _kind: str(dirs["broker"]))

        assert mod._sweep_roots(3600) == 3
        for root in dirs.values():
            assert not (root / "old").exists()
            assert (root / "new").exists()


class TestStartStopCleanupTask:
    @pytest.fixture(autouse=True)
    def _no_real_sweep(self, monkeypatch) -> None:
        import app.sandbox.artifact_cleanup as mod
        monkeypatch.setattr(mod, "_sweep_roots", lambda ttl: 0)

    @pytest.mark.asyncio
    async def test_start_returns_task(self, monkeypatch):
        # Keep the real loop from churning in tests: slow interval.
        import app.sandbox.artifact_cleanup as mod
        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 3600)
        task = start_cleanup_task()
        assert isinstance(task, asyncio.Task)
        assert not task.done()
        stop_cleanup_task()
        await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_idempotent_start(self, monkeypatch):
        import app.sandbox.artifact_cleanup as mod
        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 3600)
        t1 = start_cleanup_task()
        t2 = start_cleanup_task()
        assert t1 is t2
        stop_cleanup_task()
        await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_stop_cancels(self, monkeypatch):
        import app.sandbox.artifact_cleanup as mod
        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 3600)
        task = start_cleanup_task()
        stop_cleanup_task()
        await asyncio.sleep(0.05)
        assert task.done() or task.cancelled()

    def test_stop_when_no_task_is_noop(self):
        """Calling stop when no task is running must not raise."""
        stop_cleanup_task()
        stop_cleanup_task()  # idempotent


def _make_graph_provider(**overrides):
    gp = AsyncMock()
    gp.get_documents_paginated = AsyncMock(return_value=[])
    gp.get_document = AsyncMock(return_value=None)
    gp.update_node = AsyncMock()
    for k, v in overrides.items():
        setattr(gp, k, v)
    return gp


def _make_blob_store(**overrides):
    bs = AsyncMock()
    bs.get_document_version_history = AsyncMock(return_value=None)
    bs.config_service = AsyncMock()
    for k, v in overrides.items():
        setattr(bs, k, v)
    return bs


_PENDING_RECORD = {
    "_key": "art-1",
    "externalRecordId": "doc-1",
    "orgId": "org-1",
    "version": 2,
    "updatedAtTimestamp": 1700000000,
}

_ARTIFACT_DOC = {
    "_key": "art-1",
    "versions": "[]",
}


def _reads(records: list[dict], artifact: dict | None) -> AsyncMock:
    """``get_document`` answering each of ``records`` by key as still marked, and ``artifact`` for any artifact."""
    by_key = {r.get("_key") or r.get("id"): {**r, "reason": PENDING_RECONCILE_REASON} for r in records}

    async def get_document(key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        return by_key.get(key) if collection == "records" else artifact
    return AsyncMock(side_effect=get_document)


class TestReconcilePendingArtifacts:

    @pytest.mark.asyncio
    async def test_no_pending_records(self):
        gp = _make_graph_provider()
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 0
        gp.get_documents_paginated.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_query_exception_returns_zero(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(side_effect=RuntimeError("db down")),
        )
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 0

    @pytest.mark.asyncio
    async def test_malformed_record_missing_key(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[
                {"externalRecordId": "doc-1", "orgId": "org-1"},
            ]),
        )
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 0
        gp.get_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_malformed_record_missing_external_id(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[
                {"_key": "art-1", "orgId": "org-1"},
            ]),
        )
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 0

    @pytest.mark.asyncio
    async def test_the_read_is_filtered_to_the_org_it_runs_for(self):
        """ArangoDB and Neo4j add only the filters they are given: without the org, each org's pass reads every org's markers."""
        from app.services.artifact_registry.versioning import PENDING_RECONCILE_REASON

        gp = _make_graph_provider()
        await reconcile_pending_artifacts(gp, _make_blob_store(), "org-1")
        assert gp.get_documents_paginated.call_args.kwargs["filters"] == {"reason": PENDING_RECONCILE_REASON, "orgId": "org-1"}

    @pytest.mark.asyncio
    async def test_no_artifact_doc_clears_stale_marker(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[_PENDING_RECORD]),
            get_document=_reads([_PENDING_RECORD], None),
        )
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 0
        gp.update_node.assert_awaited_once()
        call_args = gp.update_node.call_args
        assert call_args[0][0] == "art-1"
        assert call_args[0][2] == {"reason": None}

    @pytest.mark.asyncio
    async def test_a_failed_artifact_read_keeps_the_marker(self) -> None:
        """An outage is not an absence: only a read that answers "no such artifact" clears the marker."""
        async def get_document(key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
            """Answers nothing for a failed artifact read it is not asked to raise for, as the providers do."""
            if collection == "records":
                return {**_PENDING_RECORD, "reason": PENDING_RECONCILE_REASON}
            if raise_on_error:
                raise RuntimeError("graph down")
            return None
        gp = _make_graph_provider(get_documents_paginated=AsyncMock(return_value=[_PENDING_RECORD]), get_document=get_document)

        assert await reconcile_pending_artifacts(gp, _make_blob_store(), "org-1") == 0
        gp.update_node.assert_not_awaited()
        gp.update_node_fields_if_match.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_version_history_skips(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[_PENDING_RECORD]),
            get_document=_reads([_PENDING_RECORD], _ARTIFACT_DOC),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=None),
        )
        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 0
        gp.update_node.assert_not_awaited()
        gp.update_node_fields_if_match.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new_callable=AsyncMock)
    @patch("app.services.artifact_registry.versioning.compute_content_hash")
    async def test_happy_path(self, mock_hash, mock_fetch):
        mock_fetch.return_value = b"file-content"
        mock_hash.return_value = "abc123hash"

        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[_PENDING_RECORD]),
            get_document=_reads([_PENDING_RECORD], _ARTIFACT_DOC),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=[
                {"version": 1}, {"version": 2},
            ]),
        )

        result = await reconcile_pending_artifacts(gp, bs, "org-1")

        assert result == 1
        gp.update_node.assert_not_awaited()     # both writes hold only while nothing moved since they were read
        assert gp.update_node_fields_if_match.await_count == 2

        artifacts_call = gp.update_node_fields_if_match.call_args_list[0]
        assert artifacts_call[0][:2] == ("art-1", "artifacts")
        assert artifacts_call[0][2]["contentHash"] == "abc123hash"
        assert artifacts_call[0][2]["sizeInBytes"] == len(b"file-content")
        assert artifacts_call[0][3] == {"contentHash": None, "versions": "[]"}

        records_call = gp.update_node_fields_if_match.call_args_list[1]
        assert records_call[0][:2] == ("art-1", "records")
        assert records_call[0][2]["version"] == 2       # the marker carries the version the failed bump was making
        assert records_call[0][2]["reason"] is None
        assert records_call[0][2]["isLatestVersion"] is True
        assert records_call[0][3] == {"version": 2, "reason": PENDING_RECONCILE_REASON}

    @pytest.mark.asyncio
    @patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new_callable=AsyncMock)
    @patch("app.services.artifact_registry.versioning.compute_content_hash")
    async def test_record_uses_id_fallback_when_no_key(self, mock_hash, mock_fetch):
        mock_fetch.return_value = b"data"
        mock_hash.return_value = "h"

        record = {
            "id": "art-2",
            "externalRecordId": "doc-2",
            "orgId": "org-2",
            "version": 1,
            "updatedAtTimestamp": 1700000000,
        }
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[record]),
            get_document=_reads([record], {"_key": "art-2", "versions": "[]"}),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=[{"version": 1}]),
        )

        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 1

    @pytest.mark.asyncio
    @patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new_callable=AsyncMock)
    @patch("app.services.artifact_registry.versioning.compute_content_hash")
    async def test_exception_on_one_record_continues_to_next(self, mock_hash, mock_fetch):
        mock_fetch.side_effect = [RuntimeError("blob fail"), b"ok"]
        mock_hash.return_value = "h"

        r1 = {**_PENDING_RECORD, "_key": "art-1"}
        r2 = {**_PENDING_RECORD, "_key": "art-2", "externalRecordId": "doc-2"}
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[r1, r2]),
            get_document=_reads([r1, r2], _ARTIFACT_DOC),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=[{"version": 1}]),
        )

        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 1

    @pytest.mark.asyncio
    @patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new_callable=AsyncMock)
    @patch("app.services.artifact_registry.versioning.compute_content_hash")
    async def test_version_defaults_to_one_when_missing(self, mock_hash, mock_fetch):
        mock_fetch.return_value = b"data"
        mock_hash.return_value = "h"

        record_no_version = {
            "_key": "art-1",
            "externalRecordId": "doc-1",
            "orgId": "org-1",
            "updatedAtTimestamp": 1700000000,
        }
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[record_no_version]),
            get_document=_reads([record_no_version], _ARTIFACT_DOC),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=[{"version": 1}]),
        )

        result = await reconcile_pending_artifacts(gp, bs, "org-1")
        assert result == 1
        records_call = gp.update_node_fields_if_match.call_args_list[1]
        assert records_call[0][2]["version"] == 2


class _OrgBoundGraph:
    """A graph that answers an org's reads only under that org's context, as PostgreSQL does (row security)."""

    def __init__(self, org_id: str) -> None:
        self.org_id = org_id
        self.records = {"art-1": {**_PENDING_RECORD, "orgId": org_id, "reason": "PENDING_RECONCILE"}}
        self.artifacts = {"art-1": dict(_ARTIFACT_DOC)}
        self.org_lists = 0

    def _bound(self) -> str:
        from app.core.org_context import current_org_id

        org = current_org_id()      # raises without an org context, as the PostgreSQL store does
        assert org == self.org_id
        return org

    async def get_all_orgs(self, active: bool = True, **_: object) -> list[dict]:
        self.org_lists += 1
        return [{"_key": self.org_id}]

    async def get_documents_paginated(self, collection: str, skip: int = 0, limit: int = 0, filters: dict | None = None,
                                      **_: object) -> list[dict]:
        self._bound()
        return [dict(r) for r in self.records.values() if all(r.get(k) == v for k, v in (filters or {}).items())]

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        self._bound()
        docs = self.records if collection == "records" else self.artifacts
        return dict(docs[key]) if key in docs else None

    async def update_node(self, key: str, collection: str, updates: dict) -> None:
        self._bound()
        (self.records if collection == "records" else self.artifacts)[key].update(updates)

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict) -> bool:
        self._bound()
        doc = (self.records if collection == "records" else self.artifacts)[key]
        if any(doc.get(f) != v for f, v in expected.items()):
            return False
        doc.update(updates)
        return True


class TestTheLoopRepairsPendingArtifacts:
    """CLEANUP-2: a record left PENDING_RECONCILE by a version bump is repaired by the cleanup loop itself, read under its org."""

    @pytest.mark.asyncio
    async def test_a_pending_record_is_reconciled_by_one_pass_without_an_error(self, monkeypatch, caplog) -> None:
        import app.sandbox.artifact_cleanup as mod
        from app.services.artifact_registry.versioning import PENDING_RECONCILE_REASON

        monkeypatch.setattr(mod, "_sweep_roots", lambda ttl: 0)
        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 3600)
        content = b"new bytes"
        monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", AsyncMock(return_value=content))
        graph = _OrgBoundGraph("org-1")
        graph.records["art-1"]["reason"] = PENDING_RECONCILE_REASON
        blob_store = _make_blob_store(get_document_version_history=AsyncMock(return_value=[{"version": 0}, {"version": 1}]))
        caplog.set_level(logging.INFO, logger=mod.logger.name)

        def errors() -> list[logging.LogRecord]:
            return [r for r in caplog.records if r.name == mod.logger.name and r.levelno >= logging.ERROR]

        task = mod.start_cleanup_task(graph, blob_store)
        try:
            assert await until(lambda: graph.records["art-1"].get("reason") is None or bool(errors()) or task.done())
        finally:
            mod.stop_cleanup_task()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        assert [r.getMessage() for r in errors()] == []
        assert graph.records["art-1"]["reason"] is None
        assert graph.records["art-1"]["version"] == _PENDING_RECORD["version"]
        assert graph.artifacts["art-1"]["sizeInBytes"] == len(content)
        assert graph.org_lists == 1

    @pytest.mark.asyncio
    async def test_the_loop_does_not_run_under_the_org_of_its_caller(self, monkeypatch) -> None:
        """The task starts detached: work started from inside a request never serves every later pass as that org."""
        import app.sandbox.artifact_cleanup as mod
        from app.core.org_context import (
            MissingOrgContext,
            OrgContext,
            bind,
            current_or_system,
        )

        seen: list[str] = []

        def sweep(ttl: int) -> int:
            try:
                seen.append(current_or_system().kind)
            except MissingOrgContext:
                seen.append("none")
            return 0

        monkeypatch.setattr(mod, "_sweep_roots", sweep)
        monkeypatch.setattr(mod, "_get_interval_seconds", lambda: 3600)
        with bind(OrgContext("org-1", "user-1", "user", "jwt", "r-1")):
            task = mod.start_cleanup_task()
        try:
            assert await until(lambda: bool(seen))
        finally:
            mod.stop_cleanup_task()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        assert seen == ["none"]


class TestTheRepairCompletesTheBumpThatFailed:
    """Every state ``VersionManager.add_version`` can leave after its blob write is repaired to the version that bump was
    making, never one more; and a repair cut short and run again changes nothing further."""

    ORG = "org-1"

    async def _bumps(self, monkeypatch, *, complete: int, fail_on: str | None = None) -> tuple[object, object, str]:
        """An artifact bumped ``complete`` times, then once more with the first ``fail_on`` graph write failing."""
        from app.models.entities import ArtifactType
        from app.services.artifact_registry.access import AccessPolicy
        from app.services.artifact_registry.models import Actor
        from app.services.artifact_registry.versioning import (
            PENDING_VERSION_RUN_KEY,
            VersionManager,
            VersionSyncError,
        )
        from tests.unit.services.artifact_registry.fakes import (
            FakeBlobStore,
            FakeGraphProvider,
        )

        graph, blob = FakeGraphProvider(), FakeBlobStore()
        graph.add_user("user-1")
        manager = VersionManager(graph, blob, AccessPolicy(graph))
        def actor(run_id: str) -> Actor:
            return Actor(org_id=self.ORG, user_id="user-1", run_id=run_id)
        created = await manager.create(actor=actor("run-create"), name="r.txt", artifact_type=ArtifactType.OTHER,
                                       mime_type="text/plain", content=b"v1", conversation_id="conv-1")
        for n in range(complete):
            await manager.add_version(actor=actor(f"run-v{n + 2}"), artifact_id=created.artifact_id, content=f"v{n + 2}".encode())
        if fail_on is not None:
            with self._failing(graph, fail_on):
                with pytest.raises(VersionSyncError):
                    await manager.add_version(actor=actor("run-bump"), artifact_id=created.artifact_id, content=b"bumped",
                                              mime_type="text/markdown")
            # As the next release's marker writes it (this one only reads it: test_record_rollback_safety).
            graph.nodes["records"][created.artifact_id][PENDING_VERSION_RUN_KEY] = "run-bump"

        async def fetch(*, org_id: str, config_service: object, storage_document_id: str) -> bytes:
            return blob.documents[storage_document_id]["content"]
        monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", fetch)
        return graph, blob, created.artifact_id

    @staticmethod
    @contextlib.contextmanager
    def _failing(graph, *collections: str) -> Iterator[None]:
        """The next write to each of ``collections`` in turn, plain or conditional, raises; every other write goes through."""
        real, real_if = graph.update_node, graph.update_node_fields_if_match
        failing = list(collections)

        def fail(coll: str) -> None:
            if failing and coll == failing[0]:
                failing.pop(0)
                raise RuntimeError("graph write failed")

        async def update_node(doc_id: str, coll: str, updates: dict) -> bool:
            fail(coll)
            return await real(doc_id, coll, updates)

        async def update_node_fields_if_match(doc_id: str, coll: str, updates: dict, expected: dict, **kw: object) -> bool:
            fail(coll)
            return await real_if(doc_id, coll, updates, expected, **kw)
        graph.update_node, graph.update_node_fields_if_match = update_node, update_node_fields_if_match
        try:
            yield
        finally:
            graph.update_node, graph.update_node_fields_if_match = real, real_if

    @staticmethod
    def _versions(graph, artifact_id: str) -> list[dict]:
        from app.models.entities import deserialize_artifact_versions

        return deserialize_artifact_versions(graph.nodes["artifacts"][artifact_id].get("versions"))

    async def _assert_repaired_to(self, graph, blob, artifact_id: str, version: int, *, carried: bool = True) -> None:
        """``carried``: the marker named the bump's run and type, so its version entry does too (and ``artifact_version_writer``
        names the run, which erasure matches); a marker that did not carry them leaves both unknown."""
        from app.models.entities import (
            ARTIFACT_VERSION_RUN_KEY,
            artifact_version_writer,
        )
        from app.services.artifact_registry.versioning import (
            PENDING_VERSION_RUN_KEY,
            compute_content_hash,
        )

        record = graph.nodes["records"][artifact_id]
        assert record.get("reason") is None
        assert record.get(PENDING_VERSION_RUN_KEY) is None        # cleared with the marker
        assert record["version"] == version
        (entry,) = [e for e in self._versions(graph, artifact_id) if e["registryVersion"] == version]
        writer = artifact_version_writer(graph.nodes["artifacts"][artifact_id], version)
        if carried:
            assert (entry[ARTIFACT_VERSION_RUN_KEY], entry["mimeType"]) == ("run-bump", "text/markdown")
            assert writer is not None and writer.run_id == "run-bump"
            assert graph.nodes["artifacts"][artifact_id]["mimeType"] == "text/markdown"
        else:
            assert ARTIFACT_VERSION_RUN_KEY not in entry and "mimeType" not in entry
            assert writer is None
        stored = {e["registryVersion"]: e["storageVersion"] for e in self._versions(graph, artifact_id)}
        history = blob.documents[record["externalRecordId"]]["version_history"]
        assert history[stored[version]] == b"bumped"
        assert graph.nodes["artifacts"][artifact_id]["contentHash"] == compute_content_hash(b"bumped")
        if version > 2:     # the version before keeps its own bytes
            assert history[stored[version - 1]] == f"v{version - 1}".encode()

    @pytest.mark.parametrize("complete", [0, 1])
    @pytest.mark.parametrize("fail_on", ["records", "artifacts"])
    async def test_a_bump_whose_graph_write_failed_is_completed_at_its_own_version(self, monkeypatch, complete, fail_on) -> None:
        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=complete, fail_on=fail_on)
        assert graph.nodes["records"][artifact_id]["version"] == complete + 2       # the marker carries the bump

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1
        await self._assert_repaired_to(graph, blob, artifact_id, complete + 2)

    async def test_a_completed_bump_does_not_keep_the_old_bytes_checksum(self, monkeypatch) -> None:
        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1, fail_on="records")
        graph.nodes["records"][artifact_id]["md5Checksum"] = "of-the-old-bytes"

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1
        assert graph.nodes["records"][artifact_id].get("md5Checksum") is None

    async def test_a_repair_cut_short_after_the_artifact_write_is_completed_by_the_next_pass(self, monkeypatch) -> None:
        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1, fail_on="artifacts")
        with self._failing(graph, "records"):
            assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 0
        assert graph.nodes["records"][artifact_id]["reason"] is not None

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1
        await self._assert_repaired_to(graph, blob, artifact_id, 3)
        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 0       # nothing left, nothing changed
        await self._assert_repaired_to(graph, blob, artifact_id, 3)

    @pytest.mark.parametrize("complete", [0, 1])
    async def test_a_marker_that_does_not_carry_the_bump_still_gets_one_version(self, monkeypatch, complete) -> None:
        """A marker written before it carried the bump: the record still shows the last version that was completed."""
        from app.services.artifact_registry.versioning import PENDING_RECONCILE_REASON

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=complete)
        record = graph.nodes["records"][artifact_id]
        await blob.upload_artifact_version(org_id=self.ORG, document_id=record["externalRecordId"], file_name="r.txt",
                                           file_bytes=b"bumped", content_type="text/plain")
        record["reason"] = PENDING_RECONCILE_REASON

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1
        await self._assert_repaired_to(graph, blob, artifact_id, complete + 2, carried=False)

    async def test_a_bump_whose_blob_write_failed_leaves_nothing_to_repair(self, monkeypatch) -> None:
        from app.services.artifact_registry.access import AccessPolicy
        from app.services.artifact_registry.models import Actor
        from app.services.artifact_registry.versioning import VersionManager

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1)
        blob.upload_artifact_version = AsyncMock(side_effect=RuntimeError("storage down"))
        with pytest.raises(RuntimeError):
            await VersionManager(graph, blob, AccessPolicy(graph)).add_version(
                actor=Actor(org_id=self.ORG, user_id="user-1"), artifact_id=artifact_id, content=b"bumped")
        assert graph.nodes["records"][artifact_id].get("reason") is None
        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 0
        assert graph.nodes["records"][artifact_id]["version"] == 2

    async def test_erasing_the_run_of_a_repaired_bump_matches_the_version_it_wrote(self, monkeypatch) -> None:
        """Only the repaired version names the run (the artifact was created and first bumped by others): without it, a
        deleted run's bytes would stay."""
        from app.services.artifact_registry.erasure import ArtifactEraser

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1, fail_on="artifacts")
        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1
        eraser = ArtifactEraser(graph, blob)

        assert (await eraser.redact_records(self.ORG, [], ["run-other"])).artifacts == 0
        report = await eraser.redact_records(self.ORG, [], ["run-bump"])
        assert (report.artifacts, report.blobs) == (1, 1)
        assert graph.nodes["artifacts"][artifact_id]["lifecycleStatus"] == "SOURCE_REMOVED"

    async def test_markers_that_keep_failing_do_not_starve_one_behind_them(self, monkeypatch) -> None:
        """More failing markers than a page, all ahead of a repairable one in key order: one sweep still reaches it."""
        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1, fail_on="artifacts")
        for n in range(201):        # their storage documents are gone, so every pass fails them
            key = f"!{n:03d}"       # sorts before any uuid
            graph.nodes["records"][key] = {"_key": key, "orgId": self.ORG, "externalRecordId": f"gone-{n}", "version": 2,
                                           "reason": PENDING_RECONCILE_REASON}
            graph.nodes["artifacts"][key] = {"_key": key, "versions": "[]"}
        graph.nodes["records"][artifact_id] = graph.nodes["records"].pop(artifact_id)     # last in any order a store reads

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1
        await self._assert_repaired_to(graph, blob, artifact_id, 3)
        assert sum(r.get("reason") == PENDING_RECONCILE_REASON for r in graph.nodes["records"].values()) == 201

    async def test_a_sweep_that_reaches_its_row_bound_resumes_where_it_stopped(self, monkeypatch) -> None:
        import app.sandbox.artifact_cleanup as mod

        monkeypatch.setattr(mod, "_RECONCILE_PAGE", 2)
        monkeypatch.setattr(mod, "_MAX_RECONCILE_ROWS_PER_SWEEP", 4)
        monkeypatch.setattr(mod, "_reconcile_after", {})
        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1, fail_on="artifacts")
        for n in range(5):
            key = f"!{n:03d}"
            graph.nodes["records"][key] = {"_key": key, "orgId": self.ORG, "externalRecordId": f"gone-{n}", "version": 2,
                                           "reason": PENDING_RECONCILE_REASON}
            graph.nodes["artifacts"][key] = {"_key": key, "versions": "[]"}

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 0      # four rows read, the bound
        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1      # resumed after the fourth
        await self._assert_repaired_to(graph, blob, artifact_id, 3)
        assert mod._reconcile_after == {}       # a short page ends the round: the next sweep starts over

    async def test_a_retry_while_pending_completes_the_pending_version_first(self, monkeypatch) -> None:
        """The first record write fails and leaves the marker; the caller retries the same bytes: version 2, not 3."""
        from app.services.artifact_registry.access import AccessPolicy
        from app.services.artifact_registry.models import Actor
        from app.services.artifact_registry.versioning import VersionManager

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=0, fail_on="records")
        version, metadata = await VersionManager(graph, blob, AccessPolicy(graph)).add_version(
            actor=Actor(org_id=self.ORG, user_id="user-1", run_id="run-bump"), artifact_id=artifact_id, content=b"bumped",
            mime_type="text/markdown")

        assert (version.version, version.deduplicated, metadata.version) == (2, True, 2)
        await self._assert_repaired_to(graph, blob, artifact_id, 2)

    async def test_a_bump_refuses_while_the_pending_version_cannot_be_completed(self, monkeypatch) -> None:
        from app.services.artifact_registry.access import AccessPolicy
        from app.services.artifact_registry.models import Actor
        from app.services.artifact_registry.versioning import (
            VersionConflictError,
            VersionManager,
        )

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1, fail_on="artifacts")
        blob.get_document_version_history = AsyncMock(return_value=[])         # nothing to complete it from yet
        uploads = len(next(iter(blob.documents.values()))["version_history"])

        with pytest.raises(VersionConflictError):
            await VersionManager(graph, blob, AccessPolicy(graph)).add_version(
                actor=Actor(org_id=self.ORG, user_id="user-1"), artifact_id=artifact_id, content=b"another")
        assert graph.nodes["records"][artifact_id]["reason"] == PENDING_RECONCILE_REASON
        assert len(next(iter(blob.documents.values()))["version_history"]) == uploads      # no blob written

    async def test_a_write_that_lands_during_the_repair_is_kept_and_the_marker_stays(self, monkeypatch) -> None:
        """Another write changes the artifact between the repair's read and its write: the repair writes nothing, so that
        write is not lost, and the marker is left for the next sweep."""
        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1, fail_on="artifacts")
        real = graph.get_document

        async def get_document(key: str, collection: str, transaction: str | None = None, **kw: object) -> dict | None:
            doc = await real(key, collection, transaction, **kw)
            if collection == "artifacts" and key == artifact_id:
                doc = dict(doc)
                graph.nodes["artifacts"][key]["contentHash"] = "written-meanwhile"
            return doc
        graph.get_document = get_document

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 0
        assert graph.nodes["artifacts"][artifact_id]["contentHash"] == "written-meanwhile"
        assert graph.nodes["records"][artifact_id]["reason"] == PENDING_RECONCILE_REASON

    def _manager(self, graph, blob) -> object:
        from app.services.artifact_registry.access import AccessPolicy
        from app.services.artifact_registry.versioning import VersionManager

        return VersionManager(graph, blob, AccessPolicy(graph))

    def _actor(self, run_id: str) -> object:
        from app.services.artifact_registry.models import Actor

        return Actor(org_id=self.ORG, user_id="user-1", run_id=run_id)

    async def test_a_sweep_holding_a_marker_others_completed_and_bumped_past_leaves_their_versions(self, monkeypatch) -> None:
        """The sweep reads the v2 marker; a write then completes v2 itself and bumps to v3 and v4; then the sweep acts on
        the row it read. Version 3 still maps to its own bytes, and nothing is written."""
        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=0, fail_on="artifacts")
        held = dict(graph.nodes["records"][artifact_id])
        for n in (3, 4):
            await self._manager(graph, blob).add_version(actor=self._actor(f"run-v{n}"), artifact_id=artifact_id,
                                                         content=f"v{n}".encode())
        # Version 1's mapping went with the first bump's failed write; the read path rebuilds it from the storage history.
        before = {e["registryVersion"]: e["storageVersion"] for e in self._versions(graph, artifact_id)}
        assert before == {2: 1, 3: 2, 4: 3}
        artifact = dict(graph.nodes["artifacts"][artifact_id])
        graph.get_documents_paginated = AsyncMock(return_value=[held])

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 0
        assert graph.nodes["artifacts"][artifact_id] == artifact
        record = graph.nodes["records"][artifact_id]
        assert (record["version"], record.get("reason")) == (4, None)

    async def test_a_marker_the_artifact_has_moved_past_is_cleared_and_the_artifact_untouched(self, monkeypatch, caplog) -> None:
        """The record still says v2 is pending, but the artifact already holds v2..v4 (two bumps whose writes interleaved):
        the repair maps nothing and clears the marker, which only held writes back."""
        from app.services.artifact_registry.versioning import complete_pending_version

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=0, fail_on="artifacts")
        for n in (3, 4):
            await self._manager(graph, blob).add_version(actor=self._actor(f"run-v{n}"), artifact_id=artifact_id,
                                                         content=f"v{n}".encode())
        graph.nodes["records"][artifact_id].update(version=2, reason=PENDING_RECONCILE_REASON)
        artifact = dict(graph.nodes["artifacts"][artifact_id])
        caplog.set_level(logging.ERROR)
        caplog.clear()

        assert await complete_pending_version(graph_provider=graph, blob_store=blob, org_id=self.ORG,
                                              record=dict(graph.nodes["records"][artifact_id])) is False
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == ["artifact_version.marker_cleared"]
        assert graph.nodes["artifacts"][artifact_id] == artifact
        record = graph.nodes["records"][artifact_id]
        assert (record["version"], record.get("reason")) == (2, None)

    async def test_a_bump_that_lands_between_the_repairs_read_and_its_write_is_kept(self, monkeypatch) -> None:
        """While the sweep fetches the bytes, a write completes v2 itself and bumps to v3: the sweep writes nothing."""
        import app.agents.actions.util.blob_staging as staging

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=0, fail_on="artifacts")
        fetch, raced = staging.fetch_blob_bytes, []

        async def fetch_while_bumped(**kw: object) -> bytes:
            content = await fetch(**kw)
            if not raced:
                raced.append(True)
                await self._manager(graph, blob).add_version(actor=self._actor("run-v3"), artifact_id=artifact_id,
                                                             content=b"v3")
            return content
        monkeypatch.setattr(staging, "fetch_blob_bytes", fetch_while_bumped)

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 0
        assert raced
        assert {e["registryVersion"]: e["storageVersion"] for e in self._versions(graph, artifact_id)} == {2: 1, 3: 2}
        record = graph.nodes["records"][artifact_id]
        assert (record["version"], record.get("reason")) == (3, None)

    async def test_bytes_uploaded_while_the_repair_fetches_them_are_not_stamped_on_the_pending_version(self, monkeypatch) -> None:
        """A bump uploads v3 while the sweep fetches v2's bytes and its own graph write fails: the sweep fetched v3's
        bytes, so it leaves v2 for the next pass rather than record v3's hash and size against it."""
        import app.agents.actions.util.blob_staging as staging
        from app.services.artifact_registry.versioning import compute_content_hash

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=0, fail_on="artifacts")
        fetch, raced = staging.fetch_blob_bytes, []
        document_id = graph.nodes["records"][artifact_id]["externalRecordId"]

        async def fetch_after_an_upload(**kw: object) -> bytes:
            if not raced:
                raced.append(True)
                await blob.upload_artifact_version(org_id=self.ORG, document_id=document_id, file_name="r.txt",
                                                   file_bytes=b"v3", content_type="text/plain")
            return await fetch(**kw)
        monkeypatch.setattr(staging, "fetch_blob_bytes", fetch_after_an_upload)

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 0
        assert raced
        assert all(e.get("contentHash") != compute_content_hash(b"v3") for e in self._versions(graph, artifact_id))
        assert graph.nodes["artifacts"][artifact_id].get("contentHash") != compute_content_hash(b"v3")
        assert graph.nodes["records"][artifact_id]["reason"] == PENDING_RECONCILE_REASON

    async def test_a_marker_written_after_a_later_bump_leaves_the_newer_version(self, monkeypatch, caplog) -> None:
        """A bump's artifact write fails, and another bump completes before the first one marks its record: the late marker
        must not move the record back to the first bump's version."""
        from app.services.artifact_registry.versioning import VersionSyncError

        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1)
        real, raced = graph.update_node, []

        async def update_node(doc_id: str, coll: str, updates: dict) -> bool:
            if coll == "artifacts" and not raced:
                raced.append(True)
                await self._manager(graph, blob).add_version(actor=self._actor("run-v4"), artifact_id=artifact_id,
                                                             content=b"v4")
                raise RuntimeError("graph write failed")
            return await real(doc_id, coll, updates)
        graph.update_node = update_node
        caplog.set_level(logging.ERROR)

        with pytest.raises(VersionSyncError):
            await self._manager(graph, blob).add_version(actor=self._actor("run-bump"), artifact_id=artifact_id,
                                                         content=b"bumped")
        record = graph.nodes["records"][artifact_id]
        assert (record["version"], record.get("reason")) == (4, None)
        assert "artifact_version.marker_refused" in [r.getMessage() for r in caplog.records]

    async def _a_bump_lost_then_another_marked(self, monkeypatch, *, uncounted_upload: bool = False) -> tuple:
        """v3's record write lands but its artifact write and its marker are lost; then v4's artifact write fails and v4
        is marked. ``uncounted_upload``: the storage history also holds one upload no version counts."""
        graph, blob, artifact_id = await self._bumps(monkeypatch, complete=1)
        document_id = graph.nodes["records"][artifact_id]["externalRecordId"]
        if uncounted_upload:
            blob.documents[document_id]["version_history"].append(b"uncounted")
        with self._failing(graph, "artifacts", "records"):
            with pytest.raises(Exception, match="bookkeeping failed"):
                await self._manager(graph, blob).add_version(actor=self._actor("run-v3"), artifact_id=artifact_id, content=b"v3")
        assert graph.nodes["records"][artifact_id].get("reason") is None      # the marker was lost too
        with self._failing(graph, "artifacts"):
            with pytest.raises(Exception, match="bookkeeping failed"):
                await self._manager(graph, blob).add_version(actor=self._actor("run-v4"), artifact_id=artifact_id, content=b"v4")
        assert graph.nodes["records"][artifact_id]["reason"] == PENDING_RECONCILE_REASON
        return graph, blob, artifact_id, document_id

    async def test_a_marker_two_versions_ahead_of_the_artifact_completes_both(self, monkeypatch) -> None:
        """The storage history's length proves where v3 lives, so the repair records it as well as the pending v4."""
        from app.services.artifact_registry.versioning import compute_content_hash

        graph, blob, artifact_id, document_id = await self._a_bump_lost_then_another_marked(monkeypatch)

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1
        stored = {e["registryVersion"]: e["storageVersion"] for e in self._versions(graph, artifact_id)}
        assert stored == {1: 0, 2: 1, 3: 2, 4: 3}
        history = blob.documents[document_id]["version_history"]
        assert [history[stored[v]] for v in (2, 3, 4)] == [b"v2", b"v3", b"v4"]
        record = graph.nodes["records"][artifact_id]
        assert (record["version"], record.get("reason")) == (4, None)
        assert graph.nodes["artifacts"][artifact_id]["contentHash"] == compute_content_hash(b"v4")

    async def test_a_marker_ahead_of_an_unproven_history_completes_only_its_own_version(self, monkeypatch) -> None:
        """An upload no version counts breaks the one-entry-per-version layout: v3's index cannot be proven, so only the
        pending v4 is recorded, at the latest index, and v3 is left to the read path."""
        graph, blob, artifact_id, document_id = await self._a_bump_lost_then_another_marked(monkeypatch, uncounted_upload=True)

        assert await reconcile_pending_artifacts(graph, blob, self.ORG) == 1
        stored = {e["registryVersion"]: e["storageVersion"] for e in self._versions(graph, artifact_id)}
        history = blob.documents[document_id]["version_history"]
        assert stored == {1: 0, 2: 1, 4: len(history) - 1}
        assert history[stored[4]] == b"v4"
        record = graph.nodes["records"][artifact_id]
        assert (record["version"], record.get("reason")) == (4, None)
