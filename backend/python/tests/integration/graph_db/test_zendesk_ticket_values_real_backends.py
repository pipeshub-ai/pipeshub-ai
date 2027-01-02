"""Zendesk ticket custom field values with Zendesk on ``SOURCE_ATTRIBUTE_WRITERS``, on a real Neo4j, ArangoDB and
PostgreSQL.

The values are written as the connector writes them: the ticket upsert records its version, then the ticket field kit
writes chunk 1 claims (``AttributeKit.write_first_chunk``). Ann, a member who is not an admin, asks through
``find_records``.

- A key she cannot see answers the same, word for word and with the same log lines, whatever the reason: a RESTRICTED
  key (a field Zendesk shows to staff alone), a key only tickets she cannot open hold, and a key nobody holds. That
  holds for a filter, rows, a count, a group, a sum, and describe by key and by name, and no option of a ticket she
  cannot open appears anywhere.
- An open key gives an exact total over the tickets she can open.
- A value write leaves the ticket's content revision and indexing state as they were, so it starts no indexing.
- Taken off the list, the connector's keys stop answering: a stored value that is no longer refreshed reads unknown.
- The connector's own definitions pass and coverage make a total exact only once a full read is recorded.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.attributes.kit import read_definitions
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.zendesk import custom_fields
from app.core.org_context import OrgContext, bind
from app.models import entities
from app.models.entities import FileRecord, Record, RecordType, TicketRecord
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from app.modules.attributes.coverage import INDEXED
from app.modules.attributes.definition import Visibility
from app.modules.attributes.values_pass import ChunkRead, chunk_is_current
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import attributes as attr
from app.services.graph_db import attr_rev
from app.utils.clock import use_clock
from tests.integration.graph_db.test_record_query_attributes_real_backends import (
    _cleanup,
    _edge,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "zendesk_ticket_values_it"
logger = logging.getLogger("zendesk-ticket-values-it")
C = CollectionNames
NOW = 1_766_224_800_000  # 2025-12-20T10:00Z
VERSION = 1_766_000_000_000
SENTINEL_RESTRICTED, SENTINEL_HIDDEN = "zq_sentinel_restricted", "zq_sentinel_hidden"

OPEN, RESTRICTED, ONLY_HIDDEN, NOBODY, SEATS = 901, 902, 903, 904, 905


def _dropdown(field_id: int, title: str, options: list[str], *, portal: bool) -> dict[str, Any]:
    return {"id": field_id, "type": "tagger", "title": title, "visible_in_portal": portal, "active": True,
            "custom_field_options": [{"id": field_id * 10 + i, "name": o.title(), "value": o}
                                     for i, o in enumerate(options)]}


#: ``GET /api/v2/ticket_fields`` as Zendesk lists it: a system field beside the custom ones.
TICKET_FIELDS: list[dict[str, Any]] = [
    {"id": 1, "type": "subject", "title": "Subject", "removable": False, "visible_in_portal": True, "active": True},
    _dropdown(OPEN, "Region", ["emea", "apac"], portal=True),
    _dropdown(RESTRICTED, "Legal entity", [SENTINEL_RESTRICTED], portal=False),
    _dropdown(ONLY_HIDDEN, "Vault code", [SENTINEL_HIDDEN], portal=True),
    _dropdown(NOBODY, "Quiet code", ["unused"], portal=True),
    {"id": SEATS, "type": "integer", "title": "Seats", "visible_in_portal": True, "active": True},
]
#: Ticket -> (custom field values, Ann can open it).
TICKETS: dict[str, tuple[dict[int, Any], bool]] = {
    "a": ({OPEN: "emea", SEATS: 5}, True),
    "b": ({OPEN: "emea", SEATS: 7}, True),
    "c": ({OPEN: "emea"}, False),
    "d": ({OPEN: "apac", RESTRICTED: SENTINEL_RESTRICTED}, True),
    "e": ({ONLY_HIDDEN: SENTINEL_HIDDEN}, False),
    "f": ({}, True),
}
#: Records of the same connector that are no ticket (an attachment): no ticket field applies to them.
OTHERS = ("g",)


@dataclass
class World:
    graph: IGraphDBProvider
    org: str
    store: str
    app: str = ""
    found: Any = None
    written: dict[str, dict[str, Any]] = field(default_factory=dict)

    def rid(self, name: str) -> str:
        return f"{self.org}-{name}"

    def key(self, field_id: int) -> str:
        return next(d.key for d in self.found.definitions if d.key.endswith(f"/{field_id}"))


def _kit(w: World) -> Any:  # noqa: ANN401
    return custom_fields.attribute_kit_for(w.app, Connectors.ZENDESK.value)


def _ticket_data(name: str) -> dict[str, Any]:
    """The ticket as the incremental export returns it: every custom field listed, null where unset."""
    values = TICKETS[name][0]
    return {"id": name, "custom_fields": [{"id": f["id"], "value": values.get(f["id"])} for f in TICKET_FIELDS
                                          if f["type"] != "subject"]}


def _definitions_input() -> list[dict[str, Any]]:
    return read_definitions([TICKET_FIELDS, list(custom_fields.BUILTIN_DEFINITIONS)])


async def _seed(w: World) -> None:
    graph = w.graph
    w.app = f"{w.org}-app-zendesk"
    w.found = _kit(w).definitions(_definitions_input())
    assert next(d for d in w.found.definitions if d.key == w.key(RESTRICTED)).visibility is Visibility.RESTRICTED
    assert all(next(d for d in w.found.definitions if d.key == w.key(f)).visibility is not Visibility.RESTRICTED
               for f in (OPEN, ONLY_HIDDEN, NOBODY, SEATS))
    await graph.batch_upsert_nodes([{"id": w.app, "orgId": w.org, "name": "Zendesk", "type": "ZENDESK",
                                     "appGroup": "Zendesk", "scope": "team", "isActive": True,
                                     "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    ann = f"{w.org}-ann"
    await graph.batch_upsert_nodes([{"id": ann, "userId": ann, "orgId": w.org, "email": f"ann@{w.org}.test",
                                     "fullName": "Ann", "isActive": True}], C.USERS.value)
    await graph.batch_create_edges([_edge(ann, C.USERS.value, w.app, C.APPS.value, syncState="COMPLETED",
                                          lastSyncUpdate=1)], C.USER_APP_RELATION.value)
    await graph.batch_upsert_records([_ticket(w, n) for n in TICKETS] + _others(w))
    held = [*TICKETS, *OTHERS]
    await graph.batch_create_edges([_edge(w.app, C.APPS.value, w.rid(n), C.RECORDS.value,
                                          relationshipType="PARENT_CHILD") for n in held], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([_edge(w.rid(n), C.RECORDS.value, w.app, C.APPS.value) for n in held],
                                   C.BELONGS_TO.value)
    await graph.batch_create_edges([_edge(ann, C.USERS.value, w.rid(n), C.RECORDS.value, type="USER", role="READER")
                                    for n in [*(n for n, (_, readable) in TICKETS.items() if readable), *OTHERS]],
                                   C.PERMISSION.value)
    assert await _write_values(w, w.found)


def _ticket(w: World, name: str) -> TicketRecord:
    return TicketRecord(
        id=w.rid(name), org_id=w.org, external_record_id=f"ticket-{name}", record_name=f"{name} ticket",
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.ZENDESK, connector_id=w.app, version=1,
        external_record_group_id="group_1", external_revision_id=f"rev-{name}", source_created_at=VERSION - 1000,
        source_updated_at=VERSION, source_version=VERSION, weburl=f"https://example.test/{name}",
        extraction_status=ProgressStatus.COMPLETED.value, indexing_status=ProgressStatus.COMPLETED.value,
        record_type=RecordType.TICKET, status="OPEN", source_status="open",
    )


def _others(w: World) -> list[Record]:
    return [FileRecord(id=w.rid("g"), record_name="g.pdf", record_type=RecordType.FILE, external_record_id="att-g",
                       external_record_group_id="group_1", mime_type="application/pdf", is_file=True, extension="pdf",
                       size_in_bytes=64, org_id=w.org, origin=OriginTypes.CONNECTOR, connector_name=Connectors.ZENDESK,
                       connector_id=w.app, version=1, source_created_at=VERSION - 1000, source_updated_at=VERSION,
                       indexing_status=ProgressStatus.COMPLETED.value)]


async def _write_values(w: World, found: Any) -> bool:  # noqa: ANN401
    """Chunk 1 claims of every ticket, as ``ZendeskConnector._write_ticket_values`` writes them after the upsert."""
    kit = _kit(w)
    reads = [ChunkRead(w.rid(n), kit.values(_ticket_data(n), found.fetched), VERSION, found.read_gen) for n in TICKETS]
    w.written = {r.record_id: dict(r.values) for r in reads}
    return await kit.write_first_chunk(GraphDataStore(logger, w.graph), found.fetched.values(), reads, logger)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    assert entities.writes_claims(Connectors.ZENDESK), "Zendesk is on the writers list"
    assert attr_rev.ATTR_REV_WRITE
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            graph, _db, org = await stack.enter_async_context(connect_postgres(logger))
            w = World(graph, org, "postgres")
            await _seed(w)
            yield w
            return
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                           else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if disconnect := getattr(graph, "disconnect", None):
            stack.push_async_callback(disconnect)
        if request.param == "arango":
            await graph.http_client.ensure_computed_values(C.RECORDS.value, attr_rev.ATTR_REV_COMPUTED_VALUES)
        org = f"org-zdv-{uuid.uuid4().hex[:10]}"
        w = World(graph, org, request.param)
        stack.push_async_callback(_cleanup, graph, org)
        await _seed(w)
        yield w


@pytest.fixture
async def ask(world: World, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """``find_records`` as Ann, over the real graph, with every Zendesk key ``indexed`` (a finished full read)."""
    run = _asker(world, monkeypatch)
    # What a process loads once, on its first question of a kind, is not part of any answer compared below.
    for warm in USES:
        await run(**_use(warm, world.key(NOBODY)))
    return run


def _asker(w: World, monkeypatch: pytest.MonkeyPatch, config: Any = None) -> Any:  # noqa: ANN401
    """``find_records`` as Ann. With ``config``, the catalog and its coverage are the ones stored there, read as every
    question reads them (``record_attributes.load_catalog``); without, every seeded key is ``indexed``."""
    context = EntityAccessContext(org_id=w.org, user_key=f"{w.org}-ann", app_level_app_ids=frozenset(),
                                  record_level_app_ids=frozenset({w.app}), record_group_ids=frozenset(),
                                  app_names={w.app: "Zendesk"})
    every = list(w.found.definitions)

    async def coverage(connector_id: str) -> dict[str, str]:
        return {d.key: INDEXED for d in every if d.connector_id == connector_id}

    async def catalog(_state: object, asker: EntityAccessContext) -> ra.Catalog:
        return ra.Catalog(attr.visible(every, asker.app_ids), every, coverage)

    if config is None:
        monkeypatch.setattr(op, "load_catalog", catalog)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=context))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    monkeypatch.setattr(op, "_caller_note", AsyncMock(return_value=""))
    state = _state()
    state["graph_provider"] = w.graph
    state["user_id"] = f"{w.org}-ann"
    state["current_time"] = "2025-12-20T10:00:00+00:00"
    state["timezone"] = "UTC"
    if config is not None:
        state["config_service"] = config

    async def run(**args: Any) -> tuple[bool, str]:  # noqa: ANN401
        with use_clock(NOW), bind(OrgContext(w.org, f"{w.org}-ann", "user", "jwt", "it")):
            return await op.execute_find_records(state, **args)

    return run


USES: list[dict[str, Any]] = [
    {"where": [{"field": "<k>", "in": ["emea"]}]},
    {"where": [{"field": "<k>", "missing": False}], "limit": 5},
    {"where": [{"field": "<k>", "missing": False}], "limit": 0},
    {"group_by": {"field": "<k>"}},
    {"aggregate": {"op": "sum", "field": "<k>"}},
    {"describe": ["<k>"]},
]
UNSEEN = {"restricted": RESTRICTED, "only_hidden": ONLY_HIDDEN, "nobody": NOBODY}


def _use(use: dict[str, Any], key: str) -> dict[str, Any]:
    return json.loads(json.dumps(use).replace('"<k>"', json.dumps(key)))


def _lines(caplog: pytest.LogCaptureFixture, *, replace: dict[str, str]) -> list[tuple[str, int, str]]:
    """The product's own log lines: a store driver's debug lines follow its connection pool, not the question."""
    out = []
    for r in caplog.records:
        if not r.name.startswith("app."):
            continue
        text = str(r.msg)
        for old, new in replace.items():
            text = text.replace(old, new)
        out.append((r.name, r.levelno, text))
    return out


def _free_of_hidden(text: str) -> None:
    lowered = text.lower()
    assert SENTINEL_RESTRICTED not in lowered and SENTINEL_HIDDEN not in lowered
    assert "e ticket" not in text and "c ticket" not in text


@pytest.mark.parametrize("use", USES, ids=lambda u: json.dumps(u)[:48])
async def test_a_key_ann_cannot_see_answers_the_same_whatever_the_reason(
    world: World, ask: Any, caplog: pytest.LogCaptureFixture, use: dict[str, Any],  # noqa: ANN401
) -> None:
    answers = {}
    for reason, field_id in UNSEEN.items():
        key = world.key(field_id)
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            ok, text = await ask(**_use(use, key))
        _free_of_hidden(text)
        assert all(SENTINEL_RESTRICTED not in str(r.__dict__).lower() and SENTINEL_HIDDEN not in str(r.__dict__).lower()
                   for r in caplog.records)
        answers[reason] = (ok, text.replace(key, "<k>"), _lines(caplog, replace={key: "<k>"}))
    assert answers["restricted"][0] is False
    # The reply and every line at WARNING and above are the same for all three. A key only hidden tickets hold and one
    # nobody holds also log the same lines at every level: both are checked for a holder. A restricted key is refused
    # before that check, so it logs fewer INFO and DEBUG lines, none of which names a record or a value.
    assert {r: (ok, text, [x for x in lines if x[1] >= logging.WARNING]) for r, (ok, text, lines) in answers.items()} == {
        r: (*answers["nobody"][:2], [x for x in answers["nobody"][2] if x[1] >= logging.WARNING]) for r in answers}
    assert answers["only_hidden"] == answers["nobody"]


async def test_describe_by_name_of_a_field_ann_cannot_see_answers_as_one_that_does_not_exist(
    world: World, ask: Any, caplog: pytest.LogCaptureFixture,  # noqa: ANN401
) -> None:
    """A restricted field is not in the catalog Ann reads, so its name is asked beside a name no field has, spelled one
    letter apart. A field only hidden tickets hold is asked beside one nobody holds, with names of the same shape."""
    for pair in (("Legal entity", "Legal entitz"), ("Vault code", "Quiet code")):
        answers = []
        for asked in pair:
            caplog.clear()
            with caplog.at_level(logging.DEBUG):
                ok, text = await ask(describe=[asked])
            _free_of_hidden(text)
            answers.append((ok, text.replace(asked, "<n>"), _lines(caplog, replace={asked: "<n>"})))
        assert answers[0] == answers[1], pair


async def test_an_open_key_is_an_exact_total_over_the_tickets_ann_can_open(world: World, ask: Any) -> None:  # noqa: ANN401
    key = world.key(OPEN)
    ok, text = await ask(where=[{"field": key, "in": ["emea"]}], limit=0)
    # a and b hold emea; c holds it too and Ann cannot open it.
    assert ok and text.splitlines()[0] == "Total: 2 matching records you can open (exact)", text
    ok, text = await ask(where=[{"field": key, "in": ["apac"]}])
    assert ok and text.splitlines()[0] == "Total: 1 matching records you can open (exact)", text
    ok, text = await ask(where=[{"field": world.key(SEATS), "from": 6}], limit=0)
    assert ok and text.splitlines()[0] == "Total: 1 matching records you can open (exact)", text
    _free_of_hidden(text)


async def test_the_values_are_stored_as_current_claims_on_every_store(world: World) -> None:
    written = {k: v for k, v in world.written[world.rid("a")].items() if v is not None}
    assert written == {world.key(OPEN): "emea", world.key(SEATS): 5}
    for name in TICKETS:
        record = await world.graph.get_document(world.rid(name), C.RECORDS.value)
        assert record is not None and chunk_is_current(record, 1), name
        stored = decode_map(record, SOURCE_ATTRIBUTES) or {}
        assert stored == {k: v for k, v in world.written[world.rid(name)].items() if v is not None}, name


async def test_a_value_write_leaves_the_content_revision_and_the_indexing_state(world: World) -> None:
    """A write of values alone: nothing a reindex is decided on moves, so no indexing event follows and nothing is
    embedded again (``DataSourceEntitiesProcessor._content_changed`` reads the revision and the file type)."""
    watched = ("externalRevisionId", "indexingStatus", "extractionStatus", "virtualRecordId", "version",
               "sourceLastModifiedTimestamp", "mimeType", "recordType")
    before = {n: await world.graph.get_document(world.rid(n), C.RECORDS.value) for n in TICKETS}
    reads = [ChunkRead(world.rid("a"), {world.key(OPEN): "apac"}, VERSION, world.found.read_gen)]
    assert await _kit(world).write_first_chunk(GraphDataStore(logger, world.graph), world.found.fetched.values(),
                                               reads, logger)
    after = {n: await world.graph.get_document(world.rid(n), C.RECORDS.value) for n in TICKETS}
    for n in TICKETS:
        assert {f: after[n].get(f) for f in watched} == {f: before[n].get(f) for f in watched}, n
    assert decode_map(after["a"], SOURCE_ATTRIBUTES) == {world.key(OPEN): "apac"}


async def test_off_the_list_the_connector_writes_no_values(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    key = world.key(OPEN)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    assert not entities.writes_claims(Connectors.ZENDESK)
    ticket = _ticket(world, "a")
    ticket.source_attributes = {key: "apac"}
    assert "sourceAttributes" not in ticket.to_arango_base_record()
    await world.graph.batch_upsert_records([ticket])
    stored = await world.graph.get_document(world.rid("a"), C.RECORDS.value)
    assert decode_map(stored, SOURCE_ATTRIBUTES)[key] == "emea"


async def test_off_the_list_its_keys_read_unknown_never_as_the_stored_values(
    world: World, ask: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    key = world.key(OPEN)
    exact = await ask(where=[{"field": key, "in": ["emea"]}], limit=0)
    assert exact[1].splitlines()[0] == "Total: 2 matching records you can open (exact)"
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    ok, text = await ask(where=[{"field": key, "in": ["emea"]}], limit=0)
    assert "Total: 2 matching records you can open (exact)" not in text, text
    assert "whose Region is not known yet" in text, text
    _free_of_hidden(text)


async def test_a_record_that_is_no_ticket_is_outside_a_ticket_field(world: World, ask: Any) -> None:  # noqa: ANN401
    """g (an attachment) holds no Region because no ticket field applies to it, not because it lacks a value: it is
    neither a ``missing`` match nor an unknown, and a group puts it under "does not apply"."""
    key = world.key(OPEN)
    ok, text = await ask(where=[{"field": key, "missing": True}], limit=0)
    # f is a ticket with no Region: the one missing match Ann can open.
    assert ok and "Total: 1 matching records you can open (exact)" in text.splitlines()[:2], text
    ok, text = await ask(group_by={"field": key})
    assert ok and f"- ({key} does not apply): 1 (exact)" in text, text


async def test_the_definitions_pass_and_a_full_read_make_a_total_exact(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own path: the definitions pass saves the catalog (``register``), each ticket's claims are
    written after the upsert, and coverage is recorded. The question reads that catalog and coverage as every question
    does. Before a complete read is recorded the key is not ``indexed``, and the same question is no total."""
    w = world
    config = InMemoryConfigService()
    kit = _kit(w)
    found = await kit.register(config, w.org, _definitions_input())
    assert found.fetched
    assert await _write_values(w, found)
    run = _asker(w, monkeypatch, config)
    key = w.key(OPEN)

    await kit.record_coverage(config, w.org, found.definitions, found.fetched.values(), complete=False, log=logger)
    ok, text = await run(where=[{"field": key, "in": ["emea"]}], limit=0)
    assert ok and "(exact)" not in text.splitlines()[0], text

    assert await kit.record_coverage(config, w.org, found.definitions, found.fetched.values(), complete=True,
                                     log=logger)
    ok, text = await run(where=[{"field": key, "in": ["emea"]}], limit=0)
    assert ok and text.splitlines()[0] == "Total: 2 matching records you can open (exact)", text
