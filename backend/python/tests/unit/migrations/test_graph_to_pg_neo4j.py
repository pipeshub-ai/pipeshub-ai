"""The Neo4j copy source without a server: its label and type maps, its rows, and its relationship paging."""
from __future__ import annotations

import json
import logging
import re
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.config.constants.neo4j import COLLECTION_TO_LABEL, Neo4jRelationshipType
from app.migrations.graph_to_pg.model import EDGE, LINK_REF_TYPES, NODE
from app.migrations.graph_to_pg.ports import Stream, UnknownShape
from app.migrations.graph_to_pg.readers.neo4j import (
    _PAIRS,
    DERIVED_LABELS,
    NOT_GRAPH,
    Neo4jReader,
    label_map,
    type_map,
)
from app.modules.record_index import projector
from app.schema.node_schema_registry import JSON_ENCODED_FIELDS
from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS,
    NODE_COLLECTIONS,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _reader() -> Neo4jReader:
    return Neo4jReader(Neo4jProvider(logging.getLogger("t"), MagicMock()))


def test_every_collection_has_one_label_and_every_edge_collection_one_type() -> None:
    labels, types = label_map(), type_map()
    assert {*COLLECTION_TO_LABEL, *(n for n, _ in NODE_COLLECTIONS)} <= set(labels.values())
    assert {n for n, _ in EDGE_COLLECTIONS} - {"linkRefs"} <= set(types.values())
    assert {t: types.get(t) for t in LINK_REF_TYPES} == {t: t for t in LINK_REF_TYPES} and "linkRefs" not in types.values()
    assert types["RECORD_LINK"] == "recordLinks" and types["NODE_RELATION"] == "nodeRelations"
    assert not (DERIVED_LABELS | NOT_GRAPH.keys()) & (labels.keys() | types.keys())


def test_every_label_the_provider_constrains_is_copied_or_left_out_on_purpose() -> None:
    """``ensure_schema`` gives every node collection it writes a unique id constraint (memory's own too): each such label maps to a
    collection, or the copy would refuse a store that merely ran the schema."""
    constrained = {re.search(r"FOR \(\w+:(\w+)\)", c)[1] for c in _reader()._p._generate_unique_id_constraints()}
    assert "Memoryitems" in constrained
    assert sorted(constrained - label_map().keys() - NOT_GRAPH.keys()) == []


def test_a_node_reads_as_the_provider_reads_it() -> None:
    coll, field = next((c, f) for c, fs in JSON_ENCODED_FIELDS.items() for f in fs if c in label_map().values())
    stored = {"id": "n1", "orgId": "o1", field: '{"a": 1}', "khSortName": "x", "parkedWhileOff": True}
    row = _reader().node(coll, dict(stored))
    want = Neo4jProvider(logging.getLogger("t"), MagicMock())._neo4j_to_arango_node(dict(stored), coll)
    assert (row.kind, row.coll, row.key) == (NODE, coll, ("n1",))
    assert row.doc == {k: v for k, v in want.items() if k not in ("_key", "_id")} | {"id": "n1"}
    assert row.doc[field] == {"a": 1} and "khSortName" not in row.doc and "parkedWhileOff" not in row.doc


def test_an_edge_takes_its_ends_from_the_labels_and_drops_the_order_stamps() -> None:
    rec = {"f": "u1", "fl": ["User"], "t": "r1", "tl": ["Record", "RecordWaiting"], "p": {"type": "USER", "role": "READER", "khOrd": "0"}}
    row = _reader().edge("permission", rec)
    assert (row.kind, row.coll, row.key, row.doc) == (EDGE, "permission", ("users", "u1", "records", "r1", "USER"), {"type": "USER", "role": "READER"})
    link = _reader().edge("recordLinks", {**rec, "fl": ["Record"], "p": {"relationshipType": "BLOCKS"}})
    assert (link.coll, link.key[-1]) == ("nodeRelations", "BLOCKS")


@pytest.mark.parametrize(("rel", "props", "ekey"), [
    ("REFERS_TO", {"relation": "LINKED_TO", "matchedBy": "url", "part": "body"}, "REFERS_TO\x1fLINKED_TO\x1fbody"),
    ("LIVES_AT", {"origin": "site", "dependent": False}, "at"),
    ("LIVED_AT", {"dependent": True}, "at"),
])
def test_a_link_reference_is_the_row_the_postgresql_link_writer_keeps(rel: str, props: dict, ekey: str) -> None:
    row = _reader().edge(rel, {"f": "r1", "fl": ["Record"], "t": "k1", "tl": ["LinkKey"], "p": props})
    assert (row.coll, row.key, row.doc) == ("linkRefs", ("records", "r1", "linkKeys", "k1", ekey), {**props, "kind": rel})


def test_every_relationship_type_and_label_the_neo4j_code_names_is_copied_or_left_out_on_purpose() -> None:
    """A type or label written in a statement but unknown here stops the copy of every install that holds one."""
    from pathlib import Path

    from app.modules.named_entities import graph_ops
    from app.services.graph_db.neo4j import neo4j_provider
    text = "".join(p.read_text() for p in [*Path(neo4j_provider.__file__).parent.glob("*.py"), Path(graph_ops.__file__)])
    types = {t for found in re.findall(r"\[\w*:!?([A-Z][A-Z_]+(?:\|:?[A-Z][A-Z_]+)*)", text) for t in re.split(r"\|:?", found)}
    assert {*LINK_REF_TYPES, "RECORD_LINK", "NODE_RELATION"} <= types      # the scan reads the statements
    # TYPE and Label stand for any type and label in the code's own docstrings
    assert sorted((types | {t.value for t in Neo4jRelationshipType}) - type_map().keys() - NOT_GRAPH.keys() - {"TYPE"}) == []
    labels = set(re.findall(r"(?:MERGE|CREATE|MATCH) \(\w*:([A-Z]\w+)", text))
    assert "Record" in labels
    assert sorted(labels - label_map().keys() - NOT_GRAPH.keys() - DERIVED_LABELS - {"Label"}) == []


@pytest.mark.parametrize("labels", [["Record", "File"], ["RecordWaiting"], []])
def test_a_node_in_two_collections_or_none_is_refused(labels: list[str]) -> None:
    with pytest.raises(UnknownShape):
        _reader().edge("permission", {"f": "u1", "fl": ["User"], "t": "r1", "tl": labels, "p": {"type": "USER"}})


async def test_an_unknown_label_stops_the_copy_and_a_store_private_one_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    r = _reader()
    found = {"label": ["Record", "SchemaMigration", "RecordWaiting"], "t": ["PERMISSION", "ALIAS_OF"]}

    async def read(query: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        key = "label" if "db.labels" in query else "t"
        return [{key: v} for v in found[key]]
    monkeypatch.setattr(r, "_read", read)
    assert await r.streams() == [Stream(EDGE, "permission"), Stream(NODE, "records")]
    found["label"].append("Mystery")
    with pytest.raises(UnknownShape, match="Mystery"):
        await r.streams()


async def test_an_empty_deletion_log_is_left_out_and_one_with_rows_stops_the_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projector, "RECORD_INDEX_V2_WRITE", True)
    r, held, types = _reader(), {"n": 0}, []

    async def read(query: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if "db.labels" in query:
            return [{"label": "Record"}, {"label": "DeletionLog"}]
        if "db.relationshipTypes" in query:
            return types
        return [{"count(n)": held["n"]}] if "`DeletionLog`" in query else []
    monkeypatch.setattr(r, "_read", read)
    assert await r.streams() == [Stream(NODE, "records")]
    held["n"] = 1
    with pytest.raises(UnknownShape, match="DeletionLog"):
        await r.streams()
    held["n"] = 0
    types.append({"t": "DeletionLog"})          # the exception is for the label, not for a relationship of that name
    with pytest.raises(UnknownShape, match="relationship types"):
        await r.streams()


async def test_deletion_log_nodes_left_out_are_not_read_as_nodes_in_no_known_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """Preflight checks that every node is in exactly one copied or store-private label; the log's nodes are neither, and a
    copy that leaves them out must not read them as unlabelled."""
    monkeypatch.setattr(projector, "RECORD_INDEX_V2_WRITE", False)
    r = _reader()
    held = {"Record": 3, "DeletionLog": 2}

    async def read(query: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if "db.labels" in query:
            return [{"label": "Record"}, {"label": "DeletionLog"}]
        if "db.relationshipTypes" in query:
            return []
        if "SHOW CONSTRAINTS" in query:
            return [{"label": "Record"}]
        if "AS bad_id" in query:
            return [{"bad_id": 0, "foreign": 0}]
        if query == "MATCH (n) RETURN count(n)":
            return [{"n": sum(held.values())}]
        label = re.search(r"MATCH \(\w+:`(\w+)`\) RETURN count", query)
        return [{"n": held.get(label[1], 0) if label else 0}]
    monkeypatch.setattr(r, "_read", read)
    assert [p.code for p in await r.preflight("org")] == []
    held["Stray"] = 1          # a node in no label the copy knows is still found
    assert [p.code for p in await r.preflight("org")] == ["node_labels"]


async def test_deletion_log_rows_are_left_out_while_the_record_index_projector_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store-clock switch writes a row on every delete; the projector, the log's only reader, has read none of them."""
    monkeypatch.setattr(projector, "RECORD_INDEX_V2_WRITE", False)
    r = _reader()

    async def read(query: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if "db.labels" in query:
            return [{"label": "Record"}, {"label": "DeletionLog"}]
        if "db.relationshipTypes" in query:
            return []
        return [{"count(n)": 3}] if "`DeletionLog`" in query else []
    monkeypatch.setattr(r, "_read", read)
    assert await r.streams() == [Stream(NODE, "records")]


# Start nodes and their PERMISSION relationships: 'b' holds more than a page.
GRAPH = {"Organization": {"o": 1}, "User": {"a": 2, "b": 10, "c": 1, "d": 3}}


def _fake(r: Neo4jReader, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []

    async def starts() -> dict[str, list[tuple[str, int]]]:
        return {"PERMISSION": [(x, sum(n.values())) for x, n in sorted(GRAPH.items())]}

    async def open_(label: str, rel: str, after: str, k: int) -> tuple[Any, Any]:
        opened.append(f"{label}>{after}")
        nodes = sorted(n for n in GRAPH[label] if n > after)[:k]

        async def records() -> Any:  # noqa: ANN401
            for n in nodes:
                for i in range(GRAPH[label][n]):
                    yield {"f": n, "fl": [label], "t": f"{n}{i}", "tl": ["Record"], "p": {"type": "USER"}}

        async def close() -> None:
            return None
        return records(), close
    monkeypatch.setattr(r, "starts", starts)
    monkeypatch.setattr(r, "_open", open_)
    return opened


async def _all(r: Neo4jReader, limit: int, after: str | None = None, stop: int | None = None) -> tuple[list[list[tuple]], str | None]:
    pages, s = [], Stream(EDGE, "permission")
    while True:
        p = await r.page(s, after, limit)
        pages.append([x.key for x in p.rows])
        after = p.after
        if after is None or len(pages) == stop:
            return pages, after


async def test_relationship_pages_read_each_once_and_end_after_a_whole_start_node(monkeypatch: pytest.MonkeyPatch) -> None:
    r = _reader()
    opened = _fake(r, monkeypatch)
    pages, _ = await _all(r, 3)
    keys = [k for p in pages for k in p]
    assert len(keys) == len(set(keys)) == sum(sum(n.values()) for n in GRAPH.values())
    starts_of = [[k[1] for k in p] for p in pages]
    for p, nxt in zip(starts_of, starts_of[1:]):
        assert not (p and nxt and p[-1] == nxt[0] and p[-1] != "b")   # only the hub node spans pages
    assert [p.count("b") for p in starts_of if "b" in p] == [3, 3, 3, 1]     # whole pages of the hub, then its rest with the next nodes
    assert opened.count("User>a") == 1                                # the hub is read in one open read, not once per page


async def test_a_copy_stopped_inside_a_hub_node_reads_it_again_from_its_first_relationship(monkeypatch: pytest.MonkeyPatch) -> None:
    r = _reader()
    _fake(r, monkeypatch)
    first, cursor = await _all(r, 3, stop=3)
    assert cursor is not None and json.loads(cursor)[2] == 3 and {k[1] for k in first[-1]} == {"b"}
    again = _reader()                                                  # a new process, with the saved cursor only
    _fake(again, monkeypatch)
    rest, end = await _all(again, 3, after=cursor)
    assert end is None
    b = [k for p in rest for k in p if k[1] == "b"]
    assert len(b) == len(set(b)) == GRAPH["User"]["b"]
    assert {k for p in first + rest for k in p} == {("users" if x == "User" else "organizations", n, "records", f"{n}{i}", "USER")
                                                   for x, ns in GRAPH.items() for n, c in ns.items() for i in range(c)}


async def test_uptime_is_the_servers_jvm_uptime_in_seconds_and_a_missing_one_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    r = _reader()
    answers = iter([[{"x": 90_500}], [{"x": None}]])

    async def read(_q: str, **_kw: object) -> list[dict]:
        return next(answers)
    monkeypatch.setattr(r, "_read", read)
    assert await r.uptime() == 90.5
    with pytest.raises(RuntimeError):            # never a zero that would pass for a fresh restart
        await r.uptime()


async def test_a_cursor_asked_for_again_gives_the_same_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retried page (a failed write, a cancelled sibling) must not go on from the open read: each page of a hub node has its own cursor."""
    r = _reader()
    opened = _fake(r, monkeypatch)
    s, after = Stream(EDGE, "permission"), None
    while True:
        p = await r.page(s, after, 3)
        if p.after is not None and p.after != after and {x.key[1] for x in p.rows} == {"b"}:
            break
        after = p.after
    used = p.after                                                     # the cursor after the hub node's first page
    nxt = [x.key for x in (await r.page(s, used, 3)).rows]           # goes on from the open read
    again = [x.key for x in (await r.page(s, used, 3)).rows]         # the same cursor again: never the read's next page
    assert again == [x.key for x in p.rows] and not set(nxt) & set(again)
    assert opened.count("User>a") == 2                                 # read again from the node's first relationship, as a new process does


async def test_a_cursor_naming_a_label_that_holds_none_of_the_type_stops_the_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    r = _reader()
    _fake(r, monkeypatch)
    with pytest.raises(UnknownShape, match="Team"):
        await r.page(Stream(EDGE, "permission"), '["Team","t1",0]', 3)


async def test_a_failed_read_closes_its_session(monkeypatch: pytest.MonkeyPatch) -> None:
    r, closed = _reader(), []

    async def starts() -> dict[str, list[tuple[str, int]]]:
        return {"PERMISSION": [("User", 2)]}

    async def open_(label: str, rel: str, after: str, k: int) -> tuple[Any, Any]:
        async def records() -> Any:  # noqa: ANN401
            yield {"f": "a", "fl": ["User"], "t": "r1", "tl": ["Record", "Mystery"], "p": {}}
            yield {"f": "a", "fl": ["User"], "t": "r2", "tl": ["NoSuchLabel"], "p": {}}      # an end node in no collection

        async def close() -> None:
            closed.append(label)
        return records(), close
    monkeypatch.setattr(r, "starts", starts)
    monkeypatch.setattr(r, "_open", open_)
    with pytest.raises(UnknownShape):
        await r.page(Stream(EDGE, "permission"), None, 5)
    assert closed == ["User"]


def test_every_label_the_copy_leaves_out_is_one_the_provider_still_writes() -> None:
    from pathlib import Path

    from app.services.graph_db.neo4j import neo4j_provider
    text = "".join(p.read_text() for p in Path(neo4j_provider.__file__).parent.glob("*.py"))
    assert [x for x in sorted(DERIVED_LABELS | NOT_GRAPH.keys()) if x not in text] == []


def test_a_node_that_changed_its_label_keeps_no_field_its_new_collection_lacks() -> None:
    """Relabelling a node keeps its old collection's fields, which PostgreSQL's schema of the new one refuses: node_row leaves them out."""
    from pathlib import Path

    from app.services.graph_db.neo4j import neo4j_provider
    text = "".join(p.read_text() for p in Path(neo4j_provider.__file__).parent.glob("*.py"))
    swaps = {(new, old) for new, old in re.findall(r"\bSET (?:\w+):(\w+)\s+REMOVE \w+:(\w+)", text) if new not in DERIVED_LABELS}
    assert swaps == {("App", "RecordGroup")}
    row = _reader().node("apps", {"id": "kb", "name": "Notes", "isInternal": False, "repoKey": "notes", "roleCarrier:FILE:OWNED_BY": True, "roleCarriersVersion": "v"})
    assert row.doc == {"id": "kb", "name": "Notes"}


def test_the_read_timeout_can_be_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_TO_PG_NEO4J_TX_TIMEOUT", "86400")
    assert _reader()._timeout == 86400.0


def test_parallel_relationships_are_found_without_holding_a_start_nodes_relationships() -> None:
    """Org-wide grants are all one organization's: a check that gathers a start node's relationships holds them all in one transaction."""
    q = _PAIRS.format(l="Organization", t="PERMISSION")
    assert q.startswith("MATCH (a:`Organization`)-[r:`PERMISSION`]->(b) WHERE COUNT { (a)-[:`PERMISSION`]->(b) } > 1 RETURN ")
    assert "collect(" not in q and "CALL" not in q


def test_every_node_the_neo4j_code_creates_is_found_by_id_or_read_another_way_on_purpose() -> None:
    """The copy reads a node by its id. One created under another property and no id would stop the copy of every install that holds one."""
    from pathlib import Path

    from app.models.entities import Person
    from app.modules.named_entities import graph_ops
    from app.services.graph_db.neo4j import neo4j_provider
    text = "".join(p.read_text() for p in [*Path(neo4j_provider.__file__).parent.glob("*.py"), Path(graph_ops.__file__)])
    text = re.sub(r"\{\w*Neo4jLabel\.\w+\.value\}", "{label}", text)
    created = set(re.findall(r"(?:MERGE|CREATE) \(\w*:(\w+|\{[^{}]*\}) \{+(\w+):", text))
    assert {("{label}", "id"), ("App", "id"), ("{LINK_KEY_LABEL}", "id")} <= created      # the scan reads the statements
    assert {(label, key) for label, key in created if key != "id"} == {
        ("{label}", "syncPointKey"),                                        # read by that key (_NODE_ID)
        ("{label}", "email"), ("{label}", "sourceKey"),                     # a person, created with all its properties: below
        ("{label}", "connectorId"), ("{DELETE_NOTE_LABEL}", "connectorId"),  # a running delete's handles: refused while one exists
        ("{DELETION_LOG_NEO4J_LABEL}", "orgId"),                            # refused while it holds rows
        ("{TAXONOMY_ALIAS_LABEL}", "orgId"), ("TaxonomyAlias", "orgId"), ("KhScopeMeta", "connectorId"), ("KhScope", "connectorId"),      # NOT_GRAPH
    }
    person = Person(id="p1", org_id="o1", email="a@x.com", full_name="A")
    assert _reader()._p._arango_to_neo4j_node(person.to_arango_person(), "people")["id"] == "p1"


async def test_a_sync_point_is_paged_by_its_key_and_any_other_node_by_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    r, asked = _reader(), []

    async def read(query: str, **params: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        asked.append((query, params["after"]))
        label = "SyncPoint" if "SyncPoint" in query else "Record"
        return [{"id": "o/c/records/k", "doc": {"syncPointKey": "o/c/records/k", "pageToken": "p"}, "labels": [label]}]
    monkeypatch.setattr(r, "_read", read)
    page = await r.page(Stream(NODE, "syncPoints"), "a", 1)
    assert [(x.key, x.doc) for x in page.rows] == [(("o/c/records/k",), {"id": "o/c/records/k", "syncPointKey": "o/c/records/k", "pageToken": "p"})]
    assert page.after == "o/c/records/k"
    await r.page(Stream(NODE, "records"), None, 1)
    assert "coalesce(n.id, n.syncPointKey) > $after" in asked[0][0] and "coalesce" not in asked[1][0] and "ORDER BY n.id" in asked[1][0]
