"""The attributes a custom source declares are told to nobody who asks: neither their names and texts nor their values are
in what lists or suggests filters, values and records, nor in an error. To a person who may not read the item, in its
organisation or in another one, each answer is also the one an attribute or a record that does not exist gets.

One answer is left out on purpose: the data explorer, which shows an administrator the stored rows as they are.

Environment: as ``test_custom_source_push_routes.py``.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import jwt
import pytest

import app.edition_config  # noqa: F401
from app import connectors_main
from app.agents.actions.knowledge_graph.ops.record_query import (
    LOOKUP_FAILED_MSG,
    execute_find_records,
)
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphPolicy,
)
from app.api.middlewares import auth as auth_module
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.service import config_node_constants
from app.connectors.sources.custom_source import contract
from app.connectors.sources.custom_source.attributes import Schemas
from app.connectors.sources.custom_source.model import Change, Content
from app.modules.attributes.definition import AttributeDefinition
from app.services.graph_db.common import utils as graph_utils
from app.services.graph_db.postgres.base import NotImplementedInPostgres
from app.services.graph_db.postgres.provider import unimplemented
from tests.integration.graph_db.test_custom_source_graph_writes import World
from tests.integration.graph_db.test_custom_source_push_routes import SECRET, _in_org
from tests.integration.graph_db.test_custom_source_writer import (
    STORED,
    access,
    answers,
    body,
    box,
    s,  # noqa: F401  (the fixture, on the three stores)
)
from tests.support.schema_config import SchemaConfig

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.integration.graph_db.test_custom_source_writer import Source

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

# One word per place a text can come from; none is part of another, or of anything else the product says.
NAME, LABEL, DESCRIPTION, ALIAS, OPTION, VALUE, FREE = MARKERS = (
    "zuvakiname", "yobrelabel", "wexudescr", "quvoalias", "jixaoption", "kyzovalue", "hufyfree")
NOTHING = "plomtrisk"  # a word nothing carries
ASKED = "<asked>"
DECLARED = [
    {"name": NAME, "type": "ENUM", "displayLabel": LABEL, "description": DESCRIPTION, "aliases": [ALIAS],
     "filterable": True, "facetable": True, "enumValues": [{"value": VALUE, "label": OPTION}]},
    {"name": "seats", "type": "STRING", "displayLabel": "Seats", "filterable": True},
]


def misspelt(word: str) -> str:
    return word[:-2] + word[-1] + word[-2]


class Asking:
    """The questions of one person, over the real app and the real tool."""

    def __init__(self, source: Source, config: SchemaConfig, org: str, user_id: str) -> None:
        self.source, self.config, self.org, self.user_id = source, config, org, user_id

    async def get(self, path: str, **params: str) -> str:
        claims = {"userId": self.user_id, "orgId": self.org, "role": "member", "sst": 3_900_000_000_000, "exp": 4_000_000_000}
        headers = {"Authorization": f"Bearer {jwt.encode(claims, SECRET, algorithm='HS256')}"}
        transport = httpx.ASGITransport(app=connectors_main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            sent = client.get(path, params=params, headers=headers)
            answer = await asyncio.create_task(sent, context=contextvars.Context())
        return f"{answer.status_code} {answer.text}"

    async def find(self, **query: Any) -> str:  # noqa: ANN401
        state = {
            "graph_provider": self.source.provider, "config_service": self.config, "org_id": self.org,
            "user_id": self.user_id, "current_time": "2026-12-20T10:00:00+00:00", "timezone": "UTC",
            KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(record_query=True),
        }
        said: list[str] = []

        async def ask() -> None:
            try:
                ok, text = await execute_find_records(state, **query)
                said.append(f"{ok} {text}")
            except NotImplementedInPostgres as refused:  # PostgreSQL has no record query yet
                said.append(f"refused: {refused}")

        await _in_org(self.org, ask)
        return said[0]

    async def about(self, word: str) -> dict[str, str]:
        """Every question with ``word`` where a person could type it, and what each answered, ``word`` left out."""
        key, seats = f"{self.source.conn}/{word}", f"{self.source.conn}/seats"
        found = {
            "describe the key": await self.find(describe=[key]),
            "describe the word": await self.find(describe=[word]),
            "describe a misspelling": await self.find(describe=[misspelt(word)]),
            "records without the attribute": await self.find(where=[{"field": key, "missing": True}]),
            "records with the value": await self.find(where=[{"field": seats, "in": [word]}]),
            "records by the attribute": await self.find(group_by={"field": key}),
            "search": await self.get("/api/v1/knowledge-hub/nodes", q=word, include="availableFilters,counts"),
            "search in the source": await self.get(
                "/api/v1/knowledge-hub/nodes", q=word, connector_ids=self.source.conn, include="availableFilters"),
        }
        return {what: text.replace(word, ASKED).replace(misspelt(word), ASKED) for what, text in found.items()}

    async def lists(self) -> dict[str, str]:
        """The questions that name nothing."""
        return {
            "all records": await self.find(),
            "groups": await self.find(group_by={"field": "type"}),
            "listing": await self.get(
                "/api/v1/knowledge-hub/nodes", flattened="true", include="availableFilters,counts,permissions"),
            "roots": await self.get("/api/v1/knowledge-hub/nodes", include="availableFilters"),
        }

    async def record(self, record_id: str) -> str:
        return (await self.get(f"/api/v1/records/{record_id}")).replace(record_id, ASKED)


def told(found: dict[str, str]) -> list[tuple[str, str]]:
    """The markers in the answers, each with the question it came from."""
    return [(what, marker) for what, text in found.items() for marker in MARKERS if marker in text.lower()]


@pytest.fixture
async def asking(s: Source, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], Asking]:  # noqa: F811
    """The source with the attributes declared and one item that carries them, which only Ann may read."""
    config = SchemaConfig({config_node_constants.SECRET_KEYS.value: {"jwtSecret": SECRET, "scopedJwtSecret": SECRET[::-1]}})
    await s.provider.batch_update_nodes([{"_key": s.conn, "id": s.conn, "type": "Custom Source"}], C.APPS.value)
    declared = contract.SchemaRequest.model_validate({"properties": DECLARED}).properties
    assert (await Schemas(config).declare(s.org, s.conn, declared))["created"]
    item = Change(
        "item", "doc", version=1, container="box", access=access(1, "none", "ann"),
        content=Content(title="Plan", body=body("some text"), attributes={"values": {NAME: VALUE, "seats": FREE}}),
    )
    assert answers(await s.writer.apply(s.ctx, [box("box", "ann", "bob"), item])) == [STORED, STORED]
    kept = json.dumps(await s.record("doc"), default=str)
    assert VALUE in kept and FREE in kept and NAME in kept, "the values are on the record: there is something to tell"
    await s.open_doors()
    await s.listing_ready()

    container = MagicMock()
    container.config_service.return_value = config
    container.logger.return_value = logging.getLogger(__name__)
    service = connectors_main.app
    monkeypatch.setattr(service, "container", container, raising=False)
    for name in ("get_initialized_container", "ensure_org_context"):
        if dependency := getattr(connectors_main, name, None):
            monkeypatch.setitem(service.dependency_overrides, dependency, lambda: None)
    monkeypatch.setattr(service.state, "graph_provider", s.provider, raising=False)
    monkeypatch.setattr(auth_module, "fetch_caller_role",
                        AsyncMock(return_value=CallerRole(CallerRoleStatus.VALID, "member")))
    return lambda org, user_id: Asking(s, config, org, user_id)


def no_record_query(who: Asking) -> bool:
    """On PostgreSQL, for as long as its provider says that it has none."""
    return type(who.source.provider).__name__ == "PostgresGraphProvider" and "get_record_query_candidates" in unimplemented()


def answered(who: Asking, found: dict[str, str]) -> dict[str, str]:
    """``found``, once each question in it was answered: two failures would look like two equal answers."""
    good = ("200 ", "True ", "False ")
    failed = {what: text[:300] for what, text in found.items() if not text.startswith(good) or LOOKUP_FAILED_MSG in text}
    if no_record_query(who):
        # That tool refuses whatever it is asked, and only the other questions count.
        failed = {what: text for what, text in failed.items() if LOOKUP_FAILED_MSG not in text}
    assert failed == {}
    return found


async def _finds_no_attribute(who: Asking) -> None:
    lists = answered(who, await who.lists())
    assert told(lists) == []
    nothing = answered(who, await who.about(NOTHING))
    for word in MARKERS:
        found = await who.about(word)
        assert told(found) == []
        assert found == nothing, word


async def test_a_person_who_may_not_read_the_item_is_told_nothing(asking: Callable, s: Source) -> None:  # noqa: F811
    assert await s.who("doc") == {"ann"}
    bob = asking(s.org, s.people["bob"][1])
    roots = (await bob.lists())["roots"]
    assert roots.startswith("200 ") and s.conn in roots, "the source itself is open to this person"
    await _finds_no_attribute(bob)
    assert await bob.record(s.id("item", "doc")) == await bob.record(str(uuid.uuid4()))


async def test_a_person_of_another_organisation_is_told_nothing(asking: Callable, s: Source) -> None:  # noqa: F811
    other = World(s.provider)
    await _in_org(other.org, other.seed)
    try:
        eve = asking(other.org, other.people["ann"][1])
        roots = (await eve.lists())["roots"]
        assert other.conn in roots and s.conn not in roots, "this person sees the sources of the own organisation"
        await _finds_no_attribute(eve)
        assert await eve.record(s.id("item", "doc")) == await eve.record(str(uuid.uuid4()))
    finally:
        await _in_org(other.org, other.clean)


async def test_a_reader_of_the_item_finds_no_attribute_in_filters_values_and_suggestions(
    asking: Callable, s: Source,  # noqa: F811
) -> None:
    ann = asking(s.org, s.people["ann"][1])
    # What this person may read is there to be found, or the answers below would say nothing.
    lists = await ann.lists()
    item_id = s.id("item", "doc")
    for shown in (lists["listing"], await ann.get("/api/v1/knowledge-hub/nodes", q="Plan")):
        assert shown.startswith("200 ") and item_id in shown and "Plan" in shown
    assert lists["roots"].startswith("200 ") and s.conn in lists["roots"]
    if not no_record_query(ann):
        assert "Plan" in lists["all records"]
    await _finds_no_attribute(ann)
    opened = await ann.record(s.id("item", "doc"))
    assert opened.startswith("200 ") and "Plan" in opened
    assert told({"record": opened}) == []


async def test_these_questions_would_show_an_attribute_that_is_let_through(
    asking: Callable, s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    ann = asking(s.org, s.people["ann"][1])
    monkeypatch.setattr(
        graph_utils, "INTERNAL_RECORD_FIELDS", graph_utils.INTERNAL_RECORD_FIELDS - {"sourceAttributes"})
    assert {marker for _, marker in told({"record": await ann.record(s.id("item", "doc"))})} >= {NAME, VALUE, FREE}

    monkeypatch.setattr(AttributeDefinition, "askable", property(lambda _self: True))
    nothing = await ann.about(NOTHING)
    assert (await ann.about(NAME))["describe the key"] != nothing["describe the key"]
    if not no_record_query(ann):  # a name, unlike a key, is looked up over the records
        assert (await ann.about(LABEL))["describe the word"] != nothing["describe the word"]
