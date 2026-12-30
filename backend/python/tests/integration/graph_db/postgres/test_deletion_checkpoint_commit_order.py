"""The record-index projector's deletion checkpoint on a real PostgreSQL: a delete stamped before a later one but committed
after the projector read the later one is still applied, because the checkpoint stays ``DELETION_SETTLE_MS`` behind the
store's clock and the unsettled rows are read again.

Two connections: one holds a delete open in a transaction, the other deletes and commits.
Environment: PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.record_index import projector as projector_module
from app.modules.record_index.catalog import ScopedDefinitions
from app.modules.record_index.memory_writer import InMemoryIndexWriter
from app.modules.record_index.projector import RecordIndexProjector
from app.modules.record_index.projector_state import InMemoryProjectorState
from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS,
    NODE_COLLECTIONS,
)
from app.services.vector_db.record_index import stale_marker_scope
from tests.integration.graph_db.test_claim_writes_real_backends import store_with_claims
from tests.integration.graph_db.test_deletion_log_real_backends import (
    _connector,
    _records,
)
from tests.unit.modules.record_index.conformance import doc

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

RECORDS = CollectionNames.RECORDS.value


class _LiveOrg:
    """The provider, with the org's node read as live: the test org has records but no org node of its own."""

    def __init__(self, provider: Any) -> None:  # noqa: ANN401
        self._provider = provider

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._provider, name)

    async def get_document(self, key: str, collection: str, **_: Any) -> dict[str, Any]:  # noqa: ANN401
        assert collection == CollectionNames.ORGS.value
        return {"_key": key, "isActive": True}


async def test_a_delete_committed_after_a_later_one_was_read_is_still_tombstoned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projector_module, "RECORD_INDEX_V2_WRITE", True)
    async with store_with_claims("postgres", monkeypatch) as (provider, org):
        first, second = await _records(provider, org)
        writer = InMemoryIndexWriter()
        await writer.upsert_attributes_fenced([doc(org, k, rev=1, connector=_connector(org)) for k in (first, second)],
                                              insert_scope=stale_marker_scope)
        projector = RecordIndexProjector(_LiveOrg(provider), writer, InMemoryProjectorState(), _NoCatalog(), store="memory")

        every = [name for name, _ in (*NODE_COLLECTIONS, *EDGE_COLLECTIONS)]
        held = await provider.begin_transaction([], every)
        try:
            # Stamped first, committed last.
            await provider.delete_nodes_and_edges([first], RECORDS, transaction=held)
            await provider.delete_nodes_and_edges([second], RECORDS)
            assert await projector.run_deletions(org) == 1
        except BaseException:
            await provider.rollback_transaction(held)
            raise
        await provider.commit_transaction(held)
        assert await projector.run_deletions(org) == 1
        docs = await writer.read(org, [first, second])
        assert docs[first]["tombstone"] is True and docs[second]["tombstone"] is True


class _NoCatalog:
    async def load_by_scope(self, org_id: str) -> ScopedDefinitions:
        return ScopedDefinitions({})

    async def load_scopes(self, org_id: str, scopes: object) -> list[Any]:
        return []
