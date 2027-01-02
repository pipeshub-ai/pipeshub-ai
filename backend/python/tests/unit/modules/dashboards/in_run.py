"""The dashboard tools as a chat turn holds them, over a reference world in memory (``served``)."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agents.actions.dashboards import tools
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from app.modules.retrieval import selection_scope
from harness_core.journal.types import DASHBOARD_PROPOSALS
from tests.support.bound_org import bound_like_auth
from tests.unit.agents.adapter.conftest import make_context
from tests.unit.modules.dashboards import served
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import pytest

    from app.agents.agent_loop.context import AgentContext
    from app.services.graph_db.interface.graph_db_provider import AccessCheck
    from harness_core.tools.base import ToolOutput

FULL = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True)
TICKETS: dict[str, Any] = {"field": "record_type", "in": ["TICKET"]}
COUNT: dict[str, Any] = {"type": "number", "title": "Open", "width": "third", "query": "q"}


class Sink:
    """The stream of the turn: what is written to it reaches the person's page."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    async def write(self, event: dict[str, Any]) -> None:
        self.frames.append(event)

    @property
    def proposed(self) -> list[dict[str, Any]]:
        bodies = [frame.get("data", {}) for frame in self.frames]
        return [body["value"] for body in bodies if body.get("name") == tools.PROPOSED_FRAME]


class Store(served.Store):
    """The world's store with what a run limited below a whole app asks of it: what a selection of containers and records
    covers, and whether the person may open what was selected."""

    async def get_knowledge_hub_access_v3(self, user_key: str, *args: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        """A run whose scope holds nothing asks as nobody, who has no access."""
        return await super().get_knowledge_hub_access_v3(user_key, *args, **kw) if user_key else {"apps": frozenset(), "grantees": frozenset()}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, access: Any = None, **kw: Any) -> AccessCheck:  # noqa: ANN401
        mine = access or await self.get_knowledge_hub_access_v3(user_key, org_id)
        return await super().check_access(user_key, org_id, node_ids=node_ids, access=mine, **kw)

    async def get_selection_nodes(
        self, org_id: str, *, group_ids: list[str], record_ids: list[str], exact_record_ids: list[str], limit: int,
    ) -> dict[str, Any]:
        groups = [c for c in w.CONTAINERS if any(w.in_container(c, g) for g in group_ids)]
        records = {i for i in (*record_ids, *exact_record_ids) if i in self.records}
        under = set(record_ids)
        while under := {r.id for r in self.records.values() if r.parent in under} - records:
            records |= under
        return {"groups": [{"id": c, "connectorId": w.CONTAINER_APPS.get(c, w.RECORD_LEVEL_APP)} for c in groups],
                "records": [{"id": i, "vrid": f"v-{i}", "connectorId": self.records[i].app} for i in sorted(records)]}


def chat(store: Any, asker: str = w.ADMIN, *, policy: KnowledgeGraphPolicy | None = FULL, **more: Any) -> AgentContext:  # noqa: ANN401
    """A turn of a chat ``asker`` watches in the web app, its knowledge policy decided."""
    context = make_context(**{
        "org_id": w.ORG, "user_id": asker, "graph_provider": store, "client_name": "pipeshub-ai", "chat_streaming": True,
        "config_service": served.config(include_demo=False, asker=asker), "conversation_id": "conv-1", "timezone": "UTC",
        "has_knowledge": True, "current_time": w.NOW.isoformat(), "node_features": frozenset({DASHBOARD_PROPOSALS}), **more})
    context.event_sink = Sink()
    context.tool_state |= {
        "event_sink": context.event_sink, "sse_protocol": "agui", EXCLUDED_APP_IDS_STATE_KEY: [w.DEMO_APP],
        KNOWLEDGE_GRAPH_POLICY_STATE_KEY: policy}
    return context


@contextlib.contextmanager
def offering(monkeypatch: pytest.MonkeyPatch, leases: served.Leases | None = None) -> Iterator[Callable[[], float]]:
    """A build that offers the tools, in a request of the world's organisation: dashboards on, and the shared store of the limits held in memory."""
    monkeypatch.setattr(tools, "TOOLS_OFFERED", True)
    held = leases or served.Leases()
    monkeypatch.setattr(selection_scope, "_memo", {})
    monkeypatch.setattr(tools.MessagingFactory, "create_lease_manager", lambda *_: held)
    monkeypatch.setattr(tools.MessagingUtils, "_get_redis_config", AsyncMock())
    with served.serving(monkeypatch) as seconds, bound_like_auth({"orgId": w.ORG, "userId": w.ADMIN}):
        yield seconds


def dashboard(*tiles: dict[str, Any], where: list[dict[str, Any]] | None = None, **said: Any) -> dict[str, Any]:  # noqa: ANN401
    """A definition as a model writes one: no ids."""
    return {
        "schemaVersion": 1, "title": "A dashboard", "layout": "grid", "timezone": "viewer", "weekStartsOn": "monday",
        "refreshSeconds": 300, "queries": {"q": {"where": [TICKETS] if where is None else where}}, "tiles": list(tiles or (COUNT,)),
        **said}


async def call(context: AgentContext, name: str, definition: object) -> ToolOutput:
    registry = ToolRegistry()
    assert await tools.register_dashboard_tools(registry, context), "the turn is not offered the tools"
    return await registry.resolve_by_name(name).execute(definition=definition)


async def preview(context: AgentContext, definition: object) -> ToolOutput:
    return await call(context, tools.PREVIEW_TOOL, definition)


async def propose(context: AgentContext, definition: object) -> ToolOutput:
    return await call(context, tools.PROPOSE_TOOL, definition)
