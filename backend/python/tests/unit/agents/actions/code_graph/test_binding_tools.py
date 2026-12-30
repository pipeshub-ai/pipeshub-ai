"""CG13: impact, get_neighbour and the tool lists walk BINDS; a JNI implementation reaches the Java callers of its
`native` declaration through it, gated on the implementation's `binds:` mark (a plain function costs no lookup)."""
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.code_graph.neighbours import (
    IMPACT_RELATIONS,
    get_neighbour_impl,
    impact_impl,
)
from app.agents.actions.code_graph.ops import (
    CODE_RELATIONS,
    CROSS_FILE_RELATIONS,
    HERITAGE_RELATIONS,
)
from app.agents.actions.code_graph.path import _explain_hop, find_symbol_path_impl
from app.agents.actions.code_graph.results import without_marker

from .conftest import BLOCKS, CONN, ORG, USER, QueryGraphProvider, _block

pytestmark = pytest.mark.asyncio
tb = sys.modules[__name__]  # SYMBOLS is patched per test

MARK = ["binds:jni:com.example.Calc.add"]
SYMBOLS = {
    "k_c": ("rec-c", "jni/calc.c", "function", "Java_com_example_Calc_add", MARK),
    "k_decl": ("rec-j", "src/Calc.java", "method", "Calc.add", ["declaration", "bound:jni:com.example.Calc.add"]),
    "k_twice": ("rec-u", "src/Use.java", "method", "Use.twice", None),
}


class Counting(QueryGraphProvider):
    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.binds_lookups: list[list[str]] = []

    async def get_neighbors_for_nodes_by_relationship_types(self, node_keys, node_collection, relationship_types,
                                                            direction, **kw) -> list[dict]:
        if set(relationship_types) <= {"OVERRIDES", "BINDS"}:  # the stepping-stone closure's lookups
            self.binds_lookups.append(sorted(node_keys))
        return await super().get_neighbors_for_nodes_by_relationship_types(
            node_keys, node_collection, relationship_types, direction, **kw)


def _graph(*edges, deny=(), marks=True) -> Counting:
    g = Counting(deny_records=deny)
    for key, (rid, path, kind, name, words) in SYMBOLS.items():
        block = _block(key, rid, path, key, name, kind)
        block.pop("filePath")
        block["language"] = {"c": "c", "cpp": "cpp", "java": "java", "py": "python", "pyi": "python"}[path.rpartition(".")[2]]
        if words and marks:
            block["modifiers"] = words
        g.blocks[key] = block
        g.code_files[rid] = path
        g.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-{rid}"}
    g.edges = [{"_from": f"{BLOCKS}/{a}", "_to": f"{BLOCKS}/{b}", "relationshipType": r, **extra}
               for a, b, r, *more in edges for extra in [more[0] if more else {}]]
    return g


JNI = (("k_c", "k_decl", "BINDS", {"binding": "jni"}), ("k_twice", "k_decl", "CALLS"))


async def _impact(g, path="jni/calc.c", name="function:Java_com_example_Calc_add") -> dict:
    return without_marker(await impact_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER,
                                            file_path=path, qualified_name=name))


def _files(out: dict) -> dict:
    return {f["file_path"]: f for f in out.get("impacted_files", [])}


def test_binds_is_walked_by_tools_but_is_not_heritage() -> None:
    assert "BINDS" in CROSS_FILE_RELATIONS and "BINDS" in CODE_RELATIONS and "BINDS" in IMPACT_RELATIONS
    assert "BINDS" not in HERITAGE_RELATIONS


async def test_impact_of_jni_impl_reaches_java_caller_one_hop_away_via_binding() -> None:
    files = _files(await _impact(_graph(*JNI)))
    assert files["src/Use.java"]["nearest_hop"] == 1 and "src/Calc.java" not in files  # the declaration is a stepping stone
    assert files["src/Use.java"]["via_binding"] == {"method:Use.twice": "src/Calc.java#method:Calc.add"}
    assert "via_override" not in files["src/Use.java"]


async def test_hidden_declaration_stops_the_walk() -> None:
    assert "src/Use.java" not in _files(await _impact(_graph(*JNI, deny=["rec-j"])))


async def test_an_unmarked_function_past_the_anchor_is_never_looked_up_for_bindings(monkeypatch) -> None:
    """A C/C++ anchor is looked up once (it may be a pybind11 target defined apart from its registration); an unmarked
    function a later hop reaches costs no lookup."""
    monkeypatch.setattr(tb, "SYMBOLS", {**SYMBOLS, "k_help": ("rec-h", "jni/helper.c", "function", "helper", None)})
    g = _graph(*JNI, ("k_c", "k_help", "CALLS"), marks=False)
    assert "src/Use.java" not in _files(await _impact(g, path="jni/helper.c", name="function:helper"))
    assert g.binds_lookups == [["k_help"]]


async def test_a_java_or_python_anchor_without_a_mark_is_not_looked_up_for_bindings(monkeypatch) -> None:
    monkeypatch.setattr(tb, "SYMBOLS", {**SYMBOLS, "k_py": ("rec-p", "pkg/run.py", "function", "run", None)})
    g = _graph(*JNI)
    await _impact(g, path="pkg/run.py", name="function:run")
    assert g.binds_lookups == []


async def test_impact_of_a_target_defined_apart_from_its_registration_reaches_the_stubs_callers(monkeypatch) -> None:
    """bind.cpp registers `add`, impl.cpp defines it (no `binds:` word), example.pyi declares it, run.py calls it."""
    monkeypatch.setattr(tb, "SYMBOLS", {
        "k_impl": ("rec-i", "src/impl.cpp", "function", "add", None),
        "k_stub": ("rec-s", "example.pyi", "function", "add", ["bound:py:example.add"]),
        "k_run": ("rec-r", "pkg/run.py", "function", "run", None),
    })
    g = _graph(("k_impl", "k_stub", "BINDS", {"binding": "py"}), ("k_run", "k_stub", "CALLS"))
    files = _files(await _impact(g, path="src/impl.cpp", name="function:add"))
    assert files["pkg/run.py"]["via_binding"] == {"function:run": "example.pyi#function:add"}


async def test_impact_of_the_java_declaration_reaches_its_c_implementation() -> None:
    files = _files(await _impact(_graph(*JNI), path="src/Calc.java", name="method:Calc.add"))
    assert "jni/calc.c" in files


async def test_neighbour_rows_carry_the_binding_kind() -> None:
    out = await get_neighbour_impl(graph_provider=_graph(*JNI), connector_id=CONN, org_id=ORG, user_id=USER,
                                   file_path="src/Calc.java", qualified_name="method:Calc.add", direction="inbound")
    rows = {n["qualified_name"]: n for n in out["neighbors"]}
    assert rows["function:Java_com_example_Calc_add"]["relation"] == "BINDS"
    assert rows["function:Java_com_example_Calc_add"]["binding"] == "jni"
    assert "binding" not in rows["method:Use.twice"]


async def test_a_jni_impl_reached_at_hop_one_still_steps_to_the_java_callers(monkeypatch) -> None:
    symbols = {**tb.SYMBOLS, "k_help": ("rec-h", "jni/helper.c", "function", "helper", None)}
    monkeypatch.setattr(tb, "SYMBOLS", symbols)
    g = _graph(*tb.JNI, ("k_c", "k_help", "CALLS"))
    files = _files(await _impact(g, path="jni/helper.c", name="function:helper"))
    assert "src/Use.java" in files and files["src/Use.java"]["via_binding"]


async def test_a_sibling_overload_impl_is_not_a_dependent(monkeypatch) -> None:
    symbols = {**tb.SYMBOLS, "k_c2": ("rec-c2", "jni/calc2.c", "function", "Java_com_example_Calc_add__JJ", tb.MARK)}
    monkeypatch.setattr(tb, "SYMBOLS", symbols)
    g = _graph(*tb.JNI, ("k_c2", "k_decl", "BINDS", {"binding": "jni"}))
    files = _files(await _impact(g))
    assert "jni/calc2.c" not in files


async def _path(g, a, b, **kw) -> dict:
    return await find_symbol_path_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER, file_path_a=a[0],
                                       qualified_name_a=a[1], file_path_b=b[0], qualified_name_b=b[1], **kw)


TWICE, IMPL = ("src/Use.java", "method:Use.twice"), ("jni/calc.c", "function:Java_com_example_Calc_add")


async def test_a_directed_path_crosses_from_a_native_declaration_to_its_c_implementation() -> None:
    """QA issue 3: a call to the declaration runs the implementation, as a call to a base runs an override."""
    out = await _path(_graph(*JNI), TWICE, IMPL)
    assert out["found"] is True and "reversed" not in out
    hop, = out["hops"]
    assert (hop["relation"], hop["via"]) == ("CALLS", "implementation")
    assert hop["explain"] == ("method:Use.twice calls method:Calc.add, implemented across languages (inferred binding) by "
                              "function:Java_com_example_Calc_add")


async def test_a_directed_path_crosses_from_a_stub_to_its_cpp_implementation(monkeypatch) -> None:
    monkeypatch.setattr(tb, "SYMBOLS", {
        "k_impl": ("rec-i", "src/impl.cpp", "function", "dot", None),
        "k_stub": ("rec-s", "geom/_geom.pyi", "function", "dot", ["bound:py:_geom.dot"]),
        "k_run": ("rec-r", "geom/api.py", "function", "similarity", None),
    })
    g = _graph(("k_impl", "k_stub", "BINDS", {"binding": "py"}), ("k_run", "k_stub", "CALLS"))
    out = await _path(g, ("geom/api.py", "function:similarity"), ("src/impl.cpp", "function:dot"))
    assert out["found"] is True and "reversed" not in out and [h["to"]["qualified_name"] for h in out["hops"]] == ["function:dot"]


async def test_a_hidden_implementation_is_no_path() -> None:
    out = await _path(_graph(*JNI, deny=["rec-c"]), TWICE, IMPL)
    assert out["found"] is False


async def test_the_miss_note_names_the_binding_when_the_target_implements_a_declaration(monkeypatch) -> None:
    monkeypatch.setattr(tb, "SYMBOLS", {**SYMBOLS, "k_other": ("rec-o", "src/Other.java", "method", "Other.run", None)})
    out = await _path(_graph(*JNI), ("src/Other.java", "method:Other.run"), IMPL)
    assert out["found"] is False
    assert "implements a declaration in another language (BINDS" in out["note"]
    assert "Nothing in the graph calls the second symbol, so" not in out["note"]


async def test_the_miss_note_without_a_binding_is_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(tb, "SYMBOLS", {**SYMBOLS, "k_other": ("rec-o", "src/Other.java", "method", "Other.run", None)})
    out = await _path(_graph(("k_twice", "k_decl", "CALLS")), ("src/Other.java", "method:Other.run"), IMPL)
    assert out["note"].startswith("Nothing in the graph calls the second symbol, so")


def test_a_call_across_language_families_says_inferred_binding() -> None:
    src = {"qualifiedName": "function:run", "language": "python"}
    dst = {"qualifiedName": "function:add", "language": "cpp"}
    assert "across languages (inferred binding)" in _explain_hop(src, dst, {"relation": "CALLS", "direction": "outbound"})
    assert "across" not in _explain_hop(src, {**dst, "language": "python"}, {"relation": "CALLS", "direction": "outbound"})


@pytest.mark.parametrize("collection", ["nodeRelations", "recordLinks"])
async def test_relation_enum_schemas_go_through_their_guard(collection) -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger = MagicMock()
    provider.http_client = MagicMock(record_guard=None, apps_guard=None, record_group_guard=None,
                                     update_collection_schema=AsyncMock(return_value=True))
    guard = MagicMock(ensure_wide=AsyncMock(return_value=True), is_wide=AsyncMock(return_value=True))
    provider._skill_schema_guards = {}
    provider._typed_schema_guards = {}
    provider._edge_schema_guards = {collection: guard}
    assert await provider._apply_schema(collection, {"rule": {}}) is True
    guard.ensure_wide.assert_awaited_once_with("startup")
    provider.http_client.update_collection_schema.assert_not_awaited()


async def test_a_caller_of_the_interface_a_native_method_implements_is_reached_via_binding(monkeypatch) -> None:
    """C impl -BINDS-> Calc.add -OVERRIDES-> Api.add <-CALLS- Client.run: the binding qualifier holds past the override."""
    monkeypatch.setattr(tb, "SYMBOLS", {**SYMBOLS, "k_api": ("rec-a", "src/Api.java", "method", "Api.add", None),
                                        "k_run": ("rec-r", "src/Client.java", "method", "Client.run", None)})
    g = _graph(*JNI, ("k_decl", "k_api", "OVERRIDES"), ("k_run", "k_api", "CALLS"))
    files = _files(await _impact(g))
    assert files["src/Client.java"]["via_binding"] == {"method:Client.run": "src/Api.java#method:Api.add"}
    assert "via_override" not in files["src/Client.java"]


async def test_a_direct_call_linked_across_languages_keeps_its_binding_in_impact(monkeypatch) -> None:
    """run.py's call linked straight to the C++ implementation by a pybind11 binding: inferred, and the file says so."""
    monkeypatch.setattr(tb, "SYMBOLS", {"k_impl": ("rec-i", "src/impl.cpp", "function", "add", None),
                                        "k_run": ("rec-r", "pkg/run.py", "function", "run", None)})
    files = _files(await _impact(_graph(("k_run", "k_impl", "CALLS", {"binding": "py"})), path="src/impl.cpp",
                                 name="function:add"))
    assert files["pkg/run.py"]["binding"] == {"function:run": "py"}


def test_a_file_reached_from_two_changes_keeps_every_binding_reason() -> None:
    from app.agents.actions.code_graph.diff_impact import _merge
    merged = _merge([[{"file_path": "a.py", "symbols": ["function:x"], "nearest_hop": 1}],
                     [{"file_path": "a.py", "symbols": ["function:y"], "nearest_hop": 2, "binding": {"function:y": "py"},
                       "via_binding": {"function:y": "m.pyi#function:y"}}]])
    assert merged[0]["binding"] == {"function:y": "py"}
    assert merged[0]["via_binding"] == {"function:y": "m.pyi#function:y"}
