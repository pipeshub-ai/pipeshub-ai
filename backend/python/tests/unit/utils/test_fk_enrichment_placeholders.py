"""A placeholder table at the end of a foreign key is not named beside the table, and contributes no content."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.utils.chat_helpers import enrich_virtual_record_id_to_result_with_fk_children
from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations


def _graph() -> AsyncMock:
    """Graph."""
    graph = AsyncMock()
    graph.get_child_record_ids_by_relation_type = AsyncMock(
        side_effect=lambda rid, _rel: [{"record_id": "t-real"}, {"record_id": "t-stub"}] if rid == "t-hit" else [],
    )
    graph.get_parent_record_ids_by_relation_type = AsyncMock(return_value=[])
    graph.get_virtual_record_ids_for_record_ids = AsyncMock(return_value={})
    return graph


@pytest.mark.asyncio
async def test_a_placeholder_table_is_neither_named_nor_resolved() -> None:
    """Nobody can open it, so naming it would hide the answer from every reader."""
    records = {"v": {"record_type": "SQL_TABLE", "id": "t-hit"}}
    flattened = [{"virtual_record_id": "v"}]
    graph = _graph()
    graph.check_access = AsyncMock(side_effect=lambda _k, _o, *, node_ids, **_: AccessCheck(
        node_ids=frozenset(node_ids), placeholder_ids=frozenset(node_ids) & {"t-stub"},
    ))

    with (
        patch("app.utils.chat_helpers.get_caller_user", AsyncMock(return_value={"id": "uk"})),
        patch("app.utils.chat_helpers.live_record_ids", AsyncMock(side_effect=lambda _g, ids, _o: set(ids))),
    ):
        await enrich_virtual_record_id_to_result_with_fk_children(
            records, MagicMock(), "o", graph, flattened, user_id="u",
        )

    assert [rel["record_id"] for rel in flattened[0]["fk_child_relations"]] == ["t-real"]
    graph.get_virtual_record_ids_for_record_ids.assert_awaited_once_with(["t-real"])


@pytest.mark.asyncio
async def test_a_placeholder_table_is_not_named_beside_a_table_read_by_id() -> None:
    graph = _graph()
    graph.check_access = AsyncMock(side_effect=lambda _k, _o, *, node_ids, **_: AccessCheck(
        node_ids=frozenset(node_ids), placeholder_ids=frozenset(node_ids) & {"t-stub"},
    ))
    with (
        patch("app.utils.chat_helpers.get_caller_user", AsyncMock(return_value={"id": "uk"})),
        patch("app.utils.fetch_full_record.live_record_ids", AsyncMock(side_effect=lambda _g, ids, _o: set(ids))),
    ):
        enriched = await _enrich_sql_table_with_fk_relations({"id": "t-hit"}, graph, "u", "o")

    assert [rel["record_id"] for rel in enriched["fk_child_record_ids"]] == ["t-real"]
