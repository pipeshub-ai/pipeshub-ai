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
