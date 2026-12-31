"""The paid-call service closes its configuration store when it stops: ``close`` is a coroutine, so calling it without
awaiting it leaves the store's connections and watcher running."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI

from app import paid_calls_main
from app.config.configuration_service import ConfigurationService
from app.modules.indexing import replay_set
from app.modules.pipeline import ai_mode


@pytest.fixture
def config_service(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    service = MagicMock(spec=ConfigurationService)
    container = SimpleNamespace(config_service=lambda: service, logger=lambda: logging.getLogger("test"))
    fleet = SimpleNamespace(client=MagicMock(), key=lambda *parts: ":".join(parts))
    for module, name, value in (
        (paid_calls_main, "mark_process_non_dumpable", lambda: None),
        (paid_calls_main, "install_log_redaction", lambda: None),
        (paid_calls_main, "_get_initialized_container", AsyncMock(return_value=container)),
        (paid_calls_main, "bind_service_fleet", AsyncMock(return_value=SimpleNamespace(aclose=AsyncMock()))),
        (paid_calls_main, "get_fleet_redis", lambda: fleet),
        (paid_calls_main, "bind_fleet_redis", lambda _: None),
        (replay_set, "check_main_redis_eviction_policy", AsyncMock()),
        (ai_mode, "install_indexing_gate", lambda _: None),
    ):
        monkeypatch.setattr(module, name, value)
    return service


async def test_the_configuration_store_is_closed_at_shutdown(config_service: MagicMock) -> None:
    async with paid_calls_main.lifespan(FastAPI()):
        config_service.close.assert_not_called()
    config_service.close.assert_awaited_once_with()


async def test_a_store_that_fails_to_close_does_not_fail_the_shutdown(config_service: MagicMock) -> None:
    config_service.close.side_effect = ConnectionError("store gone")
    async with paid_calls_main.lifespan(FastAPI()):
        pass
    config_service.close.assert_awaited_once_with()
