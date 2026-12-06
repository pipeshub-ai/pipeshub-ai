"""The Neo4j record listing writes no number or id into its statement: one text per filter shape, however the limit or cursor changes.

Every distinct statement text adds an entry to the server's parser cache, so a limit written into the text grows it with each page size.
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider() -> tuple[Neo4jProvider, list[tuple[str, dict]]]:
    sent: list[tuple[str, dict]] = []

    async def execute(query, parameters=None, **_kw) -> list:
        sent.append((query, dict(parameters or {})))
        return []
    provider = Neo4jProvider(logger=logging.getLogger("t"), config_service=MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(side_effect=execute)
    return provider, sent


@pytest.mark.parametrize("statuses", [None, ["QUEUED"], ["QUEUED", "FAILED"]])
async def test_the_text_is_the_same_for_every_limit_and_cursor(statuses) -> None:
    provider, sent = _provider()
    for limit, after in ((1, None), (50, "a"), (1000, "zzz-9"), (7, "x" * 40)):
        await provider.get_records_by_status("o", "c", statuses, limit=limit, after_key=after)
    assert len({query for query, _ in sent}) == 1
    assert [p["limit"] for _, p in sent] == [1, 50, 1000, 7]
    assert "LIMIT $limit" in sent[0][0]
    assert not any(token in sent[0][0] for token in ("1000", "zzz-9", "SKIP"))


async def test_an_unbounded_listing_has_no_limit_clause_or_parameter() -> None:
    provider, sent = _provider()
    await provider.get_records_by_status("o", "c", None)
    (query, params), = sent
    assert "LIMIT" not in query and "limit" not in params


def _statement(statuses, **kw) -> str:
    provider, sent = _provider()
    import asyncio
    asyncio.run(provider.get_records_by_status("o", "c", statuses, limit=5, **kw))
    return sent[0][0]


def test_the_visibility_test_has_no_or_so_the_seek_stays_in_index_order() -> None:
    """``isDeleted IS NULL OR isDeleted = false`` plans a Union and sorts the connector when nothing is deleted."""
    for statuses in (None, ["QUEUED"], ["QUEUED", "FAILED"]):
        text = _statement(statuses)
        assert "coalesce(r.isDeleted, false) <> true" in text and " OR " not in text, text


def test_a_status_filter_is_one_seek_per_status_of_the_status_index() -> None:
    text = _statement(["QUEUED", "FAILED"])
    assert "USING INDEX SEEK r:Record(connectorId, indexingStatus, id)" in text
    assert "UNWIND $status_filters AS st" in text and "r.indexingStatus = st" in text
    assert "r.indexingStatus IN" not in text


def test_no_filter_reads_the_connector_index_and_the_subquery_is_scoped() -> None:
    text = _statement(None)
    assert "USING INDEX SEEK r:Record(connectorId, id)" in text and "indexingStatus" not in text
    assert "CALL () {" in text and "CALL {" not in text   # the unscoped `CALL {` is deprecated
    with_status = _statement(["QUEUED"])
    assert "CALL (st) {" in with_status and "WITH st" in with_status   # without the WITH the planner scans the whole index


async def test_a_none_in_the_filter_is_refused_and_a_repeated_status_is_one_status() -> None:
    provider, sent = _provider()
    with pytest.raises(ValueError, match="None"):
        await provider.get_records_by_status("o", "c", [None], limit=5)
    await provider.get_records_by_status("o", "c", ["QUEUED", "QUEUED"], limit=5)
    assert sent[0][1]["status_filters"] == ["QUEUED"]
