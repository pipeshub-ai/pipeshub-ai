"""What a pushed item is (type, people, links, fields) as each graph store holds it and the product reads it.

Environment: as ``test_custom_source_push_routes``, whose app and source these tests use.
"""
# ruff: noqa: F811  (the ``source`` fixture is imported by name, then named again as each test's argument)
from __future__ import annotations

import asyncio
import contextvars
import json
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.connectors.sources.custom_source import graph_writes as gw
from app.connectors.sources.custom_source import rules
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from tests.integration.graph_db.test_custom_source_push_routes import (  # noqa: F401
    Source,
    _access,
    source,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

DUE = "2026-03-05T17:00:00+02:00"
DUE_DAY = 1_772_668_800_000  # 2026-03-05, midnight UTC


def _item(name: str, version: int, *readers: str, **more: Any) -> dict:  # noqa: ANN401
    return {"id": name, "version": version, "title": name, "content": {"none": "no_text"},
            "access": _access(version, *(readers or ("ann",))), **more}


def _who(role: str, name: str) -> dict:
    return {"role": role, "email": f"{name}@x.io"}


def _id(source: Source, name: str) -> str:
    return rules.internal_id(source.world.org, source.world.conn, "item", name)


async def _push(source: Source, *items: dict) -> None:
    source.world.made[C.RECORDS.value] |= {_id(source, item["id"]) for item in items}
    source.world.made[C.RECORDS.value] |= {
        _id(source, link["id"]) for item in items for link in item.get("links", ()) if "id" in link
    }
    answer = await source.send("POST", "/items", {"items": list(items)})
    assert answer.status_code == 200 and answer.json()["failed"] == 0, answer.text


async def _doc(source: Source, collection: str, node_id: str) -> dict | None:
    found = await source.world.provider.get_nodes_by_field_in(collection, "_key", [node_id], None, raise_on_error=True)
    return found[0] if found else None


async def _people(source: Source, name: str) -> set[tuple[str, str]]:
    """The item's person edges as (edge type, address)."""
    provider = source.world.provider
    me = f"{C.RECORDS.value}/{_id(source, name)}"
    edges = await provider.get_edges_from_node(me, C.ENTITY_RELATIONS.value, raise_on_error=True)
    edges += await provider.get_edges_to_node(me, C.ENTITY_RELATIONS.value, raise_on_error=True)
    out = set()
    for edge in edges:
        ends = [gw._end(edge, side) for side in ("from", "to")]
        collection, key = next(end for end in ends if end[0] != C.RECORDS.value)
        out.add((edge["edgeType"], (await _doc(source, collection, key))["email"]))
    return out


async def _links(source: Source, name: str) -> set[tuple[str, str]]:
    edges = await source.world.provider.get_edges_from_node(
        f"{C.RECORDS.value}/{_id(source, name)}", C.NODE_RELATIONS.value, raise_on_error=True
    )
    return {(e["relationshipType"], gw._end(e, "to")[1]) for e in edges if e["relationshipType"] != "PARENT_CHILD"}


async def _found(source: Source, who: str, *where: dict) -> Sequence[str]:
    """The record query as the agent's tool runs it for one person; PostgreSQL has none (see the module's callers)."""
    world = source.world
    context = EntityAccessContext(
        org_id=world.org, user_key=world.people[who][0], app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset({world.conn}), record_group_ids=frozenset(), app_names={world.conn: "crm"},
    )
    result = await run_record_query(
        world.provider, context, RecordQuery.model_validate({"where": list(where), "limit": 50}),
        people_and_companies=True,
    )
    return sorted(row["record_id"] for row in result.rows)


async def _indexed(source: Source, *names: str) -> None:
    """The record query reads indexed records only; no indexing service runs here."""
    for name in names:
        assert await source.world.provider.update_node(_id(source, name), C.RECORDS.value, {"indexingStatus": "COMPLETED"})


def _queries(source: Source) -> bool:
    return not type(source.world.provider).__name__.startswith("Postgres")


async def test_a_ticket_holds_what_a_connector_s_ticket_holds_and_none_of_it_gives_access(source: Source) -> None:
    world = source.world
    await _push(source, _item(
        "t-1", 1, type="ticket",
        people=[_who("author", "ann"), _who("assignee", "bob"), _who("involved", "cat"),
                {"role": "reporter", "name": "Nobody we can identify"}],
        fields={"status": "In Progress", "state": "in_progress", "priority": "high", "itemType": "bug",
                "dueAt": DUE, "labels": ["renewal"], "points": 3},
    ))
    key = _id(source, "t-1")

    assert (await _doc(source, C.RECORDS.value, key))["recordType"] == "TICKET"
    ticket = await _doc(source, C.TICKETS.value, key)
    assert (ticket["status"], ticket["sourceStatus"], ticket["priority"], ticket["type"]) == (
        "IN_PROGRESS", "In Progress", "HIGH", "BUG")
    assert (ticket["dueDateTimestamp"], ticket["stateCategory"], ticket["labels"], ticket["storyPoints"]) == (
        DUE_DAY, "in_progress", ["renewal"], 3)
    assert await _people(source, "t-1") == {
        ("AUTHORED_BY", "ann@x.io"), ("ASSIGNED_TO", "bob@x.io"), ("INVOLVED_IN", "cat@x.io")}
    # Being named gives nothing.
    assert await world.readers(key) == {"ann"}
    if _queries(source):
        await _indexed(source, "t-1")
        wanted = [
            {"field": "record_type", "in": ["ticket"]}, {"field": "priority", "in": ["HIGH"]},
            {"field": "due", "from": "2026-03-05", "to": "2026-03-05"},
            {"person": {"role": "assignee", "ids": [world.people["bob"][0]]}},
            {"person": {"role": "author", "ids": [world.people["ann"][0]]}},
        ]
        assert await _found(source, "ann", *wanted) == [key]
        assert await _found(source, "bob", *wanted) == []
    problems = await source.send("GET", "/problems")
    assert problems.status_code == 200 and "t-1" not in problems.text, problems.text


async def test_each_part_is_replaced_when_sent_and_kept_when_left_out(source: Source) -> None:
    key = _id(source, "t-1")
    await _push(source, _item(
        "t-1", 1, type="ticket", fields={"priority": "low"},
        people=[_who("assignee", "bob"), _who("involved", "cat"), _who("author", "ann")],
    ))

    await _push(source, {"id": "t-1", "version": 2, "title": "renamed"})
    assert (await _doc(source, C.TICKETS.value, key))["priority"] == "LOW"
    assert len(await _people(source, "t-1")) == 3

    await _push(source, {"id": "t-1", "version": 3, "title": "renamed", "people": [_who("author", "ann")]})
    assert await _people(source, "t-1") == {("AUTHORED_BY", "ann@x.io")}
    assert (await _doc(source, C.TICKETS.value, key))["priority"] == "LOW"

    await _push(source, {"id": "t-1", "version": 4, "title": "renamed", "type": "page", "people": []})
    assert (await _doc(source, C.RECORDS.value, key))["recordType"] == "WEBPAGE"
    assert await _doc(source, C.TICKETS.value, key) is None
    assert await _people(source, "t-1") == set()
    assert await source.world.readers(key) == {"ann"}


async def test_a_person_of_another_organization_is_never_linked(source: Source) -> None:
    world, provider = source.world, source.world.provider
    other_org, other_user = f"{world.org[:-1]}{'1' if world.org.endswith('0') else '0'}", f"eve-{world.conn}"
    await provider.batch_upsert_nodes(
        [{"_key": other_user, "id": other_user, "userId": other_user, "orgId": other_org, "email": "eve@y.io",
          "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.USERS.value)
    try:
        await _push(source, _item("t-1", 1, people=[{"role": "author", "email": "eve@y.io"}]))

        me = f"{C.RECORDS.value}/{_id(source, 't-1')}"
        edges = await provider.get_edges_from_node(me, C.ENTITY_RELATIONS.value, raise_on_error=True)
        (collection, key), = [gw._end(e, "to") for e in edges]
        assert collection == C.PEOPLE.value and key != other_user
        assert (await _doc(source, collection, key))["orgId"] == world.org
    finally:
        await provider.delete_nodes_and_edges([other_user], C.USERS.value)


async def test_a_link_is_kept_for_an_item_not_sent_yet_and_goes_when_no_side_declares_it(source: Source) -> None:
    a, b = _id(source, "a"), _id(source, "b")
    await _push(source, _item("a", 1, links=[{"type": "blocks", "id": "b"}]))

    assert await _links(source, "a") == {("BLOCKS", b)}
    assert await source.world.readers(b) == set()

    await _push(source, _item("b", 1, type="ticket", links=[{"type": "blocked_by", "id": "a"}]))
    assert await _links(source, "a") == {("BLOCKS", b)} and await _links(source, "b") == set()
    assert await source.world.readers(b) == {"ann"}
    assert (await _doc(source, C.RECORDS.value, b))["recordType"] == "TICKET"
    assert not (await _doc(source, C.RECORDS.value, b)).get("isPlaceholder")

    await _push(source, {"id": "a", "version": 2, "title": "a", "links": []})
    assert await _links(source, "a") == {("BLOCKS", b)}     # b still says so

    await _push(source, {"id": "b", "version": 2, "title": "b", "links": [{"type": "related", "id": "a"}]})
    assert await _links(source, "a") == set() and await _links(source, "b") == {("RELATED", a)}

    await _push(source, {"id": "a", "version": 3, "title": "a", "links": [{"type": "blocks", "id": "b"}]})
    await _push(source, {"id": "b", "version": 3, "title": "b", "links": []})
    assert await _links(source, "a") == {("BLOCKS", b)} and await _links(source, "b") == set()


async def test_a_link_shows_its_target_only_to_who_can_read_it(source: Source) -> None:
    await _push(source, _item("open", 1, "ann"), _item("secret", 1, "bob"))
    await _push(source, _item("t-1", 1, "ann", links=[{"type": "blocks", "id": "secret"}, {"type": "blocks", "id": "open"}]))
    world = source.world
    assert await world.readers(_id(source, "secret")) == {"bob"}
    if _queries(source):
        # Every end is indexed, so that only access can empty an answer.
        await _indexed(source, "open", "secret", "t-1")
        linked = {"linked_to": {"ids": [_id(source, "secret")]}}
        assert await _found(source, "ann", linked) == []
        assert await _found(source, "ann", {"linked_to": {"ids": [_id(source, "open")]}}) == [_id(source, "t-1")]


async def test_an_address_links_only_a_built_in_record_of_the_same_organization(source: Source) -> None:
    world, provider = source.world, source.world.provider

    def address(n: int) -> str:
        return f"https://crm.example.com/{world.conn}/{n}"

    records = {}
    for n, org in ((2, f"other-{world.org}"), (3, world.org)):
        records[n] = key = f"rec-web-{n}-{world.conn}"
        await provider.batch_upsert_nodes(
            [{"_key": key, "id": key, "orgId": org, "recordName": "page", "externalRecordId": key,
              "recordType": "FILE", "origin": "CONNECTOR", "connectorName": "WEB", "connectorId": world.other_conn,
              "webUrl": address(n), "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
            C.RECORDS.value)
        world.made[C.RECORDS.value].add(key)
    # A pushed record's address is only what its client says, so no link by address finds it.
    await _push(source, _item("target", 1, url=address(1)))

    await _push(source, _item("t-1", 1, links=[
        {"type": "related", "url": address(1)}, {"type": "related", "url": address(2)},
        {"type": "blocked_by", "url": address(3)},
    ]))

    assert await _links(source, "t-1") == {("DEPENDS_ON", records[3])}


@pytest.mark.parametrize("item_type", [
    "page", "file", "message", "mail", "ticket", "comment", "meeting", "project", "release", "iteration",
    "pull_request", "code_file", "deal", "case", "product", "table", "other",
])
async def test_every_type_the_contract_names_is_stored(source: Source, item_type: str) -> None:
    await _push(source, _item("x", 1, type=item_type, fields={"status": "Won", "amount": 5, "outcome": "won",
                                                                "health": "on_track", "closeAt": DUE}))

    stored = await _doc(source, C.RECORDS.value, _id(source, "x"))
    assert stored["recordType"] == {
        "page": "WEBPAGE", "other": "FILE", "table": "SQL_TABLE"}.get(item_type, item_type.upper())
    assert await source.world.readers(_id(source, "x")) == {"ann"}
    if item_type == "deal":
        assert (await _doc(source, C.DEALS.value, _id(source, "x")))["closeDate"] == "2026-03-05"


SIGNED_AT = "2026-06-30T10:00:00+05:30"
SIGNED_MS = 1_782_793_800_000


async def test_typed_values_are_stored_as_numbers_on_the_record_and_answered_as_sent(source: Source) -> None:
    world = source.world
    declared = await source.send("PUT", "/schema", {"properties": [
        {"name": "signedAt", "type": "DATETIME", "displayLabel": "Signed", "filterable": True},
        {"name": "term", "type": "DURATION", "displayLabel": "Term"},
        {"name": "tiers", "type": "ENUM_LIST", "displayLabel": "Tiers", "enumValues": [{"value": "gold"}]},
    ]})
    assert declared.status_code == 200, declared.text

    await _push(source, _item(
        "c-1", 1, kind="contract", fields={"status": "Active", "dueAt": SIGNED_AT},
        attributes={"schemaVersion": 1, "values": {"signedAt": SIGNED_AT, "term": "P2W1D", "tiers": ["gold"]}},
    ))

    def key(name: str) -> str:
        return f"{world.conn}/{name}"

    stored = json.loads((await _doc(source, C.RECORDS.value, _id(source, "c-1")))["sourceAttributes"])
    assert stored == {
        key("kind"): "contract", key("status"): "Active", key("dueAt"): SIGNED_MS, key("signedAt"): SIGNED_MS,
        key("term"): 1_296_000_000, key("tiers"): ["gold"],
    }
    (said,) = (await source.send("POST", "/status", {"items": ["c-1"]})).json()["results"]
    assert said["attributes"]["values"] == {"signedAt": SIGNED_AT, "term": "P2W1D", "tiers": ["gold"]}
    assert said["fields"] == {"status": "Active", "dueAt": SIGNED_AT}
    # A change that does not name them keeps them on the record.
    await _push(source, _item("c-1", 2))
    kept = json.loads((await _doc(source, C.RECORDS.value, _id(source, "c-1")))["sourceAttributes"])
    assert kept == stored
    # Another organization's token reaches neither the attributes nor the items of this source.
    for method, path, body in (("GET", "/schema", None), ("PUT", "/schema", {"properties": []})):
        # A new context: the test's own binding of this organization must not be what refuses the request.
        refused = await asyncio.create_task(
            source.send(method, path, body, org=f"other-{world.org}"), context=contextvars.Context(),
        )
        assert refused.status_code == 404, refused.text
