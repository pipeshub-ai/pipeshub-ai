"""The record-index projector's two ArangoDB scans force their index: with no such index, or one the server refuses as a
hint, they raise ``GraphIndexNotReady`` instead of letting the planner filter and sort every record of the connector
before each page's ``LIMIT``."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.services.graph_db.arango.arango_http_provider import (
    _CHANGE_FEED_FIELDS,
    _CONNECTOR_KEY_FIELDS,
    ArangoHTTPProvider,
)

SCANS = {
    "feed": (_CHANGE_FEED_FIELDS, lambda p: p.get_records_changed_since("org-1", "c1", since_ms=0, after=None, limit=10)),
    "keys": (_CONNECTOR_KEY_FIELDS, lambda p: p.get_connector_record_keys("org-1", "c1", after_key=None, limit=10)),
}


class _Refused(Exception):
    error_num = 1577


def _provider(indexes: list[dict], execute: AsyncMock) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(logging.getLogger("projector-scan-test"), MagicMock())
    provider.http_client = MagicMock()
    provider.http_client.get_indexes = AsyncMock(return_value=indexes)
    provider.http_client.execute_aql = execute
    return provider


def _index(fields: tuple[str, ...]) -> dict:
    return {"type": "persistent", "fields": list(fields), "name": "projector_idx"}


@pytest.mark.parametrize("scan", sorted(SCANS))
async def test_a_projector_scan_with_no_index_runs_nothing(scan: str) -> None:
    execute = AsyncMock(return_value=[])
    with pytest.raises(GraphIndexNotReady):
        await SCANS[scan][1](_provider([], execute))
    execute.assert_not_awaited()


@pytest.mark.parametrize("scan", sorted(SCANS))
async def test_a_projector_scan_runs_forced_onto_its_index(scan: str) -> None:
    fields, run = SCANS[scan]
    execute = AsyncMock(return_value=[{"_key": "r1", "attrRev": 1, "changedAt": 5}])
    assert await run(_provider([_index(fields)], execute)) == [{"_key": "r1", "attrRev": 1, "changedAt": 5}]
    assert 'indexHint: "projector_idx", forceIndexHint: true' in execute.await_args.args[0]


@pytest.mark.parametrize("scan", sorted(SCANS))
async def test_a_refused_hint_is_index_not_ready_and_the_index_is_looked_up_again(scan: str) -> None:
    fields, run = SCANS[scan]
    provider = _provider([_index(fields)], AsyncMock(side_effect=_Refused("index hint refused")))
    with pytest.raises(GraphIndexNotReady):
        await run(provider)
    provider.http_client.execute_aql = AsyncMock(return_value=[])
    assert await run(provider) == []
    assert provider.http_client.get_indexes.await_count == 2
