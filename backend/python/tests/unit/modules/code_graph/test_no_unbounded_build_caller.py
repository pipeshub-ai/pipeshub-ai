"""No product code may run the resident (whole-repo-in-memory) edge build (G-43).

``edge_builder.build_code_graph_edges`` holds every block of a repo in one process and has no size guard any more; it
stays as the oracle the tests compare the bounded build to. Every product caller goes through
``bounded_build.build_repo_edges``, which admits on measured memory and disk. This test reads the whole ``app/`` tree and
fails when anything but the oracle's own module names the resident build.
"""
import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[4] / "app"
RESIDENT = "build_code_graph_edges"
ALLOWED = {APP / "modules" / "code_graph" / "edge_builder.py"}     # defines it (and `__all__`)


def _names_the_resident_build(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(a.name == RESIDENT for a in node.names):
            lines.append(node.lineno)
        elif isinstance(node, ast.Name) and node.id == RESIDENT:
            lines.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == RESIDENT:
            lines.append(node.lineno)
    return lines


def test_only_the_oracle_module_names_the_resident_build() -> None:
    offenders = {}
    for path in APP.rglob("*.py"):
        if path in ALLOWED:
            continue
        found = _names_the_resident_build(ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path)))
        if found:
            offenders[str(path.relative_to(APP))] = found
    assert not offenders, f"these files use the resident build, which is unbounded: {offenders}"


def test_the_runner_and_the_operator_script_use_the_bounded_build() -> None:
    for relative in ("modules/code_graph/edge_build_runner.py", "scripts/build_code_graph_edges.py"):
        text = (APP / relative).read_text()
        assert "build_repo_edges" in text, relative


def test_the_checker_catches_a_new_caller() -> None:
    assert _names_the_resident_build(ast.parse("from app.modules.code_graph.edge_builder import build_code_graph_edges"))
    assert _names_the_resident_build(ast.parse("x = edge_builder.build_code_graph_edges(g)"))
    assert not _names_the_resident_build(ast.parse("from app.modules.code_graph.bounded_build import build_repo_edges"))
