"""CG13's binding repo and checks, shared by the Neo4j/ArangoDB and the PostgreSQL real-store tests."""
from __future__ import annotations

from typing import Any

BINDING_FILES = {
    "src/com/example/Calc.java": (
        "package com.example;\nclass Calc {\n  native int add(int a, int b);\n"
        "  int twice(int x) { return add(x, x); }\n}\n"
    ),
    "jni/calc.c": "int Java_com_example_Calc_add(void *env, void *self, int a, int b) { return a + b; }\n",
    "src/ext.cpp": (
        "int mul(int a, int b) { return a * b; }\n"
        "PYBIND11_MODULE(example, m) {\n  m.def(\"mul\", &mul);\n}\n"
    ),
    "pkg/run.py": "import example\n\n\ndef run():\n    return example.mul(1, 2)\n",
}


async def neighbours(graph: Any, key: str, relation: str, direction: str) -> dict[str, dict]:  # noqa: ANN401
    rows = await graph.get_neighbors_for_nodes_by_relationship_types(
        node_keys=[key], node_collection="blocks", relationship_types=[relation], direction=direction,
        raise_on_error=True)
    return {r["key"]: r for r in rows}


async def assert_binding_edges_round_trip(graph: Any, block: Any) -> None:  # noqa: ANN401
    """BINDS impl -> declaration and a binding CALLS come back both ways, INFERRED and with their kind."""
    impl, decl = block("jni/calc.c", "function:Java_com_example_Calc_add"), block("src/com/example/Calc.java", "method:Calc.add")
    out = await neighbours(graph, impl, "BINDS", "outbound")
    assert set(out) == {decl}
    assert (out[decl]["confidence"], out[decl]["binding"]) == ("INFERRED", "jni")
    assert set(await neighbours(graph, decl, "BINDS", "inbound")) == {impl}
    run, mul = block("pkg/run.py", "function:run"), block("src/ext.cpp", "function:mul")
    calls = await neighbours(graph, run, "CALLS", "outbound")
    assert (calls[mul]["confidence"], calls[mul]["binding"]) == ("INFERRED", "py")
    assert run in await neighbours(graph, mul, "CALLS", "inbound")
