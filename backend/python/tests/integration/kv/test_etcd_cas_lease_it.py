"""compare_and_set on a real etcd while the key's lease changes under it.

A swap is one Txn, and the key keeps whatever lease it has when that Txn runs, as Redis KEEPTTL does. Each case changes
the key just before the Txn reaches etcd (the client's KV stub runs the change first), so a lease id read any earlier
would be stale: revoked, or replaced by a newer one.

Needs Docker, and skips when ETCD_IT_URL is unset:

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.kv.yml up -d --wait etcd-kv-it
  cd backend/python && ETCD_IT_URL=http://localhost:2389 \
    pytest tests/integration/kv/test_etcd_cas_lease_it.py -m integration
"""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import pytest

from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

etcd3 = pytest.importorskip("etcd3", reason="etcd3 not installed")


@pytest.fixture(scope="module")
def etcd_url() -> str:
    return it_backends.endpoint("ETCD_IT_URL")


@pytest.fixture(scope="module")
async def store(etcd_url: str) -> AsyncIterator:
    """The plain etcd store, whose compare_and_set is the one under test."""
    from app.config.providers.etcd.etcd3_store import Etcd3DistributedKeyValueStore

    url = urlparse(etcd_url)
    kv = Etcd3DistributedKeyValueStore(
        lambda v: json.dumps(v).encode(), lambda b: json.loads(b), host=url.hostname, port=url.port
    )
    try:
        await asyncio.wait_for(kv.get_all_keys(), timeout=10.0)
    except Exception as exc:
        pytest.skip(f"etcd not available at {etcd_url} — {exc}")
    yield kv
    await kv.close()


@pytest.fixture(scope="module")
def other(etcd_url: str) -> Iterator:
    """A second client, as another process: it changes the key in the window."""
    url = urlparse(etcd_url)
    client = etcd3.client(host=url.hostname, port=url.port)
    yield client
    client.close()


class _ChangeBeforeTxn:
    """The client's KV stub, running ``change`` once just before the next Txn is sent."""

    def __init__(self, stub: object, change: Callable[[], None]) -> None:
        self._stub, self._change = stub, change

    def __getattr__(self, name: str) -> object:
        return getattr(self._stub, name)

    def Txn(self, *args: object, **kwargs: object) -> object:
        change, self._change = self._change, None
        if change is not None:
            change()
        return self._stub.Txn(*args, **kwargs)


@contextmanager
def _change_before_txn(client: object, change: Callable[[], None]) -> Iterator[None]:
    stubs = client._stubs  # the etcd3 client caches its gRPC stubs here
    real = client.kvstub
    stubs["kvstub"] = _ChangeBeforeTxn(real, change)
    try:
        yield
    finally:
        stubs["kvstub"] = real


def _lease_of(other: object, key: str) -> int:
    _, meta = other.get(key)
    return meta.lease_id


async def test_a_lease_revoked_before_the_swap_is_a_lost_race_not_an_outage(store, other) -> None:
    key = f"/it/cas-lease/{uuid.uuid4().hex}"
    await store.create_key(key, {"n": 1}, ttl=60)
    raw = await store.get_raw(key)
    lease = _lease_of(other, key)
    client = await store._client_for_call()

    with _change_before_txn(client, lambda: other.revoke_lease(lease)):
        assert await store.compare_and_set(key, raw, {"n": 2}) is False
    assert await store.get_key(key) is None

    # The same bytes written again, with no lease, before the swap: the bytes match, so it swaps, and the key keeps
    # the lease it has now (none) instead of naming the revoked one.
    await store.create_key(key, {"n": 1}, ttl=60)
    lease = _lease_of(other, key)
    with _change_before_txn(client, lambda: (other.revoke_lease(lease), other.put(key, raw))):
        assert await store.compare_and_set(key, raw, {"n": 2}) is True
    assert await store.get_key(key) == {"n": 2}
    assert _lease_of(other, key) == 0
    await store.delete_key(key)


async def test_a_newer_lease_attached_before_the_swap_is_the_one_kept(store, other) -> None:
    key = f"/it/cas-lease/{uuid.uuid4().hex}"
    await store.create_key(key, {"n": 1}, ttl=60)
    raw = await store.get_raw(key)
    newer = other.lease(120)
    client = await store._client_for_call()

    with _change_before_txn(client, lambda: other.put(key, raw, lease=newer)):
        assert await store.compare_and_set(key, raw, {"n": 2}) is True
    assert await store.get_key(key) == {"n": 2}
    assert _lease_of(other, key) == newer.id
    assert 60 < other.get_lease_info(newer.id).TTL <= 120  # the newer lease, not the 60 s one it replaced
    newer.revoke()
    assert await store.get_key(key) is None
