"""``recover regenerate`` leaves ``/services/secretKeys`` empty until the Node API's start fills it, and parsing and the
other services can be up before it has: each reader must fail or wait, never sign or check with no secret."""
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from app.config import configuration_service
from app.config.configuration_service import ConfigurationService
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.core import envelope
from app.core.signed_url import SignedUrlConfig

if TYPE_CHECKING:
    from collections.abc import Coroutine

SECRET_KEYS = "/services/secretKeys"


def _empty() -> AsyncMock:
    return AsyncMock(get_config=AsyncMock(return_value={}))


async def test_no_url_is_signed_with_an_unfilled_entry() -> None:
    with pytest.raises(ValueError, match="Private key"):
        await SignedUrlConfig.create(_empty())


async def test_no_message_key_is_derived_from_an_unfilled_entry() -> None:
    retries: list[str] = []

    def not_run(retry: Coroutine[object, object, None], *, name: str) -> None:
        retry.close()
        retries.append(name)

    with patch.object(envelope, "configure") as configured, patch.object(envelope.asyncio, "sleep", AsyncMock()), \
            patch.object(envelope, "spawn_detached", not_run), patch.object(envelope, "_retry_task", []):
        await envelope.configure_from_config(_empty())
    assert [call.args for call in configured.call_args_list] == [(None,)]
    assert retries == ["envelope-key-retry"]  # it waits for the key rather than give up on it


async def test_the_entry_is_read_again_while_it_is_empty_although_no_notification_came() -> None:
    """A reader that was up before the entry was filled must not hold the empty one for good."""
    inner = InMemoryKeyValueStore(SimpleNamespace(debug=lambda *_a, **_k: None))
    await inner.create_key(SECRET_KEYS, {})
    with patch.object(ConfigurationService, "_start_watch", lambda _s: None), \
            patch.dict("os.environ", {"SECRET_KEY": "0123456789abcdef-random-enough-for-a-test"}):
        service = ConfigurationService(SimpleNamespace(debug=lambda *_a, **_k: None, info=lambda *_a, **_k: None,
                                                       warning=lambda *_a, **_k: None, error=lambda *_a, **_k: None), inner)
    now = [1000.0]
    with patch.object(configuration_service, "time", SimpleNamespace(monotonic=lambda: now[0])):
        assert await service.get_config(SECRET_KEYS, use_cache=True) == {}
        await inner.create_key(SECRET_KEYS, {"jwtSecret": "j"})

        now[0] += 1  # still trusted: not every read of an empty entry goes to the store
        assert await service.get_config(SECRET_KEYS, use_cache=True) == {}
        now[0] += 600
        assert await service.get_config(SECRET_KEYS, use_cache=True) == {"jwtSecret": "j"}
