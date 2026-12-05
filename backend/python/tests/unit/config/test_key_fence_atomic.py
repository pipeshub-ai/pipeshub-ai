"""The key fence is compared in the same store operation as the write it guards.

The race this closes: a process holding key A reads the fence (it names A), then ``recover adopt-key`` moves the fence to
key B, then the process writes a secret encrypted with A. A fence read before the write cannot stop that write; a write
that compares the fence itself can. Here the fence is moved at the last moment, inside the backend call that does the
write, and every secret write and delete must be refused with nothing changed.
"""
import hashlib
import json
import logging
from unittest.mock import patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.key_fence import (
    FENCE_KEY,
    KeyFence,
    KeyFenced,
    ensure_key_fence,
    fence_value,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService
from tests.integration.kv.cas_cases import (
    check_a_guarded_write_needs_the_guard_in_the_same_operation,
)

log = logging.getLogger("test-key-fence-atomic")
A, B = "key-A-random-enough", "key-B-random-enough"
SMTP = {"host": "smtp.example", "fromEmail": "a@example.com", "password": "pw"}
KEY = "org1/services/smtp"


def _hex(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _store(inner: InMemoryKeyValueStore, secret: str) -> EncryptedKeyValueStore:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", _hex(secret), log)
    kv.store = inner
    return kv


def _service(inner: InMemoryKeyValueStore, secret: str) -> ConfigurationService:
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, _store(inner, secret))


async def _install() -> tuple[InMemoryKeyValueStore, ConfigurationService]:
    inner = InMemoryKeyValueStore(log)
    a = _service(inner, A)
    assert await a.create_config_if_absent(KEY, SMTP)
    await ensure_key_fence(a.store, "connectors", log)
    return inner, a


def _adopt_b_inside_the_write(inner: InMemoryKeyValueStore) -> None:
    """Every backend write and delete first moves the fence to key B: adopt-key landing after the process's fence
    check and before its write."""
    moved = json.dumps(fence_value(KeyFence(inner, _hex(B)).fp))

    def wrap(name: str) -> None:
        original = getattr(inner, name)

        async def call(key: str, *args, **kwargs) -> object:
            if key != FENCE_KEY:
                await InMemoryKeyValueStore.create_key(inner, FENCE_KEY, moved, overwrite=True)
            return await original(key, *args, **kwargs)

        setattr(inner, name, call)

    for name in ("compare_and_set", "compare_and_delete", "create_key", "update_value", "delete_key"):
        wrap(name)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["update_config", "set_config_create", "delete_config", "store_cas", "store_create",
                                       "store_delete", "store_compare_and_delete"])
async def test_a_fence_moved_between_the_check_and_the_write_stops_the_write(operation: str) -> None:
    inner, a = await _install()
    before = await inner.get_raw(KEY)
    _adopt_b_inside_the_write(inner)

    with pytest.raises(KeyFenced):
        if operation == "update_config":
            await a.update_config(KEY, lambda current: {**current, "host": "other"})
        elif operation == "set_config_create":
            await a.set_config("org1/services/webSearch", {"providers": []})
        elif operation == "delete_config":
            await a.delete_config(KEY)
        elif operation == "store_cas":
            await a.store.compare_and_set(KEY, before, {**SMTP, "host": "other"})
        elif operation == "store_create":
            await a.store.create_key(KEY, {**SMTP, "host": "other"}, overwrite=True)
        elif operation == "store_delete":
            await a.store.delete_key(KEY)
        else:
            await a.store.compare_and_delete(KEY, before)

    assert await inner.get_raw(KEY) == before
    assert await inner.get_raw("org1/services/webSearch") is None


@pytest.mark.asyncio
async def test_with_the_fence_unchanged_the_guarded_writes_land() -> None:
    inner, a = await _install()
    assert await a.update_config(KEY, lambda current: {**current, "host": "other"})
    assert (await a.get_config(KEY, use_cache=False))["host"] == "other"
    assert await a.store.create_key(KEY, SMTP, overwrite=True)
    assert await a.store.create_key("org1/services/webSearch", {"providers": []}, overwrite=False)
    assert not await a.store.create_key("org1/services/webSearch", {"providers": []}, overwrite=False)
    assert await a.store.delete_key("org1/services/webSearch")
    assert not await a.store.delete_key("org1/services/webSearch")


@pytest.mark.asyncio
async def test_a_plain_key_is_written_without_the_fence() -> None:
    inner, a = await _install()
    _adopt_b_inside_the_write(inner)
    assert await a.set_config("/services/endpoints", {"x": 1})


@pytest.mark.asyncio
async def test_the_in_memory_backend_keeps_the_guard_contract() -> None:
    await check_a_guarded_write_needs_the_guard_in_the_same_operation(InMemoryKeyValueStore(log), "/g/k", "/g/fence")
