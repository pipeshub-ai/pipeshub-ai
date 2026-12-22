"""The one-time ``orgId`` stamp on agents made before they carried one, and on what they link to."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.migrations.agent_org_id_backfill import (
    MIGRATION_FLAG_KEY,
    run_agent_org_id_backfill,
)
from tests.unit.services.janitor.support import FakeGraph

AGENTS = C.AGENT_INSTANCES.value
TOOLSETS = C.AGENT_TOOLSETS.value
TOOLS = C.AGENT_TOOLS.value
LOG = logging.getLogger("test.backfill")


class Flags:
    def __init__(self, flag: object = None) -> None:
        self.values: dict[str, Any] = {MIGRATION_FLAG_KEY: flag} if flag is not None else {}

    async def get_config(self, key: str, default: object = None, **_: object) -> object:
        return self.values.get(key, default)

    async def set_config(self, key: str, value: object) -> bool:
        self.values[key] = value
        return True


@pytest.fixture(autouse=True)
def _neo4j(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STORE", "neo4j")


def _graph() -> FakeGraph:
    graph = FakeGraph(["org-a", "org-b"])
    graph.put(C.USERS.value, "ua", orgId="org-a")
    graph.put(C.USERS.value, "ub", orgId="org-b")
    graph.put(AGENTS, "a1", createdBy="ua")
    graph.put(AGENTS, "b1", createdBy="ub")
    graph.put(AGENTS, "kept", createdBy="ub", orgId="org-x")
    graph.put(TOOLSETS, "ts1")
    graph.put(TOOLS, "tool1")
    graph.link(C.AGENT_HAS_TOOLSET.value, f"{AGENTS}/a1", f"{TOOLSETS}/ts1")
    graph.link(C.TOOLSET_HAS_TOOL.value, f"{TOOLSETS}/ts1", f"{TOOLS}/tool1")
    return graph


async def test_agents_and_their_nodes_take_the_creator_org() -> None:
    graph, flags = _graph(), Flags()

    out = await run_agent_org_id_backfill(graph, flags, LOG)

    assert out == {"success": True, "agents": 2, "children": 2, "unresolved": 0}
    assert graph.docs[AGENTS]["a1"]["orgId"] == "org-a" and graph.docs[AGENTS]["b1"]["orgId"] == "org-b"
    assert graph.docs[TOOLSETS]["ts1"]["orgId"] == "org-a" and graph.docs[TOOLS]["tool1"]["orgId"] == "org-a"
    assert graph.docs[AGENTS]["kept"]["orgId"] == "org-x"
    assert flags.values[MIGRATION_FLAG_KEY]["done"] is True


async def test_a_done_flag_skips_the_run() -> None:
    graph = _graph()

    out = await run_agent_org_id_backfill(graph, Flags({"done": True}), LOG)

    assert out.get("skipped") is True and "orgId" not in graph.docs[AGENTS]["a1"]


async def test_an_agent_with_no_creator_stays_pending_once_then_settles() -> None:
    graph, flags = _graph(), Flags()
    graph.put(AGENTS, "orphan", createdBy="nobody")

    first = await run_agent_org_id_backfill(graph, flags, LOG)
    assert first["unresolved"] == 1 and flags.values[MIGRATION_FLAG_KEY]["done"] is False

    second = await run_agent_org_id_backfill(graph, flags, LOG)
    assert second["unresolved"] == 1 and flags.values[MIGRATION_FLAG_KEY]["done"] is True
    assert "orgId" not in graph.docs[AGENTS]["orphan"]


async def test_a_failed_org_list_leaves_the_flag_unset() -> None:
    graph, flags = _graph(), Flags()
    graph.fail_on.add("get_all_orgs")

    out = await run_agent_org_id_backfill(graph, flags, LOG)

    assert out["success"] is False and MIGRATION_FLAG_KEY not in flags.values


async def test_arangodb_writes_nothing_and_leaves_the_flag_for_a_later_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """An older release's start puts back its strict agent schemas, which refuse any write to a node with ``orgId``."""
    monkeypatch.setenv("DATA_STORE", "arangodb")
    graph, flags = _graph(), Flags()

    out = await run_agent_org_id_backfill(graph, flags, LOG)

    assert out.get("skipped") is True and "orgId" not in graph.docs[AGENTS]["a1"]
    assert MIGRATION_FLAG_KEY not in flags.values


def test_agent_org_id_is_written_everywhere_but_arangodb() -> None:
    from app.agents.agent_purge import stores_agent_org_id

    assert stores_agent_org_id({}) is False
    assert stores_agent_org_id({"DATA_STORE": "ArangoDB"}) is False
    assert stores_agent_org_id({"DATA_STORE": "neo4j"}) is True
    assert stores_agent_org_id({"DATA_STORE": "postgres"}) is True
