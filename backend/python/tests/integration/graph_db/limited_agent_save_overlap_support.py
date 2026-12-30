"""Saves of one agent by tokens with a knowledge limit, at the same moment, on a real store: each keeps what the others saved. Run by
``test_limited_agent_save_overlap_real_backends.py`` (Neo4j, ArangoDB) and ``postgres/test_limited_agent_save_overlap.py``."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from app.modules.agents.service.agent_service import AgentService, AgentWriteHooks
from app.modules.agents.service.builders import _parse_knowledge_sources
from app.modules.agents.service.models import AgentActor, AgentPatch

if TYPE_CHECKING:
    from tests.integration.graph_db.agent_save_overlap_support import Agent

ROUNDS, SAVES = 4, 3


async def _add_what_is_sent(sent: dict[str, dict[str, Any]], stored: list[Any]) -> dict[str, dict[str, Any]]:
    """A limited save as the agents API makes it: what the agent has stays, and what is sent is added."""
    kept = _parse_knowledge_sources(stored)
    for source, value in sent.items():
        had = kept.get(source, {}).get("filters", {}).get("records", [])
        value["filters"]["records"] = sorted({*had, *value["filters"]["records"]})
    return {**kept, **sent}


async def check_limited_saves_at_the_same_moment_keep_each_others_changes(agent: Agent) -> None:
    await agent.seed(service=False)
    service = AgentService(
        agent.graph, MagicMock(), logging.getLogger("agent-save-overlap-it"), hooks=AgentWriteHooks(knowledge_to_save=_add_what_is_sent),
    )

    async def save(record: str) -> None:
        await service.update(
            AgentActor(user_key=agent.owner, user_id=f"uid-{agent.owner}", org_id=agent.org), agent.key,
            AgentPatch.model_validate({"knowledge": [{"connectorId": agent.source, "filters": {"records": [record]}}]}),
        )

    saved: list[str] = []
    for number in range(ROUNDS):
        records = [f"f{number}-{i}" for i in range(SAVES)]
        await asyncio.gather(*(save(record) for record in records))
        saved += records
        assert await agent.limits() == [{"records": sorted(saved)}]
