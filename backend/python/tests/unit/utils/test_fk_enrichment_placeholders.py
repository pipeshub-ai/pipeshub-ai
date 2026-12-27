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
async def test_a_table_the_review_withheld_is_neither_named_nor_added_through_a_kept_tables_keys() -> None:
    """A search found tables A and B and its review kept only A: B's DDL, sample rows and name must not come back as a
    table related to A. A related table the review did not withhold is named and added as before."""
    records = {"v": {"record_type": "SQL_TABLE", "id": "t-hit"}}
    flattened = [{"virtual_record_id": "v"}]
    graph = AsyncMock()
    graph.get_child_record_ids_by_relation_type = AsyncMock(
        side_effect=lambda rid, _rel: [{"record_id": "t-real"}, {"record_id": "t-out"}] if rid == "t-hit" else [],
    )
    graph.get_parent_record_ids_by_relation_type = AsyncMock(return_value=[])
    vrids = {"t-real": "v-real", "t-out": "v-out"}
    graph.get_virtual_record_ids_for_record_ids = AsyncMock(
        side_effect=lambda ids: {rid: vrids[rid] for rid in ids if rid in vrids},
    )
    read: list[str] = []

    class _Reader:
        async def read_record(self, vrid: str, _org: str) -> dict[str, object]:
            read.append(vrid)
            return {"id": vrid, "block_containers": {"block_groups": [], "blocks": []}}

    with (
        patch("app.utils.chat_helpers.accessible_node_ids_for_enrichment",
              AsyncMock(side_effect=lambda _g, ids, _u, _o, **_: set(ids))),
        patch("app.utils.chat_helpers.accessible_node_ids", AsyncMock(side_effect=lambda _g, ids, _u, _o, **_: set(ids))),
        patch("app.utils.chat_helpers.live_record_ids", AsyncMock(side_effect=lambda _g, ids, _o: set(ids))),
        patch("app.utils.chat_helpers.record_artifact_reader", lambda _store: _Reader()),
    ):
        await enrich_virtual_record_id_to_result_with_fk_children(
            records, MagicMock(), "o", graph, flattened, user_id="u", withheld={"v-out"},
        )

    assert [rel["record_id"] for rel in flattened[0]["fk_child_relations"]] == ["t-real"]
    assert read == ["v-real"]
    assert "v-out" not in records
    assert "t-out" not in repr(flattened)


@pytest.mark.asyncio
async def test_a_related_table_whose_record_id_the_lookup_cannot_resolve_is_not_named_while_a_review_withheld_some() -> None:
    """With tables withheld, a related table is named only once its virtual record id is known not to be one of them."""
    records = {"v": {"record_type": "SQL_TABLE", "id": "t-hit"}}
    flattened = [{"virtual_record_id": "v"}]
    graph = AsyncMock()
    graph.get_child_record_ids_by_relation_type = AsyncMock(
        side_effect=lambda rid, _rel: [{"record_id": "t-real"}, {"record_id": "t-unknown"}] if rid == "t-hit" else [],
    )
    graph.get_parent_record_ids_by_relation_type = AsyncMock(return_value=[])
    graph.get_virtual_record_ids_for_record_ids = AsyncMock(
        side_effect=lambda ids: {rid: "v-real" for rid in ids if rid == "t-real"},
    )

    class _Reader:
        async def read_record(self, vrid: str, _org: str) -> dict[str, object]:
            return {"id": vrid, "block_containers": {"block_groups": [], "blocks": []}}

    with (
        patch("app.utils.chat_helpers.accessible_node_ids_for_enrichment",
              AsyncMock(side_effect=lambda _g, ids, _u, _o, **_: set(ids))),
        patch("app.utils.chat_helpers.accessible_node_ids", AsyncMock(side_effect=lambda _g, ids, _u, _o, **_: set(ids))),
        patch("app.utils.chat_helpers.live_record_ids", AsyncMock(side_effect=lambda _g, ids, _o: set(ids))),
        patch("app.utils.chat_helpers.record_artifact_reader", lambda _store: _Reader()),
    ):
        await enrich_virtual_record_id_to_result_with_fk_children(
            records, MagicMock(), "o", graph, flattened, user_id="u", withheld={"v-out"},
        )

    assert [rel["record_id"] for rel in flattened[0]["fk_child_relations"]] == ["t-real"]
    assert "t-unknown" not in repr(flattened)


@pytest.mark.asyncio
async def test_a_table_moved_onto_a_withheld_virtual_record_id_while_enrichment_waits_adds_no_content() -> None:
    """A duplicate attach can move a kept table onto a withheld virtual record id between the lookup that names it and
    the one that fetches it: what the fetch resolves is checked against the withheld ids too."""
    records = {"v": {"record_type": "SQL_TABLE", "id": "t-hit"}}
    flattened = [{"virtual_record_id": "v"}]
    graph = AsyncMock()
    graph.get_child_record_ids_by_relation_type = AsyncMock(
        side_effect=lambda rid, _rel: [{"record_id": "t-real"}] if rid == "t-hit" else [],
    )
    graph.get_parent_record_ids_by_relation_type = AsyncMock(return_value=[])
    # First read: still its own; every later read: moved onto the withheld one.
    lookups = iter([{"t-real": "v-real"}])
    graph.get_virtual_record_ids_for_record_ids = AsyncMock(side_effect=lambda ids: next(lookups, {"t-real": "v-out"}))
    read: list[str] = []

    class _Reader:
        async def read_record(self, vrid: str, _org: str) -> dict[str, object]:
            read.append(vrid)
            return {"id": vrid, "block_containers": {"block_groups": [], "blocks": []}}

    with (
        patch("app.utils.chat_helpers.accessible_node_ids_for_enrichment",
              AsyncMock(side_effect=lambda _g, ids, _u, _o, **_: set(ids))),
        patch("app.utils.chat_helpers.accessible_node_ids", AsyncMock(side_effect=lambda _g, ids, _u, _o, **_: set(ids))),
        patch("app.utils.chat_helpers.live_record_ids", AsyncMock(side_effect=lambda _g, ids, _o: set(ids))),
        patch("app.utils.chat_helpers.record_artifact_reader", lambda _store: _Reader()),
    ):
        await enrich_virtual_record_id_to_result_with_fk_children(
            records, MagicMock(), "o", graph, flattened, user_id="u", withheld={"v-out"},
        )

    assert read == []
    assert "v-out" not in records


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
