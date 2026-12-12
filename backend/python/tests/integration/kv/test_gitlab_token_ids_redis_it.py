"""The GitLab connector's memory of the accounts its token signed in as, on a real Redis through the encrypted store
production builds. A grant to a former token holder's address waits on this compare-and-set, so writers that race for
one id must neither be told "stored" for an address that is not, nor lose another writer's address, and the pause
between attempts must let a burst of them all land.

Needs Docker, and skips when REDIS_IT_HOST is unset (see test_redis_kv_store_it.py for the container):

  cd backend/python && REDIS_IT_HOST=localhost REDIS_IT_PORT=6390 \
    pytest tests/integration/kv/test_gitlab_token_ids_redis_it.py -m integration
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.connectors.sources.gitlab import token_ids
from app.connectors.sources.gitlab.token_ids import (
    TOKEN_IDS_KEY,
    read_token_ids,
    remember_token_id,
)
from app.utils.encryption.encryption_service import EncryptionService
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration]

LOGGER = logging.getLogger("gitlab-token-ids-redis-it")
SECRET = "0cc027328ec9b923d445ea7c80a544943a3ceef09e18ecd9636978ad88bc4771"


@pytest.fixture
async def config(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConfigurationService]:
    for name, value in {
        "KV_STORE_TYPE": "redis",
        "REDIS_HOST": it_backends.endpoint("REDIS_IT_HOST"),
        "REDIS_PORT": os.environ.get("REDIS_IT_PORT", "6379"),
        "REDIS_KV_PREFIX": f"pxh-it:{uuid.uuid4().hex[:8]}:kv:",
        "SECRET_KEY": SECRET,
    }.items():
        monkeypatch.setenv(name, value)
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
    await kv.close()


async def test_a_value_from_before_addresses_were_kept_is_merged_into(config: ConfigurationService) -> None:
    connector = f"c{uuid.uuid4().hex[:6]}"
    await config.set_config(f"{TOKEN_IDS_KEY.format(connector_id=connector)}12", True)
    assert await read_token_ids(config, connector) == {"12": set()}
    assert await remember_token_id(config, LOGGER, connector, "12", {"B@x.example"})
    assert await remember_token_id(config, LOGGER, connector, "12", {"c@x.example"})
    assert await read_token_ids(config, connector) == {"12": {"b@x.example", "c@x.example"}}


@pytest.mark.parametrize("writers", [2, token_ids._ATTEMPTS, 10])
async def test_writers_racing_for_one_id_keep_each_others_addresses(
        config: ConfigurationService, writers: int) -> None:
    connector = f"c{uuid.uuid4().hex[:6]}"
    addresses = [f"w{i}@x.example" for i in range(writers)]

    told = await asyncio.gather(*(remember_token_id(config, LOGGER, connector, "21", {a}) for a in addresses))

    stored = (await read_token_ids(config, connector)).get("21", set())
    assert stored == {a for a, ok in zip(addresses, told) if ok}, "every acknowledged address, and only those"
    # A writer loses a round only to another that lands, so with no more writers than attempts every one lands;
    # with more, one may lose every attempt and is refused, which its caller reports.
    if writers <= token_ids._ATTEMPTS:
        assert all(told), f"{told.count(False)} of {writers} writers were refused"
    else:
        assert any(told)
