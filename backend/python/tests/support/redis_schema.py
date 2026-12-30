"""The schema a Redis vector index holds in the provider's unit tests, whose client is a mock with no FT.INFO."""

from __future__ import annotations

import contextlib
import inspect
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.services.vector_db.redis.redis_vector import RedisVectorService

INDEXED_FIELDS = frozenset({
    "page_content", "dense_embedding",
    "metadata_orgId", "metadata_virtualRecordId", "metadata_blockId", "metadata_contentRev", "metadata_embedKey",
    "connectorIds", "recordGroupIds", "rootRecordGroupIds",
    "pathIds", "aclScope", "scopeStamp", "scopeFieldsVersion", "scopeGeneration", "scopeFence",
})


def with_schema(svc: RedisVectorService, fields: frozenset[str] = INDEXED_FIELDS) -> RedisVectorService:
    """Answer the provider's schema lookup from ``fields`` instead of an FT.INFO the mock cannot serve."""
    svc._indexed_fields = AsyncMock(return_value=fields)  # type: ignore[method-assign]
    svc._require_settled = AsyncMock(return_value=False)  # type: ignore[method-assign]  # settled, no wait
    return svc


@contextlib.contextmanager
def searches_seen(svc: RedisVectorService, on_reply: Callable[[object], object]) -> Iterator[None]:
    """On a real server: ``on_reply`` gets the raw answer of each search and cursor read, before the store acts on it."""
    clients = list({id(c): c for c in (svc.client, svc.search_client)}.values())

    def hooked(real: Callable[..., Awaitable[object]]) -> Callable[..., Awaitable[object]]:
        async def execute(*args: object, **kwargs: object) -> object:
            reply = await real(*args, **kwargs)
            if args[0] in ("FT.SEARCH", "FT.AGGREGATE") or args[:2] == ("FT.CURSOR", "READ"):
                done = on_reply(reply)
                if inspect.isawaitable(done):
                    await done
            return reply
        return execute

    for client in clients:
        client.execute_command = hooked(client.execute_command)
    try:
        yield
    finally:
        for client in clients:
            del client.execute_command


@contextlib.contextmanager
def after_the_first_search(svc: RedisVectorService, then: Callable[[], Awaitable[object]]) -> Iterator[list[object]]:
    """``then`` runs once, between the server's first answer and what the store makes of it. Yields the answers seen."""
    seen: list[object] = []

    async def note(reply: object) -> None:
        seen.append(reply)
        if len(seen) == 1:
            await then()

    with searches_seen(svc, note):
        yield seen


def deleted_keys(execute: AsyncMock) -> list[bytes]:
    """The points the store's delete script was asked to take, in order (``execute`` is the client's ``execute_command``)."""
    from app.services.vector_db.redis.redis_vector import _DELETE_UNCHANGED

    return [key for call in execute.await_args_list if call.args[:2] == ("EVAL", _DELETE_UNCHANGED) for key in call.args[3:3 + call.args[2]]]
