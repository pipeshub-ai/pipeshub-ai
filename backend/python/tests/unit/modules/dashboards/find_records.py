"""Asks the assistant's find_records what a tile asks, over a reference world."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from tests.unit.modules.dashboards.stand_in import query_args
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import (
    GrantsProvider,
)

if TYPE_CHECKING:
    import pytest

    from app.modules.retrieval.record_query.model import RecordQueryResult
    from tests.unit.modules.retrieval.record_query_reference import tiles as t


async def ask(
    monkeypatch: pytest.MonkeyPatch, records: list[w.Record], tile: t.Tile, request: t.Request, *,
    provider: Any = None, org: str = w.ORG,  # noqa: ANN401
) -> tuple[str, RecordQueryResult]:
    """The text the assistant reads, and the result it was written from. Only the citations of listed rows are left out.
    ``provider`` and ``org``: a real store that holds the records in that org, in place of the one held in memory."""
    results: list[RecordQueryResult] = []

    async def run(*args: Any, **kw: Any) -> RecordQueryResult:  # noqa: ANN401
        results.append(await engine_run(*args, **kw))
        return results[-1]

    state: dict[str, Any] = {
        "graph_provider": provider or GrantsProvider(records), "org_id": org, "user_id": request.asker,
        "current_time": w.NOW.isoformat(), "timezone": request.zone, "filters": {"apps": sorted(request.apps or ())},
        EXCLUDED_APP_IDS_STATE_KEY: [] if request.demo_on else [w.DEMO_APP],
        KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True),
    }
    engine_run = op.run_record_query
    with monkeypatch.context() as patched:
        patched.setattr(op, "run_record_query", run)
        # The worlds name their records and containers by short ids, not by the UUIDs a stored one has.
        patched.setattr(op, "_ID_FORM", re.compile(".+"))
        patched.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
        ok, text = await op.execute_find_records(state, **query_args(tile))
    assert ok, text
    # A second run, when there is one, asks whether the asker holds any role, or counts the states of work left out.
    return text, results[0]
