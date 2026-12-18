"""``get_accessible_virtual_record_ids(..., virtual_record_ids=...)``: the accessible-records cache is neither read nor written, every
source is read for those ids only, and an empty pin reads nothing. The answer itself is held to the whole read on real stores
(``tests/permissions/test_pinned_scope.py``, ``tests/integration/graph_db/postgres/test_pinned_scope_pg.py``)."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.unit.services.graph_db.test_accessible_records_provider_routing import (
    APP_LEVEL_CONNECTOR,
    KB_APP,
    ORG,
    RECORD_LEVEL_CONNECTOR,
    USER,
    RecordingCache,
    _provider,
)

PINNED = ["v-2", "v-1", "v-1", ""]


async def test_a_pinned_read_never_asks_the_cache_and_reads_every_source_for_the_pinned_ids() -> None:
    cache = RecordingCache()
    provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, RECORD_LEVEL_CONNECTOR, KB_APP])
    provider._get_virtual_ids_for_connector = AsyncMock(side_effect=lambda *a, **kw: {"v-1": f"r-{a[2]}"})
    provider._get_kb_virtual_ids = AsyncMock(return_value={"v-2": "r-kb"})

    got = await provider.get_accessible_virtual_record_ids(USER, ORG, virtual_record_ids=PINNED)

    assert got == {"v-1": "r-conn-app", "v-2": "r-kb"}      # the smallest record id of a vrid two connectors hold
    assert cache.routes == [] and cache.store == {}
    for call in provider._get_virtual_ids_for_connector.await_args_list:
        assert call.kwargs["virtual_record_ids"] == ["v-1", "v-2"]
    assert {c.args[2] for c in provider._get_virtual_ids_for_connector.await_args_list} == {"conn-app", "conn-rec"}
    assert provider._get_kb_virtual_ids.await_args.kwargs["virtual_record_ids"] == ["v-1", "v-2"]
    provider._get_all_virtual_ids_for_connector.assert_not_called()
    provider._get_kb_virtual_ids_for_kb.assert_not_called()


async def test_an_unpinned_read_still_uses_the_cache() -> None:
    cache = RecordingCache()
    provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR])
    await provider.get_accessible_virtual_record_ids(USER, ORG)
    assert cache.routes == [("capp", "conn-app")]


async def test_a_pinned_dated_read_takes_no_shared_timeline_walk() -> None:
    provider = _provider(RecordingCache(), apps=[RECORD_LEVEL_CONNECTOR])
    window = {"source_created_after_ms": 1, "source_created_before_ms": 9}
    await provider.get_accessible_virtual_record_ids(USER, ORG, time_range=window, virtual_record_ids=["v-1"])
    call = provider._get_virtual_ids_for_connector.await_args
    assert call.kwargs["time_range"] == window and call.kwargs["virtual_record_ids"] == ["v-1"]
    assert not call.kwargs.get("with_dates")


async def test_an_empty_pin_reads_nothing_on_every_store() -> None:
    neo4j = _provider(RecordingCache(), apps=[APP_LEVEL_CONNECTOR])
    assert await neo4j.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True, virtual_record_ids=["", ""]) == {}
    neo4j.get_gated_apps.assert_not_called()
    neo4j.client.execute_query.assert_not_called()

    arango = ArangoHTTPProvider(MagicMock(), MagicMock())
    arango.http_client = MagicMock()
    arango.http_client.execute_aql = AsyncMock()
    arango._get_user_app_ids = AsyncMock()
    assert await arango.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True, virtual_record_ids=[]) == {}
    arango._get_user_app_ids.assert_not_called()
    arango.http_client.execute_aql.assert_not_called()

    db = MagicMock()
    db.run = AsyncMock()
    pg = PostgresGraphProvider(logging.getLogger("test.pinned"), db)
    assert await pg.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True, virtual_record_ids=()) == {}
    db.run.assert_not_called()
