"""Every ``from ... import name`` in ``app/`` that means a module of ``app`` names something that is there. An import inside a function fails only when
it runs, and one at the top of a module only when that module is loaded, so a function that moved can leave a caller behind.
Read from the source: nothing is imported."""
from __future__ import annotations

import ast
import functools
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).parents[2]
#: Imports that name nothing already. An entry goes when its import is put right; none is added.
KNOWN = {
    "app/connectors/core/base/token_service/token_service.py: app.connectors.core.interfaces.connector.iconnector_config",
    "app/modules/agents/capability_summary.py: app.modules.agents.qna.tool_system.get_agent_tools_with_schemas",
    "app/modules/agents/context/tool_descriptions.py: app.modules.agents.qna.tool_system._requires_sanitized_tool_names",
    "app/modules/agents/context/tool_descriptions.py: app.modules.agents.qna.tool_system.get_agent_tools_with_schemas",
    "app/services/resource_governor/container_link.py: app.services.resource_governor.models.FeedbackWindow",
    "app/sources/external/azure/example.py: app.sources.client.azure.azure_blob.AzureBlobAccountKeyConfig",
    "app/sources/external/freshdesk/example.py: app.sources.external.freshdesk.freshdesk.FreshDeskDataSource",
    "app/sources/external/workday/example.py: app.sources.client.workday.WorkdayClient",
    "app/sources/external/workday/example.py: app.sources.client.workday.WorkdayConfig",
    "app/sources/external/workday/workday.py: app.sources.client.workday.WorkdayClient",
    "app/sources/external/workday/workday.py: app.sources.client.workday.WorkdayResponse",
}
_BLOCKS = (ast.If, ast.Try, ast.With, ast.For)
_ASSIGNS = (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.With)


@functools.cache
def module(name: str, root: Path = ROOT) -> Path | None:
    """The file of a module, the directory of a package without one, or None."""
    path = root.joinpath(*name.split("."))
    return next((p for p in (path.with_suffix(".py"), path / "__init__.py", path) if p.exists()), None)


@functools.cache
def names(path: Path) -> frozenset[str]:
    """What the module defines at its top level; ``*`` when it may define anything."""
    found: set[str] = set()

    def add(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found.add("*" if node.name == "__getattr__" else node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                found.update((a.asname or a.name).split(".")[0] for a in node.names)
            elif isinstance(node, _ASSIGNS):
                found.update(n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
            if isinstance(node, _BLOCKS):
                for part in ("body", "orelse", "finalbody"):
                    add(getattr(node, part, []))
                for handler in getattr(node, "handlers", []):
                    add(handler.body)

    if path.is_file():
        add(ast.parse(path.read_text(encoding="utf-8-sig")).body)
    return frozenset(found)


def imports(body: list[ast.AST]) -> Iterator[ast.ImportFrom]:
    """Every ``from`` import under these statements. Only statements are walked: an expression holds no import."""
    for node in body:
        if isinstance(node, ast.ImportFrom):
            yield node
        for part in ("body", "orelse", "finalbody", "handlers", "cases"):
            yield from imports(getattr(node, part, []))


def unresolved(source: str, root: Path = ROOT, package: str = "app") -> set[str]:
    """The names ``source``, a module of ``package``, imports from ``app`` that are not there."""
    out = set()
    for node in imports(ast.parse(source).body):
        above = package.split(".")[:len(package.split(".")) - node.level + 1] if node.level else []
        target = ".".join([*above, *([node.module] if node.module else [])])
        if target.split(".")[0] != "app":
            continue
        path = module(target, root)
        if path is None:
            out.add(target)
            continue
        out |= {f"{target}.{a.name}" for a in node.names
                if a.name != "*" and not {a.name, "*"} & names(path) and module(f"{target}.{a.name}", root) is None}
    return out


@pytest.mark.timeout(180)     # it reads every module of the app
def test_every_name_app_imports_from_app_is_there() -> None:
    found = set()
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8-sig")
        if "from app" in text or "from ." in text:
            package = ".".join(path.relative_to(ROOT).parent.parts)
            found |= {f"{path.relative_to(ROOT).as_posix()}: {name}" for name in unresolved(text, package=package)}
    assert not found - KNOWN, "imports something that is not there"
    assert not KNOWN - found, "drop from KNOWN"


def test_a_name_that_moved_away_is_seen(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app/a.py").write_text("def here(): ...\nif True:\n    x = 1\n")
    (tmp_path / "app/lazy.py").write_text("def __getattr__(name): ...\n")
    source = "def f():\n    try: pass\n    except Exception:\n        from app.a import gone, here, x\nfrom app.lazy import any_name\nfrom app import a\nfrom app.b import y\n"
    assert unresolved(source, tmp_path) == {"app.a.gone", "app.b"}


def test_a_relative_import_is_followed(tmp_path: Path) -> None:
    (tmp_path / "app/sub").mkdir(parents=True)
    (tmp_path / "app/a.py").write_text("here = 1\n")
    source = "from . import near\nfrom .near import x\nfrom ..a import gone, here\nfrom .. import a\n"
    (tmp_path / "app/sub/near.py").write_text("x = 1\n")
    assert unresolved(source, tmp_path, "app.sub") == {"app.a.gone"}
