"""The scan behind every reference to a paid entry point in the import closure of the pod's entry modules.

A scan of ``from ... import`` lines in three directories missed six bypasses (a module alias,
``import module``, ``importlib``, the library's own helpers, a re-export, a reference in a directory that was not scanned). This
one walks **references**: every ``ast.Name`` and ``ast.Attribute`` that spells a paid entry point, every ``import`` of a paid
module and every string handed to ``importlib``, in **every module of the closure** of the entry modules, however they are
imported (a module-level import, a function-local import, a ``from package import module``).

Each reference is attributed to the function it sits in (``module:qualname``, or ``module:<module>`` at module level). It is
allowed when that function is one the site registry names, or when it is on the baseline (``parsing_paid_references_baseline.json``)
that only shrinks. A new reference anywhere in the closure fails until it moves behind ``PaidCalls``.
"""

from __future__ import annotations

import ast
import functools
from dataclasses import dataclass
from pathlib import Path

from tests.support.app_tree import may_contain_name

BACKEND = Path(__file__).resolve().parents[4]
APP = BACKEND / "app"

#: The pod's entry modules: the parsing service, the Docling service and the worker process the parse pool starts.
ENTRY_MODULES = ("app.parsing_main", "app.docling_main", "app.modules.parsers.parse_worker")

#: Names a paid call can start from, wherever they are imported or accessed.
PAID_NAMES = frozenset({
    "get_llm_for_role", "get_llm", "get_vision_llm", "get_llm_gateway", "cached_model_call", "invoke_with_structured_output_and_reflection",
    "resolve_configured_ocr", "_call_llm_for_markdown",
})
#: Modules that are a paid entry point by themselves.
PAID_MODULES = ("app.modules.ocr.vlm", "azure.ai.documentintelligence", "azure.ai.formrecognizer")
MODULE_LEVEL = "<module>"


@dataclass(frozen=True)
class Reference:
    module: str
    scope: str
    name: str
    #: An import statement names the paid entry point; it runs nothing. Every other reference (a call, an attribute, a
    #: string handed to ``getattr``) can run it, at module level as much as in a function.
    is_import: bool = False

    @property
    def where(self) -> str:
        return f"{self.module}:{self.scope}"


def module_file(module: str) -> Path | None:
    relative = Path(*module.split("."))
    package = BACKEND / relative / "__init__.py"
    if package.exists():
        return package
    flat = (BACKEND / relative).with_suffix(".py")
    return flat if flat.exists() else None


def _resolve_from(node: ast.ImportFrom, package: str) -> str:
    """The absolute module an ``ImportFrom`` reads from; ``package`` is the importing module's package."""
    base = node.module or ""
    if node.level:
        parts = package.split(".")
        parts = parts[: len(parts) - node.level + 1]
        base = ".".join([*parts, *([node.module] if node.module else [])])
    return base


def _dynamic_import_target(node: ast.AST) -> str | None:
    """The literal module name of an ``importlib.import_module`` or ``__import__`` call, else None."""
    if not isinstance(node, ast.Call) or not node.args:
        return None
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
    first = node.args[0]
    if name in ("import_module", "__import__") and isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def closure(entries: tuple[str, ...] = ENTRY_MODULES) -> dict[str, Path]:
    """Every ``app`` module reachable from ``entries`` through any import statement (and each module's parent packages)."""
    seen: dict[str, Path] = {}
    stack = list(entries)
    while stack:
        module = stack.pop()
        if module in seen:
            continue
        path = module_file(module)
        if path is None:
            continue
        seen[module] = path
        stack.extend(_facts(path, module).imports)
        parts = module.split(".")
        stack.extend(".".join(parts[:k]) for k in range(1, len(parts)))
    return seen


def _aliases(tree: ast.AST, paid_names: frozenset[str]) -> dict[str, str]:
    """Other names a module gives a paid name: ``from m import get_llm_gateway as g`` and ``g = get_llm_gateway``. A use of
    ``g`` in a function is that function's reference to the paid name, not only the module-level import's."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            found.update({a.asname: a.name for a in node.names if a.asname and a.name in paid_names})
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) and node.value.id in paid_names:
            found.update({t.id: node.value.id for t in node.targets if isinstance(t, ast.Name)})
    return found


class _Scan(ast.NodeVisitor):
    def __init__(
        self, module: str, paid_names: frozenset[str], aliases: dict[str, str] | None = None, *, is_package: bool = False,
    ) -> None:
        self.module = module
        self.package = module if is_package else module.rpartition(".")[0]
        self.names = paid_names
        self.aliases = aliases or {}
        self.stack: list[str] = []
        self.found: list[Reference] = []
        #: Every ``app`` module this one imports, however and wherever: the closure's edges, from the same pass.
        self.imports: set[str] = set()

    def _note(self, name: str, *, is_import: bool = False) -> None:
        self.found.append(Reference(self.module, ".".join(self.stack) or MODULE_LEVEL, name, is_import))

    def _scoped(self, name: str, body: list[ast.stmt], *outside: ast.AST | None) -> None:
        # Decorators, defaults, annotations and class bases run when the ``def`` or ``class`` statement does, in the
        # enclosing scope: a paid call in a default runs at import, outside every site, though it sits on the site's line.
        for node in outside:
            if node is not None:
                self.visit(node)
        self.stack.append(name)
        for statement in body:
            self.visit(statement)
        self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._scoped(
            node.name, node.body, *node.decorator_list, node.args, node.returns, *getattr(node, "type_params", ()),
        )

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scoped(
            node.name, node.body, *node.decorator_list, *node.bases, *node.keywords, *getattr(node, "type_params", ()),
        )

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in self.names:
            self._note(node.id)
        elif node.id in self.aliases:
            self._note(self.aliases[node.id])

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in self.names:
            self._note(node.attr)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if (target := _dynamic_import_target(node)) is not None and target.startswith("app"):
            # ``importlib.import_module("app.x")`` / ``__import__("app.x")``: the helper it loads is in the closure too.
            self.imports.add(target)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        resolved = _resolve_from(node, self.package)
        if resolved.startswith("app"):
            self.imports.add(resolved)
            self.imports.update(f"{resolved}.{alias.name}" for alias in node.names)
        base = node.module or ""
        if any(base == m or base.startswith(m + ".") for m in PAID_MODULES):
            self._note(base, is_import=True)
        for alias in node.names:
            if alias.name in self.names:
                self._note(alias.name, is_import=True)
            if any(f"{base}.{alias.name}" == m for m in PAID_MODULES):
                self._note(f"{base}.{alias.name}", is_import=True)

    def visit_Import(self, node: ast.Import) -> None:
        self.imports.update(alias.name for alias in node.names if alias.name.startswith("app"))
        for alias in node.names:
            if any(alias.name == m or alias.name.startswith(m + ".") for m in PAID_MODULES):
                self._note(alias.name, is_import=True)

    def visit_Constant(self, node: ast.Constant) -> None:
        # ``importlib.import_module("app.modules.ocr.vlm")`` and ``__import__`` name a module as a string.
        if isinstance(node.value, str) and any(node.value == m or node.value.startswith(m + ".") for m in PAID_MODULES):
            self._note(node.value)
        if isinstance(node.value, str) and node.value in self.names:
            self._note(node.value)         # ``getattr(module, "get_llm_for_role")``


@dataclass(frozen=True)
class _Facts:
    imports: frozenset[str]
    references: tuple[Reference, ...]


def _read(source: str, module: str, paid_names: frozenset[str], *, is_package: bool = False) -> _Facts:
    """A module's imports and references, from one parse and one walk. An alias is only ever another name for a paid name,
    which is an identifier, so a module that cannot contain one is not walked for aliases."""
    tree = ast.parse(source)
    aliases = _aliases(tree, paid_names) if may_contain_name(source, *paid_names) else {}
    scan = _Scan(module, paid_names, aliases, is_package=is_package)
    scan.visit(tree)
    return _Facts(frozenset(scan.imports), tuple(scan.found))


def references(source: str, module: str, paid_names: frozenset[str] = PAID_NAMES) -> list[Reference]:
    return list(_read(source, module, paid_names).references)


@functools.cache
def _facts(path: Path, module: str) -> _Facts:
    """``_read`` of a module's file, kept per process: the closure is about 2,800 modules and 55 MiB, and the closure and the
    scan of it would otherwise read each twice. Neither the text nor the tree is kept (tests/support/app_tree.py)."""
    return _read(path.read_text(), module, PAID_NAMES, is_package=path.name == "__init__.py")


def scan_closure(entries: tuple[str, ...] = ENTRY_MODULES) -> list[Reference]:
    found: list[Reference] = []
    for module, path in sorted(closure(entries).items()):
        found.extend(_facts(path, module).references)
    return found
