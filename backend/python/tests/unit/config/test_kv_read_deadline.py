"""A paused store never answers: a read is a ConfigStoreUnavailable (503) within KV_OPERATION_TIMEOUT_MS, as in Node,
instead of a request that waits for the client's own timeouts (tens of seconds)."""

import asyncio
import logging
import time
from unittest.mock import patch

import pytest

from app.config.configuration_service import (
    ConfigStoreUnavailable,
    ConfigurationService,
)

log = logging.getLogger("kv-read-deadline")


class _Paused:
    async def get_key(self, key: str, **_: object) -> None:
        await asyncio.sleep(3600)

    get_raw = get_key


def _service() -> ConfigurationService:
    with (
        patch.dict("os.environ", {"SECRET_KEY": "k"}),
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
    assert time.monotonic() - started < 2


async def test_a_read_for_update_of_a_paused_store_is_a_503_within_the_deadline() -> (
    None
):
    started = time.monotonic()
    with pytest.raises(ConfigStoreUnavailable):
        await _service().update_config(
            "/services/oauth/linear", lambda current: current
        )
    assert time.monotonic() - started < 2


async def test_a_default_read_answers_its_default_within_the_deadline() -> None:
    assert (
        await _service().get_config(
            "/services/oauth/linear", default="d", use_cache=False
        )
        == "d"
    )


@pytest.mark.parametrize("ttl", [0, -1])
async def test_a_ttl_that_is_not_positive_is_refused_not_read_as_no_ttl(ttl: int) -> None:
    with pytest.raises(ValueError, match="ttl_seconds"):
        await _service().set_config("/services/agents/parked-turns/c1", {"x": 1}, ttl_seconds=ttl)
