"""An agent, project or connected app bound to some repositories of a connector, and the REST
route's ``repo`` pin, hold EVERY read of a tool call, not only the main one.

Both failed before the whole call was held and the listing kept to `repo`.
"""
from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph import ops
from app.agents.actions.code_graph.query import query_code_graph_impl
from tests.unit.agents.actions.code_graph.conftest import (
    CONN,
    ORG,
    USER,
    QueryGraphProvider,
)
from tests.unit.agents.actions.code_graph.test_connection_limit import _held_tool


async def test_every_read_of_a_held_tool_call_is_held(monkeypatch) -> None:
    """H1: get_neighbour's unlinked call sites (and find_symbol_path's calls to follow, the override callers) run
    after ``_run`` returned, outside ``held_to``: an agent held to repo A lists source lines of repo B."""
    tool = _held_tool(monkeypatch, {"g-in": "repo-in"})
    holds: list[object] = []

    async def neighbour(**_kw):  # noqa: ANN202
        holds.append(("main", ops._HELD_TO.get()))
        return {"symbol": None, "direction": "inbound", "neighbors": []}

    async def search(**_kw):  # noqa: ANN202
        holds.append(("unlinked sites", ops._HELD_TO.get()))
        return {"matches": [{"file_path": "b/other_repo.py", "line": 3, "text": "secret(x)"}]}

    async def outline(**_kw):  # noqa: ANN202
        return {"symbols": []}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbour)
    monkeypatch.setattr(cg, "search_code_impl", search)
    monkeypatch.setattr(cg, "outline_impl", outline)
    await tool.get_neighbour("repo-in", qualified_name="function:secret", direction="inbound")
    assert holds and holds[0][0] == "main"
    unheld = [step for step, held in holds if held is None]
    assert not unheld, f"reads outside the agent's bound: {unheld}"


async def test_a_directory_listing_keeps_to_the_repo_it_is_pinned_to() -> None:
    """H2: the REST/MCP route pins every call to the resolved repo (``repo=<group id>``) and relies on that pin for a
    connected app's limit; a directory listing ignores ``repo`` and lists the other repositories of the connector."""
    graph = QueryGraphProvider()
    graph.records["rec-d"]["recordGroupId"] = "repo-2"          # web/api/client.ts lives in another repository
    graph.record_groups["repo-2"] = {"_key": "repo-2", "orgId": ORG, "connectorId": CONN, "groupName": "acme/other"}
    result = await query_code_graph_impl(graph_provider=graph, org_id=ORG, user_id=USER, connector_id=CONN,
                                         select="web/", repo="repo-1")
    listed = {d["select"] for d in result.get("directories") or []} | {f["path"] for f in result.get("files") or []}
    assert "web/ui/" in listed, f"repo-1's own directory missing: {result}"
    assert "web/api/" not in listed, f"repo-2's directory listed under repo=repo-1: {result}"


def test_the_route_hands_a_connected_apps_limit_to_the_toolset() -> None:
    """Defence in depth for the ``repo`` pin: the toolset holds every read to the connected app's limit itself."""
    import logging
    from types import SimpleNamespace

    from app.api.routes import code_graph as route

    container = SimpleNamespace(logger=lambda: logging.getLogger("t"), config_service=lambda: None)
    repo = SimpleNamespace(connector_id=CONN)
    limited = route._toolset(container, QueryGraphProvider(), ORG, USER, repo,
                             limit={"apps": [], "recordGroups": ["repo-1"], "records": []})
    assert limited._bounds == [{"apps": [], "recordGroups": ["repo-1"], "records": []}]
    assert route._toolset(container, QueryGraphProvider(), ORG, USER, repo)._bounds == []
