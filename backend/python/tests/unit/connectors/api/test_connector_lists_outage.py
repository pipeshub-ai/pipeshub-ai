"""The connector lists and the knowledge-graph routes answer 503 when the store cannot list, never an empty list or "not found".

Each test calls the real route function with the real ``ConnectorRegistry`` and ``ConnectorCatalog``; only the graph
provider is faked, to its contract: a listing read answers its absent value (``[]``, ``([], 0)``, ``{"apps": []}``) when
the store is down unless the caller passes ``raise_on_error=True``, and then raises the store's error.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.agents.actions.knowledge_graph.catalog import _STATE_KEY, ConnectorCatalog
from app.connectors.api import router as router_mod
from app.connectors.api import user_access_router as ua_mod
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from app.core.org_context import OrgContext, bind
from app.utils import error_class
from app.utils.user_messages import DATABASE_UNREACHABLE

ORG, USER, USER_KEY, CONNECTOR = "org-1", "u1", "uk1", "conn-1"


class _Down(ConnectionError):
    """What a stopped store raises (``error_class.retry_later``)."""


class _Graph:
    """The listing reads as the providers answer them. ``error`` is what a failed read raises when asked."""

    def __init__(self, *, error: BaseException | None = None, apps: list[dict] | None = None) -> None:
        self.error = error
        self.apps = apps or []
        self.config_service = MagicMock()
        self.flags: list[bool] = []

    def _read(self, raise_on_error: bool, absent: object, answer: object) -> object:
        self.flags.append(raise_on_error)
        if self.error is None:
            return answer
        if raise_on_error:
            raise self.error
        return absent

    async def get_filtered_connector_instances(self, *_a: object, raise_on_error: bool = False, **kw: Any) -> tuple[list, int]:  # noqa: ANN401
        apps = [a for a in self.apps if not kw.get("connector_type_filter") or a["type"] == kw["connector_type_filter"]]
        return self._read(raise_on_error, ([], 0), (apps, len(apps)))

    async def get_user_connector_instances(self, *_a: object, raise_on_error: bool = False, **_k: object) -> list:
        return self._read(raise_on_error, [], list(self.apps))

    async def get_knowledge_hub_filter_options(self, user_key: str, org_id: str, transaction: str | None = None, *,
                                               raise_on_error: bool = False) -> dict:
        return self._read(raise_on_error, {"apps": []}, {"apps": list(self.apps)})

    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False, **_k: object) -> dict | None:
        return {"_key": USER_KEY, "id": USER_KEY, "userId": user_id, "email": "a@x.io", "orgId": ORG}


_JIRA = {"_key": CONNECTOR, "id": CONNECTOR, "type": "Jira", "name": "Jira", "scope": "team", "orgId": ORG,
         "createdBy": USER, "isActive": True, "isConfigured": True, "isAgentActive": True, "appGroup": "Atlassian"}


def _request(graph: _Graph, *, config_service: object | None = None) -> SimpleNamespace:
    container = MagicMock()
    container.logger.return_value = MagicMock(spec=logging.Logger)
    container.config_service.return_value = config_service or MagicMock()
    registry = ConnectorRegistry(container)
    registry._graph_provider = graph
    registry._connectors = {"Jira": {"appGroup": "Atlassian", "config": {}}}
    return SimpleNamespace(
        app=SimpleNamespace(container=container, state=SimpleNamespace(connector_registry=registry)),
        state=SimpleNamespace(user={"userId": USER, "orgId": ORG, "role": "admin"}),
    )


async def _answer(call: Any) -> object:  # noqa: ANN401
    try:
        return await call
    except HTTPException as e:
        return e


def _assert_outage(answer: object) -> None:
    assert isinstance(answer, HTTPException), f"answered {answer!r}"
    assert (answer.status_code, answer.detail) == (503, DATABASE_UNREACHABLE)
    assert (answer.headers or {}).get("Retry-After") == "5"
    assert isinstance(answer.__cause__, _Down) and error_class._hides_text(answer.__cause__)


@pytest.fixture(autouse=True)
def _org() -> object:
    with bind(OrgContext(ORG, USER, "user", f"user:{USER}", "t")):
        yield


# ---- the connector lists ------------------------------------------------------------------------------------------

LISTS = {
    "GET /connectors/": lambda req: router_mod.get_connector_instances(
        req, scope=None, page=1, limit=20, search=None, is_authenticated=None, is_active=None, connector_type=None),
    "GET /connectors/active": router_mod.get_active_connector_instances,
    "GET /connectors/inactive": router_mod.get_inactive_connector_instances,
    "GET /connectors/configured": lambda req: router_mod.get_configured_connector_instances(
        req, scope=None, page=1, limit=20, search=None),
    "GET /connectors/agents/active": lambda req: router_mod.get_active_agent_instances(
        req, scope=None, page=1, limit=20, search=None),
}


def _listed(answer: dict[str, Any]) -> list[dict]:
    """The connectors a list answer carries (``/configured`` nests its page one level down)."""
    listed = answer["connectors"]
    return listed["connectors"] if isinstance(listed, dict) else listed


@pytest.mark.parametrize("route", LISTS)
async def test_an_outage_of_the_connector_list_answers_503_not_an_empty_list(route: str) -> None:
    _assert_outage(await _answer(LISTS[route](_request(_Graph(error=_Down("graph down at 10.0.0.7:7687"))))))


@pytest.mark.parametrize("route", LISTS)
async def test_a_failure_that_is_not_an_outage_keeps_the_routes_500(route: str) -> None:
    # A retry cannot fix a bug: no Retry-After that would loop forever.
    answer = await _answer(LISTS[route](_request(_Graph(error=ValueError("unexpected row shape")))))
    assert isinstance(answer, HTTPException) and answer.status_code == 500, answer


@pytest.mark.parametrize("route", LISTS)
async def test_an_org_with_no_connectors_is_an_empty_list(route: str) -> None:
    answer = await _answer(LISTS[route](_request(_Graph())))
    assert isinstance(answer, dict) and answer["success"] is True, answer
    assert _listed(answer) == []


@pytest.mark.parametrize("route", ["GET /connectors/", "GET /connectors/active", "GET /connectors/configured"])
async def test_a_healthy_store_lists_the_connector(route: str) -> None:
    answer = await _answer(LISTS[route](_request(_Graph(apps=[dict(_JIRA)]))))
    assert isinstance(answer, dict), answer
    assert [c["_key"] for c in _listed(answer)] == [CONNECTOR]


async def _per_user(graph: _Graph) -> object:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value={"auth": {}})
    return await _answer(ua_mod.list_my_per_user_connectors(_request(graph, config_service=config_service),
                                                           graph_provider=graph))


async def test_an_outage_of_the_per_user_connector_list_answers_503() -> None:
    _assert_outage(await _per_user(_Graph(error=_Down("graph down at 10.0.0.7:7687"))))


async def test_no_per_user_connectors_is_an_empty_list() -> None:
    assert await _per_user(_Graph()) == {"connectors": []}


# ---- the knowledge-graph routes and their connector catalog -------------------------------------------------------

def _lookup(graph: _Graph) -> Any:  # noqa: ANN401
    return router_mod.knowledge_graph_lookup(_request(graph), identifiers=["PA-1787"], connector_name=None,
                                             graph_provider=graph)


def _navigate(graph: _Graph) -> Any:  # noqa: ANN401
    return router_mod.knowledge_graph_navigate(
        _request(graph), node_id=None, page=1, limit=50, depth=1, node_types=None, created_after=None,
        created_before=None, modified_after=None, modified_before=None, cursor=None, graph_provider=graph)


@pytest.mark.parametrize("route", [_lookup, _navigate], ids=["lookup", "navigate"])
async def test_an_outage_of_the_catalog_answers_503_not_not_found(route: Any) -> None:  # noqa: ANN401
    _assert_outage(await _answer(route(_Graph(error=_Down("graph down at 10.0.0.7:7687")))))


async def test_a_user_with_no_connectors_is_not_found() -> None:
    answer = await _answer(_lookup(_Graph()))
    assert isinstance(answer, dict) and answer["text"] == "Not found or no access."
    assert answer["not_found_identifiers"] == ["PA-1787"]


async def _build(graph: _Graph, state: dict, **flag: bool) -> ConnectorCatalog:
    return await ConnectorCatalog.build(state, graph_provider=graph, user_key=USER_KEY, org_id=ORG, **flag)


async def test_the_catalog_of_an_agent_path_stays_soft_and_is_cached() -> None:
    # Agent tools and chat modes build without the flag: a blip reads as no connectors, not a failed tool call.
    graph, state = _Graph(error=_Down("graph down")), {}
    catalog = await _build(graph, state)
    assert graph.flags == [False] and catalog.connector_ids() == [] and state[_STATE_KEY] is catalog


async def test_a_catalog_asked_to_raise_raises_and_caches_nothing() -> None:
    graph, state = _Graph(error=_Down("graph down")), {}
    with pytest.raises(_Down):
        await _build(graph, state, raise_on_error=True)
    assert graph.flags == [True] and _STATE_KEY not in state
