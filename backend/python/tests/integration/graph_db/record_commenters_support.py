"""The commenters-only write on a real store, shared by the Neo4j and ArangoDB file and the PostgreSQL one.

``DataSourceEntitiesProcessor.link_record_commenters`` writes a record's commenters from comments read outside its sync
(the indexing stream, the commenter backfill). It replaces only the ``COMMENTED_BY`` edges and ``commenterCount``: the
people its sync wrote (an assignee, a sharee) stay, and a later sync that did not read the comments
(``commenters=None``) keeps what the commenters-only write stored. ``records_with_commenter_count`` names the records
that store a count, which is how the backfill tells a settled record.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EntityRelations,
    OriginTypes,
)
from app.connectors.core.base.data_processor import commenters as commenters_module
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTERS_PARTIAL_FIELD,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.record_people import link_record_people
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models.entities import Commenter, RecordType, SourcePerson, TicketRecord
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import pytest

logger = logging.getLogger("record-commenters-it")

USERS = ("ann", "bob", "cat", "dan")


def users(org: str) -> list[dict[str, Any]]:
    """The members the record names, as user documents of ``org``."""
    return [{"_key": f"{org}-{u}", "id": f"{org}-{u}", "userId": f"{org}-{u}", "orgId": org,
             "email": f"{u}@{org}.test", "fullName": u.title(), "isActive": True} for u in USERS]


def ticket(org: str, *, synced: bool, commenters: list[str] | None, unlinked: int = 0) -> TicketRecord:
    """The ticket as its sync writes it (``synced``: with its assignee and sharee) or as the stored record a later
    read hands the commenters-only write (no people fields)."""
    people: dict[str, Any] = {
        "assignee_email": f"ann@{org}.test", "shared_with": [SourcePerson(email=f"bob@{org}.test")],
    } if synced else {}
    return TicketRecord(
        id=f"{org}-t1", org_id=org, external_record_id=f"{org}-t1", record_name="Ticket 1",
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=f"{org}-conn",
        record_type=RecordType.TICKET, version=1, source_created_at=1000, source_updated_at=1000,
        indexing_status="COMPLETED",
        commenters=None if commenters is None else [Commenter(email=f"{u}@{org}.test") for u in commenters],
        commenters_unlinked=unlinked, **people,
    )


def processor(provider: object, org: str) -> DataSourceEntitiesProcessor:
    p = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, provider), InMemoryConfigService())
    p.org_id = org
    p.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    return p


async def check_commenters_only_write(
    provider: Any,  # noqa: ANN401
    org: str,
    edges: Callable[[str], Awaitable[list[tuple[str, str]]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``edges(record_id)`` reads the record's person edges as sorted ``(user key, edgeType)`` pairs."""
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset({Connectors.JIRA}))
    store = GraphDataStore(logger, provider)
    proc = processor(provider, org)
    record_id = f"{org}-t1"
    await provider.batch_upsert_records([ticket(org, synced=True, commenters=None)])

    async def count() -> object:
        doc = await provider.get_document(record_id, CollectionNames.RECORDS.value)
        return (doc or {}).get(COMMENTER_COUNT_FIELD)

    # The sync: its assignee, its sharee and the commenters it read.
    async with store.transaction() as tx:
        await link_record_people(ticket(org, synced=True, commenters=["ann", "cat"]), tx, logger)
    assert await edges(record_id) == [
        (f"{org}-ann", "ASSIGNED_TO"), (f"{org}-ann", "COMMENTED_BY"), (f"{org}-bob", "SHARED_WITH"),
        (f"{org}-cat", "COMMENTED_BY"),
    ]
    assert await count() == 2
    assert await proc.records_with_commenter_count([record_id, f"{org}-absent"]) == {record_id}

    # The commenters-only write, from the stored record: only COMMENTED_BY and the count change.
    await proc.link_record_commenters(ticket(org, synced=False, commenters=None), [Commenter(email=f"dan@{org}.test")],
                                      unlinked=2)
    after = [
        (f"{org}-ann", "ASSIGNED_TO"), (f"{org}-bob", "SHARED_WITH"), (f"{org}-dan", "COMMENTED_BY"),
    ]
    assert await edges(record_id) == after
    assert await count() == 3

    # A later sync that did not read the comments keeps what the commenters-only write stored.
    async with store.transaction() as tx:
        await link_record_people(ticket(org, synced=True, commenters=None), tx, logger)
    assert await edges(record_id) == after
    assert await count() == 3

    # Nobody commented any more: the edges go and the count is 0, which is still a count.
    await proc.link_record_commenters(ticket(org, synced=False, commenters=None), [])
    assert await edges(record_id) == [(f"{org}-ann", "ASSIGNED_TO"), (f"{org}-bob", "SHARED_WITH")]
    assert await count() == 0
    assert await proc.records_with_commenter_count([record_id]) == {record_id}

    # A connector that does not write commenters changes nothing.
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset())
    await proc.link_record_commenters(ticket(org, synced=False, commenters=None), [Commenter(email=f"cat@{org}.test")])
    assert await edges(record_id) == [(f"{org}-ann", "ASSIGNED_TO"), (f"{org}-bob", "SHARED_WITH")]
    assert await count() == 0


async def check_commenters_partial_marks(
    provider: Any,  # noqa: ANN401
    org: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``commentersPartial`` as each path leaves it on the stored record: set when a writer creates a ticket, kept by an
    upsert that does not carry it (a build before the field) and by a write that did not read commenters, settled by a
    commenters write, and settled from the stored count and edges by the backfill's pass."""
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset({Connectors.JIRA}))
    store = GraphDataStore(logger, provider)
    proc = processor(provider, org)
    record_id = f"{org}-t1"

    async def mark() -> object:
        doc = await provider.get_document(record_id, CollectionNames.RECORDS.value)
        return (doc or {}).get(COMMENTERS_PARTIAL_FIELD)

    await provider.batch_upsert_records([ticket(org, synced=True, commenters=None)])
    assert await mark() is None
    async with store.transaction() as tx:
        await link_record_people(ticket(org, synced=True, commenters=None), tx, logger, may_have_edges=False)
    assert await mark() is True

    # An upsert that does not name the field, and a sync that did not read the comments, leave it as stored.
    await provider.batch_upsert_records([ticket(org, synced=True, commenters=None)])
    assert await mark() is True
    async with store.transaction() as tx:
        await link_record_people(ticket(org, synced=True, commenters=None), tx, logger)
    assert await mark() is True

    # Every commenter linked: whole. One the text shows without a name: partial again.
    await proc.link_record_commenters(ticket(org, synced=False, commenters=None),
                                      [Commenter(email=f"cat@{org}.test"), Commenter(email=f"dan@{org}.test")])
    assert await mark() is False
    await proc.link_record_commenters(ticket(org, synced=False, commenters=None), [Commenter(email=f"cat@{org}.test")],
                                      unlinked=1)
    assert await mark() is True

    # The backfill's settling reads the stored count against the store's commenter edges (one: cat).
    await provider.batch_update_nodes([{"id": record_id, COMMENTER_COUNT_FIELD: 1}], CollectionNames.RECORDS.value)
    await proc.settle_commenters_partial([record_id, f"{org}-absent"])
    assert await mark() is False
    await provider.batch_update_nodes([{"id": record_id, COMMENTER_COUNT_FIELD: 4}], CollectionNames.RECORDS.value)
    await proc.settle_commenters_partial([record_id])
    assert await mark() is True
    # From a settled mark, so the write is what makes it true.
    await provider.batch_update_nodes([{"id": record_id, COMMENTERS_PARTIAL_FIELD: False}], CollectionNames.RECORDS.value)
    assert await mark() is False
    await proc.mark_partial([record_id], EntityRelations.COMMENTED_BY)
    assert await mark() is True
