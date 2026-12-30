"""On Neo4j, ArangoDB and PostgreSQL: a chat record's row carries its message node's thread flag.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is
unreachable fails the test).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown
from tests.integration.graph_db.test_chat_channel_fields_real_backends import (  # noqa: F401
    _message,
    store,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_a_chat_row_carries_whether_it_is_part_of_a_thread(store: tuple[Any, str, str, dict]) -> None:  # noqa: F811
    graph, org, run, made = store
    reply, top = _message(org, run, "reply", None), _message(org, run, "top", None)
    reply.is_reply = True
    await graph.batch_upsert_records([reply, top])
    made[CollectionNames.RECORDS.value] = {reply.id, top.id}
    rows = {r["_key"]: r for r in await graph.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [reply.id, top.id]), pushdown=Pushdown())}
    assert (rows[reply.id].get("message") or {}).get("isReply") is True
    assert (rows[top.id].get("message") or {}).get("isReply") is False
