"""CG13: impact, get_neighbour and the tool lists walk BINDS; a JNI implementation reaches the Java callers of its
`native` declaration through it, gated on the implementation's `binds:` mark (a plain function costs no lookup)."""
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
from app.agents.actions.code_graph.results import without_marker

from .conftest import BLOCKS, CONN, ORG, USER, QueryGraphProvider, _block

pytestmark = pytest.mark.asyncio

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


async def test_an_unmarked_function_is_never_looked_up_for_bindings() -> None:
    g = _graph(*JNI, marks=False)
    assert "src/Use.java" not in _files(await _impact(g))
    assert g.binds_lookups == []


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
