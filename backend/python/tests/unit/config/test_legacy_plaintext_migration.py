"""The one key released builds wrote as plaintext is re-encrypted once, in place, by compare-and-set; plaintext
anywhere else stays an error."""

import hashlib
import json
import logging
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.legacy_plaintext import (
    MIGRATION_FLAG_KEY,
    LegacyPlaintextMigrationFailed,
    reencrypt_legacy_plaintext_keys,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable

log = logging.getLogger("legacy-plaintext")
KEY = "/services/metricsCollection"
VALUE = {"enableMetricCollection": "true", "pushIntervalMs": 60000}


def make() -> tuple[ConfigurationService, InMemoryKeyValueStore]:
    inner = InMemoryKeyValueStore(log)
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv), inner


async def plant(inner: InMemoryKeyValueStore, key: str, value: object) -> None:
    """What a released build did: a JSON value written as it is."""
    await inner.create_key(key, value)


async def test_the_legacy_key_is_read_and_then_re_encrypted_once() -> None:
    svc, inner = make()
    await plant(inner, KEY, VALUE)
    assert await svc.get_config(KEY, use_cache=False) == VALUE  # tolerated until the migration has run

    counts = await reencrypt_legacy_plaintext_keys(svc, log)

    assert counts == {"reencrypted": 1, "already_encrypted": 0, "absent": 0}
    stored = await inner.get_key(KEY)
    assert isinstance(stored, str) and json.loads(svc.store.encryption_service.decrypt(stored)) == VALUE
    assert await svc.get_config(KEY, use_cache=False) == VALUE
    assert (await svc.get_config(MIGRATION_FLAG_KEY, use_cache=False))["done"] is True
    assert (await reencrypt_legacy_plaintext_keys(svc, log))["skipped"] == 1


async def test_an_absent_or_already_encrypted_key_is_left_alone() -> None:
    svc, inner = make()
    assert (await reencrypt_legacy_plaintext_keys(svc, log))["absent"] == 1
    svc2, inner2 = make()
    await svc2.set_config(KEY, VALUE)
    before = await inner2.get_raw(KEY)
    assert (await reencrypt_legacy_plaintext_keys(svc2, log))["already_encrypted"] == 1
    assert await inner2.get_raw(KEY) == before


async def test_a_concurrent_writer_is_not_overwritten() -> None:
    svc, inner = make()
    await plant(inner, KEY, VALUE)
    real = inner.compare_and_set
    calls = {"n": 0}

    async def raced(key: str, expected: object, new: object) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            await inner.create_key(key, {"enableMetricCollection": "false"})  # someone else wrote in between
        return await real(key, expected, new)

    inner.compare_and_set = raced  # type: ignore[method-assign]
    await reencrypt_legacy_plaintext_keys(svc, log)

    assert calls["n"] == 2  # the first swap lost, the second re-read and won
    assert (await svc.get_config(KEY, use_cache=False)) == {"enableMetricCollection": "false"}


async def test_failure_refuses_and_leaves_the_flag_unset() -> None:
    svc, inner = make()
    await plant(inner, KEY, VALUE)

    async def never(*_: object) -> bool:
        return False

    inner.compare_and_set = never  # type: ignore[method-assign]
    with pytest.raises(LegacyPlaintextMigrationFailed):
        await reencrypt_legacy_plaintext_keys(svc, log)
    assert await inner.get_key(KEY) == VALUE
    assert await svc.get_config(MIGRATION_FLAG_KEY, use_cache=False) is None


async def test_plaintext_under_any_other_encrypted_key_is_an_error() -> None:
    svc, inner = make()
    await plant(inner, "/services/oauth/jira", [{"_id": "a"}])
    with pytest.raises(SecretUnavailable) as raised:
        await svc.get_config("/services/oauth/jira", default=[])
    assert raised.value.reason == "plaintext"


@pytest.fixture(autouse=True)
def _restore_tolerance() -> Iterator[None]:
    import app.config.secret_keys as keys

    keys._legacy_tolerance_active = True
    yield
    keys._legacy_tolerance_active = True


async def test_an_upgrade_from_a_v0_5_0_shaped_store_ends_with_the_key_encrypted_and_plaintext_refused() -> None:
    # v0.5.0 left the metrics settings as plain JSON next to ordinary encrypted keys.
    svc, inner = make()
    await svc.set_config("/services/smtp", {"host": "smtp.example"})
    await plant(inner, KEY, {"enableMetricCollection": "true", "serverUrl": "https://m.example", "apiKey": "k", "installId": "i"})

    await reencrypt_legacy_plaintext_keys(svc, log)

    assert await svc.get_config("/services/smtp", use_cache=False) == {"host": "smtp.example"}
    assert (await svc.get_config(KEY, use_cache=False))["serverUrl"] == "https://m.example"
    stored = await inner.get_key(KEY)
    assert isinstance(stored, str) and stored.count(":") == 2
    # from now on plaintext under that key is an error like under any other
    await plant(inner, KEY, {"enableMetricCollection": "false"})
    with pytest.raises(SecretUnavailable) as raised:
        await svc.get_config(KEY, use_cache=False)
    assert raised.value.reason == "plaintext"


async def test_a_start_that_finds_the_flag_done_ends_the_tolerance_too() -> None:
    svc, inner = make()
    await reencrypt_legacy_plaintext_keys(svc, log)  # absent key: flag set
    import app.config.secret_keys as keys

    keys._legacy_tolerance_active = True
    assert (await reencrypt_legacy_plaintext_keys(svc, log))["skipped"] == 1
    assert keys.legacy_plaintext_allowed(KEY) is False
