"""Two writers of a user's hand-over record, or of an org purge's wait record, never lose each other's change.

Real ``ConfigurationService`` over the real ``EncryptedKeyValueStore`` and the in-memory backend. Every backend call
yields, so concurrent writers interleave between their read and their write.
"""

import asyncio
import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import patch

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.services.principal_lifecycle.org_purge import _settle, indexing_wait_key
from app.services.principal_lifecycle.user_handover import handover_key, record_handover
from app.services.vector_db.collection_epoch import sweep_window_seconds
from app.utils.encryption.encryption_service import EncryptionService
from tests.unit.services.principal_lifecycle.support import FakeGraph

log = logging.getLogger("test-purge-state-write-races")
ORG = "o1"
# At least 32 characters: shorter secret keys are refused at startup.
SECRET_KEY = "race-test-secret-key-0123456789abcdef"


class _SlowStore(InMemoryKeyValueStore):
    async def get_key(self, key: str, **kwargs: object) -> object:
        await asyncio.sleep(0.002)
        return await super().get_key(key, **kwargs)

    async def get_raw(self, key: str) -> bytes | None:
        await asyncio.sleep(0.002)
        return await super().get_raw(key)

    async def create_key(self, key: str, value: object, overwrite: bool = True, ttl: int | None = None) -> bool:
        await asyncio.sleep(0.002)
        return await super().create_key(key, value, overwrite=overwrite, ttl=ttl)

    async def compare_and_set(self, key: str, expected_raw: bytes | None, new_value: object, **kwargs: object) -> bool:
        await asyncio.sleep(0.002)
        return await super().compare_and_set(key, expected_raw, new_value, **kwargs)


class _DeletedAfterFirstRead(InMemoryKeyValueStore):
    """Another pass deletes ``key`` right after the first read of it returns, before the reader writes."""

    def __init__(self, logger: logging.Logger, key: str) -> None:
        super().__init__(logger)
        self.watched = key
        self.armed = False
        self.deleted = False

    async def _after_read(self, key: str) -> None:
        if self.armed and key == self.watched and not self.deleted:
            self.deleted = True
            await super().delete_key(key)

    async def get_key(self, key: str, **kwargs: object) -> object:
        value = await super().get_key(key, **kwargs)
        await self._after_read(key)
        return value

    async def get_raw(self, key: str) -> bytes | None:
        value = await super().get_raw(key)
        await self._after_read(key)
        return value


class _SetAfterFirstRead(_DeletedAfterFirstRead):
    """Another pass writes ``value`` to ``key`` right after the first read of it returns, before the reader writes."""

    def __init__(self, logger: logging.Logger, key: str, value: dict) -> None:
        super().__init__(logger, key)
        self.value = value

    async def _after_read(self, key: str) -> None:
        if self.armed and key == self.watched and not self.deleted:
            self.deleted = True
            await InMemoryKeyValueStore.create_key(self, key, self.value)


def _service(inner: InMemoryKeyValueStore) -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(SECRET_KEY.encode()).hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": SECRET_KEY}), patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, kv)


async def test_two_hand_overs_recorded_at_once_keep_both_items() -> None:
    inner = _SlowStore(log)
    first, second = _service(inner), _service(inner)

    async def record(service: ConfigurationService, item_id: str) -> None:
        await record_handover(FakeGraph(), service, ORG, "u1", heir_user_id="admin1", heir_key="hk", items=[{"c": "apps", "id": item_id}])

    await asyncio.gather(record(first, "kb-1"), record(second, "kb-2"))

    stored = await first.get_config(handover_key(ORG, "u1"), use_cache=False)
    assert sorted(i["id"] for i in stored["items"]) == ["kb-1", "kb-2"]


async def test_settle_does_not_bring_back_a_wait_record_another_pass_erased() -> None:
    key = indexing_wait_key(ORG)
    inner = _DeletedAfterFirstRead(log, key)
    service = _service(inner)
    assert await service.create_config_if_absent(key, {"since": 1, "skipped": ["r1"]})
    inner.armed = True

    assert await _settle(SimpleNamespace(config_service=service), ORG, now=10_000) is None

    assert inner.deleted
    assert await service.get_config(key, use_cache=False) is None


async def test_settle_keeps_the_settle_start_another_pass_recorded() -> None:
    key = indexing_wait_key(ORG)
    inner = _SetAfterFirstRead(log, key, {"since": 1, "skipped": ["r1"], "settleFrom": 5_000})
    service = _service(inner)
    assert await service.create_config_if_absent(key, {"since": 1, "skipped": ["r1"]})
    inner.armed = True

    # The window counts from the recorded start, so it is over here; counted from now it would still be open.
    now = 5_000 + int(sweep_window_seconds() * 1000)

    assert await _settle(SimpleNamespace(config_service=service), ORG, now=now) is None

    stored = await service.get_config(key, use_cache=False)
    assert stored["settleFrom"] == 5_000
