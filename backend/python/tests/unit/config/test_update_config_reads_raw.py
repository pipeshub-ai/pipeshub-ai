"""``update_config`` mutates what is stored, never what is cached: a value another process changed since this one cached it
must not be written back over."""

import hashlib
import logging
from unittest.mock import patch

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("update-config-reads-raw")


def make() -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log)
    kv.store = InMemoryKeyValueStore(log)
    with patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv)


async def test_the_mutator_sees_the_stored_value_not_the_cached_one() -> None:
    svc = make()
    await svc.set_config("/services/x", ["stored"])
    svc.cache["/services/x"] = ["stale"]  # another process changed the key; the invalidation has not arrived
    seen: list = []

    def mutate(current: list) -> list:
        seen.append(list(current))
        return [*current, "ours"]

    await svc.update_config("/services/x", mutate, default=[])

    assert seen == [["stored"]]
    assert await svc.get_config("/services/x", use_cache=False) == ["stored", "ours"]
