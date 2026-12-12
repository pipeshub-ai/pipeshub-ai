"""No product code may run the resident (whole-repo-in-memory) edge build unguarded.

``edge_builder.build_code_graph_edges`` holds every block of a repo in one process. It is the fast path for a repo whose
working set fits the reservation, and the oracle the tests compare the bounded build to. Every product caller goes
through ``bounded_build.build_repo_edges``, which admits on measured memory and disk, runs the resident build only when
the estimate fits, and watches it while it loads (``guard``). This test reads the whole ``app/`` tree and fails when
anything but those two modules names the resident build, or when ``bounded_build`` calls it without a guard.
"""
import ast

from tests.support.app_tree import APP, may_contain_name, sources

RESIDENT = "build_code_graph_edges"
ALLOWED = {APP / "modules" / "code_graph" / "edge_builder.py",      # defines it (and `__all__`)
           APP / "modules" / "code_graph" / "bounded_build.py"}      # the one caller: admitted and guarded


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
    for path, text in sources():              # the tree is read once per process, and only a file that can name it is parsed
        if path in ALLOWED or not may_contain_name(text, RESIDENT):
            continue
        found = _names_the_resident_build(ast.parse(text, filename=str(path)))
        if found:
            offenders[str(path.relative_to(APP))] = found
    assert not offenders, f"these files use the resident build, which is unbounded: {offenders}"


def test_the_only_caller_runs_it_guarded_and_only_when_the_estimate_fits() -> None:
    tree = ast.parse((APP / "modules" / "code_graph" / "bounded_build.py").read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == RESIDENT]
    assert len(calls) == 1 and "guard" in {k.arg for k in calls[0].keywords}, "the resident build must be called once, with a guard"
    guarded_by_estimate = [n for n in ast.walk(tree) if isinstance(n, ast.If) and calls[0] in list(ast.walk(n))
                           and "needed" in ast.unparse(n.test) and "reservation" in ast.unparse(n.test)]
    assert guarded_by_estimate, "the resident build must sit under `if needed <= reservation`"


def test_the_runner_and_the_operator_script_use_the_bounded_build() -> None:
    for relative in ("modules/code_graph/edge_build_runner.py", "scripts/build_code_graph_edges.py"):
        text = (APP / relative).read_text()
        assert "build_repo_edges" in text, relative


def test_the_checker_catches_a_new_caller() -> None:
    assert _names_the_resident_build(ast.parse("from app.modules.code_graph.edge_builder import build_code_graph_edges"))
    assert _names_the_resident_build(ast.parse("x = edge_builder.build_code_graph_edges(g)"))
    assert not _names_the_resident_build(ast.parse("from app.modules.code_graph.bounded_build import build_repo_edges"))
