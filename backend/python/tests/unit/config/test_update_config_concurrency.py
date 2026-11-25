"""Concurrent writers through the real primitive: no write is ever lost, and a writer that keeps losing gets a 409.

Real ``ConfigurationService`` over the real ``EncryptedKeyValueStore`` and the in-memory backend, with 2 ms of latency on
every backend call so that the writers interleave between their read and their compare-and-set.
"""

import asyncio
import hashlib
import logging
from unittest.mock import patch

import pytest

from app.config.configuration_service import ConfigConflict, ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("test-update-config-concurrency")
KEY = "/services/connectors/c1/config"


class _SlowStore(InMemoryKeyValueStore):
    async def get_raw(self, key: str) -> bytes | None:
        await asyncio.sleep(0.002)
        return await super().get_raw(key)

    async def compare_and_set(self, key: str, expected_raw: bytes | None, new_value: object) -> bool:
        await asyncio.sleep(0.002)
        return await super().compare_and_set(key, expected_raw, new_value)


def _service(inner: InMemoryKeyValueStore) -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"key-A").hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": "key-A", "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, kv)


async def test_two_writers_to_different_fields_of_one_key_both_land() -> None:
    """An admin save of the sync settings races a token refresh that rotates the credentials: both changes stay."""
    inner = _SlowStore(log)
    admin, refresher = _service(inner), _service(inner)
    assert await admin.create_config_if_absent(KEY, {"sync": {"strategy": "MANUAL"}, "credentials": {"refresh_token": "r1"}})
    both_read = asyncio.Barrier(2)
    attempts = {"admin": 0, "refresh": 0}

    async def admin_change(current: dict) -> dict:
        attempts["admin"] += 1
        if attempts["admin"] == 1:
            await both_read.wait()
        return {**current, "sync": {"strategy": "SCHEDULED"}}

    async def refresh_change(current: dict) -> dict:
        attempts["refresh"] += 1
        if attempts["refresh"] == 1:
            await both_read.wait()
        return {**current, "credentials": {"refresh_token": "r2"}}

    await asyncio.gather(admin.update_config(KEY, admin_change), refresher.update_config(KEY, refresh_change))

    stored = await admin.get_config(KEY, use_cache=False)
    assert stored == {"sync": {"strategy": "SCHEDULED"}, "credentials": {"refresh_token": "r2"}}
    assert attempts["admin"] + attempts["refresh"] == 3  # exactly one of them lost the first race and re-read


async def test_twenty_simultaneous_writers_lose_no_write_and_a_leftover_conflict_is_a_409() -> None:
    inner = _SlowStore(log)
    services = [_service(inner) for _ in range(20)]
    assert await services[0].create_config_if_absent(KEY, {"items": []})

    async def append(index: int) -> str:
        try:
            await services[index].update_config(KEY, lambda current: {**current, "items": [*current["items"], index]})
        except ConfigConflict:
            return "conflict"
        return "ok"

    outcomes = await asyncio.gather(*(append(i) for i in range(20)))

    stored = (await services[0].get_config(KEY, use_cache=False))["items"]
    succeeded = {i for i, outcome in enumerate(outcomes) if outcome == "ok"}
    print(f"20 writers: {len(succeeded)} succeeded, {outcomes.count('conflict')} got 409, stored {len(stored)}")
    assert set(stored) == succeeded, "a write that reported success is missing (lost update), or one that failed landed"
    assert len(stored) == len(set(stored))
    assert len(succeeded) >= 15  # lockstep retries let only max_attempts writers through per burst


@pytest.mark.parametrize("attempts", [1, 3])
async def test_a_writer_that_keeps_losing_gets_a_conflict_and_writes_nothing(attempts: int) -> None:
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    assert await service.create_config_if_absent(KEY, {"n": 0})
    other = _service(inner)

    async def mutate(current: dict) -> dict:
        await other.update_config(KEY, lambda c: {"n": c["n"] + 1})  # someone always wins between our read and swap
        return {"n": -1}

    with pytest.raises(ConfigConflict):
        await service.update_config(KEY, mutate, max_attempts=attempts)
    assert (await service.get_config(KEY, use_cache=False))["n"] == attempts
