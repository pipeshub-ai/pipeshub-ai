"""`find_symbol_path` bounds its walk and says when the bound bit.

`max_depth` used to reach `range(max_depth)` unclamped -- one graph query per
hop, at the model's discretion -- and a frontier that hit `_FRONTIER_LIMIT`
came back as a plain `found: False`, which reads as "no path exists".
"""
import pytest

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph import path as path_mod
from app.agents.actions.code_graph.ops import STRUCTURAL_RELATIONS
from app.agents.actions.code_graph.path import MAX_PATH_DEPTH, find_symbol_path_impl
from app.agents.actions.code_graph.results import without_marker

from .conftest import BLOCKS, CONN, ORG, USER, FakeGraphProvider, _block

pytestmark = pytest.mark.asyncio

CALLER = ("src/a.py", "function:caller")
RUN = ("src/b.py", "method:run")
THING = ("src/b.py", "class:Thing")
PANEL = ("web/ui/panel.ts", "function:renderPanel")


def _add(graph, key: str, name: str, kind: str, *, parent: str) -> None:
    block = _block(key, "rec-b", "src/b.py", f"src_b_{name}", name, kind)
    block.pop("filePath")  # the fake keeps paths per record
    graph.blocks[key] = {**block, "parentBlockId": parent}


async def _path(graph, a=CALLER, b=RUN, **kwargs) -> dict:
    # The toolset turns the repos a result touched into graph_status; not this test's subject.
    result = await find_symbol_path_impl(
        graph_provider=graph, connector_id=CONN, org_id=ORG, user_id=USER,
        file_path_a=a[0], qualified_name_a=a[1],
        file_path_b=b[0], qualified_name_b=b[1], **kwargs,
    )
    return without_marker(result)


class TestPath:
    async def test_finds_the_chain_across_relation_types(self, graph) -> None:
        """caller -CALLS-> target -INHERITS-> Thing."""
        result = await _path(graph, b=THING)
        assert result["found"] is True
        assert [h["relation"] for h in result["hops"]] == ["CALLS", "INHERITS"]
        assert "capped" not in result

    async def test_reaching_a_class_does_not_reach_each_of_its_methods(self, graph) -> None:
        """A call into a class is its constructor; stepping on from Thing into `run`
        made every method of every class a call reached look called."""
        assert (await _path(graph))["found"] is False

    async def test_a_call_into_a_class_reaches_its_constructor(self, graph) -> None:
        """`Thing()` is an edge to the class; the path to `Thing.__init__` is that call
        and the one step down into the constructor, though no other method is reached."""
        _add(graph, "k_init", "__init__", "method", parent="k_class")
        graph.edges.append({"_from": f"{BLOCKS}/k_class", "_to": f"{BLOCKS}/k_init",
                            "relationshipType": "CONTAINS"})
        result = await _path(graph, b=("src/b.py", "method:__init__"))
        assert result["found"] is True
        assert [h["relation"] for h in result["hops"]] == ["CALLS", "INHERITS", "CONTAINS"]
        assert result["hops"][-1]["to"]["qualified_name"] == "method:__init__"

    async def test_a_path_goes_on_down_through_nested_definitions(self, graph) -> None:
        """Out of `run` to its class, then down through a nested definition's own."""
        _add(graph, "k_inner", "Inner", "class", parent="k_class")
        _add(graph, "k_leaf", "leaf", "field", parent="k_inner")
        graph.edges += [
            {"_from": f"{BLOCKS}/k_class", "_to": f"{BLOCKS}/k_inner", "relationshipType": "DEFINES"},
            {"_from": f"{BLOCKS}/k_inner", "_to": f"{BLOCKS}/k_leaf", "relationshipType": "DEFINES"},
        ]
        result = await _path(graph, a=RUN, b=("src/b.py", "field:leaf"))
        assert result["found"] is True
        assert [h["relation"] for h in result["hops"]][-2:] == ["DEFINES", "DEFINES"]

    async def test_an_exhausted_search_is_a_miss_that_says_what_it_does_not_prove(self, graph) -> None:
        result = await _path(graph, b=PANEL)
        assert {k: v for k, v in result.items() if k != "note"} == {
            "found": False, "hops": [], "searched_hops": MAX_PATH_DEPTH}
        assert "not reached" in result["note"]


def _call(graph, src: str, dst: str) -> None:
    graph.edges.append({"_from": f"{BLOCKS}/{src}", "_to": f"{BLOCKS}/{dst}", "relationshipType": "CALLS"})


class TestDirectCallsFirst:
    async def test_a_chain_of_direct_calls_wins_over_a_shorter_one_through_other_relations(self, graph) -> None:
        """caller -CALLS-> target -INHERITS-> Thing is two hops, but a reader can check only calls line by
        line, so the three-call chain is the answer, with no note."""
        _add(graph, "k_m1", "m1", "function", parent="k_class")
        _add(graph, "k_m2", "m2", "function", parent="k_class")
        _call(graph, "k_caller", "k_m1")
        _call(graph, "k_m1", "k_m2")
        _call(graph, "k_m2", "k_class")
        result = await _path(graph, b=THING)
        assert [h["relation"] for h in result["hops"]] == ["CALLS", "CALLS", "CALLS"]
        assert "note" not in result

    async def test_a_chain_that_is_not_all_calls_says_so(self, graph) -> None:
        result = await _path(graph, b=THING)
        assert [h["relation"] for h in result["hops"]] == ["CALLS", "INHERITS"]
        assert f"No chain of direct calls within {path_mod.DEFAULT_MAX_DEPTH} hops" in result["note"]

    async def test_a_call_to_a_class_steps_into_its_constructor_as_a_call(self, graph) -> None:
        """`Thing()` runs `Thing.__init__`: a call chain, with the step marked as constructing."""
        _add(graph, "k_init", "__init__", "method", parent="k_class")
        graph.edges.append({"_from": f"{BLOCKS}/k_class", "_to": f"{BLOCKS}/k_init", "relationshipType": "CONTAINS"})
        _call(graph, "k_caller", "k_class")
        result = await _path(graph, b=("src/b.py", "method:__init__"))
        assert [h["relation"] for h in result["hops"]] == ["CALLS", "CONTAINS"]
        assert result["hops"][-1]["constructs"] is True
        assert "note" not in result

    async def test_calls_never_step_from_a_class_into_its_other_methods(self, graph) -> None:
        """Only the constructor is what a call into a class runs; `run` stays out of the call passes."""
        _call(graph, "k_caller", "k_class")
        assert (await _path(graph))["found"] is False


    async def test_a_start_class_reaches_through_its_own_constructor_as_a_call_chain(self, graph) -> None:
        """Constructing Thing runs __init__, which calls target: a call chain, with no mixed-path note."""
        _add(graph, "k_init", "__init__", "method", parent="k_class")
        graph.edges.append({"_from": f"{BLOCKS}/k_class", "_to": f"{BLOCKS}/k_init", "relationshipType": "DEFINES"})
        _call(graph, "k_init", "k_target")
        result = await _path(graph, a=THING, b=("src/b.py", "function:target"))
        assert [h["relation"] for h in result["hops"]] == ["DEFINES", "CALLS"]
        assert result["hops"][0]["constructs"] is True
        assert "note" not in result

    async def test_a_method_named_constructor_is_not_construction_in_python(self, graph) -> None:
        """`C()` in Python runs `__init__`; a method called `constructor` is only a method."""
        _add(graph, "k_ctor", "constructor", "method", parent="k_class")
        graph.blocks["k_ctor"]["language"] = "python"
        graph.edges.append({"_from": f"{BLOCKS}/k_class", "_to": f"{BLOCKS}/k_ctor", "relationshipType": "DEFINES"})
        _add(graph, "k_maker", "maker", "function", parent="")
        _call(graph, "k_maker", "k_class")
        _call(graph, "k_ctor", "k_target")
        result = await _path(graph, a=("src/b.py", "function:maker"), b=("src/b.py", "function:target"))
        assert result["found"] is False

    async def test_a_nested_init_in_a_function_is_not_construction(self, graph) -> None:
        _add(graph, "k_init", "__init__", "function", parent="k_target")
        graph.edges.append({"_from": f"{BLOCKS}/k_target", "_to": f"{BLOCKS}/k_init", "relationshipType": "DEFINES"})
        result = await _path(graph, b=("src/b.py", "function:__init__"))
        assert result["found"] is True
        assert [h["relation"] for h in result["hops"]] == ["CALLS", "DEFINES"]
        assert not any(h.get("constructs") for h in result["hops"])

    async def test_an_undirected_search_makes_no_claim_about_call_chains(self, graph) -> None:
        result = await _path(graph, b=THING, undirected=True)
        assert result["found"] is True
        assert "direct calls" not in result.get("note", "")

    async def test_a_capped_call_pass_stays_capped_and_softens_the_note(self, graph, monkeypatch) -> None:
        """The every-relation pass finding a path does not erase that a call pass dropped part of its frontier."""
        real = path_mod._bfs_edges

        async def capped_calls(*args, calls_mode: bool = False, **kwargs) -> tuple[list[dict] | None, bool]:
            if calls_mode:
                return None, True
            return await real(*args, calls_mode=calls_mode, **kwargs)

        monkeypatch.setattr(path_mod, "_bfs_edges", capped_calls)
        result = await _path(graph, b=THING)
        assert result["capped"] is True
        assert result["note"].startswith("The call-only search hit its traversal cap")


class TestDepth:
    async def test_max_depth_is_clamped_not_rejected(self) -> None:
        class Endless(FakeGraphProvider):
            calls = 0

            async def get_neighbors_for_nodes_by_relationship_types(
                self, node_keys, node_collection, relationship_types, direction,
                limit=5000, transaction=None, raise_on_error=False, after=None
            ) -> list[dict]:
                # A directed walk asks for outbound edges once per hop, plus inbound
                # containment while it climbs out of the start symbol; count the hops.
                if direction != "outbound":
                    return []
                self.calls += 1
                key = f"k_chain_{self.calls}"
                # A readable block, so the per-hop access check lets the walk go on.
                self.blocks[key] = {**self.blocks["k_caller"], "_key": key}
                return [{
                    "anchorKey": node_keys[0], "collection": BLOCKS,
                    "key": key, "direction": "outbound",
                    "relationshipType": "CALLS",
                }]

        graph = Endless()
        result = await _path(graph, max_depth=99)
        assert result["found"] is False and result["searched_hops"] == MAX_PATH_DEPTH
        # One query per hop, capped: three forward passes (calls, calls with dispatch, every relation)
        # and once more from the far end when the forward search finds nothing; plus the miss note's one outbound
        # BINDS probe (does the target implement a declaration in another language).
        assert graph.calls == 4 * MAX_PATH_DEPTH + 1

    async def test_a_depth_short_of_the_path_misses(self, graph) -> None:
        assert (await _path(graph, max_depth=2))["found"] is False


class TestFrontierCap:
    async def test_hitting_the_cap_is_reported_not_silent(self, graph, monkeypatch) -> None:
        monkeypatch.setattr(path_mod, "_FRONTIER_LIMIT", 1)
        # Two readable steps from the start: more than one row to keep.
        graph.edges.append({"_from": f"{BLOCKS}/k_caller", "_to": f"{BLOCKS}/k_client",
                            "relationshipType": "CALLS"})
        result = await _path(graph, b=PANEL)
        assert result["found"] is False
        assert result["capped"] is True
        assert "cap" in result["note"]


class TestUnprovenMiss:
    """An uncapped miss is no proof either: CALLS holds only calls whose receiver
    type is known, and agents read a bare `found: False` as "never reached"."""

    async def test_a_target_nothing_calls_says_every_call_to_it_is_unlinked(self, graph) -> None:
        note = (await _path(graph, b=PANEL))["note"]
        assert note.startswith("Nothing in the graph calls the second symbol")

    async def test_a_target_with_linked_callers_says_unlinked_calls_can_still_join(self, graph) -> None:
        graph.edges.append({"_from": f"{BLOCKS}/k_client", "_to": f"{BLOCKS}/k_panel",
                            "relationshipType": "CALLS"})
        note = (await _path(graph, b=PANEL))["note"]
        assert note.startswith("No chain of linked calls joins them")

    async def test_a_target_only_handed_over_as_a_value_says_so(self, graph) -> None:
        graph.edges.append({"_from": f"{BLOCKS}/k_client", "_to": f"{BLOCKS}/k_panel",
                            "relationshipType": "INDIRECT_CALL"})
        note = (await _path(graph, b=PANEL))["note"]
        assert note.startswith("Nothing in the graph calls the second symbol directly, but it is handed over")

    async def test_a_handover_from_a_file_the_caller_cannot_read_is_not_counted(self) -> None:
        graph = FakeGraphProvider(deny_records=["rec-d"])
        graph.edges.append({"_from": f"{BLOCKS}/k_client", "_to": f"{BLOCKS}/k_panel",
                            "relationshipType": "INDIRECT_CALL"})
        note = (await _path(graph, b=PANEL))["note"]
        assert note.startswith("Nothing in the graph calls the second symbol, so")

    async def test_unreadable_handovers_filling_the_scan_limit_leave_it_open(self, monkeypatch) -> None:
        """A scan spent on handovers the caller cannot read proves neither a handover nor its absence."""
        monkeypatch.setattr(path_mod, "_CALLER_PROBE", 2)
        monkeypatch.setattr(path_mod, "_CALLER_SCAN_LIMIT", 2)
        graph = FakeGraphProvider(deny_records=["rec-d"])
        for i in range(3):  # k_client's file, rec-d, is unreadable
            graph.blocks[f"k_hidden{i}"] = {**graph.blocks["k_client"], "_key": f"k_hidden{i}"}
            graph.edges.append({"_from": f"{BLOCKS}/k_hidden{i}", "_to": f"{BLOCKS}/k_panel",
                                "relationshipType": "INDIRECT_CALL"})
        note = (await _path(graph, b=PANEL))["note"]
        assert note.startswith("Nothing in the graph calls the second symbol directly, and the scan limit")

    async def test_a_caller_in_a_file_the_caller_cannot_read_is_not_counted(self) -> None:
        """"Something calls it" from a hidden file would reveal that the file calls it."""
        graph = FakeGraphProvider(deny_records=["rec-d"])
        graph.edges.append({"_from": f"{BLOCKS}/k_client", "_to": f"{BLOCKS}/k_panel",
                            "relationshipType": "CALLS"})
        note = (await _path(graph, b=PANEL))["note"]
        assert note.startswith("Nothing in the graph calls the second symbol")

    async def test_no_note_when_calls_were_not_searched_or_direction_ignored(self, graph) -> None:
        assert "note" not in await _path(graph, b=PANEL, edge_types=["INHERITS"])
        assert "note" not in await _path(graph, b=PANEL, undirected=True)


class TestAccessControl:
    async def test_a_missing_endpoint_and_a_denied_one_are_the_same_miss(self) -> None:
        """An error naming the symbol for a miss, next to `found: False` for a
        denial, would tell the caller which of the two it hit."""
        missing = await _path(FakeGraphProvider(), b=("src/b.py", "function:nope"))
        denied = await _path(FakeGraphProvider(deny_records=["rec-b"]))
        assert missing == denied == {"found": False, "hops": []}


@pytest.mark.asyncio
async def test_a_provider_failure_is_not_reported_as_no_path() -> None:
    """`found: False` reads as "no path exists"; a failed hop must surface instead."""
    from app.agents.actions.code_graph.path import _bfs_edges

    class _Broken:
        async def get_neighbors_for_nodes_by_relationship_types(self, **kwargs: object) -> list:
            raise RuntimeError("neo4j is down")

    with pytest.raises(RuntimeError, match="Failed to walk"):
        await _bfs_edges(_Broken(), "a", "b", max_depth=2, relations=["CALLS"])


class TestDirectedWalkAsksOnlyForEdgesItCanTake:
    """B2: a hub's thousands of callers were fetched and access-checked, then dropped."""

    async def test_inbound_edges_are_asked_for_only_containment_while_climbing(self) -> None:
        class Recording(FakeGraphProvider):
            asked: list[tuple[str, tuple[str, ...]]] = []

            async def get_neighbors_for_nodes_by_relationship_types(
                self, node_keys, node_collection, relationship_types, direction,
                limit=5000, transaction=None, raise_on_error=False, after=None
            ) -> list[dict]:
                self.asked.append((direction, tuple(relationship_types), limit))
                return []

        graph = Recording()
        await _path(graph)
        assert {d for d, _, _ in graph.asked} == {"outbound", "inbound"}
        inbound_calls = [(r, n) for d, r, n in graph.asked
                         if d == "inbound" and not set(r) <= set(STRUCTURAL_RELATIONS)]
        # The miss's note probes the target's callers, then (none found) its handovers, each bounded; the walk
        # asks for none.
        assert inbound_calls == [(("CALLS",), path_mod._CALLER_PROBE), (("INDIRECT_CALL",), path_mod._CALLER_PROBE)]


class TestCallsToFollow:
    """A path search that found nothing names the first symbol's calls and what each could run:
    the missing link is usually one of them, on a value whose type the graph could not tell."""

    @staticmethod
    def _tool() -> cg.CodeGraph:
        return cg.CodeGraph({"org_id": ORG, "user_id": USER,
                             "graph_provider": FakeGraphProvider(), "blob_store": object()})

    async def test_a_miss_lists_the_calls_and_their_definitions(self, monkeypatch) -> None:
        tool = self._tool()
        searched = []

        async def read(**_kwargs) -> dict:
            return {"code": "def handle(self, req):\n    if len(req):\n        self.loader.fetch(req)\n"
                            "        print(req)\n        return render(req)\n"}

        async def search(**kwargs) -> dict:
            searched.append(kwargs["pattern"])
            hits = {"fetch": [{"file_path": "src/l.py", "qualified_name": "method:Loader.fetch", "kind": "method"},
                              {"file_path": "src/c.py", "qualified_name": "method:Cache.fetch", "kind": "method"}],
                    "render": [{"file_path": "src/v.py", "qualified_name": "function:render", "kind": "function"}]}
            return {"matches": hits.get(kwargs["pattern"], [])}

        monkeypatch.setattr(cg, "read_code_impl", read)
        monkeypatch.setattr(cg, "search_code_impl", search)
        out = await tool._with_next_calls({"found": False}, "c1", None, "src/h.py", "method:H.handle",
                                          include_tests=False)
        assert searched == ["fetch", "render"], "builtins and the definition's own name are not leads"
        calls = out["calls_to_follow"]["calls"]
        assert calls[0] == {"call": "self.loader.fetch(req)",
                            "could_run": ["src/l.py::Loader.fetch", "src/c.py::Cache.fetch"]}
        assert calls[1]["could_run"] == ["src/v.py::render"]
        assert "untrusted" in out

    async def test_one_line_of_many_calls_stays_within_the_lookup_cap(self, monkeypatch) -> None:
        tool = self._tool()
        searched = []

        async def read(**_kwargs) -> dict:
            return {"code": "def h():\n    " + " + ".join(f"f{i}()" for i in range(20)) + "\n"}

        async def search(**kwargs) -> dict:
            searched.append(kwargs["pattern"])
            return {"matches": []}

        monkeypatch.setattr(cg, "read_code_impl", read)
        monkeypatch.setattr(cg, "search_code_impl", search)
        await tool._with_next_calls({"found": False}, "c1", None, "src/h.py", "function:h", include_tests=False)
        assert len(searched) == cg._NEXT_CALLS * 2

    async def test_same_named_non_callables_do_not_hide_the_definition(self, monkeypatch) -> None:
        tool = self._tool()

        async def read(**_kwargs) -> dict:
            return {"code": "def h(self):\n    return self.fetch()\n"}

        async def search(**kwargs) -> dict:
            assert kwargs["limit"] > cg._NEXT_CANDIDATES, "filter by kind before taking two"
            return {"matches": [{"file_path": "src/a.py", "qualified_name": "field:A.fetch", "kind": "field"},
                                {"file_path": "src/b.py", "qualified_name": "field:B.fetch", "kind": "field"},
                                {"file_path": "src/l.py", "qualified_name": "method:L.fetch", "kind": "method"}]}

        monkeypatch.setattr(cg, "read_code_impl", read)
        monkeypatch.setattr(cg, "search_code_impl", search)
        out = await tool._with_next_calls({"found": False}, "c1", None, "src/h.py", "method:H.h",
                                          include_tests=False)
        assert out["calls_to_follow"]["calls"][0]["could_run"] == ["src/l.py::L.fetch"]

    async def test_a_capped_search_adds_no_leads(self, monkeypatch) -> None:
        tool = self._tool()

        async def read(**_kwargs) -> dict:
            raise AssertionError("a capped search may have missed a linked chain; nothing to read")

        monkeypatch.setattr(cg, "read_code_impl", read)
        out = await tool._with_next_calls({"found": False, "capped": True}, "c1", None, "src/h.py",
                                          "method:H.handle", include_tests=False)
        assert "calls_to_follow" not in out

    async def test_the_miss_stands_when_the_source_cannot_be_read(self, monkeypatch) -> None:
        tool = self._tool()

        async def read(**_kwargs) -> dict:
            raise RuntimeError("blob store down")

        monkeypatch.setattr(cg, "read_code_impl", read)
        out = await tool._with_next_calls({"found": False}, "c1", None, "src/h.py", "method:H.handle",
                                          include_tests=False)
        assert out == {"found": False}
