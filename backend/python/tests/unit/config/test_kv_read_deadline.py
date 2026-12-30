"""A paused store never answers: a read is a ConfigStoreUnavailable (503) within KV_OPERATION_TIMEOUT_MS, as in Node,
instead of a request that waits for the client's own timeouts (tens of seconds)."""

import asyncio
import logging
import time
from unittest.mock import AsyncMock, patch

import pytest

from app.api.middlewares.caller_role import nodejs_endpoint
from app.config.configuration_service import (
    NODE_ENDPOINT_ENV,
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.config.constants.service import config_node_constants

log = logging.getLogger("kv-read-deadline")


class _Paused:
    async def get_key(self, key: str, **_: object) -> None:
        await asyncio.sleep(3600)

    get_raw = get_key
    list_keys_in_directory = get_key


def _service() -> ConfigurationService:
    with (
        patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}),
        patch.object(ConfigurationService, "_start_watch"),
    ):
        return ConfigurationService(log, _Paused())


@pytest.fixture(autouse=True)
def _short_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KV_OPERATION_TIMEOUT_MS", "50")


async def test_a_raising_read_of_a_paused_store_is_a_503_within_the_deadline() -> None:
    started = time.monotonic()
    with pytest.raises(ConfigStoreUnavailable):
        await _service().get_config(
            "/services/oauth/linear", use_cache=False, raise_on_error=True
        )
    # wall-clock-ok: the unguarded read hangs for the store's own timeout, the deadline is 50 ms
    assert time.monotonic() - started < 2


async def test_a_read_for_update_of_a_paused_store_is_a_503_within_the_deadline() -> (
    None
):
    started = time.monotonic()
    with pytest.raises(ConfigStoreUnavailable):
        await _service().update_config(
            "/services/oauth/linear", lambda current: current
        )
    # wall-clock-ok: the unguarded read hangs for the store's own timeout, the deadline is 50 ms
    assert time.monotonic() - started < 2


async def test_a_default_read_answers_its_default_within_the_deadline() -> None:
    assert (
        await _service().get_config(
            "/services/oauth/linear", default="d", use_cache=False
        )
        == "d"
    )


async def test_a_known_node_address_outlives_a_paused_store_and_follows_a_save(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(NODE_ENDPOINT_ENV, raising=False)
    service = _service()
    key = config_node_constants.ENDPOINTS.value

    def store_answers(address: str) -> AsyncMock:
        return AsyncMock(return_value={"iam": {"endpoint": address}})

    with patch.object(service.store, "get_key", store_answers("http://localhost:3001")):
        assert await nodejs_endpoint(service) == "http://localhost:3001"
    # The store is paused again: the address read before is used, not the default port.
    assert await nodejs_endpoint(service) == "http://localhost:3001"

    service._invalidation_callback(key)  # another process saved the endpoints
    with patch.object(service.store, "get_key", store_answers("http://node:4000")):
        assert await nodejs_endpoint(service) == "http://node:4000"


@pytest.mark.parametrize("ttl", [0, -1])
async def test_a_ttl_that_is_not_positive_is_refused_not_read_as_no_ttl(ttl: int) -> None:
    with pytest.raises(ValueError, match="ttl_seconds"):
        await _service().set_config("/services/agents/parked-turns/c1", {"x": 1}, ttl_seconds=ttl)


async def test_a_listing_of_a_paused_store_is_a_503_within_the_listing_deadline() -> None:
    started = time.monotonic()
    with pytest.raises(ConfigStoreUnavailable):
        await _service().list_keys_in_directory("/services/toolsets/")
    # Node's KV_LIST_TIMEOUT_FACTOR (6) times the 50 ms set here.
    # wall-clock-ok: the unguarded read hangs for the store's own timeout, the deadline is 50 ms
    assert 0.3 <= time.monotonic() - started < 2


async def test_a_listing_may_take_longer_than_one_read() -> None:
    service = _service()

    async def slow(_directory: str) -> list[str]:
        await asyncio.sleep(0.1)
        return ["/services/toolsets/i/u"]

    with patch.object(service.store, "list_keys_in_directory", slow):
        assert await service.list_keys_in_directory("/services/toolsets/") == ["/services/toolsets/i/u"]


async def test_a_listing_the_store_refuses_is_a_503() -> None:
    service = _service()

    async def refused(_directory: str) -> list[str]:
        raise ConnectionError("Failed to list keys in directory: refused")

    with patch.object(service.store, "list_keys_in_directory", refused), pytest.raises(ConfigStoreUnavailable):
        await service.list_keys_in_directory("/services/toolsets/")
