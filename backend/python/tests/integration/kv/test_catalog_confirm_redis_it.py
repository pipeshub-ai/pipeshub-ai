"""The record query's catalog confirm on a real v2 catalog store: a field closed by another process's save is answered
as one that does not exist by a process that still holds the catalog in its cache, in the same question.

``GenerationalCatalogStore`` over ``EncryptedKeyValueStore`` (KV_STORE_TYPE=redis) under ``ConfigurationService``, the
stores production builds; the graph is the unit suite's fake, since the store under test is the catalog's.

Needs Docker, and skips when REDIS_IT_HOST is unset:

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.kv.yml up -d --wait redis-kv-it
  cd backend/python && REDIS_IT_HOST=localhost REDIS_IT_PORT=6390 \\
    pytest tests/integration/kv/test_catalog_confirm_redis_it.py -m integration

Environment: REDIS_IT_HOST (required), REDIS_IT_PORT (default 6379), REDIS_IT_PASSWORD (optional). Every key lives
under a prefix of this run's own.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.coverage import INDEXED, CoverageStore
from app.modules.attributes.definition import Visibility
from app.modules.record_index import lookup as lookup_module
from app.utils.encryption.encryption_service import EncryptionService
from tests.support import it_backends
from tests.unit.agents.actions.knowledge_graph import (
    test_find_records_attributes as unit,
)
from tests.unit.modules.retrieval.test_record_query_attributes import (
    CONTEXT,
    JIRA,
    SEVERITY,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

CLOSED_USES, EVERY, _find = unit.CLOSED_USES, unit.EVERY, unit._find
#: The unit suite's world: its fake graph, readable records and access context.
world = unit.world
#: Its Jira connector is on the writers list, so its keys answer from their coverage.
_jira_writes_values = unit._jira_writes_values

LOGGER = logging.getLogger("catalog-confirm-it")
SECRET = "0cc027328ec9b923d445ea7c80a544943a3ceef09e18ecd9636978ad88bc4771"


@pytest.fixture
async def config(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConfigurationService]:
    """The ``ConfigurationService`` production builds for KV_STORE_TYPE=redis, on this test's own key prefix."""
    monkeypatch.setenv("KV_STORE_TYPE", "redis")
    monkeypatch.setenv("REDIS_HOST", it_backends.endpoint("REDIS_IT_HOST"))
    monkeypatch.setenv("REDIS_PORT", os.environ.get("REDIS_IT_PORT", "6379"))
    monkeypatch.setenv("REDIS_KV_PREFIX", f"pxh-it:{uuid.uuid4().hex[:8]}:catalog:")
    monkeypatch.setenv("SECRET_KEY", SECRET)
    if os.environ.get("REDIS_IT_PASSWORD"):
        monkeypatch.setenv("REDIS_PASSWORD", os.environ["REDIS_IT_PASSWORD"])
    else:
        monkeypatch.delenv("REDIS_PASSWORD", raising=False)
    monkeypatch.setattr(EncryptionService, "_instance", None)
    kv = EncryptedKeyValueStore(LOGGER)
    try:
        healthy = await asyncio.wait_for(kv.store.health_check(), timeout=10.0)
    except Exception as exc:
        it_backends.unavailable("REDIS_IT_HOST", exc)
    if not healthy:
        it_backends.unavailable("REDIS_IT_HOST", "health check answered False")
    yield ConfigurationService(LOGGER, kv)
    for key in await kv.get_all_keys():
        await kv.delete_key(key)


@pytest.mark.parametrize("use", CLOSED_USES, ids=lambda u: str(u)[:60])
async def test_a_field_closed_after_the_catalog_was_cached_answers_as_one_that_does_not_exist(
    world: dict[str, Any], config: ConfigurationService, monkeypatch: pytest.MonkeyPatch, use: dict[str, Any],
) -> None:
    org = CONTEXT.org_id
    jira = [d for d in EVERY if d.connector_id == JIRA]
    store = GenerationalCatalogStore(config)
    await store.save_scope(org, JIRA, jira)
    await CoverageStore(config).update(org, JIRA, lambda _: {d.key: INDEXED for d in jira})
    monkeypatch.setattr(lookup_module, "_caches", {})
    monkeypatch.setattr(op, "load_catalog", ra.load_catalog)
    world["state"]["config_service"] = config

    ok, warm = await _find(world, **use)
    assert ok and "Severity" in warm and "High" in warm
    # Another process closes the field: a store of its own over the same keys.
    closed_scope = [dataclasses.replace(d, visibility=Visibility.RESTRICTED) if d.key == SEVERITY else d for d in jira]
    await GenerationalCatalogStore(config).save_scope(org, JIRA, closed_scope)
    closed = await _find(world, **use)
    assert "Severity (" not in closed[1] and "High (" not in closed[1]
    monkeypatch.setattr(lookup_module, "_caches", {})
    assert closed == await _find(world, **use)
