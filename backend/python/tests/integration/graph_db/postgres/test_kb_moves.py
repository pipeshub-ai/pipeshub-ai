"""Moves inside a knowledge base on PostgreSQL, through the real KB service and entities processor.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from tests.integration.graph_db.test_kb_duplicate_name_checks import (
    overlapping_moves,
)
from tests.integration.graph_db.test_partial_write_failures_real_backends import (
    move_into_each_other,
)
from tests.support.in_memory_config import InMemoryConfigService

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("kb-moves-pg")


async def test_two_folders_moved_into_each_other_at_once_make_no_cycle(pg_provider, pg_db, org_ctx) -> None:
    org = uuid.uuid4().hex[:24]
    user = f"user-{org}"
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, pg_provider), InMemoryConfigService())
    processor.org_id = org
    processor.messaging_producer = AsyncMock()
    processor.messaging_producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)
    service = KnowledgeBaseService(logger, pg_provider, MagicMock(), processor_for_kb=AsyncMock(return_value=processor))
    with org_ctx(org):
        try:
            assert await pg_provider.batch_upsert_nodes(
                [{"_key": f"ukey-{org}", "userId": user, "orgId": org, "email": f"{user}@example.com", "isActive": True}], "users")
            created = await service.create_knowledge_base(user_id=user, org_id=org, name="Handbook")
            kb_id = created["id"]
            a, b = [(await service.create_folder_in_kb(kb_id, name, user, org))["id"] for name in ("A", "B")]

            answers = await move_into_each_other(service, processor, kb_id, user, a, b)

            assert sorted(answer.get("code", 200) for answer in answers) == [200, 400], answers
            below = [await pg_provider.is_record_descendant_of(a, b), await pg_provider.is_record_descendant_of(b, a)]
            assert sorted(below) == [False, True], "each folder lies below the other"
        finally:
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@pytest.mark.parametrize("order", ["b-commits-before-a-locks", "b-runs-while-a-holds"])
async def test_two_overlapping_moves_that_would_close_a_cycle_leave_none(
    pg_provider, pg_db, org_ctx, order: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.uuid4().hex[:24]
    user = f"user-{org}"
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, pg_provider), InMemoryConfigService())
    processor.org_id = org
    processor.messaging_producer = AsyncMock()
    processor.messaging_producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)
    service = KnowledgeBaseService(logger, pg_provider, MagicMock(), processor_for_kb=AsyncMock(return_value=processor))
    with org_ctx(org):
        try:
            assert await pg_provider.batch_upsert_nodes(
                [{"_key": f"ukey-{org}", "userId": user, "orgId": org, "email": f"{user}@example.com", "isActive": True}], "users")
            kb_id = (await service.create_knowledge_base(user_id=user, org_id=org, name="Handbook"))["id"]
            a, b = [(await service.create_folder_in_kb(kb_id, name, user, org))["id"] for name in ("A", "B")]

            answers, steps = await overlapping_moves(service, kb_id, user, a, b, order, monkeypatch)

            print(f"STEPS moves PostgresGraphProvider {order}: " + " | ".join(steps))
            assert [answer["success"] for answer in answers].count(True) == 1, (answers, steps)
            below = [await pg_provider.is_record_descendant_of(a, b), await pg_provider.is_record_descendant_of(b, a)]
            assert sorted(below) == [False, True], f"each folder lies below the other: {steps}"
        finally:
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
