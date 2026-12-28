"""``@inject`` belongs only on a function with a ``Provide[...]`` parameter.

On any other function dependency_injector does nothing but warn, once per function, when the module is
imported, and every service that loads the module then logs those warnings at start.
"""

import ast
from pathlib import Path

import app

_APP = Path(app.__file__).parent


def _injected_functions(source: str) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(isinstance(d, ast.Name) and d.id == "inject" for d in node.decorator_list)
    ]


def _has_provide_parameter(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(isinstance(node, ast.Name) and node.id == "Provide" for node in ast.walk(fn.args))


def test_every_injected_function_has_a_provide_parameter() -> None:
    checked = 0
    redundant: list[str] = []
    for path in sorted(_APP.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "@inject" not in source:
            continue
        for fn in _injected_functions(source):
            checked += 1
            if not _has_provide_parameter(fn):
                redundant.append(f"{path.relative_to(_APP)}: {fn.name}")

    assert checked, "no @inject function was found, so nothing was checked"
    assert redundant == [], "remove @inject from these functions: none of their parameters uses Provide[...]"
