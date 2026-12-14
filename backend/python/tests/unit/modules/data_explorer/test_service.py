"""The explorer service: answers in one shape, pages with opaque cursors, caps and redacts."""
import pytest

from app.modules.data_explorer.models import (
    ExpandRequest,
    Filter,
    NodeRequest,
    SearchRequest,
)
from app.modules.data_explorer.redaction import REDACTED
from app.modules.data_explorer.service import (
    BadCursor,
    DataExplorerService,
    SecretField,
    caption,
    collection_fields,
    decode_cursor,
    encode_cursor,
)

from .fakes import world


async def test_schema_lists_collections_with_counts() -> None:
    got = await DataExplorerService(world(), "o1").schema()
    assert [{k: c[k] for k in ("name", "count", "capped")} for c in got["nodeCollections"]] == [
        {"name": "records", "count": 1, "capped": False}, {"name": "users", "count": 250, "capped": False}]
    assert {e["name"] for e in got["edgeCollections"]} == {"permission", "isOfType"}


async def test_search_pages_with_a_cursor_and_redacts() -> None:
    svc = DataExplorerService(world(), "o1")
    first = await svc.search(SearchRequest(collection="users", limit=100))
    assert len(first["nodes"]) == 100 and first["nextCursor"]
    n = first["nodes"][0]
    assert n["id"] == "users/u000" and n["label"] == "User 0" and n["props"]["accessToken"] == REDACTED
    second = await svc.search(SearchRequest(collection="users", limit=100, cursor=first["nextCursor"]))
    third = await svc.search(SearchRequest(collection="users", limit=100, cursor=second["nextCursor"]))
    assert len(third["nodes"]) == 50 and third["nextCursor"] is None
    assert len({x["id"] for x in first["nodes"] + second["nodes"] + third["nodes"]}) == 250


async def test_search_filters() -> None:
    svc = DataExplorerService(world(), "o1")
    got = await svc.search(SearchRequest(collection="users", filter=Filter(field="fullName", op="contains", value="user 24")))
    assert [x["key"] for x in got["nodes"]] == ["u024"] + [f"u{i}" for i in range(240, 250)]


async def test_a_search_never_matches_a_value_the_answer_masks() -> None:
    # Otherwise repeated "starts with" searches on an ordinary field would spell out a token stored in it.
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlX2hlcmU"
    graph = world()
    graph.nodes["users"]["u001"]["note"] = jwt
    graph.nodes["users"]["u002"]["note"] = '{"password": "hunter2"}'
    graph.nodes["users"]["u003"]["note"] = "eyJ is how a token starts"
    svc = DataExplorerService(graph, "o1")
    for value in ("eyJ", '{"password'):
        got = await svc.search(SearchRequest(collection="users", filter=Filter(field="note", op="prefix", value=value)))
        assert [x["key"] for x in got["nodes"]] == (["u003"] if value == "eyJ" else [])


async def test_a_filter_on_a_secret_field_is_refused() -> None:
    # The answer masks it, but "starts with" searches would spell it out one character at a time.
    svc = DataExplorerService(world(), "o1")
    for field in ("accessToken", "password", "apiKey", "clientSecret"):
        with pytest.raises(SecretField):
            await svc.search(SearchRequest(collection="users", filter=Filter(field=field, op="prefix", value="a")))


def test_collection_fields_come_from_the_declared_schema_without_secrets() -> None:
    users = collection_fields("users")
    names = [f["name"] for f in users]
    assert names[0] == "id" and "email" in names and "fullName" in names
    assert not any("token" in n.lower() or "password" in n.lower() or "secret" in n.lower() for n in names)
    assert {f["name"]: f["type"] for f in users}["email"] == "string"
    assert collection_fields("no_such_collection") == [{"name": "id", "type": "string"}]


async def test_node_has_its_edge_counts_and_a_missing_node_is_none() -> None:
    svc = DataExplorerService(world(), "o1")
    got = await svc.node(NodeRequest(collection="records", id="r1"))
    assert got["node"]["label"] == "Plan.pdf"
    assert {(c["edgeCollection"], c["direction"], c["count"]) for c in got["edgeCounts"]} == {("permission", "in", 250), ("isOfType", "out", 1)}
    assert await svc.node(NodeRequest(collection="records", id="nope")) is None


async def test_expand_pages_and_marks_missing_far_nodes() -> None:
    svc = DataExplorerService(world(), "o1")
    req = {"collection": "records", "id": "r1", "edgeCollection": "permission", "direction": "in", "limit": 200}
    first = await svc.expand(ExpandRequest(**req))
    assert len(first["nodes"]) == 200 and len(first["edges"]) == 200 and first["nextCursor"]
    assert first["edges"][0]["props"] == {"role": "READER", "token": REDACTED}
    assert first["edges"][0]["to"] == "records/r1"
    rest = await svc.expand(ExpandRequest(**req, cursor=first["nextCursor"]))
    assert len(rest["nodes"]) == 50 and rest["nextCursor"] is None
    gone = await svc.expand(ExpandRequest(collection="records", id="r1", edgeCollection="isOfType", direction="out"))
    assert gone["nodes"] == [{"id": "files/gone", "collection": "files", "key": "gone", "label": "gone", "props": None, "missing": True}]


@pytest.mark.parametrize(("cursor", "kind"), [("!!", str), ("bm90IGpzb24", str), (encode_cursor(["a", 1]), list), (encode_cursor("a"), list)])
def test_bad_cursors_are_refused(cursor: str, kind: type) -> None:
    with pytest.raises(BadCursor):
        decode_cursor(cursor, kind)


def test_an_empty_cursor_is_the_first_page() -> None:
    assert decode_cursor("", str) is None and decode_cursor(None, list) is None


def test_caption_prefers_names_and_falls_back_to_the_id() -> None:
    assert caption({"recordName": "A", "email": "b"}, "x") == "A"
    assert caption({"other": 1}, "fallback") == "fallback"
    assert caption(None, "x") == "x"
