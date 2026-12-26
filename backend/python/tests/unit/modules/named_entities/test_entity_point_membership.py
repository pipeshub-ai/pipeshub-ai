"""A named entity's vector point carries the connector and record group of the
records that mention it, as every other shared entity point does.

Entity search filters each scoped pass by ``connectorIds`` / ``recordGroupIds``
(``EntityVectorStore.search_entities_passes``), and connector cleanup finds a
connector's points by ``connectorIds``. A point written with no membership is
found only by the org-wide pass and is never touched by connector cleanup.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.entities import EntityType
from app.modules.named_entities import stage
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.models import (
    Mention,
    NamedEntity,
    NamedEntityExtraction,
)
from app.modules.transformers.entity_vectorstore import EntityWriteOutcome


def _record() -> SimpleNamespace:
    return SimpleNamespace(
        id="rec-1", org_id="org-1", connector_id="conn-1", record_group_id="rg-1", semantic_metadata=None,
    )


def _extraction() -> NamedEntityExtraction:
    entity = NamedEntity(
        kind=EntityKind.ORGANIZATION,
        display_name="Acme",
        norm_key="acme",
        mentions=[Mention(block_index=0, char_start=0, char_end=4, surface="Acme", extractor="agent")],
    )
    return NamedEntityExtraction(strategy="agent", termination_reason="finish_ok", status="COMPLETED", entities=[entity])


def _store() -> SimpleNamespace:
    tx = MagicMock(txn="tx-1")

    @asynccontextmanager
    async def transaction(explicit: bool | None = None) -> AsyncIterator[MagicMock]:
        yield tx

    return SimpleNamespace(transaction=transaction)


def _graph() -> MagicMock:
    return MagicMock(
        get_named_entities_for_record=AsyncMock(return_value=[]),
        find_named_entities=AsyncMock(return_value=[]),
        create_named_entities_if_absent=AsyncMock(),
        add_named_entity_aliases=AsyncMock(),
        replace_named_entity_values=AsyncMock(),
        clear_named_entity_persist_retry=AsyncMock(return_value=True),
    )


async def _persist(vectors) -> str:
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
        reconciler.return_value.reconcile = AsyncMock()
        return await stage.persist_named_entities(
            SimpleNamespace(record=_record()), _extraction(),
            graph_provider=_graph(), graph_data_store=_store(), entity_vector_store=vectors, enabled=True,
        )


async def test_a_named_entity_point_carries_the_mentioning_records_connector_and_group() -> None:
    vectors = MagicMock(upsert_entities_batch=AsyncMock(return_value=EntityWriteOutcome(written=1)))

    assert await _persist(vectors) == "written"

    (entities,), kwargs = vectors.upsert_entities_batch.await_args
    (point,) = [e for e in entities if e.entity_type is EntityType.NAMED_ENTITY]
    assert (point.name, point.kind) == ("Acme", "organization")
    assert point.connector_ids == ["conn-1"]
    assert point.record_group_ids == ["rg-1"]
    # Shared by every record that mentions it: membership is merged, never replaced by one record.
    assert kwargs.get("merge_membership", True) is True


async def test_the_index_path_writes_the_membership_the_duplicate_path_writes() -> None:
    """A deduplicated record's copy of the same entity already gets its membership
    (``SinkOrchestrator.sync_entities_for_duplicate``); the two writers must agree."""
    import logging

    from app.modules.named_entities.keys import named_entity_key
    from app.modules.transformers.sink_orchestrator import SinkOrchestrator

    vectors = MagicMock(upsert_entities_batch=AsyncMock(return_value=EntityWriteOutcome(written=1)))
    await _persist(vectors)
    (indexed,), _ = vectors.upsert_entities_batch.await_args

    key = named_entity_key("org-1", "organization", "acme")
    graph = MagicMock(
        get_taxonomy_entities_for_record=AsyncMock(return_value=[]),
        get_named_entities_for_record=AsyncMock(return_value=[
            {"id": key, "kind": "organization", "name": "Acme", "orgId": "org-1"},
        ]),
        get_record_group_by_id=AsyncMock(return_value=None),
    )
    sink = SinkOrchestrator.__new__(SinkOrchestrator)
    sink.logger = logging.getLogger("test")
    sink.graph_provider = graph
    sink.entity_vector_store = MagicMock(upsert_entities_batch=AsyncMock(return_value=EntityWriteOutcome()))
    sink._sync_record_linked_entities = AsyncMock(return_value=0)      # people and organisations: not under test
    assert await sink.sync_entities_for_duplicate(
        {"_key": "rec-1", "orgId": "org-1", "connectorId": "conn-1", "recordGroupId": "rg-1"},
    )
    duplicated = [
        e for call in sink.entity_vector_store.upsert_entities_batch.await_args_list for e in call.args[0]
        if e.entity_type is EntityType.NAMED_ENTITY
    ]

    def membership(points: list) -> list[tuple]:
        return [(p.entity_id, p.connector_ids, p.record_group_ids) for p in points]

    assert membership(indexed) == membership(duplicated)
