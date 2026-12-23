"""A key an earlier release wrote encrypted (registry ``legacyEncryptedPlain``) is still written in that form, so a
rollback to that release reads what this one wrote. The earlier release's read is reproduced below: the backend's JSON
deserializer, then the cipher, then ``json.loads``, for every key it did not list as plain (it listed only
endpoints, storage, migrations and deployment, all under ``/services/``).
"""

import hashlib
import io
import json
import logging
from unittest.mock import patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.key_fence import FENCE_KEY, fence_value, fingerprint_of_secret
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.recover_main import EXIT_OK, Recovery
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("test-legacy-family-rollback")
SECRET = "key-A-random-enough"
STRATEGY = "/services/vectordb/collection_strategy"


def _store(inner: InMemoryKeyValueStore) -> EncryptedKeyValueStore:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(SECRET.encode()).hexdigest(), log)
    kv.store = inner
    return kv


def _service(inner: InMemoryKeyValueStore) -> ConfigurationService:
    with patch.dict("os.environ", {"SECRET_KEY": SECRET, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, _store(inner))


def _read_as_the_earlier_release(inner: InMemoryKeyValueStore, raw: bytes) -> object:
    stored = json.loads(raw)
    assert isinstance(stored, str), "the earlier release decrypts a string; it cannot read a plain JSON value"
    return json.loads(_store(inner).encryption_service.decrypt(stored))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("/migrations/node_relation_v1", {"done": True, "migrated": 3, "timestamp": 1}),
        ("/migrations/kb_apps_v1", True),
        ("/migrations/class_units_backfill/2026.11.25", {"done": True}),
        ("/migrations/file_type_requeue", {"version": 2, "requeued": 5}),
        ("/migrations/service_account_kind_v1", {"version": 1, "done": True, "userIds": ["u1"]}),
        (STRATEGY, "single"),
    ],
)
@pytest.mark.parametrize("write", ["update_config", "set_config"])
async def test_a_fresh_write_reads_under_the_earlier_release(key: str, value: object, write: str) -> None:
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    if write == "update_config":
        await service.update_config(key, lambda _current: value)
    else:
        assert await service.set_config(key, value)

    raw = await inner.get_raw(key)
    assert _read_as_the_earlier_release(inner, raw) == value
    assert await service.get_config(key, use_cache=False) == value  # and this release reads it back


async def test_a_plain_key_outside_the_family_stays_plain() -> None:
    inner = InMemoryKeyValueStore(log)
    await _service(inner).update_config("/migrations/some_new_flag_v1", lambda _current: {"done": True})
    assert json.loads(json.loads(await inner.get_raw("/migrations/some_new_flag_v1"))) == {"done": True}  # JSON, no cipher


async def test_recover_set_strategy_writes_the_form_the_earlier_release_reads() -> None:
    inner = InMemoryKeyValueStore(log)
    await inner.create_key(FENCE_KEY, json.dumps(fence_value(fingerprint_of_secret(SECRET))), overwrite=True)
    assert await Recovery(_store(inner), io.StringIO()).set_strategy("single", ["records"]) == EXIT_OK
    assert _read_as_the_earlier_release(inner, await inner.get_raw(STRATEGY)) == "single"
