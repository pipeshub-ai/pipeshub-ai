"""The deletion log and record values collections are marked ready only once their index exists: a failed index
creation is not cached, so the next call creates it again."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db import attr_rev
from app.services.graph_db.arango.arango_http_provider import DELETION_LOG, ArangoHTTPProvider


def _provider(index_results: list[bool]) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    p.logger = MagicMock()
    p.http_client = MagicMock()
    p.http_client.collection_exists = AsyncMock(return_value=True)
    p.http_client.ensure_persistent_index = AsyncMock(side_effect=index_results)
    p.http_client.ensure_ttl_index = AsyncMock()           # the record values' tombstone TTL index
    return p


@pytest.mark.asyncio
@pytest.mark.parametrize(("ensure", "collection"), [("_ensure_deletion_log", DELETION_LOG),
                                                    ("_ensure_record_values", attr_rev.RECORD_VALUES)])
async def test_a_failed_index_creation_is_retried_on_the_next_call(ensure: str, collection: str) -> None:
    results = [False, True] if ensure == "_ensure_record_values" else [False, True, True]
    p = _provider(results)
    with pytest.raises(RuntimeError):
        await getattr(p, ensure)()
    await getattr(p, ensure)()
    assert [c.args[0] for c in p.http_client.ensure_persistent_index.await_args_list].count(collection) == 2
    await getattr(p, ensure)()
    assert p.http_client.ensure_persistent_index.await_count == len(results)


@pytest.mark.asyncio
async def test_an_update_of_type_rows_bumps_only_the_records_whose_type_row_it_updated(monkeypatch: pytest.MonkeyPatch) -> None:
    """The update skips a missing type row; bumping its record anyway would move attrRev with no change to read."""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    p = _provider([])
    p.http_client.execute_aql = AsyncMock(return_value=[{"_key": "a"}])
    p._bump_records = AsyncMock()
    ok = await p.batch_update_nodes([{"id": "a", "status": "x"}, {"id": "b", "status": "y"}], "tickets", transaction="txn-1")
    assert ok is False
    p._bump_records.assert_awaited_once_with(["a"], "txn-1")
