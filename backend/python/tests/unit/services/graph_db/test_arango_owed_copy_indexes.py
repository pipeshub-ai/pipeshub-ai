"""The record indexes of the owed-copy and lost-hand-off reads are built in the background (a foreground build holds the collection's
exclusive lock, so every record write would wait for it at the first start after an upgrade), and one that is not built is reported:
those reads hint their index, so without it they fail."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango.arango_http_provider import (
    EXTRACTION_WAITING_INDEXES,
    ArangoHTTPProvider,
    owed_due_index_name,
)
from app.services.graph_db.interface.graph_db_provider import OWED_FIELDS

NAMES = {owed_due_index_name(due) for _marker, due in OWED_FIELDS.values()} | {name for name, _fields in EXTRACTION_WAITING_INDEXES.values()}


def _provider(ok: bool = True) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = AsyncMock()
    provider.http_client.ensure_persistent_index = AsyncMock(side_effect=lambda *_a, **kw: ok or kw.get("name") not in NAMES)
    return provider


def _calls(provider: ArangoHTTPProvider) -> dict[str, dict]:
    return {
        call.kwargs["name"]: call.kwargs for call in provider.http_client.ensure_persistent_index.await_args_list
        if call.kwargs.get("name") in NAMES and call.args[0] == CollectionNames.RECORDS.value
    }


@pytest.mark.asyncio
async def test_the_owed_and_waiting_record_indexes_are_built_in_the_background() -> None:
    provider = _provider()
    await provider._ensure_indexes()
    calls = _calls(provider)
    assert set(calls) == NAMES
    assert all(kwargs.get("in_background") is True for kwargs in calls.values()), calls


@pytest.mark.asyncio
async def test_an_owed_or_waiting_index_that_was_not_built_is_reported() -> None:
    provider = _provider(ok=False)
    await provider._ensure_indexes()
    errors = [str(c) for c in provider.logger.error.call_args_list if "was not created" in str(c)]
    assert len(errors) == len(NAMES), errors
    assert all(any(name in e for e in errors) for name in NAMES)


@pytest.mark.asyncio
async def test_the_version_time_pending_index_is_built_in_the_background() -> None:
    """Built on the first start after an upgrade whether or not any connector reads version times: in the foreground its
    build would hold every record write for as long as it takes over the whole records collection."""
    from app.services.graph_db.version_time_queries import PENDING_INDEX_NAME

    provider = _provider()
    await provider._ensure_indexes()
    calls = [c.kwargs for c in provider.http_client.ensure_persistent_index.await_args_list if c.kwargs.get("name") == PENDING_INDEX_NAME]
    assert len(calls) == 1 and calls[0].get("in_background") is True, calls


class _HintRefused(Exception):
    error_num = 1577


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["count", "page"])
async def test_a_missing_pending_index_is_built_again_in_the_background(read: str) -> None:
    """Its build at schema setup failed: the reads force the index, so every pass failed until the schema was set up again. A read
    that finds it missing starts its background build (not awaited: the create call answers only once the build is done), skips
    this pass, and does not start another build while one runs or soon after."""
    import asyncio

    from app.exceptions.graph_db_exceptions import GraphIndexNotReady
    from app.services.graph_db.version_time_queries import PENDING_INDEX_NAME

    provider = _provider()
    provider.http_client.execute_aql = AsyncMock(side_effect=_HintRefused("could not use index hint to serve query"))
    building = asyncio.Event()

    async def ensure(*_a: object, **_kw: object) -> bool:
        await building.wait()
        return True

    provider.http_client.ensure_persistent_index = AsyncMock(side_effect=ensure)

    async def ask() -> object:
        return await (provider.count_version_time_pending("conn-1") if read == "count" else provider.get_version_time_pending_page("conn-1", 20))

    for _ in range(2):
        with pytest.raises(GraphIndexNotReady):
            await ask()
    await asyncio.sleep(0)
    building.set()
    await asyncio.sleep(0)
    with pytest.raises(GraphIndexNotReady):
        await ask()
    calls = [c.kwargs for c in provider.http_client.ensure_persistent_index.await_args_list]
    assert len(calls) == 1 and calls[0]["name"] == PENDING_INDEX_NAME and calls[0]["in_background"] is True, calls


def _pending_index(name: str) -> list[dict]:
    from app.services.graph_db.version_time_queries import PENDING_INDEX_FIELDS

    return [{"type": "persistent", "fields": list(PENDING_INDEX_FIELDS), "sparse": False, "name": name}]


@pytest.mark.asyncio
async def test_another_failure_of_a_pending_read_is_not_an_index_miss() -> None:
    from app.exceptions.graph_db_exceptions import GraphIndexNotReady

    provider = _provider()
    provider.http_client.get_indexes = AsyncMock(return_value=_pending_index("records_version_time_pending"))
    provider.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("connection reset"))
    with pytest.raises(RuntimeError) as raised:
        await provider.count_version_time_pending("conn-1")
    assert not isinstance(raised.value, GraphIndexNotReady)
    provider.http_client.ensure_persistent_index.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["count", "page"])
async def test_the_pending_reads_hint_the_index_found_by_its_definition(read: str) -> None:
    """An install that already held an index on the same fields keeps its name (the build answers that one): the reads force
    that index, not the name it would have been built with, and ask for no build."""
    provider = _provider()
    provider.http_client.get_indexes = AsyncMock(return_value=_pending_index("idx_1790000000000"))
    provider.http_client.execute_aql = AsyncMock(return_value=[0])
    await (provider.count_version_time_pending("conn-1") if read == "count" else provider.get_version_time_pending_page("conn-1", 20))
    call = provider.http_client.execute_aql.await_args
    assert call.kwargs["bind_vars"]["index"] == "idx_1790000000000"
    assert "@index" in call.args[0]
    provider.http_client.ensure_persistent_index.assert_not_awaited()
