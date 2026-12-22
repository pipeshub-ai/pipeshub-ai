"""The AI-mode package imports and builds with nothing patched, on a real ConfigurationService and store."""

from __future__ import annotations

import importlib
import logging
import secrets
import statistics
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
    from app.utils.encryption.encryption_service import EncryptionService

    # The cipher is cached on the class from the first key it is given: build this one from the random key, and
    # put the cache back afterwards (monkeypatch), so later tests never get a cipher keyed to it.
    monkeypatch.setattr(EncryptionService, "_instance", None)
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
async def test_a_cached_resolve_costs_at_most_fifteen_cached_reads(config_service) -> None:
    """A cached resolve is one cached read of the document plus building the policy (about 6x the read). The control
    is that cached read, timed in the same loop on this thread's CPU clock, so a slower host, interpreter or coverage
    run moves both; medians, since a few microseconds' p99 is mostly noise. Parsing the contract on every resolve
    (about 40x) does not fit."""
    from app.ai_mode.resolver import MAX_AGE_WITH_CHANGE_FEED_S, AiModeResolver
    from tests.support.cpu_budget import thread_cpu

    await config_service.set_config("/services/aiModels", {"aiMode": {"mode": "gpu_small", "overrides": {"keepMax": 6}}})
    resolver = AiModeResolver(config_service, env_mode=None)
    await resolver.resolve("org-1")
    resolves, reads = [], []
    for _ in range(2000):
        with thread_cpu() as reading:
            await resolver.resolve("org-1")
        resolves.append(reading.seconds)
        with thread_cpu() as reading:
            await config_service.get_config(
                "/services/aiModels", use_cache=True, max_age_seconds=MAX_AGE_WITH_CHANGE_FEED_S, raise_on_error=True
            )
        reads.append(reading.seconds)
    assert statistics.median(resolves) <= 15 * statistics.median(reads)
