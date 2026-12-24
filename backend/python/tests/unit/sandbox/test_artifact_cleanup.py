"""Tests for app.sandbox.artifact_cleanup."""

import asyncio
import contextlib
import logging
import os
import time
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


class TestReconcilePendingArtifacts:

    @pytest.mark.asyncio
    async def test_no_pending_records(self):
        gp = _make_graph_provider()
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs)
        assert result == 0
        gp.get_documents_paginated.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_query_exception_returns_zero(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(side_effect=RuntimeError("db down")),
        )
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs)
        assert result == 0

    @pytest.mark.asyncio
    async def test_malformed_record_missing_key(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[
                {"externalRecordId": "doc-1", "orgId": "org-1"},
            ]),
        )
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs)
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
        result = await reconcile_pending_artifacts(gp, bs)
        assert result == 0

    @pytest.mark.asyncio
    async def test_malformed_record_missing_org_id(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[
                {"_key": "art-1", "externalRecordId": "doc-1"},
            ]),
        )
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs)
        assert result == 0

    @pytest.mark.asyncio
    async def test_no_artifact_doc_clears_stale_marker(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[_PENDING_RECORD]),
            get_document=AsyncMock(return_value=None),
        )
        bs = _make_blob_store()
        result = await reconcile_pending_artifacts(gp, bs)
        assert result == 0
        gp.update_node.assert_awaited_once()
        call_args = gp.update_node.call_args
        assert call_args[0][0] == "art-1"
        assert call_args[0][2] == {"reason": None}

    @pytest.mark.asyncio
    async def test_no_version_history_skips(self):
        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[_PENDING_RECORD]),
            get_document=AsyncMock(return_value=_ARTIFACT_DOC),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=None),
        )
        result = await reconcile_pending_artifacts(gp, bs)
        assert result == 0
        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new_callable=AsyncMock)
    @patch("app.services.artifact_registry.versioning.compute_content_hash")
    async def test_happy_path(self, mock_hash, mock_fetch):
        mock_fetch.return_value = b"file-content"
        mock_hash.return_value = "abc123hash"

        gp = _make_graph_provider(
            get_documents_paginated=AsyncMock(return_value=[_PENDING_RECORD]),
            get_document=AsyncMock(return_value=_ARTIFACT_DOC),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=[
                {"version": 1}, {"version": 2},
            ]),
        )

        result = await reconcile_pending_artifacts(gp, bs)

        assert result == 1
        assert gp.update_node.await_count == 2

        artifacts_call = gp.update_node.call_args_list[0]
        assert artifacts_call[0][0] == "art-1"
        assert artifacts_call[0][2]["contentHash"] == "abc123hash"
        assert artifacts_call[0][2]["sizeInBytes"] == len(b"file-content")

        records_call = gp.update_node.call_args_list[1]
        assert records_call[0][0] == "art-1"
        assert records_call[0][2]["version"] == 3
        assert records_call[0][2]["reason"] is None
        assert records_call[0][2]["isLatestVersion"] is True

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
            get_document=AsyncMock(return_value={"_key": "art-2", "versions": "[]"}),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=[{"version": 1}]),
        )

        result = await reconcile_pending_artifacts(gp, bs)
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
            get_document=AsyncMock(return_value=_ARTIFACT_DOC),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=[{"version": 1}]),
        )

        result = await reconcile_pending_artifacts(gp, bs)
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
            get_document=AsyncMock(return_value=_ARTIFACT_DOC),
        )
        bs = _make_blob_store(
            get_document_version_history=AsyncMock(return_value=[{"version": 1}]),
        )

        result = await reconcile_pending_artifacts(gp, bs)
        assert result == 1
        records_call = gp.update_node.call_args_list[1]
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

    async def get_documents_paginated(self, collection: str, skip: int = 0, limit: int = 0, filters: dict | None = None) -> list[dict]:
        self._bound()
        return [dict(r) for r in self.records.values() if all(r.get(k) == v for k, v in (filters or {}).items())]

    async def get_document(self, key: str, collection: str) -> dict | None:
        self._bound()
        return dict(self.artifacts[key]) if collection == "artifacts" and key in self.artifacts else None

    async def update_node(self, key: str, collection: str, updates: dict) -> None:
        self._bound()
        (self.records if collection == "records" else self.artifacts)[key].update(updates)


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
            async def repaired_or_failed() -> None:
                while graph.records["art-1"].get("reason") is not None and not errors() and not task.done():
                    await asyncio.sleep(0.01)
            await settle(repaired_or_failed())
        finally:
            mod.stop_cleanup_task()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        assert [r.getMessage() for r in errors()] == []
        assert graph.records["art-1"]["reason"] is None
        assert graph.records["art-1"]["version"] == _PENDING_RECORD["version"] + 1
        assert graph.artifacts["art-1"]["sizeInBytes"] == len(content)
        assert graph.org_lists == 1

    @pytest.mark.asyncio
    async def test_the_loop_does_not_run_under_the_org_of_its_caller(self, monkeypatch) -> None:
        """The task starts detached: work started from inside a request never serves every later pass as that org."""
        import app.sandbox.artifact_cleanup as mod
        from app.core.org_context import MissingOrgContext, OrgContext, bind, current_or_system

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
            async def swept() -> None:
                while not seen:
                    await asyncio.sleep(0.01)
            await settle(swept())
        finally:
            mod.stop_cleanup_task()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        assert seen == ["none"]
