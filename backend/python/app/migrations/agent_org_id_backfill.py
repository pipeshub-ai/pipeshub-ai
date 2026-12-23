"""Give agents made before they carried ``orgId`` their org, and the same on their knowledge, toolset, tool and MCP
server nodes.

The org is the agent's creator's. Each org's pass stamps only the agents that resolve to that org: on PostgreSQL a
pass lists only its own org's agents, on Neo4j and ArangoDB every org's, so an agent is stamped once either way. An
agent whose creator is gone stays unset and is counted; the flag is set once nothing is left unresolved, or when a
second run leaves the same number, so an agent nobody can place does not keep the migration running at every start.
Only missing values are written, so a rerun after a partial run is harmless. Skipped on ArangoDB, without setting
the flag, while agents are not written with ``orgId`` there (``stores_agent_org_id``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_jobs import for_each_org
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIGRATION_FLAG_KEY = "/migrations/agent_org_id_v1"
PAGE = 500
AGENTS = CollectionNames.AGENT_INSTANCES.value
_LINKS: tuple[tuple[str, str, str | None], ...] = (
    (CollectionNames.AGENT_HAS_KNOWLEDGE.value, CollectionNames.AGENT_KNOWLEDGE.value, None),
    (CollectionNames.AGENT_HAS_TOOLSET.value, CollectionNames.AGENT_TOOLSETS.value, CollectionNames.TOOLSET_HAS_TOOL.value),
    (CollectionNames.AGENT_HAS_MCP_SERVER.value, CollectionNames.AGENT_MCP_SERVERS.value, CollectionNames.MCP_SERVER_HAS_TOOL.value),
)
_TOOLS = CollectionNames.AGENT_TOOLS.value


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


def _target(edge: dict[str, Any]) -> str:
    return str(edge.get("to_id") or edge.get("_to") or "").split("/", 1)[-1]


async def _stamp(graph: IGraphDBProvider, key: str, coll: str, org_id: str) -> int:
    doc = await graph.get_document(key, coll, raise_on_error=True)
    if not doc or doc.get("orgId"):
        return 0
    await graph.update_node(key, coll, {"orgId": org_id})
    return 1


async def stamp_agent(graph: IGraphDBProvider, agent_key: str, org_id: str) -> int:
    """``orgId`` on the agent and on every node it links to that has none; how many nodes were written."""
    written = await _stamp(graph, agent_key, AGENTS, org_id)
    for link, coll, tool_link in _LINKS:
        for edge in await graph.get_edges_from_node(f"{AGENTS}/{agent_key}", link, raise_on_error=True) or []:
            child = _target(edge)
            if not child:
                continue
            written += await _stamp(graph, child, coll, org_id)
            if tool_link:
                for tool_edge in await graph.get_edges_from_node(f"{coll}/{child}", tool_link, raise_on_error=True) or []:
                    if tool := _target(tool_edge):
                        written += await _stamp(graph, tool, _TOOLS, org_id)
    return written


async def run_agent_org_id_backfill(
    graph_provider: IGraphDBProvider,
    config_service: ConfigurationService,
    logger,
) -> dict[str, Any]:
    from app.agents.agent_purge import OrgResolver, stores_agent_org_id

    if not stores_agent_org_id():
        return {"success": True, "agents": 0, "skipped": True}
    previous: dict[str, Any] = {}
    try:
        flag = await config_service.get_config(MIGRATION_FLAG_KEY)
        if isinstance(flag, dict):
            if flag.get("done") is True:
                return {"success": True, "agents": 0, "skipped": True}
            previous = flag
    except Exception as e:
        logger.debug(f"Unable to read the agent orgId backfill flag (assuming not done): {error_text(e)}")

    resolver = OrgResolver(graph_provider)
    agents = children = 0
    unresolved: set[str] = set()

    async def backfill_org(org_id: str) -> None:
        nonlocal agents, children
        after: str | None = None
        while True:
            page = await graph_provider.get_documents_paginated(
                AGENTS, limit=PAGE, sort_field="_key", after_key=after, raise_on_error=True,
            )
            for doc in page:
                key = _key(doc)
                if not key or doc.get("orgId"):
                    continue
                owner = await resolver.org_of(doc)
                if owner is None:
                    unresolved.add(key)
                elif owner == org_id:
                    unresolved.discard(key)
                    written = await stamp_agent(graph_provider, key, org_id)
                    agents += 1
                    children += max(written - 1, 0)
            if len(page) < PAGE:
                return
            after = _key(page[-1])

    try:
        failed = await for_each_org(graph_provider, "agent_org_id_backfill", backfill_org, logger, raise_on_error=True)
    except Exception as e:
        return {"success": False, "agents": agents, "error": f"could not list the organizations: {e}"}
    if failed:
        return {"success": False, "agents": agents, "error": f"{len(failed)} organization(s) failed"}

    done = not unresolved or previous.get("unresolved") == len(unresolved)
    if unresolved:
        logger.warning(f"{len(unresolved)} agent(s) without orgId have no creator to take it from; left unset")
    try:
        await config_service.set_config(
            MIGRATION_FLAG_KEY,
            {"done": done, "agents": agents, "children": children, "unresolved": len(unresolved),
             "timestamp": get_epoch_timestamp_in_ms()},
        )
    except Exception as e:
        logger.warning(f"Failed to set the agent orgId backfill flag: {error_text(e)}; it will re-run (harmlessly)")
    return {"success": True, "agents": agents, "children": children, "unresolved": len(unresolved)}
