"""A connected app limited to some sources reaches no repository outside them.

The universal agent's sources are every source the user can read, so the
repositories the toolset may open have to be cut to the turn's bounds: a
connected app's limit, a saved agent's or a project's sources.
"""
import json
from types import SimpleNamespace

import pytest

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph import ops
from app.modules.retrieval import selection_scope
from app.modules.retrieval.selection_scope import SelectionScope, within_connection

from .conftest import ORG, USER, FakeGraphProvider

pytestmark = pytest.mark.asyncio


def _tool(limit: dict) -> cg.CodeGraph:
    return cg.CodeGraph({
        "org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object(),
        "apps": ["repo-in", "repo-out"], "kb": [],
        "filters": within_connection({}, {"recordGroups": [], "records": [], **limit}),
    })


async def test_a_repository_outside_the_limit_is_refused() -> None:
    tool = _tool({"apps": ["repo-in"]})

    assert await tool._in_scope("repo-in") is None
    assert "error" in (await tool._in_scope("repo-out") or {})


async def test_a_limit_with_no_repository_reaches_none() -> None:
    """An empty allow-list means every connector, so a bound that leaves none must refuse."""
    tool = _tool({"apps": ["kb-only"]})

    assert "error" in (await tool._in_scope("repo-in") or {})
    assert "error" in (await tool._in_scope("repo-out") or {})


async def test_without_a_limit_every_repository_of_the_agent_stays_open() -> None:
    tool = cg.CodeGraph({
        "org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object(),
        "apps": ["repo-in", "repo-out"], "kb": [], "filters": {},
    })

    assert await tool._in_scope("repo-in") is None and await tool._in_scope("repo-out") is None


async def test_a_strict_scope_with_no_repository_reaches_none() -> None:
    """A service-account agent or a project with no sources left: strictScope makes the empty scope mean nothing."""
    tool = cg.CodeGraph({
        "org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object(),
        "apps": [], "kb": [], "filters": {"strictScope": True},
    })

    assert "error" in (await tool._in_scope("repo-in") or {})


async def test_a_strict_scope_keeps_its_own_repositories_open() -> None:
    tool = cg.CodeGraph({
        "org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object(),
        "apps": ["repo-in"], "kb": [], "filters": {"strictScope": True},
    })

    assert await tool._in_scope("repo-in") is None
    assert "error" in (await tool._in_scope("repo-out") or {})


# Sources that name some repositories of a connector (many repositories in one instance).

def _held_tool(monkeypatch: pytest.MonkeyPatch, groups: dict[str, str]) -> cg.CodeGraph:
    async def user_key(_graph: object, user_id: str, _org: str) -> str:
        return f"key-{user_id}"

    async def resolve(_graph: object, _key: str, _org: str, bound: dict, *, readable_only: bool = True) -> SelectionScope:
        # The bound (as stored), and the turn's pick that a connected app with no pick of its own gets from its limit.
        assert bound["recordGroups"] == sorted(groups)
        return SelectionScope(groups=groups)

    monkeypatch.setattr(selection_scope, "resolve_user_key", user_key)
    monkeypatch.setattr(selection_scope, "resolve_selection_scope", resolve)
    tool = _tool({"apps": [], "recordGroups": sorted(groups)})
    # The turn records the apps its selection touches (here the connected app's limit, picked whole).
    tool._derived_apps = ("repo-in", "repo-out")
    return tool


async def test_sources_naming_one_repository_of_a_connector_admit_that_connector(monkeypatch) -> None:
    tool = _held_tool(monkeypatch, {"g-in": "repo-in"})

    assert await tool._in_scope("repo-in") is None
    assert "error" in (await tool._in_scope("repo-out") or {})


async def test_every_read_of_such_a_connector_is_held_to_the_named_repositories(monkeypatch) -> None:
    tool = _held_tool(monkeypatch, {"g-in": "repo-in"})
    seen: list[object] = []

    @cg._counted
    async def call(self: cg.CodeGraph) -> tuple[bool, str]:
        seen.append(ops._HELD_TO.get())
        return True, "{}"

    await call(tool)
    ((user_key, scopes),) = seen
    assert user_key == f"key-{USER}" and scopes[0].groups == {"g-in": "repo-in"}
    assert ops._HELD_TO.get() is None, "the hold ends with the call"


def _agent_tool(filters: dict) -> cg.CodeGraph:
    """A saved agent's or a project's bound, with no pick in the turn: the agent's own apps are admitted first."""
    return cg.CodeGraph({
        "org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object(),
        "apps": ["repo-in", "repo-out"], "kb": [], "filters": filters,
    })


async def test_sources_that_cannot_be_resolved_refuse_instead_of_widening(monkeypatch) -> None:
    async def down(*_a: object, **_k: object) -> None:
        raise ConnectionError("graph down")

    monkeypatch.setattr(selection_scope, "resolve_user_key", down)
    agent = _agent_tool({"allowedApps": [], "allowedRecordGroups": ["g-in"], "allowedRecords": []})
    assert "repo-in" in agent._derived_apps, "the agent's own apps would admit the connector if the error were ignored"
    for tool in (_tool({"apps": [], "recordGroups": ["g-in"]}), agent):
        assert "error" in (await tool._in_scope("repo-in") or {})
        assert "error" in (await tool._in_scope("repo-out") or {})


async def test_a_connector_is_admitted_only_when_every_bound_reaches_it(monkeypatch) -> None:
    """An agent's sources name a repository of one connector, the project's one of another: neither is in both."""
    async def user_key(*_a: object) -> str:
        return "key"

    async def resolve(_graph: object, _key: str, _org: str, bound: dict, **_k: object) -> SelectionScope:
        return SelectionScope(groups={g: {"g-in": "repo-in", "g-out": "repo-out"}[g] for g in bound["recordGroups"]})

    monkeypatch.setattr(selection_scope, "resolve_user_key", user_key)
    monkeypatch.setattr(selection_scope, "resolve_selection_scope", resolve)
    tool = _agent_tool({"allowedApps": [], "allowedRecordGroups": ["g-in"], "allowedRecords": [],
                        "projectApps": [], "projectRecordGroups": ["g-out"], "projectRecords": []})
    assert "error" in (await tool._in_scope("repo-in") or {})
    assert "error" in (await tool._in_scope("repo-out") or {})


async def test_a_bound_too_large_to_resolve_says_so(monkeypatch) -> None:
    async def user_key(*_a: object) -> str:
        return "key"

    async def too_large(*_a: object, **_k: object) -> None:
        raise selection_scope.SelectionTooLargeError

    monkeypatch.setattr(selection_scope, "resolve_user_key", user_key)
    monkeypatch.setattr(selection_scope, "resolve_selection_scope", too_large)
    tool = _agent_tool({"allowedApps": [], "allowedRecordGroups": ["g-in"], "allowedRecords": []})
    assert (await tool._in_scope("repo-in") or {}).get("error") == selection_scope.AGENT_LIMIT_TOO_LARGE_MESSAGE


async def test_a_bound_unreadable_in_an_outage_asks_to_retry(monkeypatch) -> None:
    """A graph outage while the sources resolve is an outage (the REST route answers 503), never a narrower scope."""
    async def user_key(*_a: object) -> str:
        raise ConnectionError("graph down")

    monkeypatch.setattr(selection_scope, "resolve_user_key", user_key)
    tool = _agent_tool({"allowedApps": [], "allowedRecordGroups": ["g-in"], "allowedRecords": []})

    @cg._counted
    async def call(self: cg.CodeGraph) -> tuple[bool, str]:
        raise AssertionError("the tool must not run unheld")

    ok, out = await call(tool)
    assert not ok and json.loads(out)[cg.UNAVAILABLE_KEY] is True


async def test_a_turn_that_picks_one_repository_holds_every_read_to_it(monkeypatch) -> None:
    """A user picks one repository of a multi-repository connector in chat: the code graph keeps to it, as search does."""
    picked: list[bool] = []

    async def user_key(*_a: object) -> str:
        return "key"

    async def resolve(_graph: object, _key: str, _org: str, filters: dict, *, readable_only: bool = True) -> SelectionScope:
        picked.append(readable_only)
        assert filters["recordGroups"] == ["g-in"]
        return SelectionScope(groups={"g-in": "repo-in"})

    monkeypatch.setattr(selection_scope, "resolve_user_key", user_key)
    monkeypatch.setattr(selection_scope, "resolve_selection_scope", resolve)
    tool = _agent_tool({"apps": [], "recordGroups": ["g-in"], "selectionApps": ["repo-in"]})
    seen: list[object] = []

    @cg._counted
    async def call(self: cg.CodeGraph) -> tuple[bool, str]:
        seen.append(ops._HELD_TO.get())
        return True, "{}"

    await call(tool)
    ((_key, (scope,)),) = seen
    assert scope.groups == {"g-in": "repo-in"} and picked == [True], "held to the pick, as the user can read it"
    assert await tool._in_scope("repo-in") is None
    assert "error" in (await tool._in_scope("repo-out") or {})


class _Graph:
    """Every record readable by the user; ``inside`` the ones the scopes admit."""

    def __init__(self, inside: set[str]) -> None:
        self.inside = inside
        self.scopes: list[object] = []

    async def filter_accessible_record_ids(self, ids, _user, _org):  # noqa: ANN202
        return list(ids)

    async def check_access(self, user_key, org_id, *, node_ids=(), scopes=()):  # noqa: ANN202
        self.scopes.append(scopes)
        return SimpleNamespace(node_ids_in_scope=frozenset(set(node_ids) & self.inside))


async def test_record_access_held_to_sources_admits_only_records_inside_them() -> None:
    graph = _Graph({"r-in"})
    with ops.held_to(("key", (SelectionScope(groups={"g-in": "repo-in"}),))):
        assert await ops.RecordAccess(graph, ORG, USER).readable(["r-in", "r-out"]) == {"r-in"}
    assert await ops.RecordAccess(graph, ORG, USER).readable(["r-in", "r-out"]) == {"r-in", "r-out"}
    assert len(graph.scopes) == 1, "no scope check without such sources"


async def test_a_record_id_outside_the_named_repositories_is_answered_as_not_a_code_file(monkeypatch) -> None:
    """Resolving a `Record ID` before the read must not say a record of another repository exists."""
    async def readable(*_a: object) -> bool:
        return True

    monkeypatch.setattr(cg, "_user_can_read", readable)
    tool = _held_tool(monkeypatch, {"g-in": "repo-in"})
    tool._graph_provider = _Graph(set())
    path, _repo, error = await tool._anchor_path("repo-in", None, "r-out")
    assert path is None and "is not an indexed code file" in error["error"]


async def test_a_repository_judged_under_such_sources_is_not_cached_for_other_callers(monkeypatch) -> None:
    import asyncio

    from app.agents.actions.code_graph import repos

    async def cached(*_a: object) -> bool:
        raise AssertionError("an answer held to an agent's sources went to the shared cache")

    async def sample(*_a: object) -> list[str]:
        return ["r-out"]

    monkeypatch.setattr(repos.CACHE, "readable", cached)
    graph = _Graph(set())
    graph.sample_record_ids_in_group = sample
    repo = SimpleNamespace(group_id="g-out", connector_id="repo-in")
    with ops.held_to(("key", (SelectionScope(groups={"g-in": "repo-in"}),))):
        access = ops.RecordAccess(graph, ORG, USER)
        assert await repos._readable(graph, ORG, USER, repo, access, asyncio.Semaphore(1), None) is False
