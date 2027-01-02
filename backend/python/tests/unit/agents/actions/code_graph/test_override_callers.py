"""Callers of an override: what calls the methods it overrides reaches it too (impact walks through them
itself: test_impact_overrides.py)."""
import pytest

from app.agents.actions.code_graph import code_graph as cg

from .conftest import CONN, ORG, USER, FakeGraphProvider

pytestmark = pytest.mark.asyncio


async def test_an_overrides_callers_include_the_callers_of_the_method_it_overrides(monkeypatch) -> None:
    """`self.speak()` inside Animal, or on a value typed as Animal, runs Dog.speak for a Dog; the
    graph links that call to Animal.speak alone, so Dog.speak's caller list left it out."""
    asked = []

    async def neighbours(**kwargs) -> dict:
        asked.append((kwargs["qualified_name"], kwargs["direction"], tuple(kwargs["edge_types"])))
        if kwargs["edge_types"] == ["OVERRIDES", "BINDS"]:
            return {"neighbors": [{"file_path": "src/animal.py", "qualified_name": "method:Animal.speak",
                                   "relation": "OVERRIDES"}]}
        return {"neighbors": [{"file_path": "src/zoo.py", "qualified_name": "function:feed", "line": 9}]}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER,
                         "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_dispatch({"neighbors": []}, CONN, "src/dog.py", None, "method:Dog.speak",
                                    include_tests=False)
    assert asked == [("method:Dog.speak", "outbound", ("OVERRIDES", "BINDS")),
                     ("method:Animal.speak", "inbound", ("CALLS",))]
    assert out["through_overridden_methods"]["by_base"] == {
        "src/animal.py::method:Animal.speak": [{"file_path": "src/zoo.py", "qualified_name": "function:feed",
                                                "line": 9}]}


async def test_a_method_that_overrides_nothing_gets_no_section(monkeypatch) -> None:
    async def neighbours(**_kwargs) -> dict:
        return {"neighbors": []}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER,
                         "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_dispatch({"neighbors": []}, CONN, "src/dog.py", None, "method:Dog.bark",
                                    include_tests=False)
    assert out == {"neighbors": []}


async def test_the_answer_stands_when_the_overridden_methods_cannot_be_walked(monkeypatch) -> None:
    async def neighbours(**_kwargs) -> dict:
        raise RuntimeError("graph down")

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER,
                         "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_dispatch({"neighbors": []}, CONN, "src/dog.py", None, "method:Dog.speak",
                                    include_tests=False)
    # The answer stands; the outage is said (`complete: false`), not read as "no base callers".
    assert out["neighbors"] == [] and out["through_overridden_methods"]["truncated"] is True
    assert out["through_overridden_methods"]["by_base"] == {}


async def test_a_base_whose_walk_fails_is_left_out_not_reported_empty(monkeypatch) -> None:
    async def neighbours(**kwargs) -> dict:
        if kwargs["edge_types"] == ["OVERRIDES", "BINDS"]:
            return {"neighbors": [{"file_path": "src/animal.py", "qualified_name": "method:Animal.speak",
                                   "relation": "OVERRIDES"},
                                  {"file_path": "src/pet.py", "qualified_name": "method:Pet.speak",
                                   "relation": "OVERRIDES"}]}
        if kwargs["qualified_name"] == "method:Animal.speak":
            return {"error": "walk failed"}
        return {"neighbors": [{"file_path": "src/zoo.py", "qualified_name": "function:feed", "line": 9}]}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER,
                         "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_dispatch({"neighbors": []}, CONN, "src/dog.py", None, "method:Dog.speak",
                                    include_tests=False)
    assert list(out["through_overridden_methods"]["by_base"]) == ["src/pet.py::method:Pet.speak"]


async def test_the_answer_stands_when_the_override_walk_returns_an_error(monkeypatch) -> None:
    async def neighbours(**kwargs) -> dict:
        assert kwargs["edge_types"] == ["OVERRIDES", "BINDS"], "no base walk after the override walk failed"
        return {"error": "walk failed"}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER,
                         "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_dispatch({"neighbors": []}, CONN, "src/dog.py", None, "method:Dog.speak",
                                    include_tests=False)
    # The answer stands; the outage is said (`complete: false`), not read as "no base callers".
    assert out["neighbors"] == [] and out["through_overridden_methods"]["truncated"] is True
    assert out["through_overridden_methods"]["by_base"] == {}


async def test_callers_reached_through_a_binding_are_named_as_a_binding_not_an_override(monkeypatch) -> None:
    async def neighbours(**kwargs) -> dict:
        if kwargs["edge_types"] == ["OVERRIDES", "BINDS"]:
            return {"neighbors": [{"file_path": "src/Calc.java", "qualified_name": "method:Calc.add", "relation": "BINDS"}]}
        return {"neighbors": [{"file_path": "src/Use.java", "qualified_name": "method:Use.twice", "line": 4}]}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_dispatch({"neighbors": []}, CONN, "jni/calc.c", None, "function:Java_com_example_Calc_add",
                                    include_tests=False)
    assert "through_overridden_methods" not in out
    assert out["through_bindings"]["by_declaration"] == {
        "src/Calc.java::method:Calc.add": [{"file_path": "src/Use.java", "qualified_name": "method:Use.twice", "line": 4}]}
    assert "binding" in out["through_bindings"]["note"]


async def test_a_base_reached_past_a_binding_is_named_as_a_binding(monkeypatch) -> None:
    """impl -BINDS-> Calc.add -OVERRIDES-> Api.add: Api.add's callers reach the C function through the binding."""
    async def neighbours(**kwargs) -> dict:
        if kwargs["edge_types"] == ["OVERRIDES", "BINDS"]:
            return {"neighbors": [
                {"file_path": "src/Api.java", "qualified_name": "method:Api.add", "relation": "OVERRIDES", "hop": 2,
                 "via": "src/Calc.java#method:Calc.add"},
                {"file_path": "src/Calc.java", "qualified_name": "method:Calc.add", "relation": "BINDS", "hop": 1}]}
        if kwargs["qualified_name"] == "method:Api.add":
            return {"neighbors": [{"file_path": "src/Client.java", "qualified_name": "method:Client.run", "line": 7}]}
        return {"neighbors": []}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_dispatch({"neighbors": []}, CONN, "jni/calc.c", None, "function:Java_com_example_Calc_add",
                                    include_tests=False)
    assert "through_overridden_methods" not in out
    assert out["through_bindings"]["by_declaration"] == {
        "src/Api.java::method:Api.add": [{"file_path": "src/Client.java", "qualified_name": "method:Client.run",
                                          "line": 7}]}


async def test_a_binding_whose_callers_cannot_be_read_is_said_as_a_binding_not_an_override(monkeypatch) -> None:
    """CodeRabbit round 3: a BINDS declaration's failed caller walk named the impl an override of nothing."""
    from app.agents.actions.code_graph.results import with_completeness

    async def neighbours(**kwargs) -> dict:
        if kwargs["edge_types"] == ["OVERRIDES", "BINDS"]:
            return {"neighbors": [{"file_path": "src/Calc.java", "qualified_name": "method:Calc.add", "relation": "BINDS"}]}
        return {"error": "walk failed"}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = with_completeness(await tool._with_dispatch({"neighbors": []}, CONN, "jni/calc.c", None,
                                                      "function:Java_com_example_Calc_add", include_tests=False))
    assert "through_overridden_methods" not in out
    assert out["through_bindings"]["by_declaration"] == {} and out["through_bindings"]["truncated"] is True
    assert "binding" in out["through_bindings"]["note"] and "below" not in out["through_bindings"]["note"]
    assert out["complete"] is False and out["incomplete_because"] == ["through_bindings.truncated"]


async def test_an_outage_before_any_base_is_found_claims_no_override(monkeypatch) -> None:
    async def neighbours(**_kwargs) -> dict:
        return {"error": "walk failed"}

    monkeypatch.setattr(cg, "get_neighbour_impl", neighbours)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_dispatch({"neighbors": []}, CONN, "src/dog.py", None, "method:Dog.speak", include_tests=False)
    assert "overrides the ones below" not in out["through_overridden_methods"]["note"]
