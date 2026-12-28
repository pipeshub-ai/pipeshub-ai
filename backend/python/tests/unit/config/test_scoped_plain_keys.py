"""Keys the stores do not encrypt read as plain JSON, org-scoped or not, exactly as Node writes them.

Real ``EncryptedKeyValueStore`` and ``ConfigurationService`` over the in-memory backend. The bytes are what Node's
``KeyValueStoreService`` writes for these keys (``JSON.stringify`` of the value, no cipher).
"""

import hashlib
import json
import logging
from unittest.mock import patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("test-scoped-plain")
VALUE = {"parentOrgId": "parent1", "aiModels": True, "smtp": True}


def _service(inner: InMemoryKeyValueStore, secret: str = "key-A") -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, kv)


@pytest.mark.parametrize(
    "key",
    ["/services/inheritance", "org1/services/inheritance", "org1/services/storage", "org1/services/mcp/accessPolicy/p1"],
)
async def test_plain_json_under_a_plain_key_reads_as_its_value(key: str) -> None:
    inner = InMemoryKeyValueStore(log)
    await inner.create_key(key, VALUE, overwrite=True)
    assert await _service(inner).get_config(key) == VALUE


@pytest.mark.parametrize("key", ["org1/services/storage", "org1/services/inheritance"])
async def test_python_writes_an_org_scoped_plain_key_as_plain_json(key: str) -> None:
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    assert await service.set_config(key, VALUE)
    stored = json.loads(await inner.get_raw(key))
    if isinstance(stored, str):  # the in-memory serializer quotes the JSON text the encrypted store hands it
        stored = json.loads(stored)
    assert stored == VALUE
