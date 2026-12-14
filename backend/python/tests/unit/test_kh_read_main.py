"""The Knowledge Hub read service: only the Knowledge Hub routes and /health, no background work but the plan keeper, writes refused."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import app.kh_read_main as kh
from app.connectors.sources.localKB.api.knowledge_hub_router import knowledge_hub_router
from tests.support.log_capture import failure_line


def test_the_app_mounts_only_the_knowledge_hub_routes_and_health() -> None:
    mounted = {(r.path, tuple(sorted(r.methods))) for r in kh.app.routes if isinstance(r, APIRoute)}
    wanted = {(r.path, tuple(sorted(r.methods))) for r in knowledge_hub_router.routes if isinstance(r, APIRoute)}
    assert wanted, "the Knowledge Hub router lists no routes"
    assert mounted == wanted | {("/health", ("GET",))}
    assert all(path.startswith("/api/v1/knowledge-hub/") for path, _ in wanted)
    assert all(methods == ("GET",) for _, methods in wanted)


def test_health_is_the_only_open_path_and_answers_503_until_the_graph_store_is_open(monkeypatch) -> None:
    assert kh.OPEN_PATHS == ("/health",)
    monkeypatch.delattr(kh.app.state, "graph_provider", raising=False)
    client = TestClient(kh.app)
    assert client.get("/health").status_code == 503
    monkeypatch.setattr(kh.app.state, "graph_provider", object(), raising=False)
    assert client.get("/health").status_code == 200


async def test_the_lifespan_refuses_writes_first_and_starts_nothing_but_the_plan_keeper(monkeypatch) -> None:
    calls: list[str] = []
    graph = object()
    config = SimpleNamespace(close=AsyncMock())
    container = MagicMock()
    container.data_store = AsyncMock(return_value=SimpleNamespace(graph_provider=graph))
    container.config_service.return_value = config
    monkeypatch.setattr(kh, "container", container)
    monkeypatch.setattr(kh, "refuse_writes", lambda: calls.append("refuse_writes"))
    monkeypatch.setattr(kh, "register_viewer_scope_version", AsyncMock(side_effect=lambda *_: calls.append("viewer_scope")))
    monkeypatch.setattr(kh, "register_permission_epochs", AsyncMock(side_effect=lambda *_: calls.append("epochs")))
    monkeypatch.setattr(kh, "check_main_redis_eviction_policy", AsyncMock(side_effect=lambda *_: calls.append("eviction")))
    keeper_started = asyncio.Event()

    async def warm(provider, _logger) -> None:
        assert provider is graph
        calls.append("warm")

    async def keeper(provider, config_service, _logger) -> None:
        assert (provider, config_service) == (graph, config)
        calls.append("keeper")
        keeper_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(kh, "_kh_plan_keeper", keeper)
    monkeypatch.setattr(kh, "kh_warm_before_serving", warm)
    spawned: list[str] = []
    real_spawn = kh.spawn_detached

    def spawn(coro: Any, *, name: str) -> asyncio.Task[Any]:  # noqa: ANN401
        spawned.append(name)
        return real_spawn(coro, name=name)

    monkeypatch.setattr(kh, "spawn_detached", spawn)
    tasks_before = asyncio.all_tasks()
    app = SimpleNamespace(state=SimpleNamespace())
    async with kh.lifespan(app):
        await asyncio.wait_for(keeper_started.wait(), 5)
        assert calls[0] == "refuse_writes"
        assert spawned == ["kh_plan_keeper"]
        assert app.state.graph_provider is graph and app.container is container
        assert len(asyncio.all_tasks() - tasks_before) == 1  # the plan keeper, and nothing started without spawn_detached
        assert {"viewer_scope", "epochs", "eviction"} <= set(calls)
        assert calls[-2:] == ["warm", "keeper"]  # the class indexes are built before the worker takes a request
        assert vars(app.state).keys() == {"config_service", "graph_provider"}
    config.close.assert_awaited_once()
    assert asyncio.all_tasks() - tasks_before == set()


async def test_a_failed_config_close_is_logged_without_its_text(monkeypatch, caplog) -> None:
    container = MagicMock()
    container.data_store = AsyncMock(return_value=SimpleNamespace(graph_provider=object()))
    container.config_service.return_value = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("SECRET-close-text")))
    container.logger.return_value = logging.getLogger("test.kh_read")
    monkeypatch.setattr(kh, "container", container)
    for name in ("refuse_writes", "register_viewer_scope_version", "register_permission_epochs", "check_main_redis_eviction_policy"):
        monkeypatch.setattr(kh, name, AsyncMock() if name != "refuse_writes" else MagicMock())
    monkeypatch.setattr(kh, "_kh_plan_keeper", AsyncMock())
    with caplog.at_level("WARNING"):
        async with kh.lifespan(SimpleNamespace(state=SimpleNamespace())):
            pass
    failure_line(caplog.records, "kh_read.config_close_failed", "internal", logging.WARNING, "SECRET-close-text")


async def test_a_failed_warm_up_still_lets_the_worker_serve(monkeypatch, caplog) -> None:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    class Store:
        get_all_orgs = AsyncMock(side_effect=RuntimeError("SECRET-driver-text"))
        kh_warm_classes = AsyncMock(return_value=1)
        get_knowledge_hub_warm_samples = IGraphDBProvider.get_knowledge_hub_warm_samples

    graph = Store()
    container = MagicMock()
    container.data_store = AsyncMock(return_value=SimpleNamespace(graph_provider=graph))
    container.config_service.return_value = SimpleNamespace(close=AsyncMock())
    container.logger.return_value = logging.getLogger("test.kh_read")
    monkeypatch.setattr(kh, "container", container)
    for name in ("refuse_writes", "register_viewer_scope_version", "register_permission_epochs", "check_main_redis_eviction_policy"):
        monkeypatch.setattr(kh, name, AsyncMock() if name != "refuse_writes" else MagicMock())
    monkeypatch.setattr(kh, "_kh_plan_keeper", AsyncMock())
    app = SimpleNamespace(state=SimpleNamespace())
    with caplog.at_level("WARNING"):
        async with kh.lifespan(app):
            assert app.state.graph_provider is graph
    graph.kh_warm_classes.assert_not_called()
    failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.WARNING, "SECRET-driver-text")


def test_the_module_runs_no_setup_step_of_the_connectors_service() -> None:
    names = set(vars(kh))
    assert not names & {"initialize_container", "get_initialized_container", "ensure_schema", "resume_sync_services"}


class TestRun:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch) -> None:
        for var in ("PIPESHUB_BIND_PORT", "PIPESHUB_BIND_HOST"):
            monkeypatch.delenv(var, raising=False)
        # run_uvicorn writes these two; setenv records them for teardown even when they were unset (delenv of an unset one does not).
        for var in ("KH_READ_WORKERS", "KH_READ_UVICORN_EXECED"):
            monkeypatch.setenv(var, "")

    def test_several_workers_exec_the_uvicorn_cli_on_port_8089(self, monkeypatch) -> None:
        monkeypatch.setenv("KH_READ_WORKERS", "3")
        with patch("os.execvp") as execvp, patch("uvicorn.run") as run:
            kh.run()
        run.assert_not_called()
        argv = execvp.call_args[0][1]
        assert argv[1:4] == ["-m", "uvicorn", "app.kh_read_main:app"]
        assert argv[argv.index("--port") + 1] == "8089" and argv[argv.index("--workers") + 1] == "3"

    def test_a_count_of_zero_still_serves_one_worker_once_started(self, monkeypatch) -> None:
        monkeypatch.setenv("KH_READ_WORKERS", "0")
        with patch("os.execvp") as execvp, patch("uvicorn.run") as run:
            kh.run()
        execvp.assert_not_called()
        assert run.call_args.args[0] == "app.kh_read_main:app"
        assert run.call_args.kwargs["workers"] == 1 and run.call_args.kwargs["reload"] is False
