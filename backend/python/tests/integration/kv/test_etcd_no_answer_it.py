"""The etcd store when a call gets no answer: the process goes on with its settings as soon as the server can be reached again.

etcd3 refuses its node for 300 s after one unanswered call, and gRPC would give the next client the same dead connection. The calls go
through a proxy that lets connections go silent (a frozen server, a lost NAT entry) or takes none (a restart).

Needs Docker, and skips when ETCD_IT_URL is unset:

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.kv.yml up -d --wait etcd-kv-it
  cd backend/python && ETCD_IT_URL=http://localhost:2389 \
    pytest tests/integration/kv/test_etcd_no_answer_it.py -m integration
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import pytest

from tests.support import it_backends
from tests.support.eventually import until
from tests.support.resume_proxy import DelayProxy

if TYPE_CHECKING:
    from app.config.providers.etcd.etcd3_store import Etcd3DistributedKeyValueStore

pytestmark = pytest.mark.integration
CALL_TIMEOUT_S = 1.0


def _store(port: int) -> Etcd3DistributedKeyValueStore:
    pytest.importorskip("etcd3", reason="etcd3 not installed")
    from app.config.providers.etcd.etcd3_store import Etcd3DistributedKeyValueStore

    return Etcd3DistributedKeyValueStore(
        lambda v: json.dumps(v).encode(), lambda b: json.loads(b), host="127.0.0.1", port=port, timeout=CALL_TIMEOUT_S,
    )


def _proxy(*, dark: bool = False) -> DelayProxy:
    url = urlparse(it_backends.endpoint("ETCD_IT_URL"))
    return DelayProxy(url.hostname, url.port, dark=dark)


async def test_a_connection_that_went_silent_costs_the_calls_on_it_and_no_later_one() -> None:
    proxy, changed, key = _proxy(), [], f"/it/no-answer/{uuid.uuid4().hex}"
    async with proxy as port:
        store = _store(port)
        await store.create_key(key, {"n": 1})
        await store.subscribe_changes(changed.append)
        proxy.mute()

        with pytest.raises(ConnectionError):
            await store.get_key(key)
        assert await asyncio.wait_for(store.get_key(key), CALL_TIMEOUT_S) == {"n": 1}

        # The subscription moved to the new connection too: a change is heard again.
        changed.clear()
        await store.create_key(f"{key}/other", 1)
        assert await until(lambda: f"{key}/other" in changed)
        await store.close()


async def test_a_server_that_was_away_is_used_again_at_the_first_call_after_it_is_back() -> None:
    """Long enough away for gRPC's reconnect back-off to grow past a second, which a client on the old connection would sit out."""
    proxy, key = _proxy(), f"/it/no-answer/{uuid.uuid4().hex}"
    async with proxy as port:
        store = _store(port)
        await store.create_key(key, {"n": 1})
        away = 6.0
        proxy.failover(away)
        back = time.monotonic() + away
        while time.monotonic() < back - 0.3:
            with pytest.raises(ConnectionError):
                await store.get_key(key)
            await asyncio.sleep(0.2)
        await asyncio.sleep(max(0.0, back + 0.1 - time.monotonic()))

        assert await asyncio.wait_for(store.get_key(key), CALL_TIMEOUT_S) == {"n": 1}
        await store.close()


async def test_a_process_that_started_while_the_server_was_silent_connects_later() -> None:
    """The first caller gives up at its own deadline, in the middle of the connect."""
    proxy = _proxy(dark=True)
    async with proxy as port:
        store = _store(port)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(store.get_key("/it/no-answer/absent"), CALL_TIMEOUT_S / 4)
        proxy.dark = False

        assert await asyncio.wait_for(store.get_key("/it/no-answer/absent"), 2 * CALL_TIMEOUT_S) is None
        await store.close()
