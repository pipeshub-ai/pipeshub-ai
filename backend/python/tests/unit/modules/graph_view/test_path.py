"""The path between two symbols, end to end over the fake store: the hops, their direction, and what may be seen."""
from tests.unit.agents.actions.code_graph.conftest import CONN, ORG

from .world import Spec, World, client, personas


def path(world: World, user: str, a: str, b: str, **body: object):  # noqa: ANN201
    return client(world, {"orgId": ORG, "userId": user}).post(
        "/api/v1/graph/path", json={"source": "code", "fromId": f"block:{a}", "toId": f"block:{b}", **body})


def hops(res) -> list[tuple[str, str, str]]:
    return [(e["from"].removeprefix("block:"), e["to"].removeprefix("block:"), e["type"]) for e in res.json()["edges"]]


def test_the_hops_from_one_symbol_to_another_the_way_the_links_point() -> None:
    res = path(World(personas()), "alice", "secret", "main")
    assert res.status_code == 200 and res.headers["cache-control"] == "private, no-store"
    body = res.json()
    assert body["found"] is True and body["reversed"] is False
    assert hops(res) == [("secret", "lib", "CALLS"), ("lib", "main", "IMPORTS_FROM")]
    assert {n["id"] for n in body["nodes"]} == {"block:secret", "block:lib", "block:main"}
    assert {n["qualifiedName"] for n in body["nodes"]} == {"function:secret", "function:lib", "function:main"}


def test_when_the_first_does_not_reach_the_second_the_path_the_other_way_is_given_and_said_so() -> None:
    res = path(World(personas()), "alice", "main", "tst", includeTests=True)
    assert res.json()["found"] is True and res.json()["reversed"] is True
    assert hops(res) == [("tst", "main", "CALLS")]


def test_a_path_through_something_the_caller_cannot_read_is_no_path() -> None:
    spec = Spec(
        records={"r_a": CONN, "r_h": CONN, "r_b": CONN},
        blocks={"a": "r_a", "h": "r_h", "b": "r_b"},
        edges=[("a", "h", "CALLS"), ("h", "b", "CALLS")],
    )
    spec.acl = {"alice": {"r_a", "r_h", "r_b"}, "bob": {"r_a", "r_b"}}
    world = World(spec)
    assert hops(path(world, "alice", "a", "b")) == [("a", "h", "CALLS"), ("h", "b", "CALLS")]
    assert path(world, "bob", "a", "b").json() == {"found": False, "limited": False, "nodes": [], "edges": []}


def test_a_hidden_or_missing_end_is_the_same_404() -> None:
    world = World(personas())
    hidden, missing = path(world, "bob", "secret", "main"), path(world, "bob", "nope", "main")
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json()


def test_no_path_is_an_answer_not_an_error() -> None:
    spec = Spec(records={"r_a": CONN, "r_b": CONN}, blocks={"a": "r_a", "b": "r_b"}, edges=[])
    spec.acl = {"alice": {"r_a", "r_b"}}
    res = path(World(spec), "alice", "a", "b")
    assert res.status_code == 200 and res.json() == {"found": False, "limited": False, "nodes": [], "edges": []}


def test_a_search_that_stopped_at_its_cap_says_so_rather_than_that_there_is_no_path(monkeypatch) -> None:
    from app.modules.graph_view.sources import code

    async def capped(*_args: object, **_kwargs: object) -> tuple[None, bool]:
        return None, True

    monkeypatch.setattr(code, "_bfs_edges", capped)
    res = path(World(personas()), "alice", "secret", "main")
    assert res.status_code == 200 and res.json() == {"found": False, "limited": True, "nodes": [], "edges": []}


def test_a_symbol_reaches_itself_with_no_hops() -> None:
    spec = Spec(records={"r_a": CONN}, blocks={"a": "r_a"}, edges=[])
    spec.acl = {"alice": {"r_a"}}
    body = path(World(spec), "alice", "a", "a").json()
    assert body["found"] is True and body["edges"] == []
    assert [n["id"] for n in body["nodes"]] == ["block:a"]


def test_a_call_into_a_class_reaches_its_constructor() -> None:
    # `Foo()` is an edge to the class; the path then steps down into __init__, as the code-graph tool's does.
    spec = Spec(
        records={"r_c": CONN, "r_k": CONN},
        blocks={"caller": "r_c", "Foo": "r_k", "__init__": "r_k"},
        edges=[("caller", "Foo", "CALLS"), ("Foo", "__init__", "METHOD")],
    )
    spec.acl = {"alice": {"r_c", "r_k"}}
    world = World(spec)
    world.blocks["__init__"]["parentBlockId"] = "Foo"
    res = path(world, "alice", "caller", "__init__")
    assert res.json()["found"] is True and res.json()["reversed"] is False
    assert hops(res) == [("caller", "Foo", "CALLS"), ("Foo", "__init__", "METHOD")]
