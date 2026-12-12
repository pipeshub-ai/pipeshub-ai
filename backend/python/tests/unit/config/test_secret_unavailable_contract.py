"""a stored secret that cannot be decrypted is an error, never an absent value.

Every reader is handed a value that is present but unreadable (written under another key, damaged, in a format
the cipher does not write). None may answer ``default``, the environment fallback or ``None``, with or without
``raise_on_error``; each raises ``SecretUnavailable``.
"""

import hashlib
import logging

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.constants.service import config_node_constants
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.etcd.etcd3_encrypted_store import Etcd3EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import (
    DecryptionError,
    EncryptionService,
    SecretUnavailable,
)

log = logging.getLogger("secret-unavailable-contract")
KEY = "/services/oauth/jira"
RIGHT = hashlib.sha256(b"the-right-key").hexdigest()
WRONG = hashlib.sha256(b"some-other-key").hexdigest()


def cipher(hex_key: str) -> EncryptionService:
    return EncryptionService("aes-256-gcm", hex_key, log)


def unreadable_values() -> dict[str, str]:
    other = cipher(WRONG)
    return {
        "tag_failure": other.encrypt('[{"_id": "a"}]'),
        "unknown_format_garbage": "this is not a ciphertext",
        "unknown_format_bad_hex": "zz:yy:xx",
        "unknown_format_four_parts": "aa:bb:cc:dd",
        "decrypts_to_non_json": cipher(RIGHT).encrypt("{{{ not json"),
    }


@pytest.fixture(params=list(unreadable_values()))
def unreadable(request) -> str:
    return unreadable_values()[request.param]


def encrypted_store() -> EncryptedKeyValueStore:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = cipher(RIGHT)
    kv.store = InMemoryKeyValueStore(log)
    return kv


@pytest.fixture
def config_service(monkeypatch) -> ConfigurationService:
    monkeypatch.setenv("SECRET_KEY", "unit-test")
    monkeypatch.setenv("PIPESHUB_HARDENED", "false")  # a key this short
    monkeypatch.setenv("KAFKA_BROKERS", "broker:9092")  # an environment fallback exists for the Kafka key
    return ConfigurationService(log, encrypted_store())


async def put(svc: ConfigurationService, key: str, stored: str) -> None:
    await svc.store.store.create_key(key, stored)


@pytest.mark.parametrize("raise_on_error", [False, True])
async def test_encrypted_store_get_key_raises(unreadable: str, raise_on_error: bool) -> None:
    kv = encrypted_store()
    await kv.store.create_key(KEY, unreadable)
    with pytest.raises(SecretUnavailable) as excinfo:
        await kv.get_key(KEY, raise_on_error=raise_on_error)
    assert excinfo.value.key == KEY
    assert excinfo.value.reason in {"tag_failure", "unknown_format"}


@pytest.mark.parametrize("raise_on_error", [False, True])
@pytest.mark.parametrize("default", [None, [], {"fallback": True}])
async def test_config_service_get_config_ignores_default(
    config_service, unreadable: str, default, raise_on_error: bool
) -> None:
    await put(config_service, KEY, unreadable)
    with pytest.raises(SecretUnavailable):
        await config_service.get_config(KEY, default=default, raise_on_error=raise_on_error)


async def test_config_service_does_not_use_the_environment_fallback(config_service, unreadable: str) -> None:
    key = config_node_constants.KAFKA.value
    await put(config_service, key, unreadable)
    with pytest.raises(SecretUnavailable):
        await config_service.get_config(key, default=None)
    with pytest.raises(SecretUnavailable):
        await config_service.get_config(key, default=None, raise_on_error=True)


async def test_update_config_raises_and_writes_nothing(config_service, unreadable: str) -> None:
    await put(config_service, KEY, unreadable)
    before = await config_service.store.get_raw(KEY)
    with pytest.raises(SecretUnavailable):
        await config_service.update_config(KEY, {"replaced": True})
    assert await config_service.store.get_raw(KEY) == before


async def test_read_for_update_and_cas_raise_and_write_nothing(config_service, unreadable: str) -> None:
    await put(config_service, KEY, unreadable)
    before = await config_service.store.get_raw(KEY)
    with pytest.raises(SecretUnavailable):
        await config_service.read_config_for_update(KEY, default=[])
    with pytest.raises(SecretUnavailable):
        await config_service.update_config(KEY, lambda value: [*value, "new"], default=[])
    assert await config_service.store.get_raw(KEY) == before


async def test_a_missing_key_is_still_missing(config_service) -> None:
    assert await config_service.get_config("/services/never/written", default="d") == "d"
    assert (await config_service.read_config_for_update("/services/never/written", default=[])).raw is None


async def test_a_readable_value_round_trips(config_service) -> None:
    assert await config_service.set_config(KEY, [{"_id": "a"}])
    assert await config_service.get_config(KEY, use_cache=False) == [{"_id": "a"}]


@pytest.mark.parametrize("raise_on_error", [False, True])
async def test_etcd_encrypted_store_get_key_raises(unreadable: str, raise_on_error: bool) -> None:
    kv = Etcd3EncryptedKeyValueStore.__new__(Etcd3EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = cipher(RIGHT)
    kv.store = InMemoryKeyValueStore(log)
    await kv.store.create_key(KEY, unreadable)
    with pytest.raises(SecretUnavailable):
        await kv.get_key(KEY, raise_on_error=raise_on_error)


def test_both_decrypt_failures_are_typed_and_stay_decryption_errors() -> None:
    with pytest.raises(SecretUnavailable) as tag:
        cipher(RIGHT).decrypt(cipher(WRONG).encrypt("x"))
    assert tag.value.reason == "tag_failure"
    with pytest.raises(SecretUnavailable) as fmt:
        cipher(RIGHT).decrypt("not-a-ciphertext")
    assert fmt.value.reason == "unknown_format"
    assert isinstance(tag.value, DecryptionError)  # callers that caught the old error still do


def test_the_error_carries_no_value() -> None:
    ciphertext = cipher(WRONG).encrypt("super-secret-plaintext")
    with pytest.raises(SecretUnavailable) as excinfo:
        cipher(RIGHT).decrypt(ciphertext)
    text = repr(excinfo.value) + str(excinfo.value)
    assert "super-secret-plaintext" not in text
    assert ciphertext.split(":")[1] not in text
