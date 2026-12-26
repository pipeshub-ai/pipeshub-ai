"""Removing a soft-deleted agent or agent template for good.

Built on the generic graph primitives only, so Neo4j, ArangoDB and PostgreSQL take the same steps. A knowledge,
toolset or MCP server node goes only when no other agent links to it, and a tool only when nothing that survives
links to it. The agent node goes last, guarded on ``isDeleted``: a crash part-way leaves the agent for the next
run, which finds what is still linked and finishes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import quote

from app.agents.versions import AgentVersionStore
from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import TokenScopes
from app.core.org_context import org_of
from app.schema.arango.documents import arango_graph_store
from app.services.janitor.node_call import NodeCallError, NodeTransport, post_to_node

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

AGENTS = CollectionNames.AGENT_INSTANCES.value
TEMPLATES = CollectionNames.AGENT_TEMPLATES.value
_TOOLS = CollectionNames.AGENT_TOOLS.value
_CHILDREN: tuple[tuple[str, str, str | None], ...] = (
    (CollectionNames.AGENT_HAS_KNOWLEDGE.value, CollectionNames.AGENT_KNOWLEDGE.value, None),
    (CollectionNames.AGENT_HAS_TOOLSET.value, CollectionNames.AGENT_TOOLSETS.value, CollectionNames.TOOLSET_HAS_TOOL.value),
    (CollectionNames.AGENT_HAS_MCP_SERVER.value, CollectionNames.AGENT_MCP_SERVERS.value, CollectionNames.MCP_SERVER_HAS_TOOL.value),
)
_TOOL_LINKS = (CollectionNames.TOOLSET_HAS_TOOL.value, CollectionNames.MCP_SERVER_HAS_TOOL.value)

CHATS_PATH = "/api/v1/agents/{agent_key}/conversations/internal/soft-delete"


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


def _end(edge: dict[str, Any], side: str) -> str:
    """An edge end's bare key: ArangoDB (and Neo4j's outgoing reads) give ``_from``/``_to`` as ``coll/key``, Neo4j's
    incoming reads ``from_id``/``to_id`` as the bare key."""
    bare = edge.get(f"{side}_id")
    if bare:
        return str(bare).split("/", 1)[-1]
    return str(edge.get(f"_{side}") or "").split("/", 1)[-1]


@dataclass
class AgentPurgePlan:
    """What purging one agent removes besides the agent node."""

    children: dict[str, list[str]] = field(default_factory=dict)
    tools: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {**{coll: len(keys) for coll, keys in self.children.items()}, _TOOLS: len(self.tools)}


async def plan_agent_purge(graph: IGraphDBProvider, agent_key: str) -> AgentPurgePlan:
    """Read-only: the child and tool nodes only this agent holds."""
    plan = AgentPurgePlan()
    tool_candidates: list[str] = []
    for link, coll, tool_link in _CHILDREN:
        owned: list[str] = []
        for edge in await graph.get_edges_from_node(f"{AGENTS}/{agent_key}", link, raise_on_error=True) or []:
            child = _end(edge, "to")
            if not child or child in owned:
                continue
            holders = await graph.get_edges_to_node(f"{coll}/{child}", link, raise_on_error=True) or []
            if any(_end(h, "from") != agent_key for h in holders):
                continue
            owned.append(child)
            if tool_link:
                for tool_edge in await graph.get_edges_from_node(f"{coll}/{child}", tool_link, raise_on_error=True) or []:
                    tool = _end(tool_edge, "to")
                    if tool and tool not in tool_candidates:
                        tool_candidates.append(tool)
        plan.children[coll] = owned
    going = {key for keys in plan.children.values() for key in keys}
    for tool in tool_candidates:
        holders = [
            h for tool_link in _TOOL_LINKS
            for h in await graph.get_edges_to_node(f"{_TOOLS}/{tool}", tool_link, raise_on_error=True) or []
        ]
        if all(_end(h, "from") in going for h in holders):
            plan.tools.append(tool)
    return plan


async def purge_agent(graph: IGraphDBProvider, org_id: str, agent_key: str) -> dict[str, int] | None:
    """Removes a soft-deleted agent with what only it holds and its published versions. None, and nothing removed,
    when the agent is gone or not deleted. A store error raises; what was removed stays removed."""
    agent = await graph.get_document(agent_key, AGENTS, raise_on_error=True)
    if not agent or agent.get("isDeleted") is not True:
        return None
    plan = await plan_agent_purge(graph, agent_key)
    if plan.tools:
        await graph.delete_nodes_and_edges(plan.tools, _TOOLS)
    for coll, keys in plan.children.items():
        if keys:
            await graph.delete_nodes_and_edges(keys, coll)
    versions = await AgentVersionStore(graph).erase_agent(org_id, agent_key)
    removed = await graph.delete_node_if_match(agent_key, AGENTS, {"isDeleted": True})
    return {**plan.counts(), CollectionNames.AGENT_VERSIONS.value: versions, AGENTS: int(removed)}


async def purge_template(graph: IGraphDBProvider, template_key: str) -> bool:
    """Removes a soft-deleted template and its edges; False when it is gone or not deleted."""
    return await graph.delete_node_if_match(template_key, TEMPLATES, {"isDeleted": True})


class _Users(Protocol):
    async def get_document(
        self, document_key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> dict[str, Any] | None: ...

    async def get_edges_to_node(
        self, node_id: str, edge_collection: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> list[dict]: ...


def stores_agent_org_id(env: Mapping[str, str] | None = None) -> bool:
    """Whether agents' child nodes are written with ``orgId`` and older agents get theirs. Not on ArangoDB yet (``arango_graph_store``):
    after a rollback those agents could not be edited. There the org is the creator's."""
    return not arango_graph_store(env)


_GRANTEES = (CollectionNames.ORGS.value, CollectionNames.USERS.value, CollectionNames.TEAMS.value)


def _source(edge: dict[str, Any]) -> tuple[str, str]:
    """An edge's source as (collection, bare key): Neo4j and PostgreSQL name both, ArangoDB gives ``coll/key``."""
    coll, key = edge.get("from_collection"), edge.get("from_id")
    if coll and key:
        return str(coll), str(key).split("/", 1)[-1]
    coll, _, key = str(edge.get("_from") or "").partition("/")
    return coll, key


class OrgResolver:
    """The org of an agent or template: its own ``orgId``, else its creator's (agents made before they carried one),
    else the org of whoever it is shared with, else the install's only org. ArangoDB never writes ``orgId`` on
    agents, so there an agent whose creator is gone would otherwise belong to no org and never be purged."""

    def __init__(self, graph: _Users, orgs: list[str] | None = None) -> None:
        self._graph = graph
        self._orgs = orgs or []
        self._owners: dict[tuple[str, str], str | None] = {}

    async def _org_of_node(self, coll: str, key: str) -> str | None:
        if coll == CollectionNames.ORGS.value:
            return key or None
        if (coll, key) not in self._owners:
            node = await self._graph.get_document(key, coll, raise_on_error=True)
            self._owners[(coll, key)] = (org_of(node) or "").strip() or None
        return self._owners[(coll, key)]

    async def org_of(self, doc: dict[str, Any], collection: str = AGENTS) -> str | None:
        own = (org_of(doc) or "").strip()
        if own:
            return own
        creator = str(doc.get("createdBy") or "").strip()
        if creator and (found := await self._org_of_node(CollectionNames.USERS.value, creator)):
            return found
        key = _key(doc)
        if key:
            for edge in await self._graph.get_edges_to_node(
                f"{collection}/{key}", CollectionNames.PERMISSION.value, raise_on_error=True,
            ) or []:
                coll, grantee = _source(edge)
                if coll in _GRANTEES and grantee and (found := await self._org_of_node(coll, grantee)):
                    return found
        return self._orgs[0] if len(self._orgs) == 1 else None


async def delete_agent_chats(
    config_service: ConfigurationService, org_id: str, agent_key: str, transport: NodeTransport | None = None,
) -> bool:
    """Asks Node to soft-delete every chat of the agent in the org and remove its schedules; True only on its 200."""
    path = CHATS_PATH.format(agent_key=quote(agent_key, safe=""))
    try:
        await post_to_node(config_service, org_id, TokenScopes.CONVERSATION_PURGE, path, {}, transport)
    except NodeCallError:
        return False
    return True


__all__ = [
    "AGENTS",
    "CHATS_PATH",
    "TEMPLATES",
    "AgentPurgePlan",
    "OrgResolver",
    "delete_agent_chats",
    "plan_agent_purge",
    "purge_agent",
    "purge_template",
    "stores_agent_org_id",
]
