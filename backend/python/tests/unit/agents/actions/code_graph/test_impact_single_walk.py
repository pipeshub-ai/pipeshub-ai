"""Impact walks once, and lists the same tests the second walk (with tests) used to add."""
import pytest

from app.agents.actions.code_graph import neighbours
from app.agents.actions.code_graph.neighbours import get_neighbour_impl, impact_impl

from .conftest import BLOCKS, CONN, ORG, USER, QueryGraphProvider, _block


def _graph(roles: dict) -> QueryGraphProvider:
    g = QueryGraphProvider(file_roles=roles)
    g.edges += [
        {"_from": f"{BLOCKS}/k_panel", "_to": f"{BLOCKS}/k_caller", "relationshipType": "CALLS"},
        {"_from": f"{BLOCKS}/k_client", "_to": f"{BLOCKS}/k_panel", "relationshipType": "CALLS"},
    ]
    return g


CTX = {"connector_id": CONN, "org_id": ORG, "user_id": USER}


async def _old_tests(g, depth) -> tuple[list, bool]:
    """What today's second walk (tests=True) adds: the oracle."""
    kw = dict(graph_provider=g, **CTX, file_path="src/b.py", qualified_name="function:target",
              direction="inbound", edge_types=neighbours.IMPACT_RELATIONS, depth=depth, limit=neighbours._IMPACT_ROWS,
              max_depth=neighbours.MAX_IMPACT_DEPTH, override_bases=True)
    first = await get_neighbour_impl(**kw, include_tests=False)
    everything = await get_neighbour_impl(**kw, include_tests=True)
    shown = {(n.get("file_path"), n.get("qualified_name")) for n in first["neighbors"]}
    tests = [n for n in everything["neighbors"] if (n.get("file_path"), n.get("qualified_name")) not in shown]
    return neighbours._by_file(tests), bool(everything.get("truncated"))


@pytest.mark.parametrize("roles", [{"rec-a": "test"}, {"rec-a": "test", "rec-c": "test"}, {"rec-c": "test"},
                                   {"rec-a": "test", "rec-c": "test", "rec-d": "test"}])
@pytest.mark.parametrize("depth", [1, 2, 3])
async def test_one_walk_lists_the_same_tests_as_two(roles, depth, monkeypatch) -> None:
    g = _graph(roles)
    expected, truncated = await _old_tests(g, depth)
    calls = []
    real = neighbours.get_neighbour_impl

    async def counted(**kw):  # noqa: ANN202
        calls.append(kw)
        return await real(**kw)
    monkeypatch.setattr(neighbours, "get_neighbour_impl", counted)
    out = await impact_impl(graph_provider=g, **CTX, file_path="src/b.py", qualified_name="function:target",
                            depth=depth)
    assert len(calls) == 1
    assert out.get("impacted_tests", []) == expected
    assert bool(out.get("truncated")) == truncated
    assert "_hidden_rows" not in out


async def test_a_test_reached_only_through_a_test_is_listed() -> None:
    out = await impact_impl(graph_provider=_graph({"rec-a": "test", "rec-c": "test"}), **CTX,
                            file_path="src/b.py", qualified_name="function:target", depth=2)
    files = {f["file_path"] for f in out["impacted_tests"]}
    assert files == {"src/a.py", "web/ui/panel.ts"}


async def test_tests_past_the_row_cap_make_the_answer_truncated(monkeypatch) -> None:
    """Below the cap nothing else shows: the hidden tests alone pass it, as the second walk said."""
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 1)
    g = _graph({"rec-a": "test", "rec-c": "test"})
    _, old_truncated = await _old_tests(g, 2)
    out = await impact_impl(graph_provider=g, **CTX, file_path="src/b.py", qualified_name="function:target", depth=2)
    assert old_truncated and out["truncated"] is True


async def test_a_hidden_test_row_names_the_symbol_it_was_reached_through() -> None:
    """The kept rows read as the second walk's did, `via` a source symbol included."""
    kw = dict(graph_provider=_graph({"rec-c": "test"}), **CTX, file_path="src/b.py", qualified_name="function:target",
              direction="inbound", edge_types=neighbours.IMPACT_RELATIONS, depth=2, limit=neighbours._IMPACT_ROWS,
              max_depth=neighbours.MAX_IMPACT_DEPTH, override_bases=True)
    everything = await get_neighbour_impl(**kw, include_tests=True)
    hidden, _, _ = (await get_neighbour_impl(**kw, include_tests=False, keep_hidden=True))["_hidden_rows"]
    panel = [n for n in everything["neighbors"] if n["file_path"] == "web/ui/panel.ts"]
    assert panel and panel[0].get("via") == "src/a.py#function:caller"
    # The answer stamps `repo` on its rows later; the kept rows go through `_by_file`, which does not read it.
    assert [{k: v for k, v in n.items() if k != "repo"} for n in hidden if n["file_path"] == "web/ui/panel.ts"] == [
        {k: v for k, v in n.items() if k != "repo"} for n in panel]


def _capped_graph() -> QueryGraphProvider:
    """`target` has a source caller and a test caller that the store lists first; the test has its own test caller."""
    g = QueryGraphProvider(file_roles={"rec-t": "test", "rec-u": "test"})
    for key, rid, path, name in (("k_a_test", "rec-t", "tests/test_b.py", "test_target"),
                                 ("k_u_test", "rec-u", "tests/test_helpers.py", "test_helper")):
        g.blocks[key] = _block(key, rid, path, f"s_{name}", name)
        g.code_files[rid] = g.blocks[key].pop("filePath")
        g.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-{rid}",
                          "recordGroupId": "repo-1"}
    g.edges += [
        {"_from": f"{BLOCKS}/k_a_test", "_to": f"{BLOCKS}/k_target", "relationshipType": "CALLS"},
        {"_from": f"{BLOCKS}/k_u_test", "_to": f"{BLOCKS}/k_a_test", "relationshipType": "CALLS"},
    ]
    return g


async def test_a_capped_frontier_lists_the_tests_a_walk_with_tests_reaches(monkeypatch) -> None:
    """The walk without tests keeps test rows last, so a capped hop can cut a test the walk with tests expands."""
    monkeypatch.setattr(neighbours, "_NEIGHBOUR_FANOUT", 1)
    g = _capped_graph()
    expected, truncated = await _old_tests(g, 2)
    assert "tests/test_helpers.py" in {f["file_path"] for f in expected}  # the case: reached only by the walk with tests
    out = await impact_impl(graph_provider=g, **CTX, file_path="src/b.py", qualified_name="function:target", depth=2)
    assert out["impacted_tests"] == expected
    assert out["truncated"] is True and truncated
