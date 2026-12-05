"""The grounding check's own search reads only what the turn's people admit."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.harness.assembly.grounding_gate import GroundingGate
from harness_core.logs import HarnessLog

LOG = HarnessLog(logging.getLogger("test.grounding_people"), {})


@pytest.mark.asyncio
async def test_the_probe_is_given_a_check_over_the_turns_state() -> None:
    graph = object()
    context = SimpleNamespace(org_id="org-1", user_id="user-1", user_info={"userId": "user-1"}, tool_state={"filters": {}})
    chat = SimpleNamespace(
        setup=SimpleNamespace(query_info={"query": "q", "filters": {}}, blob_store=None),
        retrieval_service=object(), graph_provider=graph,
    )
    gate_check = AsyncMock(return_value={"r1"})
    probe = AsyncMock(return_value=None)
    gate = GroundingGate(SimpleNamespace(query="q"), context, chat, LOG)  # type: ignore[arg-type]

    with patch("app.agents.chat_modes.prefetch.prefetch_retrieval", probe), \
            patch("app.agents.actions.knowledge_graph.ops.turn_people.ids_by_turn_people", gate_check):
        await gate._probe("subject")
        assert await probe.await_args.kwargs["admit_ids"]({"r1", "r2"}) == {"r1"}

    gate_check.assert_awaited_once_with(context.tool_state, graph, "org-1", {"r1", "r2"})
