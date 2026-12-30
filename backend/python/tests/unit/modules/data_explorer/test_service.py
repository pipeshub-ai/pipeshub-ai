"""The explorer service: answers in one shape, pages with opaque cursors, caps and redacts."""
import asyncio
from types import SimpleNamespace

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
from harness_core.testing.virtual_time import on_virtual_time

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


async def test_the_cursor_says_nothing_of_a_match_on_a_masked_value() -> None:
    """Named or only hinted at, a dropped hit in the cursor would tell a right guess from a wrong one."""
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlX2hlcmU"
    graph = world()
    users = graph.nodes["users"]
    svc = DataExplorerService(graph, "o1")

    async def ask(limit: int = 1, cursor: str | None = None) -> dict:
        return await svc.search(SearchRequest(
            collection="users", limit=limit, cursor=cursor, filter=Filter(field="note", op="prefix", value="eyJ")))

    for key in ("u001", "u002", "u004", "u006"):
        users[key]["note"] = jwt
    assert await ask() == {"nodes": [], "edges": [], "nextCursor": None}  # as if nothing had matched
    for key in ("u003", "u005"):
        users[key]["note"] = "eyJ is how a token starts"
    first = await ask()
    assert [n["key"] for n in first["nodes"]] == ["u003"]
    assert decode_cursor(first["nextCursor"], str) == "u003"
    last = await ask(cursor=first["nextCursor"])
    assert ([n["key"] for n in last["nodes"]], last["nextCursor"]) == (["u005"], None)


async def test_reading_on_past_masked_matches_never_ends_in_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Many masked matches answer as none do: an empty page, not "too slow"."""
    monkeypatch.setattr("app.modules.data_explorer.service.READ_ON_S", 0.05)
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlLXZhbHVl"
    reads = 0

    class Slow:
        async def explorer_find_nodes(self, *_a: object, limit: int, after: str | None, **_k: object) -> list[dict]:
            nonlocal reads
            reads += 1
            await asyncio.sleep(0.02)
            start = int(after or 0) + 1
            return [{"id": f"{i:09d}", "note": token} for i in range(start, start + limit)]

    ask = SearchRequest(collection="users", limit=1, filter=Filter(field="note", op="prefix", value="eyJ"))
    assert await asyncio.wait_for(DataExplorerService(Slow(), "org-1").search(ask), 2) == {
        "nodes": [], "edges": [], "nextCursor": None}
    assert 1 < reads < 10


@on_virtual_time
async def test_a_slow_first_read_leaves_less_time_to_read_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both together stay inside the limit of the route, whose timeout is another answer."""
    monkeypatch.setattr("app.modules.data_explorer.service.READ_TIMEOUT_S", 1.3)
    monkeypatch.setattr("app.modules.data_explorer.service.time", SimpleNamespace(monotonic=asyncio.get_running_loop().time))
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlLXZhbHVl"

    class Slow:
        async def explorer_find_nodes(self, *_a: object, limit: int, after: str | None, **_k: object) -> list[dict]:
            await asyncio.sleep(0.2)
            start = int(after or 0) + 1
            return [{"id": f"{i:09d}", "note": token} for i in range(start, start + limit)]

    ask = SearchRequest(collection="users", limit=1, filter=Filter(field="note", op="prefix", value="eyJ"))
    assert (await asyncio.wait_for(DataExplorerService(Slow(), "org-1").search(ask), 1.3))["nodes"] == []


async def test_a_search_cut_short_after_shown_hits_can_go_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.data_explorer.service.READ_ON_S", 0.05)
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlLXZhbHVl"

    class Slow:
        async def explorer_find_nodes(self, *_a: object, limit: int, after: str | None, **_k: object) -> list[dict]:
            await asyncio.sleep(0.02)
            start = int(after or 0) + 1
            return [{"id": f"{i:09d}", "note": "eyJ is how it starts" if i == 1 else token} for i in range(start, start + limit)]

    ask = SearchRequest(collection="users", limit=2, filter=Filter(field="note", op="prefix", value="eyJ"))
    page = await DataExplorerService(Slow(), "org-1").search(ask)
    assert [n["key"] for n in page["nodes"]] == ["000000001"]
    assert decode_cursor(page["nextCursor"], str) == "000000001"  # a shown row, never a masked one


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
