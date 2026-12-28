"""Compare-and-set against a real Redis and a real etcd. The PostgreSQL store is run through
the same cases in tests/integration/pg_runtime/test_kv_cas.py, which has the migrated database.

Needs Docker. A backend whose variable is set (CI) but cannot be reached fails the test, because a skipped CAS test
proves nothing; with the variable unset the test is skipped (kv_backends.py):

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.kv.yml up -d --wait
  cd backend/python && REDIS_IT_HOST=127.0.0.1 REDIS_IT_PORT=6390 ETCD_IT_URL=http://127.0.0.1:2389 \
    pytest tests/integration/kv/test_cas.py -m integration

Environment: REDIS_IT_HOST (no default: unset skips Redis), REDIS_IT_PORT (default 6389; the compose file publishes
6390), ETCD_IT_URL (no default: unset skips etcd).
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.configuration_service import ConfigConflict, ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable

from .cas_cases import (
    check_a_backend_failure_raises_not_false,
    check_a_guarded_write_needs_the_guard_in_the_same_operation,
    check_conflict_is_false_and_value_is_kept,
    check_exactly_one_concurrent_writer_wins,
)
from .kv_backends import ETCD_URL, REDIS_HOST, REDIS_PORT, etcd_address, require

if TYPE_CHECKING:
    from app.config.providers.etcd.etcd3_store import Etcd3DistributedKeyValueStore
    from app.config.providers.redis.redis_store import RedisDistributedKeyValueStore

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

log = logging.getLogger("cas-it")


def ser(value: object) -> bytes:
    return json.dumps(value).encode()


def de(raw: bytes) -> object:
    # As the production deserializer: text that is not JSON (an etcd value written unquoted) is returned as text.
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw.decode()


def make_redis(port: int = REDIS_PORT, prefix: str | None = None) -> "RedisDistributedKeyValueStore":
    from app.config.providers.redis.redis_store import RedisDistributedKeyValueStore

    return RedisDistributedKeyValueStore(
        ser, de, host=REDIS_HOST, port=port, key_prefix=prefix or f"cas-it:{uuid.uuid4().hex}:", connect_timeout=2.0
    )


def make_etcd(url: str = ETCD_URL) -> "Etcd3DistributedKeyValueStore":
    from app.config.providers.etcd.etcd3_store import Etcd3DistributedKeyValueStore

    host, port = etcd_address(url)
    return Etcd3DistributedKeyValueStore(ser, de, host=host, port=port, timeout=2.0)


@pytest.fixture(params=["redis", "etcd"])
def backend(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def store(backend: str) -> "RedisDistributedKeyValueStore | Etcd3DistributedKeyValueStore":
    require(backend)
    return make_redis() if backend == "redis" else make_etcd()


@pytest.fixture
def unreachable_store(backend: str) -> "RedisDistributedKeyValueStore | Etcd3DistributedKeyValueStore":
    return make_redis(port=1) if backend == "redis" else make_etcd("http://127.0.0.1:1")


@pytest.fixture
def key() -> str:
    return f"/it/cas/{uuid.uuid4().hex}"


async def test_conflict_is_false_and_nothing_is_written(store, key) -> None:
    await check_conflict_is_false_and_value_is_kept(store, key)


async def test_a_guarded_write_needs_the_guard_in_the_same_operation(store, key) -> None:
    await check_a_guarded_write_needs_the_guard_in_the_same_operation(store, key, f"{key}-fence")


async def test_exactly_one_concurrent_writer_wins(store, key) -> None:
    await check_exactly_one_concurrent_writer_wins(store, key)


async def test_a_backend_failure_raises_instead_of_reporting_a_conflict(unreachable_store, key) -> None:
    await check_a_backend_failure_raises_not_false(unreachable_store, key)


def encrypted_over(inner, secret: str) -> EncryptedKeyValueStore:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    return kv


async def test_unreadable_secret_blocks_the_read_modify_write_on_a_real_backend(store, key, monkeypatch) -> None:
    monkeypatch.setenv("SECRET_KEY", "x")
    monkeypatch.setenv("PIPESHUB_HARDENED", "false")  # a key this short
    # The change-watch thread runs its own event loop on the same store; this test is about reads and writes.
    monkeypatch.setattr(ConfigurationService, "_start_watch", lambda self: None)
    writer = ConfigurationService(log, encrypted_over(store, "the-right-key"))
    reader = ConfigurationService(log, encrypted_over(store, "a-different-key"))
    try:
        assert await writer.set_config(key, [{"_id": "a"}, {"_id": "b"}, {"_id": "c"}])
        raw = await store.get_raw(key)

        with pytest.raises(SecretUnavailable):
            await reader.update_config(key, lambda apps: [*apps, {"_id": "new"}], default=[])

        assert await store.get_raw(key) == raw
        assert [a["_id"] for a in await writer.get_config(key, use_cache=False)] == ["a", "b", "c"]
    finally:
        await writer.close()
        await reader.close()


async def test_read_modify_write_conflicts_when_the_key_changes_under_it(store, key, monkeypatch) -> None:
    monkeypatch.setenv("SECRET_KEY", "x")
    monkeypatch.setenv("PIPESHUB_HARDENED", "false")  # a key this short
    monkeypatch.setattr(ConfigurationService, "_start_watch", lambda self: None)
    svc = ConfigurationService(log, encrypted_over(store, "k"))
    try:
        assert await svc.set_config(key, ["a"])
        snapshot = await svc.read_config_for_update(key, default=[])
        assert await svc.update_config(key, lambda _current: ["a", "other-writer"])
        with pytest.raises(ConfigConflict):
            await svc.write_config_if_unchanged(key, snapshot, ["a", "ours"])
        assert await svc.get_config(key, use_cache=False) == ["a", "other-writer"]

        # update_config re-reads on a lost race and lands its change on top of the winner's
        assert await svc.update_config(key, lambda v: [*v, "ours"], default=[]) is True
        assert await svc.get_config(key, use_cache=False) == ["a", "other-writer", "ours"]
    finally:
        await svc.close()


async def test_a_swap_keeps_the_keys_expiry(store, key, backend) -> None:
    """A swap of an expiring key must not make it permanent (Redis KEEPTTL, etcd lease, Postgres expires_at)."""
    assert await store.create_key(key, {"n": 1}, ttl=120) is True
    raw = await store.get_raw(key)
    assert await store.compare_and_set(key, raw, {"n": 2}) is True
    if backend == "redis":
        remaining = await store._get_client().pttl(store._build_key(key))
        assert 0 < remaining <= 120_000
    else:
        client = store.client
        _, meta = client.get(key)
        assert getattr(meta, "lease_id", 0), "the swap detached the key from its lease"
