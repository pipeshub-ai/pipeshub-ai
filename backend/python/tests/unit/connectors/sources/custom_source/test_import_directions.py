"""Who may import whom inside the custom source package. A new module, or a new arrow, is a change of design.

The source is read, not imported, so an import inside a function or under ``TYPE_CHECKING`` counts like any other.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[5] / "app"
ROOT = APP / "connectors/sources/custom_source"
PACKAGE = "app.connectors.sources.custom_source"
ROWS = "app.services.graph_db.ingest_rows"
# The other row store: what waits, and the doors.
PUSH_ROWS = "app.services.graph_db.push_rows"

WRITER_PARTS = {"model", "rules", "ingest_rows", "graph_writes", "people", "content", "background"}
BELOW_THE_ROUTES = WRITER_PARTS | {
    "writer",
    "contract",
    "entries",
    "problems",
    "access_job",
    "sweep",
    "move_job",
    "places",
    "credentials",
}
# module -> what it may use of the others. "ingest_rows" is the store interface under services/graph_db.
# `rules` is pure and sits below everything but `model`: whoever compares an address or a list asks it.
MAY_USE: dict[str, set[str]] = {
    "watch": set(),
    "watch_task": {"watch", "ingest_rows"},
    "busiest": set(),
    "busy": set(),  # how long a request waits for a row
    "__init__": set(),
    "model": set(),
    "rules": {"model"},
    "graph_writes": {"model", "ingest_rows"},
    "people": {"model", "rules", "doors", "push_addresses", "push_rows"},
    # What waits to be indexed again, taken out of reading before access may change.
    "old_text": {"ingest_rows"},
    "doors": {"model", "push_addresses", "ingest_rows", "push_rows", "old_text"},
    "push_addresses": set(),
    "held": {"doors", "push_rows"},
    # Its answers and refusals are the writer's; the writer knows it only as the ``ContentStore`` protocol.
    "content": {"model", "rules", "contract", "ingest_rows", "writer", "upload_storage", "busy"},
    "background": {"model"},
    "writer": (WRITER_PARTS - {"content"}) | {"attributes"} | {"watch", "busy", "old_text"},
    "contract": {"model"},
    "problems": {"model", "rules", "contract", "ingest_rows", "graph_writes", "push_rows"},
    "entries": {"model", "contract"},
    "access_job": WRITER_PARTS | {"writer"},
    "sweep": {"model", "rules", "ingest_rows", "graph_writes", "writer", "background"},
    "move_job": {"model", "rules", "ingest_rows", "graph_writes", "background"},
    "places": {"contract"},
    # The client of the storage service, and serving a stored body: both know nothing of the package.
    "upload_storage": set(),
    "stream": set(),
    "credentials": {"model", "busy"},
    "attributes": {"contract"},
    "router": BELOW_THE_ROUTES | {"entrance", "upload_routes", "attributes", "upload_storage"} | {"watch"},
    "upload_routes": {"model", "contract", "content", "entries", "places"},
    "entrance": {"model", "contract", "entries", "places"},
    "admin_router": BELOW_THE_ROUTES | {"entrance", "held"},
    # What is left after a source's delete, and the repair after a graph was restored.
    "removal": {"model", "ingest_rows", "content", "upload_storage", "attributes", "watch"},
    "restore": {"model", "ingest_rows", "old_text"},
    "cleanup": {"sweep", "model", "rules", "contract", "ingest_rows", "graph_writes", "content", "upload_storage", "background", "writer"} | {"watch"},
    "connector": {"model", "content", "stream", "pull.run", "credentials", "watch", "old_text"},
    "pull.__init__": set(),
    "pull.entries": {"model", "contract", "entries"},
    "pull.client": {"model", "contract"},
    "pull.schedule": {"model"},
    "pull.run": BELOW_THE_ROUTES | {"pull.entries", "pull.client", "pull.schedule"},
}
MAY_USE["writer"] |= {"push_rows"}
MAY_USE["cleanup"] |= {"doors", "push_addresses"}
PURE = {"model", "rules", "pull.schedule"}
# What a pure module may take from the standard library: nothing that reads a clock, a file or a socket.
PURE_STDLIB = {
    "__future__",
    "bisect",
    "collections",
    "dataclasses",
    "enum",
    "functools",
    "hashlib",
    "itertools",
    "json",
    "math",
    "re",
    "types",
    "typing",
    "unicodedata",
    "uuid",
}
# Ours, and as pure as the standard library it is made of: the one way JSON is written before it is hashed.
PURE_OTHERS = "harness_core.contracts.canonical_json."
DRIVERS = {"neo4j", "arango", "asyncpg", "psycopg", "sqlalchemy"}
HTTP = {"fastapi", "starlette"}
# Under services/graph_db, but they read nothing.
ID_CHECKS = {
    "app.services.graph_db.common.utils.is_storage_document_id",
    "app.services.graph_db.common.push_door.is_custom_source",
    "app.services.graph_db.common.record_visibility.HAS_INDEXED_COPY",
    "app.services.graph_db.common.record_visibility.holds_replaced_text",
}


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts)


def imported(source: str, package: str) -> set[str]:
    """Every dotted name an import statement names; `from a import b` gives `a.b`."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                above = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*above, base] if base else above)
            found |= {f"{base}.{alias.name}" for alias in node.names}
    return found


def is_under(name: str, module: str) -> bool:
    return name == module or name.startswith(module + ".")


def sibling(name: str) -> str | None:
    """The module of this package that `name` belongs to, or None when it is not one of them."""
    if is_under(name, ROWS):
        return "ingest_rows"
    if is_under(name, PUSH_ROWS):
        return "push_rows"
    if not is_under(name, PACKAGE):
        return None
    rest = name.removeprefix(PACKAGE).lstrip(".").split(".")
    if rest[0] == "pull" and len(rest) > 1:
        return f"pull.{rest[1]}"
    return rest[0] or "__init__"


def faults(module: str, source: str) -> list[str]:
    if module not in MAY_USE:
        return [f"{module}: not in the module map"]
    package = f"{PACKAGE}.pull" if module.startswith("pull.") else PACKAGE
    wrong = []
    for name in sorted(imported(source, package)):
        top, other = name.split(".")[0], sibling(name)
        if other is not None:
            if other not in MAY_USE[module]:
                wrong.append(f"{module} may not use {other} ({name})")
            continue
        if module in PURE and top not in PURE_STDLIB and not name.startswith(PURE_OTHERS):
            wrong.append(f"{module} is pure and may not use {name}")
        if top in DRIVERS or (is_under(name, "app.services.graph_db") and name not in ID_CHECKS):
            wrong.append(f"{module} reaches the database itself ({name})")
        if top in HTTP and module not in ("router", "entrance", "upload_routes", "admin_router", "connector", "stream", "watch"):
            wrong.append(f"{module} knows about HTTP ({name})")
        if top == "importlib":
            wrong.append(f"{module} hides an import ({name})")
        if "async_jobs" in name and module != "background":
            wrong.append(f"only background may know the job runner ({module}: {name})")
        if "edition" in name and not is_under(name, "app.edition_services"):
            wrong.append(f"{module} asks for the edition outside app.edition_services ({name})")
        if name == "app.edition_services" and module in PURE:
            wrong.append(f"{module} asks for the edition")
    return wrong


def test_no_module_imports_against_the_map() -> None:
    sources = sorted(ROOT.rglob("*.py"))
    assert {"model", "rules"} <= {module_name(path) for path in sources}, f"nothing to check under {ROOT}"
    wrong = [fault for path in sources for fault in faults(module_name(path), path.read_text(encoding="utf-8"))]
    assert not wrong, "\n".join(wrong)


def test_the_row_stores_hold_no_rules() -> None:
    """The three databases lock, read and save; of this package they know the types only."""
    wrong = [
        f"{path.relative_to(APP)}: {name}"
        for path in sorted((APP / "services/graph_db").rglob("*_rows.py"))
        for name in sorted(imported(path.read_text(encoding="utf-8"), ""))
        if is_under(name, PACKAGE) and sibling(name) != "model"
    ]
    assert not wrong, "\n".join(wrong)


def test_the_map_has_no_loop() -> None:
    def walk(module: str, path: tuple[str, ...]) -> None:
        assert module not in path, " -> ".join([*path, module])
        for other in sorted(MAY_USE.get(module, ())):
            walk(other, (*path, module))

    for module in MAY_USE:
        walk(module, ())


@pytest.mark.parametrize(
    ("module", "source"),
    [
        ("rules", f"from {PACKAGE}.writer import apply"),
        ("rules", f"from {PACKAGE} import writer"),
        ("rules", "from .writer import apply"),
        ("rules", "from . import writer"),
        ("rules", f"import {PACKAGE}.writer as w"),
        ("rules", f"from {ROWS} import IngestRows"),
        ("rules", "from app.services.graph_db import ingest_rows"),
        ("rules", "def f():\n    import time"),
        ("rules", "from datetime import datetime"),
        ("rules", "import logging"),
        ("rules", "from harness_core.contracts import canonical_json"),
        ("rules", "from app.config.constants.arangodb import Connectors"),
        ("model", "from .rules import decide"),
        ("graph_writes", "from .rules import decide"),
        ("graph_writes", "from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider"),
        ("writer", "import asyncpg"),
        ("writer", "from fastapi import HTTPException"),
        ("writer", "from .router import router"),
        ("writer", "if TYPE_CHECKING:\n    from .sweep import run"),
        ("writer", "from app.services.async_jobs.core import start"),
        ("writer", "import importlib"),
        ("writer", "from app.edition_config import chatbot_router"),
        ("pull.schedule", "from ..writer import apply"),
        ("pull.schedule", "from . import run"),
        ("entries", "from .pull.entries import decode"),
        ("helpers", ""),
    ],
)
def test_control_an_import_against_the_map_is_found(module: str, source: str) -> None:
    assert faults(module, source)


@pytest.mark.parametrize(
    ("module", "source"),
    [
        ("rules", f"import hashlib\nfrom {PACKAGE}.model import Change"),
        ("writer", f"from . import rules\nfrom {ROWS} import IngestRows\nfrom app.edition_services import x"),
        ("pull.run", "from ..writer import apply\nfrom .schedule import next_step"),
        ("rules", "from harness_core.contracts.canonical_json import canonical_json"),
    ],
)
def test_control_an_import_along_the_map_is_allowed(module: str, source: str) -> None:
    assert faults(module, source) == []


def test_control_the_pure_list_names_real_modules() -> None:
    assert sys.stdlib_module_names >= PURE_STDLIB
