"""Shims and an in-memory graph for driving the Folder connector.

The connector's module imports the real application container, which loads without a stub; no module of the process is replaced, so a test
collected later in the same run sees the real ``app.containers.connector``.
"""

# ruff: noqa: ANN201, ANN202, ANN204

from __future__ import annotations

import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path

# --- Import shims (must run before ``from app.connectors...connector import``) ---
try:
    # redis is a pinned dependency (pyproject: redis==5.2.1) and provides every
    # name stubbed below. Stub only when it is genuinely absent: installing the
    # stub over a working install shadows it, and the stub then has to keep pace
    # with every redis symbol the app imports -- which it did not, so importing
    # this module first in a collection run failed outright.
    import redis.asyncio.cluster  # noqa: F401
    from redis.exceptions import NoScriptError  # noqa: F401
except ImportError:
    _redis_exc = types.ModuleType("redis.exceptions")
    _redis_exc.ConnectionError = type("RedisConnectionError", (Exception,), {})
    _redis_exc.TimeoutError = type("RedisTimeoutError", (Exception,), {})
    # app.services.messaging.distributed_concurrency imports this name at module
    # scope; without it the stub shadows a perfectly good installed redis and
    # the module fails to import whenever nothing else pulled redis in first.
    _redis_exc.NoScriptError = type("RedisNoScriptError", (Exception,), {})
    sys.modules["redis.exceptions"] = _redis_exc

    _redis_backoff = types.ModuleType("redis.backoff")

    class _ExponentialBackoff:
        pass

    _redis_backoff.ExponentialBackoff = _ExponentialBackoff
    sys.modules["redis.backoff"] = _redis_backoff

    _redis_retry = types.ModuleType("redis.asyncio.retry")

    class _Retry:
        pass

    _redis_retry.Retry = _Retry
    sys.modules["redis.asyncio.retry"] = _redis_retry

    _redis_asyncio = types.ModuleType("redis.asyncio")
    _redis_asyncio.Redis = type("Redis", (), {})
    sys.modules["redis.asyncio"] = _redis_asyncio

    _redis = types.ModuleType("redis")
    _redis.asyncio = _redis_asyncio
    sys.modules["redis"] = _redis

if "etcd3" not in sys.modules:
    _etcd3 = types.ModuleType("etcd3")
    _etcd3.client = type("client", (), {})

from unittest.mock import AsyncMock, MagicMock

from app.connectors.core.registry.filters import FilterCollection  # noqa: F401
from app.connectors.sources.local_folder import connector as mod
from app.models.entities import User


class Graph:
    """Just enough of the entities processor: records by external id, deleted on request."""

    def __init__(self):
        self.records = {}
        self.groups = []
        self.perms = []
        self.deleted = []
        self.new_calls = []
        self.kept = []
        self.stored_groups = {}      # the groups an earlier sync wrote, by external group id

    async def on_new_records(self, batch):
        self.new_calls.append([r.external_record_id for r, _ in batch])
        for rec, _ in batch:
            self.records[rec.external_record_id] = rec

    def note_kept_records(self, connector_id, record_ids):
        self.kept.extend(record_ids)

    async def get_record_by_external_id(self, connector_id, ext):
        return self.records.get(ext)

    async def on_record_deleted(self, record_id):
        for k, r in list(self.records.items()):
            if r.id == record_id:
                del self.records[k]
                self.deleted.append(k)
        return False

    async def get_records_by_status(self, connector_id, statuses, limit=None, after_key=None, **kw):
        ordered = sorted(self.records.values(), key=lambda r: r.id)
        return [r for r in ordered if after_key is None or r.id > after_key][:limit]

    async def on_new_record_groups(self, groups):
        self.groups += [g for g, _ in groups]
        self.perms += [p for _, ps in groups for p in ps]


class _Tx:
    def __init__(self, graph):
        self.graph = graph

    async def get_record_group_by_external_id(self, connector_id, external_id):
        return self.graph.stored_groups.get(external_id)


class _Store:
    """The data store the connector reads the groups it already wrote from."""

    def __init__(self, graph):
        self.graph = graph

    @asynccontextmanager
    async def transaction(self):
        yield _Tx(self.graph)


class FakeSyncPoint:
    def __init__(self):
        self.doc = {}

    async def read_sync_point(self, key):
        return dict(self.doc)

    async def update_sync_point(self, key, data, encrypt_fields=None):
        # The Neo4j store keeps each value as a node property: a collection inside a collection is refused there.
        for name, value in data.items():
            assert not (isinstance(value, (list, tuple)) and any(isinstance(v, (list, tuple, dict)) for v in value)), f"sync point {name} is not storable"
            assert not isinstance(value, dict), f"sync point {name} is not storable"
        self.doc.update(data)  # merge, like the real stores




class RootedConnector(mod.FolderConnector):
    """The directory sync on the root its test config names (the real subclass takes it from the server's own store)."""

    def _resolve_root(self, sync_cfg):
        return Path(sync_cfg["root"]).resolve()


def make_connector(root, sync=None):
    """A connector on ``root`` whose graph and sync point live in memory."""
    graph = Graph()
    graph.org_id = "org-1"
    user = MagicMock(spec=User)
    user.id, user.org_id, user.email, user.full_name, user.is_active = "u1", "org-1", "dev@example.com", "Dev", True
    graph.get_user_by_user_id = AsyncMock(return_value=user)
    graph.on_new_app_users = AsyncMock()
    graph.reindex_existing_records = AsyncMock()
    sync = {"root": str(root)} if sync is None else sync
    cfg = MagicMock()
    cfg.get_config = AsyncMock(side_effect=lambda path, **_: {"sync": sync})
    c = RootedConnector(MagicMock(), graph, _Store(graph), cfg, "c1", "personal", "u1")
    c.record_sync_point = FakeSyncPoint()
    return c, graph, sync


async def full_sync_unlinks(c, graph) -> set[str]:
    """Run ``c`` as a full sync and return the external ids the sync runner unlinks after it.

    As in production: the sync points are deleted first (``event_service``), the processor notes each record the run writes or keeps
    (``on_new_records``, ``note_kept_records``), and once the run returns every stored record it did not note loses its links, unless
    ``full_sync_coverage()`` says the run did not read everything. Records the connector deleted itself are not counted.
    """
    c.record_sync_point.doc = {}
    before = set(graph.records)
    seen: set[str] = set()
    write = graph.on_new_records

    async def on_new_records(batch):
        seen.update(r.external_record_id for r, _ in batch)
        await write(batch)

    def note_kept_records(connector_id, record_ids):
        graph.kept.extend(record_ids)
        by_id = {r.id: ext for ext, r in graph.records.items()}
        seen.update(by_id[i] for i in record_ids if i in by_id)

    graph.on_new_records = on_new_records
    graph.note_kept_records = note_kept_records
    try:
        await c.run_sync()
    finally:
        graph.on_new_records = write
        del graph.note_kept_records
    coverage = c.full_sync_coverage()
    if not coverage.complete or not coverage.lists_everything:
        return set()
    return {ext for ext in before if ext in graph.records and ext not in seen}
