"""The AI-mode package imports and builds with nothing patched, on a real ConfigurationService and store."""

from __future__ import annotations

import importlib
import logging
import secrets
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.config.configuration_service import ConfigurationService

MODULES = ("app.ai_mode", "app.ai_mode.contract", "app.ai_mode.policy", "app.ai_mode.resolver", "app.ai_mode.caps",
           "app.ai_mode.errors", "app.ai_mode.locality")


@pytest.mark.parametrize("name", MODULES)
def test_module_imports_unpatched(name: str) -> None:
    importlib.import_module(name)


@pytest.fixture
async def config_service(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConfigurationService]:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    from app.config.configuration_service import ConfigurationService
    from app.config.providers.in_memory_store import InMemoryKeyValueStore

    service = ConfigurationService(logging.getLogger("ai-mode-smoke"), InMemoryKeyValueStore(logging.getLogger("s")))
    yield service
    await service.close()


@pytest.mark.asyncio
async def test_the_resolver_builds_and_resolves_on_the_real_service(config_service) -> None:
    from app.ai_mode.resolver import AiModeResolver

    resolver = AiModeResolver(config_service, env_mode=None)
    assert (await resolver.resolve("org-1")).mode == "cloud"
    assert await config_service.set_config("/services/aiModels", {"aiMode": {"mode": "cpu", "overrides": {}}})
    assert (await resolver.resolve("org-1")).mode == "cpu"


@pytest.mark.asyncio
async def test_a_cached_resolve_stays_within_two_milliseconds_at_p99(config_service) -> None:
    """The budget is the resolver's own work, so it is read on this thread's CPU clock, not the host's wall clock."""
    from app.ai_mode.resolver import AiModeResolver
    from tests.support.cpu_budget import thread_cpu

    await config_service.set_config("/services/aiModels", {"aiMode": {"mode": "gpu_small", "overrides": {"keepMax": 6}}})
    resolver = AiModeResolver(config_service, env_mode=None)
    await resolver.resolve("org-1")
    timings = []
    for _ in range(2000):
        with thread_cpu() as reading:
            await resolver.resolve("org-1")
        timings.append(reading.seconds)
    timings.sort()
    assert timings[int(len(timings) * 0.99)] <= 0.002
