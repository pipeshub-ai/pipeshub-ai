"""The secret-bearing key registry, the refusal of a plain overwrite, and plaintext under an encrypted key."""

import hashlib
import logging
from unittest.mock import patch

import pytest

from app.config.configuration_service import ConfigurationService, PlainWriteRefused
from app.config.constants.service import config_node_constants
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.etcd.etcd3_encrypted_store import Etcd3EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.secret_key_registry_data import REGISTRY
from app.config.secret_keys import (
    COMPONENT_SEALED_KEYS,
    LEGACY_PLAINTEXT_KEYS,
    UNENCRYPTED_KEYS,
    UNENCRYPTED_PREFIXES,
    is_secret_bearing,
    is_unencrypted_key,
    merged_unencrypted_keys,
)
from app.edition import extra_unencrypted_keys
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable

log = logging.getLogger("secret-keys")


def make(store_cls=EncryptedKeyValueStore) -> tuple[ConfigurationService, InMemoryKeyValueStore]:
    inner = InMemoryKeyValueStore(log)
    kv = store_cls.__new__(store_cls)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv), inner


def test_a_key_is_secret_bearing_exactly_when_the_encrypted_store_encrypts_it() -> None:
    for key in UNENCRYPTED_KEYS:
        assert not is_secret_bearing(key)
    assert not is_secret_bearing(UNENCRYPTED_PREFIXES[0] + "member")
    assert not is_secret_bearing("/migrations/kb_apps_v1")  # markers, not secrets
    for key in ("/services/oauth/jira", "org1/services/smtp", "/services/connectors/c1/config", "/anything/else"):
        assert is_secret_bearing(key) and not is_unencrypted_key(key)
    assert set(UNENCRYPTED_KEYS) == {
        config_node_constants.ENDPOINTS.value,
        config_node_constants.STORAGE.value,
        config_node_constants.MIGRATIONS.value,
        config_node_constants.DEPLOYMENT.value,
        "/services/inheritance",
        "/services/keyFence",  # the key fence: a fingerprint every process must read, whatever key it holds
        "/services/vectordb/collection_strategy",  # a layout name, no secret: readable whatever key a process holds
        config_node_constants.PRECISION_VERDICT.value,  # the weight-precision verdict the Node health route reads
        "/system/dataEdition",  # the edition stamp: an edition name, read at boot whatever key a process holds
        "/system/setupTokenSeed",  # a random seed: no token without SECRET_KEY, so nothing to hide
    } | set(extra_unencrypted_keys())  # the plain keys this build adds through its extension point


def test_a_build_adds_a_plain_key_only_when_the_shared_registry_does_not_classify_it() -> None:
    assert merged_unencrypted_keys(("/services/added/key",)) == (*REGISTRY["unencryptedKeys"], "/services/added/key")
    for key in (
        config_node_constants.STORAGE.value,  # already plain
        UNENCRYPTED_PREFIXES[0] + "member",  # plain through a prefix
        LEGACY_PLAINTEXT_KEYS[0],
        COMPONENT_SEALED_KEYS[0],
        "org1/services/added/key",  # not an unscoped path
    ):
        with pytest.raises(RuntimeError, match="shared registry does not classify"):
            merged_unencrypted_keys((key,))


def test_both_stores_share_the_registry() -> None:
    from app.config.providers import encrypted_store, etcd

    assert encrypted_store.is_unencrypted_key is is_unencrypted_key
    assert etcd.etcd3_encrypted_store.is_unencrypted_key is is_unencrypted_key


async def test_a_secret_bearing_key_can_be_created_but_not_overwritten_by_set_config() -> None:
    svc, inner = make()
    assert await svc.set_config("/services/oauth/x", [1]) is True
    before = await inner.get_raw("/services/oauth/x")
    with pytest.raises(PlainWriteRefused):
        await svc.set_config("/services/oauth/x", [2])
    assert await inner.get_raw("/services/oauth/x") == before
    assert await svc.update_config("/services/oauth/x", lambda current: [*current, 2]) is True
    assert await svc.get_config("/services/oauth/x", use_cache=False) == [1, 2]


async def test_plaintext_keys_and_leases_can_still_be_set() -> None:
    svc, _ = make()
    for _ in range(2):
        assert await svc.set_config(config_node_constants.ENDPOINTS.value, {"a": 1})
        assert await svc.set_config("/services/lock/x", {"held": 1}, ttl_seconds=30)


async def test_the_emergency_switch_turns_the_refusal_off(monkeypatch) -> None:
    svc, _ = make()
    assert await svc.set_config("/services/oauth/x", [1])
    monkeypatch.setenv("CONFIG_STRICT_SECRET_WRITES", "false")
    assert await svc.set_config("/services/oauth/x", [2]) is True


@pytest.mark.parametrize("store_cls", [EncryptedKeyValueStore, Etcd3EncryptedKeyValueStore])
@pytest.mark.parametrize("plain", [{"clientSecret": "planted"}, [1, 2], 5])
async def test_plain_json_under_an_encrypted_key_is_an_error_not_a_value(store_cls, plain) -> None:
    svc, inner = make(store_cls)
    await inner.create_key("/services/oauth/x", plain)
    with pytest.raises(SecretUnavailable) as raised:
        await svc.get_config("/services/oauth/x", default=[])
    assert raised.value.reason == "plaintext"
    with pytest.raises(SecretUnavailable):
        await svc.update_config("/services/oauth/x", lambda current: [*current, 1], default=[])
    assert await inner.get_key("/services/oauth/x") == plain  # nothing was written over it


async def test_the_rollback_switch_logs_an_error_at_startup_and_on_every_blind_overwrite(monkeypatch, caplog) -> None:
    monkeypatch.setenv("CONFIG_STRICT_SECRET_WRITES", "false")
    svc, _ = make()
    svc.logger = logging.getLogger("rollback-switch")
    caplog.set_level(logging.ERROR, logger="rollback-switch")
    assert await svc.set_config("/services/oauth/x", [1])
    assert await svc.set_config("/services/oauth/x", [2])
    messages = [r.getMessage() for r in caplog.records]
    assert sum("overwriting a secret-bearing key" in m for m in messages) == 2
