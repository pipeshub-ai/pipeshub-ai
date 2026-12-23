"""The copy's row shape, fold and command line, without a store."""
from __future__ import annotations

import pytest

from app.migrations.graph_to_pg.__main__ import Usage, main, parse
from app.migrations.graph_to_pg.model import (
    EDGE,
    NODE,
    Fold,
    digest,
    edge_row,
    node_row,
)


def test_a_node_is_kept_as_the_provider_stores_it() -> None:
    r = node_row("records", {"_key": "r1", "_id": "records/r1", "_rev": "_x", "recordName": "Q3", "gone": None, "nested": {"a": None}})
    assert (r.kind, r.coll, r.key) == (NODE, "records", ("r1",))
    assert r.doc == {"id": "r1", "recordName": "Q3", "nested": {"a": None}}      # top-level nulls go, as every writer drops them


@pytest.mark.parametrize("key", [None, "", 7])
def test_a_node_without_a_string_key_is_refused(key: object) -> None:
    with pytest.raises(ValueError, match="string key"):
        node_row("records", {"_key": key, "recordName": "Q3"})


def test_an_edge_takes_the_key_the_postgres_writer_gives_it() -> None:
    grant = edge_row("permission", {"_key": "k", "_from": "users/u1", "_to": "records/r1", "type": "USER", "role": "READER"})
    assert (grant.kind, grant.coll, grant.key) == (EDGE, "permission", ("users", "u1", "records", "r1", "USER"))
    assert grant.doc == {"type": "USER", "role": "READER"}
    link = edge_row("recordLinks", {"_from": "records/a", "_to": "records/b", "relationshipType": "LINKED_TO"})
    assert (link.coll, link.key[-1]) == ("nodeRelations", "LINKED_TO")         # a link is a nodeRelations row keyed by its type
    child = edge_row("nodeRelations", {"_from": "records/a", "_to": "records/b", "relationshipType": "PARENT_CHILD"})
    assert child.key[-1] == ""


def test_the_fold_is_order_free_and_sees_any_change() -> None:
    rows = [node_row("apps", {"_key": f"a{i}", "name": f"n{i}", "isActive": True}) for i in range(5)]
    a, b = Fold(), Fold()
    for r in rows:
        a.add(digest(r))
    for r in reversed(rows):
        b.add(digest(r))
    assert a == b
    assert digest(node_row("apps", {"_key": "a1", "x": 1, "y": 2})) == digest(node_row("apps", {"y": 2, "_key": "a1", "x": 1}))
    c = Fold()
    for r in [*rows[:4], node_row("apps", {"_key": "a4", "name": "n4", "isActive": False})]:
        c.add(digest(r))
    assert c != a
    edge = {"_from": "users/u1", "_to": "records/r1", "type": "USER"}
    assert digest(edge_row("permission", edge)) != digest(edge_row("permission", {**edge, "_to": "records/r2"}))


@pytest.mark.parametrize("argv", [
    [], ["copy"], ["bulk"], ["bulk", "--offline", "--online"], ["bulk", "--offline", "--offline"], ["bulk", "--offline", "--workers"],
    ["bulk", "--offline", "--workers", "0"], ["bulk", "--offline", "--force"], ["verify", "--sample", "x"], ["reset"], ["status", "--yes"],
    ["preflight", "--accept", "--sample"],
])
def test_a_bad_command_line_is_a_usage_error(argv: list[str]) -> None:
    with pytest.raises(Usage):
        parse(argv)


def test_the_flags_of_each_command_are_read() -> None:
    assert parse(["bulk", "--offline", "--workers", "2", "--stop-after-batches", "3"]) == ("bulk", {"--offline": True, "--workers": 2, "--stop-after-batches": 3})
    assert parse(["verify", "--sample", "5", "--accept", "a.json"]) == ("verify", {"--sample": 5, "--accept": "a.json"})
    assert parse(["reset", "--yes"]) == ("reset", {"--yes": True})


async def test_a_usage_error_exits_2_before_any_store_is_opened(tmp_path) -> None:
    async def build(_logger: object) -> None:
        raise AssertionError("no store is opened for a usage error")
    assert await main(["bulk", "--online"], build) == 2
    bad = tmp_path / "accept.json"
    bad.write_text('{"not": "a list"}')
    assert await main(["verify", "--accept", str(bad)], build) == 2
