"""The bytes each vector store's client library emits for a flush, taken through the library itself and no server.

* Qdrant gRPC: ``UpsertPoints.ByteSize()`` of the protos the adapter prepares (qdrant-client passes them as they are).
* Qdrant REST: the request bodies qdrant-client sends, through an ``httpx.MockTransport``.
* OpenSearch: the bulk bodies opensearch-py's ``async_bulk`` sends, through a capturing connection.
* Redis: redis-py's packed ``HSET`` commands.
* pgvector: asyncpg's binary Bind size, from a size function that ``tests/integration/vector_db/test_pgvector_bind_size.py``
  validates against a real PostgreSQL through a byte-counting proxy.
"""

from __future__ import annotations

import functools
import json
from typing import TYPE_CHECKING, Any

from app.services.vector_db.opensearch.utils import OpenSearchUtils
from app.services.vector_db.pgvector import writes as pg_writes
from app.services.vector_db.qdrant.utils import QdrantUtils
from app.services.vector_db.redis import utils as redis_utils

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.services.vector_db.models import VectorPoint

COLLECTION_64 = "pipeshub_vectors_0123456789abcdef_0123456789abcdef_0123456789abcd"  # 64 characters


def grpc_request_bytes(points: Sequence[VectorPoint]) -> int:
    from qdrant_client import grpc

    protos = QdrantUtils.vector_points_to_grpc(list(points))
    # a 64-character collection name, and the 5-byte gRPC message frame, as a server receives the request
    return grpc.UpsertPoints(collection_name=COLLECTION_64[:64], wait=True, points=protos).ByteSize() + 5


@functools.cache
def _rest_client() -> Any:  # noqa: ANN401
    """One AsyncQdrantClient a process: building one costs tens of milliseconds (it deep-copies the inference schema), and the
    per-store grid measures hundreds of flushes. It keeps no transport, loop or sizes: each call brings its own and closes it."""
    from qdrant_client import AsyncQdrantClient

    client = AsyncQdrantClient(url="http://127.0.0.1:1", prefer_grpc=False, check_compatibility=False)
    assert hasattr(client._client.http.client, "_async_client"), "the pinned qdrant-client changed where its httpx client lives"
    return client


async def rest_request_bytes(points: Sequence[VectorPoint]) -> int:
    import httpx

    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sizes.append(len(request.content))
        return httpx.Response(200, json={"result": {"operation_id": 1, "status": "completed"}, "status": "ok", "time": 0.0})

    client = _rest_client()
    api = client._client.http.client
    # shortcut: the transport is swapped on the one shared client, so two calls must not overlap; none do.
    api._async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:1")
    try:
        for batch in QdrantUtils.vector_points_to_batches(list(points)):
            await client.upsert(collection_name="c", points=batch)
    finally:
        await api._async_client.aclose()
    return sum(sizes)


async def opensearch_request_bytes(points: Sequence[VectorPoint], index: str = COLLECTION_64) -> int:
    from opensearchpy import AsyncOpenSearch
    from opensearchpy import helpers as os_helpers
    from opensearchpy._async.http_aiohttp import AsyncConnection

    sizes: list[int] = []

    class Capture(AsyncConnection):
        async def perform_request(self, method, url, params=None, body=None, timeout=None, ignore=(), headers=None) -> tuple[int, dict, str]:
            if "_bulk" in url:
                raw = body if isinstance(body, (bytes, bytearray)) else str(body).encode()
                sizes.append(len(raw))
                items = [{"index": {"status": 201}} for _ in range(raw.count(b"\n") // 2)]
                return 200, {}, json.dumps({"took": 1, "errors": False, "items": items})
            return 200, {}, "{}"

        async def close(self) -> None:
            return None

    client = AsyncOpenSearch(hosts=[{"host": "127.0.0.1", "port": 1}], connection_class=Capture)
    actions = [{"_index": index, "_id": p.id, "_source": OpenSearchUtils.vector_point_to_document(p)} for p in points]
    try:
        await os_helpers.async_bulk(client, actions, chunk_size=500, raise_on_error=True, refresh=False)
    finally:
        await client.close()
    return sum(sizes)


def redis_request_bytes(points: Sequence[VectorPoint], dtype: str, collection: str = COLLECTION_64) -> int:
    from redis.asyncio.connection import Connection

    conn = Connection()
    total = 0
    for p in points:
        flat: list[object] = []
        for k, v in redis_utils.vector_point_to_hash_fields(p, dtype).items():
            flat.extend((k, v))
        total += sum(len(x) for x in conn.pack_command("HSET", f"{collection}:{p.id}", *flat))
    return total


def pg_bind_bytes(points: Sequence[VectorPoint], *, statements: int = 1, groups: bool = True) -> int:
    """asyncpg's binary Bind parameters for the point statement of ``writes.upsert``, from the wire format.

    ``statements`` is how many times the arguments are sent. The group arrays (sent once per group) are left out with ``groups=False``.
    """
    b = pg_writes.prepare(list(points))

    def arr(elems: Sequence[object], size_of) -> int:
        return 4 + 20 + sum(4 + (0 if e is None else size_of(e)) for e in elems)  # parameter length + one-dimension header + elements

    def text(e: object) -> int:
        return len(str(e).encode())

    n = 4 + len(b.org.encode()) + 4 + 4 + 4 + 4  # $1 text, $2 and $3 int
    n += arr(b.point_ids, lambda e: 16)
    for col in (b.group_keys, b.vrids, b.block_ids, b.ent_types, b.ent_ids, b.ent_kinds, b.ent_levels, b.embeddings):
        n += arr(col, text)
    n += arr(b.term_start, lambda e: 4) + arr(b.term_end, lambda e: 4)
    n += arr(b.terms, lambda e: 8) + arr(b.weights, lambda e: 4)
    n += arr(b.payloads, text) + arr(b.contents, text)
    for col in (b.owner_ids, b.item_ids, b.partition_keys, b.statuses):  # the memory columns (retrieval_0013)
        n += arr(col, text)
    n += arr(b.point_ids, lambda e: 16)
    n += arr(b.said_ats, lambda e: 8)  # metadata.saidAt (retrieval_0014), after the ids of the points to write
    group_bytes = 0
    for g in b.groups.values():
        for ids in g.values():
            if isinstance(ids, (list, tuple)):
                group_bytes += 24 + sum(4 + len(str(x).encode()) for x in ids)
    return statements * n + (group_bytes if groups else 0)


#: asyncpg sends a statement's text in two Parse messages per call (the statement cache is off behind a pooler, and a miss re-parses),
#: each with a 9-byte header and name and parameter-count fields.
PARSE_MESSAGES = 2
PARSE_OVERHEAD = 9
#: What the Bind, Execute and Sync framing of one call measured on asyncpg 0.32 against PostgreSQL (``test_pgvector_bind_size``).
BIND_FRAMING = 86


def parse_bytes(sql: str) -> int:
    return PARSE_MESSAGES * (len(sql.encode()) + PARSE_OVERHEAD)


def pg_request_bytes(points: Sequence[VectorPoint]) -> int:
    """The largest single statement of a pgvector flush as the client sends it with its statement cache off: the point arrays
    (``pg_bind_bytes``), the Bind framing and the statement's text, for the larger of the insert and the update (a flush
    re-sends the arrays through the update when the points already exist)."""
    return pg_bind_bytes(points) + BIND_FRAMING + max(parse_bytes(pg_writes._INSERT_NEW), parse_bytes(pg_writes._UPDATE_OLD))
