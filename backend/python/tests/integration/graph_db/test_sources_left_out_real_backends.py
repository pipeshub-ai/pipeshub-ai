"""What the knowledge tools and the people picker tell a person when a store leaves a source out of what it lists
(``IGraphDBProvider.get_entity_access_context``), on real servers: that something may be missing, never a plain "none" and never
"all". The unit tests hold every tool to it; here the store finds the people, the records and who may open them.

The worlds and the servers are those of ``test_dashboard_tiles_real_backends.py``, the wrapped store that of
``test_sources_by_record_real_backends.py``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from fastapi import Response

import app.edition_config  # noqa: F401 - the route modules load cleanly only after this
from app.agents.actions.knowledge_graph.ops.entity_filters import SOURCES_LEFT_OUT_NOTE
from app.agents.actions.knowledge_graph.ops.entity_records import (
    execute_find_records_by_entity,
)
from app.agents.actions.knowledge_graph.ops.people import execute_find_records_by_person
from app.agents.actions.knowledge_graph.ops.record_query import execute_find_records
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.api.routes import entity_tools
from tests.integration.graph_db.test_dashboard_tiles_real_backends import (
    Written,
    store,  # noqa: F401 - the servers
    written,
)
from tests.integration.graph_db.test_sources_by_record_real_backends import (
    EVERY_APP,
    ByRecord,
)
from tests.support.bound_org import another_request
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.worlds import tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [
    pytest.mark.integration, pytest.mark.timeout(600),
    pytest.mark.parametrize("store", ["neo4j", "postgres", "postgres_kg"], indirect=True),
]

AUTHOR = "AUTHORED_BY"


async def _answers(world: Written, graph: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[str, bool]]:  # noqa: ANN401
    """Each answer, and whether it says that something may be missing."""
    user = world.id(w.ADMIN)
    state = {"org_id": world.org, "user_id": user, "graph_provider": graph, "config_service": served.config(), "filters": {},
             "has_knowledge": True, KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True)}
    colleague, nobody = world.id(w.EMAILS[w.COLLEAGUE]), world.id("nobody@org.test")
    asked = {
        "by person": lambda: execute_find_records_by_person(dict(state), colleague),
        "by a person nobody knows": lambda: execute_find_records_by_person(dict(state), nobody),
        "by group": lambda: execute_find_records_by_entity(dict(state), world.id("c-team"), entity_type="record_group"),
        "by a group nobody knows": lambda: execute_find_records_by_entity(dict(state), world.id("c-nowhere"), entity_type="record_group"),
        "a query naming nobody": lambda: execute_find_records(dict(state), where=[{"person": {"name": nobody}}]),
    }
    told: dict[str, tuple[str, bool]] = {}
    with another_request(world.org, user):
        for name, ask in asked.items():
            ok, text = await ask()
            assert ok, (name, text)
            told[name] = (world_text(world, text), SOURCES_LEFT_OUT_NOTE in text)

        async def entity_state(*_: object) -> dict[str, Any]:
            return dict(state)

        monkeypatch.setattr(entity_tools, "_entity_state", entity_state)
        request = MagicMock()
        request.state.user = {"orgId": world.org, "userId": user}
        for q in ("", "Colleague", "Nobody"):
            response = Response()
            people = await entity_tools.search_people(request, response, q=q, agentKey=None, role="author", limit=20,
                                                      connectorIds=None, members=False, graph_provider=graph)
            told[f"picking {q!r}"] = (str([p.id for p in people]).replace(f"{world.org}-", ""),
                                      entity_tools.SOURCES_LEFT_OUT_HEADER in response.headers)
    return told


def world_text(world: Written, text: str) -> str:
    return text.replace(f"{world.org}-", "")


async def test_every_answer_says_when_a_source_was_left_out(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """A store that lists everything and adds that there is more changes what is said, not what is found. One whose sources are
    only named to be read record by record has its tools find nothing, and that is not told as "none"."""
    records = tickets("team", 3, people=[w.person_on(AUTHOR, w.COLLEAGUE)])
    async with written(store, records) as world:
        whole = await _answers(world, world.graph, monkeypatch)
        more = await _answers(world, _Listing(world.graph), monkeypatch)
        apart = await _answers(world, ByRecord(world.graph, frozenset(map(world.id, EVERY_APP))), monkeypatch)
    assert not [name for name, (_, says) in whole.items() if says]
    assert "team 2" in whole["by person"][0] and "That is all 3" in whole["by person"][0]
    assert "of 3 readable record(s) in all" in whole["by group"][0]
    assert w.COLLEAGUE in whole["picking 'Colleague'"][0] and w.COLLEAGUE in whole["picking ''"][0]

    assert not [name for name, (_, says) in more.items() if not says]
    assert "team 2" in more["by person"][0] and "That is all" not in more["by person"][0]
    assert "at least 3 readable record(s)" in more["by group"][0]
    assert {n: people for n, (people, _) in more.items() if n.startswith("picking")} == {
        n: people for n, (people, _) in whole.items() if n.startswith("picking")}

    assert not [name for name, (_, says) in apart.items() if not says]
    assert "team 2" not in "".join(text for text, _ in apart.values())
    # A person, and a group, whose records are all there and one that does not exist get one answer.
    for known, unknown in (("by person", "by a person nobody knows"), ("by group", "by a group nobody knows")):
        assert _named_alike(apart[known][0]) == _named_alike(apart[unknown][0])


def _named_alike(text: str) -> str:
    for name in (w.EMAILS[w.COLLEAGUE], "nobody@org.test"):
        text = text.replace(name, "them")
    return text


class _Listing(ByRecord):
    """Lists all it has, and says that there is more."""

    def __init__(self, graph: IGraphDBProvider) -> None:
        super().__init__(graph, frozenset(), left_out=True)

    async def get_entity_access_context(self, *args: Any, **kw: Any) -> dict[str, Any] | None:  # noqa: ANN401
        found = await self._graph.get_entity_access_context(*args, **kw)
        return found and {**found, "left_out": True}
