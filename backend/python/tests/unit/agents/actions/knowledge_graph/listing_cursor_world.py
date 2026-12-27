"""One entity and one person over the same generated candidates, and the three surfaces that list them with a cursor:
the entity tool, the person tool and the neighbors route. The engine and the access check are the real ones."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from fastapi import HTTPException

from app.agents.actions.knowledge_graph.ops import (
    entity_filters,
    entity_records,
    people,
)
from app.agents.actions.knowledge_graph.ops.entity_records import (
    execute_find_records_by_entity,
)
from app.agents.actions.knowledge_graph.ops.people import execute_find_records_by_person
from app.api.routes import knowledge_search as ks
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from app.services.graph_db.common.utils import EntityCandidateRows
from tests.support.cursor_config import cursor_config
from tests.unit.modules.retrieval.entity_access_fakes import entity_graph

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    import pytest

JIRA = "jira-1"
TOPIC, OTHER_TOPIC = "t1", "t2"
PRIYA = {"id": "u-p", "fullName": "Priya Shah", "email": "priya@x.io"}
SAM = {"id": "u-s", "fullName": "Sam Roe", "email": "sam@x.io"}
CONTEXT = EntityAccessContext(
    org_id="org-1", user_key="ukey", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({JIRA}),
    record_group_ids=frozenset(), app_names={JIRA: "Jira"},
)
_CURSOR = re.compile(r'cursor="([^"]+)"')


def rows(keys: Iterable[str]) -> list[dict[str, Any]]:
    return [{"_key": k, "recordName": f"Ticket {k}", "recordType": "TICKET", "connectorId": JIRA} for k in keys]


@dataclass
class World:
    """``keys``: the candidates in listing order, under both topics and both people; ``readable``: those the user opens."""

    keys: list[str]
    readable: set[str]
    context: EntityAccessContext = CONTEXT
    dates: dict[str, int] | None = None
    secret: str | None = "listing-cursor-test-secret"
    more_state: dict[str, Any] = field(default_factory=dict)
    graph: Any = field(init=False)

    def __post_init__(self) -> None:
        listed = rows(self.keys)

        def build(refs: list[dict], _org: str, *, limit_per_entity: int, offset: int, **_: object) -> dict:
            return {
                (ref["type"], ref["id"]): EntityCandidateRows(listed[offset:offset + limit_per_entity]) for ref in refs
            }

        self.graph = entity_graph(build, permitted=self.readable)
        self.graph.find_users = AsyncMock(side_effect=lambda _org, query, **_: [
            u for u in (PRIYA, SAM) if query.casefold() in (u["email"], u["fullName"].casefold())
        ])
        self.graph.find_people = AsyncMock(return_value=[])
        self.graph.get_record_taxonomy_links = AsyncMock(return_value=[])
        self.graph.listing_context = self.context

    def of(self, **changes: object) -> World:
        """The same records asked about by another person, organization or limit."""
        return World(self.keys, self.readable, replace(self.context, **changes), self.dates, self.secret)

    def dated(self, dates: dict[str, int] | None) -> World:
        return World(self.keys, self.readable, self.context, dates, self.secret)

    def state(self) -> dict[str, Any]:
        """A new state per call, as each request has."""
        return {
            "org_id": self.context.org_id, "user_id": "user-1", "user_email": "me@x.io", "filters": {},
            "graph_provider": self.graph, "config_service": cursor_config(self.secret),
            **({TURN_TIME_RANGE_STATE_KEY: self.dates} if self.dates else {}), **self.more_state,
        }


def with_second_node(world: World) -> World:
    """Priya's email is also stored on another node, under another name: her email finds both, her name only hers."""
    second = {"id": "p-1", "fullName": "P. Shah", "email": PRIYA["email"]}
    world.graph.find_people = AsyncMock(
        side_effect=lambda _org, query, **_: [second] if query.casefold() in (second["email"], "p. shah") else [],
    )
    world.graph.get_record_people = AsyncMock(return_value=[{"id": PRIYA["id"]}])
    return world


@dataclass(frozen=True)
class Answer:
    ok: bool
    text: str
    listed: list[str]
    cursor: str | None


def _of_text(ok: bool, text: str) -> Answer:  # noqa: FBT001
    found = _CURSOR.search(text)
    return Answer(ok, text, re.findall(r"record_id=([\w-]+)", text), found.group(1) if found else None)


async def by_entity(
    world: World, cursor: str | None = None, *, limit: int = 2, other: bool = False, record_types: list[str] | None = None,
) -> Answer:
    return _of_text(*await execute_find_records_by_entity(
        world.state(), OTHER_TOPIC if other else TOPIC, entity_type="topic", record_types=record_types, limit=limit,
        cursor=cursor,
    ))


async def by_person(
    world: World, cursor: str | None = None, *, limit: int = 2, other: bool = False, record_types: list[str] | None = None,
    roles: list[str] | None = None,
) -> Answer:
    return _of_text(*await execute_find_records_by_person(
        world.state(), (SAM if other else PRIYA)["email"], roles=roles, record_types=record_types, limit=limit, cursor=cursor,
    ))


async def by_route(
    world: World, cursor: str | None = None, *, limit: int = 2, other: bool = False, record_types: list[str] | None = None,
) -> Answer:
    body = ks.EntityNeighborsQuery(
        entityId=OTHER_TOPIC if other else TOPIC, entityType="topic", recordTypes=record_types, recordLimit=limit,
        cursor=cursor,
    )
    ks._entity_state.return_value = world.state()
    try:
        response = await ks.entity_neighbors(None, body, world.graph)
    except HTTPException as exc:
        return Answer(False, f"{exc.status_code} {exc.detail}", [], None)
    out = json.loads(response.body)
    return Answer(True, response.body.decode(), [r["recordId"] for r in out["records"]], out.get("nextCursor"))


SURFACES: dict[str, Any] = {"entity tool": by_entity, "person tool": by_person, "neighbors route": by_route}


async def walk(ask: Callable[..., Awaitable[Answer]], world: World, *, limit: int = 2) -> list[Answer]:
    """Every page, each asked with the cursor the one before printed."""
    pages = [await ask(world, limit=limit)]
    while pages[-1].cursor is not None:
        assert len(pages) <= 2 * len(world.keys) + 2, "the listing never ran out of pages"
        pages.append(await ask(world, pages[-1].cursor, limit=limit))
    return pages


def wire(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the tools and the route read besides the listing."""

    async def context_of(graph: Any, **_: object) -> EntityAccessContext:  # noqa: ANN401
        return graph.listing_context

    monkeypatch.setattr(entity_filters, "get_entity_access_context", context_of)
    monkeypatch.setattr(ks, "_entity_state", AsyncMock())
    monkeypatch.setattr(ks, "learn_app_types", AsyncMock())
    for module in (people, entity_records, ks):
        monkeypatch.setattr(module, "resolve_frontend_url", AsyncMock(return_value=None))
    for module in (people, entity_records):
        monkeypatch.setattr(module, "cite_listed_records", AsyncMock(return_value={}))
