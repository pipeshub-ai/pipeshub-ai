"""The attributes a source declares are stored, and no question can be asked about them yet: ``find_records``, its lookup and
its suggestions answer word for word as in an organization where nothing was declared, over the real stores and engine."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import Connectors
from app.connectors.sources.custom_source import attributes as schema
from app.connectors.sources.custom_source import contract
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.coverage import INDEXED, CoverageStore
from app.modules.attributes.definition import AttributeType
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine
from app.utils.clock import use_clock
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state
from tests.unit.modules.retrieval.test_record_query_attributes import (
    JIRA,
    NOW,
    SEVERITY,
    FakeProvider,
    _day,
    _definition,
    _row,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

ORG, PUSHED = "org-1", "crm-1"
CONTEXT = EntityAccessContext(
    org_id=ORG, user_key="u", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({JIRA, PUSHED}),
    record_group_ids=frozenset(), app_names={JIRA: "Jira", PUSHED: "CRM"},
)
DECLARED = [
    {"name": "region", "type": "ENUM", "displayLabel": "Sales region", "filterable": True, "facetable": True,
     "description": "Where the deal is", "aliases": ["territory"],
     "enumValues": [{"value": "emea", "label": "Europe"}, {"value": "vault", "label": "Secret vault"}]},
    {"name": "seats", "type": "INT", "displayLabel": "Seats sold", "filterable": True},
    {"name": "endsOn", "type": "DATE", "displayLabel": "Contract end", "filterable": True},
]
TOLD = ("Sales region", "territory", "Europe", "emea", "Secret vault", "Seats sold", "Contract end", "Where the deal is")


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Awaitable[tuple[bool, str]]]:
    """``ask(declared, **query)``: the tool's answer to somebody who may open every record of both sources."""
    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(keys)

    for module in (engine, access_module):
        monkeypatch.setattr(module, "admitted_node_ids", admitted)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=CONTEXT))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    monkeypatch.setattr(op, "_caller_note", AsyncMock(return_value=""))

    async def run(declared: bool, **query: Any) -> tuple[bool, str]:  # noqa: ANN401
        config = InMemoryConfigService()
        severity = _definition(SEVERITY, "Severity", AttributeType.KEYWORD)
        await GenerationalCatalogStore(config).save_scope(ORG, JIRA, [severity])
        await CoverageStore(config).update(ORG, JIRA, lambda _: {SEVERITY: INDEXED})
        values = {f"{PUSHED}/region": "emea", f"{PUSHED}/seats": 7, f"{PUSHED}/kind": "deal"}
        if declared:
            given = contract.SchemaRequest.model_validate({"properties": DECLARED}).properties
            assert (await schema.Schemas(config).declare(ORG, PUSHED, given))["created"]
        rows = [_row(1, {SEVERITY: "High"}, due=_day("2026-12-01")), _row(2, values, connector=PUSHED)]
        state = _state()
        state.update(graph_provider=FakeProvider(rows), config_service=config, current_time="2026-12-20T10:00:00+00:00", timezone="UTC")
        with use_clock(NOW):
            return await op.execute_find_records(state, **query)

    return run


@pytest.mark.parametrize("query", [
    {"where": [{"field": f"{PUSHED}/region", "in": ["Europe"]}]},
    {"where": [{"field": f"{PUSHED}/region", "in": ["nowhere"]}]},
    {"where": [{"field": f"{PUSHED}/seats", "from": 5}]},
    {"where": [{"field": f"{PUSHED}/kind", "in": ["deal"]}]},
    {"where": [{"field": f"{PUSHED}/region", "missing": True}]},
    {"where": [{"any_of": [{"field": SEVERITY, "in": ["High"]}, {"field": f"{PUSHED}/region", "in": ["emea"]}]}]},
    {"group_by": {"field": f"{PUSHED}/region"}},
    {"aggregate": {"op": "sum", "field": f"{PUSHED}/seats"}},
    {"describe": [f"{PUSHED}/region"]},
    {"describe": ["Sales region"]},
    {"describe": ["Sales regoin"]},
    {"describe": ["territory", "Seats", "region", "Europe", "Secret vault", "Kind"]},
    {},
], ids=lambda q: json.dumps(q)[:70])
async def test_a_declared_attribute_answers_as_one_that_does_not_exist(ask: Callable, query: dict[str, Any]) -> None:
    ok, text = await ask(True, **query)

    assert (ok, text) == await ask(False, **query)
    named = json.dumps(query)
    assert not [t for t in TOLD if t in text and t not in named]


@pytest.fixture
def jira_writes_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))


@pytest.mark.usefixtures("jira_writes_values")
async def test_the_attributes_of_other_sources_still_answer(ask: Callable) -> None:
    ok, text = await ask(True, where=[{"field": SEVERITY, "in": ["High"]}])
    assert ok and text.startswith("Total: 1 ")
    ok, text = await ask(True, describe=["Severity"])
    assert ok and SEVERITY in text


async def test_every_definition_is_stored_and_none_is_askable() -> None:
    config = InMemoryConfigService()
    given = contract.SchemaRequest.model_validate({"properties": DECLARED}).properties
    await schema.Schemas(config).declare(ORG, PUSHED, given)
    stored = await GenerationalCatalogStore(config).load_scope(ORG, PUSHED)
    assert {d.key for d in stored} >= {f"{PUSHED}/{p['name']}" for p in DECLARED}
    assert not [d.key for d in stored if d.askable]
