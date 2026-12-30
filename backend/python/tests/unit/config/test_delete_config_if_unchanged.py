"""``delete_config_if_unchanged`` deletes only the value a read-for-update saw: a value written since is kept and the
call is a 409 ``ConfigConflict``; an outage is a 503, never a lost race."""

import hashlib
import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.config.configuration_service import (
    ConfigConflict,
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("delete-config-if-unchanged")
KEY = "/services/agent-tool-confirmations/org-1/agent-1"


def make() -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log)
    kv.store = InMemoryKeyValueStore(log)
    with patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}), \
         patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv)


async def test_the_value_that_was_read_is_deleted() -> None:
    svc = make()
    await svc.update_config(KEY, lambda _c: {"confirmedAt": 1})
    snapshot = await svc.read_config_for_update(KEY)

    await svc.delete_config_if_unchanged(KEY, snapshot)

    assert await svc.get_config(KEY, use_cache=False, raise_on_error=True) is None


async def test_a_value_written_since_the_read_is_kept() -> None:
    svc = make()
    await svc.update_config(KEY, lambda _c: {"confirmedAt": 1})
    snapshot = await svc.read_config_for_update(KEY)
    await svc.update_config(KEY, lambda _c: {"confirmedAt": 2})

    with pytest.raises(ConfigConflict):
        await svc.delete_config_if_unchanged(KEY, snapshot)

    assert await svc.get_config(KEY, use_cache=False, raise_on_error=True) == {"confirmedAt": 2}


async def test_a_read_of_nothing_deletes_nothing() -> None:
    svc = make()
    snapshot = await svc.read_config_for_update(KEY)
    await svc.update_config(KEY, lambda _c: {"confirmedAt": 3})

    await svc.delete_config_if_unchanged(KEY, snapshot)

    assert await svc.get_config(KEY, use_cache=False, raise_on_error=True) == {"confirmedAt": 3}


async def test_a_store_that_cannot_be_reached_is_503_not_a_conflict() -> None:
    svc = make()
    await svc.update_config(KEY, lambda _c: {"confirmedAt": 1})
    snapshot = await svc.read_config_for_update(KEY)

    with patch.object(type(svc.store), "compare_and_delete", new_callable=AsyncMock, side_effect=ConnectionError("down")), \
         pytest.raises(ConfigStoreUnavailable):
        await svc.delete_config_if_unchanged(KEY, snapshot)
