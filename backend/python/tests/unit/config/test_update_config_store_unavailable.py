"""A read-modify-write that cannot reach the store answers 503 (``ConfigStoreUnavailable``), never a 500, and is
still the ``ConnectionError`` the store raised, so services that retry or log an outage see the class they did. A lost
race stays a 409 ``ConfigConflict``."""

import hashlib
import logging
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.config.configuration_service import (
    ConfigConflict,
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService
from app.utils.error_class import classify_error

log = logging.getLogger("update-config-store-unavailable")
KEY = "/services/smtp"


def make() -> tuple[ConfigurationService, InMemoryKeyValueStore]:
    inner = InMemoryKeyValueStore(log)
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv), inner


def _down(*_args: object, **_kwargs: object) -> None:
    raise ConnectionError("Failed to compare-and-set key: connection refused")


@pytest.mark.parametrize("step", ["read", "write"])
async def test_a_store_that_cannot_be_reached_is_503_not_500(step: str) -> None:
    svc, inner = make()
    await svc.update_config(KEY, lambda _c: {"host": "smtp.example.com"}, default={})
    before = dict(inner.store)
    target = "get_raw" if step == "read" else "compare_and_set"
    with patch.object(type(svc.store), target, new_callable=AsyncMock, side_effect=_down), pytest.raises(ConfigStoreUnavailable) as exc:
        await svc.update_config(KEY, lambda c: {**c, "port": 2525}, default={})

    err = exc.value
    assert isinstance(err, HTTPException) and isinstance(err, ConnectionError)
    assert err.status_code == 503 and err.key == KEY
    assert isinstance(err.__cause__, ConnectionError) and not isinstance(err.__cause__, ConfigStoreUnavailable)
    assert classify_error(err) == "unavailable"
    assert dict(inner.store) == before


async def test_a_lost_race_is_still_a_409_conflict() -> None:
    svc, _inner = make()
    with patch.object(type(svc.store), "compare_and_set", new_callable=AsyncMock, return_value=False), \
         patch("app.config.configuration_service.asyncio.sleep", new_callable=AsyncMock), pytest.raises(ConfigConflict) as exc:
        await svc.update_config(KEY, lambda _c: {"host": "x"}, default={}, max_attempts=2)
    assert exc.value.status_code == 409 and not isinstance(exc.value, ConfigStoreUnavailable)


async def test_read_config_for_update_and_write_config_if_unchanged_answer_the_same() -> None:
    svc, _inner = make()
    with patch.object(type(svc.store), "get_for_update", new_callable=AsyncMock, side_effect=_down), pytest.raises(ConfigStoreUnavailable):
        await svc.read_config_for_update(KEY, default={})
    snapshot = await svc.read_config_for_update(KEY, default={})
    with patch.object(type(svc.store), "compare_and_set", new_callable=AsyncMock, side_effect=_down), pytest.raises(ConfigStoreUnavailable):
        await svc.write_config_if_unchanged(KEY, snapshot, {"host": "x"})
