"""Ciphertext under a plain key is read through the cipher only for migration flags an earlier release wrote
encrypted, and those are rewritten as plain JSON once. Under every other plain key a value is returned as stored, so
ciphertext a store writer copies there never reads back as plaintext.

Real ``ConfigurationService`` and ``EncryptedKeyValueStore`` over the in-memory backend.
"""

import asyncio
import hashlib
import importlib
import inspect
import json
import logging
import pkgutil
from unittest.mock import MagicMock, patch

import pytest

import app.migrations
from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.secret_keys import InvalidConfigKey

log = logging.getLogger("test-legacy-encrypted-plain")
SMTP = {"host": "smtp.example", "fromEmail": "a@example.com", "password": "TOP-SECRET"}


def _service(inner: InMemoryKeyValueStore, secret: str = "key-A") -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = __import__(
        "app.utils.encryption.encryption_service", fromlist=["EncryptionService"]
    ).EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret}), patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, kv)


def _ciphertext(service: ConfigurationService, value: object) -> str:
    return service.store.encryption_service.encrypt(json.dumps(value))


@pytest.mark.parametrize(
    "key",
    ["/services/endpoints", "/services/deployment", "org1/services/storage", "org1/services/mcp/accessPolicy/p1",
     "/services/platform/artifactRollout/membership/m1", "org1/services/inheritance"],
)
async def test_ciphertext_copied_under_a_plain_key_is_never_decrypted(key: str) -> None:
    """The reviewer's probe: a secret saved through the primitive, its ciphertext copied with the backend client."""
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    assert await service.create_config_if_absent("/services/smtp", SMTP)
    stolen = json.loads(await inner.get_raw("/services/smtp"))
    await inner.create_key(key, stolen, overwrite=True)

    got = await service.get_config(key, use_cache=False)

    assert got == stolen
    assert "TOP-SECRET" not in json.dumps(got)


async def test_a_legacy_encrypted_migration_flag_reads_and_is_rewritten_plain_once() -> None:
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    await inner.create_key("/migrations/kb_apps_v1", _ciphertext(service, {"done": True}), overwrite=True)

    assert await service.get_config("/migrations/kb_apps_v1", use_cache=False) == {"done": True}  # first boot
    rewritten = json.loads(await inner.get_raw("/migrations/kb_apps_v1"))
    if isinstance(rewritten, str):
        rewritten = json.loads(rewritten)
    assert rewritten == {"done": True}

    second = _service(inner)  # second boot reads plain JSON and writes nothing
    before = await inner.get_raw("/migrations/kb_apps_v1")
    assert await second.get_config("/migrations/kb_apps_v1", use_cache=False) == {"done": True}
    assert await inner.get_raw("/migrations/kb_apps_v1") == before


async def test_two_boots_rewriting_the_same_legacy_flag_at_once_both_read_it_and_it_ends_plain() -> None:
    inner = InMemoryKeyValueStore(log)
    first, second = _service(inner), _service(inner)
    await inner.create_key("/migrations/all_team_v1", _ciphertext(first, {"done": True}), overwrite=True)

    results = await asyncio.gather(
        first.get_config("/migrations/all_team_v1", use_cache=False),
        second.get_config("/migrations/all_team_v1", use_cache=False),
    )

    assert results == [{"done": True}, {"done": True}]
    stored = json.loads(await inner.get_raw("/migrations/all_team_v1"))
    assert (json.loads(stored) if isinstance(stored, str) else stored) == {"done": True}


def test_only_the_listed_migrations_keys_are_allowlisted() -> None:
    from app.config.secret_keys import is_legacy_encrypted_plain

    ciphertext = json.dumps("aa11:bb22:cc33").encode()
    assert is_legacy_encrypted_plain("/migrations/kb_apps_v1", ciphertext)
    assert is_legacy_encrypted_plain("org1/migrations/kb_apps_v1", ciphertext)
    assert is_legacy_encrypted_plain("/migrations/code_graph_backfill/3", ciphertext)
    assert not is_legacy_encrypted_plain("/migrations/x_v1", ciphertext)  # under /migrations/ but not listed
    assert not is_legacy_encrypted_plain("/migrations/code_graph_backfill/3/x", ciphertext)
    assert not is_legacy_encrypted_plain("/migrationsX/x_v1", ciphertext)  # a secret key: decrypted as one, not as a flag
    assert not is_legacy_encrypted_plain("/services/endpoints", ciphertext)
    assert not is_legacy_encrypted_plain("/migrations/kb_apps_v1", json.dumps({"done": True}).encode())


async def test_a_legacy_flag_written_under_another_key_is_unreadable_not_a_string() -> None:
    from app.utils.encryption.encryption_service import SecretUnavailable

    inner = InMemoryKeyValueStore(log)
    await inner.create_key("/migrations/kb_apps_v1", _ciphertext(_service(inner, "key-A"), {"done": True}), overwrite=True)
    with pytest.raises(SecretUnavailable):
        await _service(inner, "key-B").get_config("/migrations/kb_apps_v1", use_cache=False)


def _flag_checks() -> list[tuple[str, str, str]]:
    """(module, class, method) of every class migration that reads its own done flag."""
    found = []
    for module_info in pkgutil.iter_modules(app.migrations.__path__):
        module = importlib.import_module(f"app.migrations.{module_info.name}")
        for name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__:
                continue
            found.extend(
                (module.__name__, name, method)
                for method in ("_is_migration_already_done", "_is_already_done", "_is_agent_knowledge_migration_already_done")
                if hasattr(cls, method)
            )
    return found


FLAG_CHECKS = _flag_checks()


def test_every_flag_check_is_covered() -> None:
    assert len(FLAG_CHECKS) >= 13


@pytest.mark.parametrize("module_name,class_name,method", FLAG_CHECKS, ids=[f"{c}.{m}" for _, c, m in FLAG_CHECKS])
async def test_no_migration_re_runs_on_a_store_with_its_flag_written_encrypted(module_name: str, class_name: str, method: str) -> None:
    module = importlib.import_module(module_name)
    cls = getattr(module, class_name)
    source = inspect.getsource(getattr(cls, method))
    flag_name = "AGENT_KNOWLEDGE_MIGRATION_FLAG_KEY" if "AGENT_KNOWLEDGE" in source else "MIGRATION_FLAG_KEY"
    flag_key = getattr(cls, flag_name, None) or getattr(module, flag_name)

    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    await inner.create_key(flag_key, _ciphertext(service, {"done": True}), overwrite=True)
    migration = cls.__new__(cls)
    migration.config_service = service
    migration.logger = MagicMock()

    assert await getattr(migration, method)() is True


@pytest.mark.parametrize("key", ["/services/smtp\n", "org1/services/storage\r", "/services/x ", "/a\x00b", "/b\x7f"])
async def test_a_key_name_with_a_control_character_is_refused(key: str) -> None:
    service = _service(InMemoryKeyValueStore(log))
    with pytest.raises(InvalidConfigKey):
        await service.get_config(key)
    with pytest.raises(InvalidConfigKey):
        await service.update_config(key, lambda current: {"x": 1})
    with pytest.raises(InvalidConfigKey):
        await service.set_config(key, {"x": 1})


async def test_a_secret_copied_under_a_migration_flag_key_is_never_answered_or_rewritten_as_plaintext() -> None:
    """The design review's probe: SMTP ciphertext copied to /migrations/qa_probe used to read as the SMTP settings and be
    rewritten into the store as plaintext. A decrypted value that is not flag-shaped stays as stored."""
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    assert await service.create_config_if_absent("/services/smtp", SMTP)
    stolen = json.loads(await inner.get_raw("/services/smtp"))
    await inner.create_key("/migrations/qa_probe", stolen, overwrite=True)
    before = await inner.get_raw("/migrations/qa_probe")

    got = await service.get_config("/migrations/qa_probe", use_cache=False)

    assert got == stolen
    assert await inner.get_raw("/migrations/qa_probe") == before
    assert b"TOP-SECRET" not in await inner.get_raw("/migrations/qa_probe")
