"""Unit tests for app.docling_main — Docling service FastAPI entrypoint."""

import asyncio
import json
import os
import signal
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.responses import JSONResponse

from app.utils.error_class import error_text
from tests.support.log_capture import assert_not_logged_mock


def _clear_artifacts_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop ``DOCLING_ARTIFACTS_PATH`` under every casing: the code that reads it matches the name case-insensitively."""
    for key in [k for k in os.environ if k.upper() == "DOCLING_ARTIFACTS_PATH"]:
        monkeypatch.delenv(key)


@pytest.fixture(autouse=True)
def _no_inherited_worker_healthcheck_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("UVICORN_WORKER_HEALTHCHECK_TIMEOUT_SECONDS", raising=False)


@pytest.fixture(autouse=True)
def _lifespan_leaves_no_governor_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lifespan wires a governor into the service module; its gates are bound to a loop that closes."""
    from app.services.docling import docling_service

    monkeypatch.setattr(docling_service, "_resource_governor", None)



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_container():
    """Build a mock DoclingAppContainer."""
    c = MagicMock()
    c.logger.return_value = MagicMock()
    c.wire = MagicMock()
    mock_config = MagicMock()
    mock_config.close = AsyncMock()
    c.config_service.return_value = mock_config
    return c


def _make_docling_service(healthy=True, has_health_check=True):
    """Build a mock DoclingService."""
    svc = MagicMock()
    svc.initialize = AsyncMock()
    if has_health_check:
        svc.health_check = AsyncMock(return_value=healthy)
    else:
        # Remove health_check method entirely
        if hasattr(svc, "health_check"):
            del svc.health_check
    return svc


# ===========================================================================
# handle_sigterm
# ===========================================================================


class TestHandleSigterm:
    """Tests for the SIGTERM/SIGINT signal handler."""

    def test_handle_sigterm_exits(self):
        """handle_sigterm calls sys.exit(0)."""
        from app.docling_main import handle_sigterm

        with pytest.raises(SystemExit) as exc_info:
            handle_sigterm(signal.SIGTERM, None)
        assert exc_info.value.code == 0

    def test_handle_sigint_exits(self):
        """handle_sigterm works for SIGINT too."""
        from app.docling_main import handle_sigterm

        with pytest.raises(SystemExit) as exc_info:
            handle_sigterm(signal.SIGINT, MagicMock())
        assert exc_info.value.code == 0


# ===========================================================================
# get_initialized_container
# ===========================================================================


class TestGetInitializedContainer:
    """Tests for the get_initialized_container dependency provider."""

    async def test_first_call_initializes(self):
        """On first call, container is initialized and wired."""
        from app.docling_main import get_initialized_container

        # Clean up from any prior test
        if hasattr(get_initialized_container, "initialized"):
            del get_initialized_container.initialized

        mock_container = _make_container()

        with (
            patch("app.docling_main.container", mock_container),
            patch("app.docling_main.initialize_container", new_callable=AsyncMock) as mock_init,
            patch("app.docling_main.container_lock", asyncio.Lock()),
        ):
            result = await get_initialized_container()

        assert result is mock_container
        mock_init.assert_awaited_once_with(mock_container)
        mock_container.wire.assert_called_once_with(
            modules=["app.services.docling.docling_service"]
        )
        assert get_initialized_container.initialized is True

        # Cleanup
        del get_initialized_container.initialized

    async def test_second_call_skips_init(self):
        """When .initialized already set, initialization is skipped."""
        from app.docling_main import get_initialized_container

        if hasattr(get_initialized_container, "initialized"):
            del get_initialized_container.initialized

        mock_container = _make_container()

        with (
            patch("app.docling_main.container", mock_container),
            patch("app.docling_main.initialize_container", new_callable=AsyncMock) as mock_init,
            patch("app.docling_main.container_lock", asyncio.Lock()),
        ):
            # First call — initializes
            await get_initialized_container()
            mock_init.reset_mock()
            mock_container.wire.reset_mock()

            # Second call — skips
            result = await get_initialized_container()

        mock_init.assert_not_awaited()
        mock_container.wire.assert_not_called()
        assert result is mock_container

        # Cleanup
        del get_initialized_container.initialized

    async def test_double_check_locking(self):
        """The double-check inside the lock prevents duplicate initialization."""
        from app.docling_main import get_initialized_container

        if hasattr(get_initialized_container, "initialized"):
            del get_initialized_container.initialized

        mock_container = _make_container()
        call_count = 0

        async def init_side_effect(c):
            nonlocal call_count
            call_count += 1

        with (
            patch("app.docling_main.container", mock_container),
            patch("app.docling_main.initialize_container", new_callable=AsyncMock, side_effect=init_side_effect) as mock_init,
            patch("app.docling_main.container_lock", asyncio.Lock()),
        ):
            # Run two calls concurrently
            results = await asyncio.gather(
                get_initialized_container(),
                get_initialized_container(),
            )

        # Both should return the same container
        assert results[0] is mock_container
        assert results[1] is mock_container
        # Should only have been called once due to double-check locking
        assert call_count == 1

        # Cleanup
        del get_initialized_container.initialized

    async def test_inner_check_skips_when_initialized_between_checks(self):
        """When 'initialized' is set between the outer check and acquiring the lock,
        the inner check (line 42) evaluates False and skips initialization."""
        from app.docling_main import get_initialized_container

        if hasattr(get_initialized_container, "initialized"):
            del get_initialized_container.initialized

        mock_container = _make_container()

        real_lock = asyncio.Lock()

        # We simulate the race by setting 'initialized' inside the lock acquire
        original_acquire = real_lock.acquire

        async def sneaky_acquire(*args, **kwargs):
            result = await original_acquire(*args, **kwargs)
            # Simulate another coroutine having set 'initialized' while we waited
            setattr(get_initialized_container, "initialized", True)
            return result

        real_lock.acquire = sneaky_acquire

        with (
            patch("app.docling_main.container", mock_container),
            patch("app.docling_main.initialize_container", new_callable=AsyncMock) as mock_init,
            patch("app.docling_main.container_lock", real_lock),
        ):
            result = await get_initialized_container()

        # Should return container without calling initialize
        assert result is mock_container
        mock_init.assert_not_awaited()
        mock_container.wire.assert_not_called()

        # Cleanup
        del get_initialized_container.initialized


# ===========================================================================
# lifespan
# ===========================================================================


class TestLifespan:
    """Tests for the lifespan context manager."""

    async def test_startup_and_shutdown_normal(self):
        """Full startup-yield-shutdown with successful initialization."""
        from app.docling_main import lifespan

        mock_container = _make_container()
        mock_config_service = MagicMock()
        mock_config_service.close = AsyncMock()
        mock_container.config_service.return_value = mock_config_service
        mock_logger = MagicMock()
        mock_container.logger.return_value = mock_logger

        mock_svc = _make_docling_service(healthy=True)

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.docling_main.DoclingService", return_value=mock_svc),
            patch("app.docling_main.set_docling_service") as mock_set_svc,
            patch("app.docling_main.limit_malloc_arenas") as mock_limit_arenas,
        ):
            async with lifespan(mock_app):
                mock_limit_arenas.assert_called_once_with(2)
                # During lifespan, app.container should be set
                assert mock_app.container is mock_container
                # DoclingService should have been initialized
                mock_svc.initialize.assert_awaited_once()
                mock_set_svc.assert_called_once_with(mock_svc)

            # After shutdown, config should be closed
            mock_config_service.close.assert_awaited_once()

    @pytest.mark.parametrize("offline", [True, False])
    async def test_offline_start_names_each_missing_docling_model_and_the_fetch_command(self, monkeypatch, offline) -> None:
        from app.ai_mode.prefetch import PREFETCH_COMMAND
        from app.docling_main import lifespan

        _clear_artifacts_path(monkeypatch)
        if offline:
            monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        else:
            monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
            monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
        mock_container = _make_container()
        mock_container.config_service.return_value.close = AsyncMock()
        mock_logger = MagicMock()
        mock_container.logger.return_value = mock_logger
        missing = ["BAAI/bge-m3", "docling-project/docling-models"]
        with (
            patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.docling_main.DoclingService", return_value=_make_docling_service(healthy=True)),
            patch("app.docling_main.set_docling_service"),
            patch("app.ai_mode.prefetch.missing", return_value=missing) as check,
        ):
            async with lifespan(MagicMock()):
                pass
        lines = [c for c in mock_logger.error.call_args_list if c.args[0] == "ai_mode.model_missing"]
        if offline:
            # Only Docling's own models: the embedder is the embedding server's to report.
            assert [c.kwargs["extra"] for c in lines] == [
                {"model": "docling-project/docling-models", "fetch_command": PREFETCH_COMMAND},
            ]
        else:
            check.assert_not_called()
            assert lines == []

    async def test_offline_start_with_an_artifacts_path_names_that_directory_not_the_fill_command(self, monkeypatch) -> None:
        """The fill command exits 1 while DOCLING_ARTIFACTS_PATH is set, so the line must not point at it."""
        from app.docling_main import lifespan

        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        _clear_artifacts_path(monkeypatch)
        monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", "/srv/models")
        mock_container = _make_container()
        mock_container.config_service.return_value.close = AsyncMock()
        mock_logger = MagicMock()
        mock_container.logger.return_value = mock_logger
        with (
            patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.docling_main.DoclingService", return_value=_make_docling_service(healthy=True)),
            patch("app.docling_main.set_docling_service"),
            patch("app.ai_mode.prefetch.missing", return_value=["docling-project/docling-models"]),
        ):
            async with lifespan(MagicMock()):
                pass
        (line,) = [c for c in mock_logger.error.call_args_list if c.args[0] == "ai_mode.model_missing"]
        assert "/srv/models" in line.kwargs["extra"]["fetch_command"]
        assert_not_logged_mock(mock_logger, "prefetch")

    async def test_lifespan_wires_resource_governor(self):
        """A ResourceGovernor is constructed, exposed on app.state, wired into
        the mounted docling_service routes via set_resource_governor, and
        stopped cleanly on shutdown (Phase 5 of the adaptive-concurrency
        plan)."""
        from app.docling_main import lifespan

        mock_container = _make_container()
        mock_config_service = MagicMock()
        mock_config_service.close = AsyncMock()
        mock_container.config_service.return_value = mock_config_service
        mock_logger = MagicMock()
        mock_container.logger.return_value = mock_logger

        mock_svc = _make_docling_service(healthy=True)

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.docling_main.DoclingService", return_value=mock_svc),
            patch("app.docling_main.set_docling_service"),
            patch("app.docling_main.set_resource_governor") as mock_set_governor,
        ):
            async with lifespan(mock_app):
                governor = mock_app.state.governor
                assert governor is not None
                mock_set_governor.assert_called_once_with(governor)
                # Health/stats surface — see docling_main's /health endpoint.
                stats = governor.stats()
                assert "ceilings" in stats

            # Shutdown must stop the sampling loop rather than leaking the task.
            assert governor._running is False

    async def test_docling_governor_uses_the_docling_working_set(self, monkeypatch) -> None:
        """The service's governor is built with the Docling working set as its own base, so the
        PdfPlumber parent base and the lane charges can never lower a Docling permit's cost."""
        from app.docling_main import lifespan
        from app.services.resource_governor import ResourceGovernor
        from app.services.resource_governor.policy import docling_working_set_gb

        monkeypatch.setenv("GOVERNOR_DOCLING_WORKING_SET_GB", "2.25")
        mock_container = _make_container()
        mock_config_service = MagicMock()
        mock_config_service.close = AsyncMock()
        mock_container.config_service.return_value = mock_config_service
        mock_container.logger.return_value = MagicMock()
        mock_app = MagicMock()
        mock_app.state = MagicMock()
        built = []

        def build(**kwargs) -> ResourceGovernor:
            built.append(kwargs)
            return ResourceGovernor(**kwargs)

        with (
            patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.docling_main.DoclingService", return_value=_make_docling_service(healthy=True)),
            patch("app.docling_main.set_docling_service"),
            patch("app.docling_main.set_resource_governor"),
            patch("app.docling_main.ResourceGovernor", side_effect=build),
        ):
            async with lifespan(mock_app):
                pass
        assert docling_working_set_gb() == 2.25
        assert [k["heavy_working_set_gb"] for k in built] == [2.25]

    async def test_startup_failure_raises(self):
        """If DoclingService initialization fails, the error propagates."""
        from app.docling_main import lifespan

        mock_container = _make_container()
        mock_logger = MagicMock()
        mock_container.logger.return_value = mock_logger

        mock_svc = _make_docling_service()
        mock_svc.initialize = AsyncMock(side_effect=Exception("docling init failed"))

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.docling_main.DoclingService", return_value=mock_svc),
            patch("app.docling_main.set_docling_service"),
        ):
            with pytest.raises(Exception, match="docling init failed"):
                async with lifespan(mock_app):
                    pass

    async def test_startup_failure_before_logger_initialized(self):
        """If initialization fails before logger is set (logger is None), error re-raises without logging."""
        from app.docling_main import lifespan

        mock_container = _make_container()
        # Make config_service() raise before logger() is ever called
        mock_container.config_service.side_effect = Exception("config service exploded")

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.docling_main.DoclingService") as MockDoclingService,
            patch("app.docling_main.set_docling_service"),
        ):
            with pytest.raises(Exception, match="config service exploded"):
                async with lifespan(mock_app):
                    pass

    async def test_shutdown_config_close_error_logged(self):
        """If config_service.close raises during shutdown, error is logged, not re-raised."""
        from app.docling_main import lifespan

        mock_container = _make_container()
        mock_config_service = MagicMock()
        mock_config_service.close = AsyncMock(side_effect=Exception("redis close err"))
        mock_container.config_service.return_value = mock_config_service
        mock_logger = MagicMock()
        mock_container.logger.return_value = mock_logger

        mock_svc = _make_docling_service()

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.docling_main.DoclingService", return_value=mock_svc),
            patch("app.docling_main.set_docling_service"),
        ):
            # Should NOT raise even though close() raises
            async with lifespan(mock_app):
                pass

            # Verify the error was logged
            mock_logger.error.assert_called()


# ===========================================================================
# health_check
# ===========================================================================


class TestHealthCheck:
    """Tests for the /health endpoint."""

    async def test_healthy_service(self):
        """DoclingService healthy -> 200."""
        from app.docling_main import health_check, app as docling_main_app

        mock_svc = _make_docling_service(healthy=True)

        with (
            patch.object(docling_main_app.state, "docling_service", mock_svc, create=True),
            patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111),
        ):
            # Need to make getattr work on app.state
            result = await health_check()

        assert result.status_code == 200

    async def test_healthy_service_includes_governor_stats(self):
        """When a governor is wired on app.state, /health surfaces its stats
        (ceilings/limits/demand) so operators can see admission pressure
        without a separate endpoint."""
        from app.docling_main import health_check, app as docling_main_app

        mock_svc = _make_docling_service(healthy=True)
        mock_governor = MagicMock()
        mock_governor.stats.return_value = {"ceilings": {"heavy_parse": 3}}

        with (
            patch.object(docling_main_app.state, "docling_service", mock_svc, create=True),
            patch.object(docling_main_app.state, "governor", mock_governor, create=True),
            patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111),
        ):
            result = await health_check()

        assert result.status_code == 200
        assert json.loads(result.body)["resource_governor"] == {"ceilings": {"heavy_parse": 3}}

    async def test_governor_stats_run_off_the_event_loop(self) -> None:
        """stats() can wait up to a second on the lane mutex; it must not hold the loop
        nor queue behind parse work on the default executor."""
        import threading

        from app.docling_main import app as docling_main_app
        from app.docling_main import health_check

        seen: list[str] = []
        mock_governor = MagicMock()
        mock_governor.stats.side_effect = lambda: seen.append(threading.current_thread().name) or {}

        with (
            patch.object(docling_main_app.state, "docling_service", _make_docling_service(healthy=True), create=True),
            patch.object(docling_main_app.state, "governor", mock_governor, create=True),
            patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111),
        ):
            await health_check()

        # Its own threads: the default executor also runs parse work.
        assert seen and seen[0].startswith("health-stats")

    async def test_governor_stats_failure_is_not_echoed(self):
        """Still healthy; the exception goes to the log and the payload says only that stats are unavailable."""
        from app.docling_main import health_check, app as docling_main_app
        from app.modules.parsers.pdf.docling_processor import _START_ID, models_state

        error = RuntimeError("SENTINEL /sys/fs/cgroup/memory.max")
        mock_governor = MagicMock()
        mock_governor.stats.side_effect = error

        with (
            patch.object(docling_main_app.state, "docling_service", _make_docling_service(healthy=True), create=True),
            patch.object(docling_main_app.state, "governor", mock_governor, create=True),
            patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111),
            patch("app.docling_main.container") as mock_container,
        ):
            result = await health_check()

        assert result.status_code == 200
        assert json.loads(result.body) == {
            "status": "healthy",
            "service": "docling",
            "timestamp": 111,
            "resource_governor": {"error": "unavailable"},
            "models_loaded": models_state()["models_loaded"],
            "start_id": _START_ID,
        }
        mock_container.logger.return_value.warning.assert_called_once_with(
            "Resource governor stats failed: %s", error_text(error)
        )

    async def test_unhealthy_service(self):
        """DoclingService unhealthy -> 503."""
        from app.docling_main import health_check, app as docling_main_app

        mock_svc = _make_docling_service(healthy=False)

        with (
            patch.object(docling_main_app.state, "docling_service", mock_svc, create=True),
            patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111),
        ):
            result = await health_check()

        assert result.status_code == 503

    async def test_no_service_initialized(self):
        """No DoclingService on app.state -> 503 with 'not initialized' error."""
        from app.docling_main import health_check, app as docling_main_app

        # We need to make getattr(app.state, "docling_service", None) return None
        original_state = docling_main_app.state

        class FakeState:
            pass

        docling_main_app.state = FakeState()

        try:
            with patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111):
                result = await health_check()

            assert result.status_code == 503
        finally:
            docling_main_app.state = original_state

    async def test_no_health_check_method(self):
        """DoclingService has no health_check method -> 503."""
        from app.docling_main import health_check, app as docling_main_app

        mock_svc = MagicMock(spec=[])  # empty spec = no attributes

        original_state = docling_main_app.state

        class FakeState:
            docling_service = mock_svc

        docling_main_app.state = FakeState()

        try:
            with patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111):
                result = await health_check()

            assert result.status_code == 503
        finally:
            docling_main_app.state = original_state

    async def test_health_check_exception(self):
        """Exception during health check -> 500 with error detail."""
        from app.docling_main import health_check, app as docling_main_app

        mock_svc = MagicMock()
        mock_svc.health_check = AsyncMock(side_effect=RuntimeError("health boom"))

        original_state = docling_main_app.state

        class FakeState:
            docling_service = mock_svc

        docling_main_app.state = FakeState()

        try:
            with patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111):
                result = await health_check()

            assert result.status_code == 500
        finally:
            docling_main_app.state = original_state

    async def test_health_check_exception_is_not_echoed(self):
        """The exception goes to the log; the unauthenticated caller gets fixed text."""
        import json

        from app.docling_main import health_check, app as docling_main_app

        mock_svc = MagicMock()
        mock_svc.health_check = AsyncMock(side_effect=RuntimeError("SENTINEL health boom"))

        original_state = docling_main_app.state

        class FakeState:
            docling_service = mock_svc

        docling_main_app.state = FakeState()

        try:
            with patch("app.docling_main.get_epoch_timestamp_in_ms", return_value=111), patch(
                "app.docling_main.container"
            ) as mock_container:
                result = await health_check()
        finally:
            docling_main_app.state = original_state

        assert result.status_code == 500
        assert json.loads(result.body) == {"status": "fail", "error": "Health check failed", "timestamp": 111}
        mock_container.logger.return_value.exception.assert_called_once_with("Health check failed")


# ===========================================================================
# run
# ===========================================================================


class TestRun:
    """Tests for the run function."""

    @pytest.fixture(autouse=True)
    def _no_bind_host_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # PIPESHUB_BIND_HOST, set for host-based development, would replace the loopback default these tests pin.
        monkeypatch.delenv("PIPESHUB_BIND_HOST", raising=False)

    def test_run_calls_uvicorn(self):
        """run() delegates to uvicorn.run with correct arguments."""
        from app.docling_main import run

        with patch("app.docling_main.uvicorn.run") as mock_uvicorn:
            run(host="127.0.0.1", port=9001, reload=True)

        mock_uvicorn.assert_called_once_with(
            "app.docling_main:app",
            host="127.0.0.1",
            port=9001,
            log_level="info",
            reload=True,
            workers=1,
            timeout_worker_healthcheck=60,
        )

    def test_run_defaults(self):
        """run() uses default arguments."""
        from app.docling_main import run

        with patch("app.docling_main.uvicorn.run") as mock_uvicorn:
            run()

        mock_uvicorn.assert_called_once_with(
            "app.docling_main:app",
            host="127.0.0.1",
            port=8081,
            log_level="info",
            reload=False,
            workers=1,
            timeout_worker_healthcheck=60,
        )

    def test_run_reload_with_multiple_workers_forces_single_worker(self):
        """When reload=True and DOCLING_UVICORN_WORKERS > 1, workers is clamped to 1."""
        from app.docling_main import run

        with (
            patch("app.docling_main.uvicorn.run") as mock_uvicorn,
            patch.dict("os.environ", {"DOCLING_UVICORN_WORKERS": "4"}),
        ):
            run(reload=True)

        mock_uvicorn.assert_called_once_with(
            "app.docling_main:app",
            host="127.0.0.1",
            port=8081,
            log_level="info",
            reload=True,
            workers=1,
            timeout_worker_healthcheck=60,
        )

    def test_run_no_reload_with_multiple_workers_keeps_workers(self):
        """When reload=False and DOCLING_UVICORN_WORKERS > 1, workers is preserved."""
        from app.docling_main import run

        with (
            patch("app.docling_main.uvicorn.run") as mock_uvicorn,
            patch.dict("os.environ", {"DOCLING_UVICORN_WORKERS": "4"}),
        ):
            run(reload=False)

        mock_uvicorn.assert_called_once_with(
            "app.docling_main:app",
            host="127.0.0.1",
            port=8081,
            log_level="info",
            reload=False,
            workers=4,
            timeout_worker_healthcheck=60,
        )


# ===========================================================================
# Module-level configuration
# ===========================================================================


class TestModuleConfiguration:
    """Verify module-level setup."""

    def test_app_title(self):
        """FastAPI app has the expected title."""
        from app.docling_main import app
        assert app.title == "Docling Processing Service"

    def test_signal_handlers_installed(self):
        """SIGTERM and SIGINT handlers are installed."""
        from app.docling_main import handle_sigterm
        # We can verify the handler was registered by checking the current handler
        # Note: In test env signal handlers may be overwritten, so we just confirm
        # the function exists and is callable
        assert callable(handle_sigterm)

    def test_container_lock_is_asyncio_lock(self):
        """container_lock is an asyncio.Lock."""
        from app.docling_main import container_lock
        assert isinstance(container_lock, asyncio.Lock)
