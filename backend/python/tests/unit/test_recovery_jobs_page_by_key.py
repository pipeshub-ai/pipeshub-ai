"""A job of the recovery pass pages by key, never by offset (graph_db AGENTS.md).

An offset page costs the rows it skips and loses a record for each one that leaves the set behind the cursor. The guard is structural: it reads every call
of an ``IGraphDBProvider`` method that has a ``skip`` or ``offset`` parameter (taken from the interface, so a method added later is covered), in the modules
the recovery pass runs, and fails on a ``skip=``/``offset=`` keyword, a ``**`` unpack, or a positional argument in that parameter's place. ``OFFSET_PAGED`` is the
reviewed list of what still pages by offset, each with its reason; a job that moves to a keyset must leave it (the second test).
"""
from __future__ import annotations

import ast
import collections
import inspect
import re
from pathlib import Path

import pytest

from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

APP = Path(__file__).resolve().parents[2] / "app"
# The modules the recovery pass runs (``run_stale_recovery_loop`` and what it calls): files, or folders searched whole.
RECOVERY_MODULES = (
    "indexing_main.py",
    "connectors/services/vector_store_rebuild.py",
    "events",
    "modules/artifacts",
    "modules/indexing",
    "modules/pipeline",
)
# (file, function, kind of read) -> (how many such reads, why it still pages by offset): by call site, so that a second read in a function already on the list
# fails. Each is a job that is to move to a keyset, or a read of a collection that holds a handful of rows.
OFFSET_PAGED = {
    ("indexing_main.py", "recover_in_progress_records", "call get_documents_paginated"): (1, "the IN_PROGRESS scan of the three status fields (to move to a keyset)"),
    ("indexing_main.py", "_sweep_queued_records_for_inactive_connectors", "call get_documents_paginated"): (1, "the connector sweep (to move to a keyset)"),
    ("modules/indexing/lane_upkeep.py", "_read_apps", "call get_documents_paginated"): (1, "the org's connector instances: a few rows, one page per org"),
    # The connectors' record listing the recovery pass reaches through the rebuild job's helpers they are to move to a keyset and leave this list.
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "get_records_by_status", "call get_records_by_status"): (2, "the sync's listing of a connector's records (to move to a keyset)"),
    ("connectors/core/base/data_store/graph_data_store.py", "get_records_by_status", "call get_records_by_status"): (1, "the same listing's data-store wrapper (moves with it)"),
}


def paged_methods() -> dict[str, tuple[int, str]]:
    """Every interface method with a ``skip``/``offset`` parameter: name -> (its position among the arguments without self, the parameter's name)."""
    found: dict[str, tuple[int, str]] = {}
    for name, fn in inspect.getmembers(IGraphDBProvider, inspect.isfunction):
        params = [p for p in inspect.signature(fn).parameters if p != "self"]
        for index, param in enumerate(params):
            if param in ("skip", "offset"):
                found[name] = (index, param)
    return found


def _zero(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value in (0, None)


# A statement (Cypher, SQL or AQL) that pages by offset: the keywords are case-insensitive in all three, and AQL's two-argument ``LIMIT @offset, @count`` is an offset.
_STATEMENT = re.compile(r"\bMATCH\s*\(|\bSELECT\b.*\bFROM\b|\bFOR\s+\w+\s+IN\s+\S|\bUNWIND\s+[$@]", re.I | re.S)
_RAW_OFFSET = re.compile(r"\b(SKIP|OFFSET)\b|\bLIMIT\s+[@$:]?\w+\s*,\s*[@$:]?\w+", re.I)


def offset_reads(source: str, methods: dict[str, tuple[int, str]]) -> collections.Counter[tuple[str, str]]:
    """The offset reads of ``source`` by call site: a count per (function, what it reads with).

    Four kinds: a call of one of ``methods`` with a ``skip``/``offset`` keyword that is not a literal 0, a ``**``/``*`` unpack, or a positional argument in the
    offset's place; a reference to one of ``methods`` that is not a call, or ``getattr(x, 'name')`` (an alias is a call the scan cannot follow, so it is refused); and a statement
    literal with a raw ``SKIP`` or ``OFFSET`` (a Cypher or SQL offset passed to ``execute_query``). The count is per site: a second read in a function that
    already has one is a new finding."""
    found: collections.Counter[tuple[str, str]] = collections.Counter()
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body
        and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
    }
    owner: dict[int, str] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                owner[id(node)] = fn.name       # the innermost function wins (ast.walk is breadth first, so nested ones overwrite)
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    # An f-string is one statement: its pieces are read together (``MATCH`` and ``SKIP`` sit in different constants around a ``{where}``).
    in_fstring = {id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in ast.walk(node) if isinstance(part, ast.Constant)}
    for node in ast.walk(tree):
        name = owner.get(id(node), "<module>")
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else " x " for v in node.values)
            if _STATEMENT.search(text) and _RAW_OFFSET.search(text):
                found[(name, "raw SKIP/OFFSET in a statement")] += 1
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in methods:
            index, param = methods[node.func.attr]
            by_keyword = any((k.arg in ("skip", "offset") and not _zero(k.value)) or k.arg is None for k in node.keywords)
            by_position = len(node.args) > index and not _zero(node.args[index]) or any(isinstance(a, ast.Starred) for a in node.args)
            if by_keyword or by_position:
                found[(name, f"call {node.func.attr}")] += 1
        elif isinstance(node, ast.Attribute) and node.attr in methods and id(node) not in called and isinstance(node.ctx, ast.Load):
            found[(name, f"alias {node.attr}")] += 1
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and node.args[1].value in methods:
            found[(name, f"alias getattr {node.args[1].value}")] += 1
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings and id(node) not in in_fstring and _STATEMENT.search(node.value) and _RAW_OFFSET.search(node.value):
            found[(name, "raw SKIP/OFFSET in a statement")] += 1
    return found


def _imported_app_modules(source: str) -> set[str]:
    """The ``app.`` modules a source imports, as dotted names (``from app.x import y`` names both ``app.x`` and ``app.x.y``)."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app"):
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names if alias.name.startswith("app"))
    return names


def _files() -> list[Path]:
    """The recovery modules and every module they import that itself uses the graph provider: a helper there is a job of the pass as much as the caller is."""
    out: list[Path] = []
    for entry in RECOVERY_MODULES:
        path = APP / entry
        out += sorted(path.rglob("*.py")) if path.is_dir() else [path]
    seen = set(out)
    for path in list(out):
        for dotted in _imported_app_modules(path.read_text()):
            candidate = APP.parent / (dotted.replace(".", "/") + ".py")
            if candidate.is_file() and candidate not in seen and "/services/graph_db/" not in str(candidate) and ("graph_provider" in candidate.read_text() or "IGraphDBProvider" in candidate.read_text()):
                seen.add(candidate)
                out.append(candidate)
    return out


_SCANNED: dict[str, collections.Counter[tuple[str, str, str]]] = {}


def _found() -> collections.Counter[tuple[str, str, str]]:
    """The offset reads of every recovery module, by (file, function, kind), scanned once per run (the parse of the larger modules is the cost)."""
    if "found" not in _SCANNED:
        methods = paged_methods()
        total: collections.Counter[tuple[str, str, str]] = collections.Counter()
        for f in _files():
            for (function, kind), n in offset_reads(f.read_text(), methods).items():
                total[(str(f.relative_to(APP)), function, kind)] += n
        _SCANNED["found"] = total
    return _SCANNED["found"]


@pytest.mark.timeout(240)
def test_no_job_of_the_recovery_pass_pages_by_offset_beyond_the_reviewed_list() -> None:
    assert {"get_documents_paginated", "get_records_by_status"} <= set(paged_methods()), "the interface's offset methods are found"
    allowed = {key: count for key, (count, _why) in OFFSET_PAGED.items()}
    new = {key: n - allowed.get(key, 0) for key, n in _found().items() if n > allowed.get(key, 0)}
    assert not new, f"offset-paged reads (file, function, kind: extra) {new}: page by key (get_documents_paginated after_key=, or a keyset read of the provider such as get_waiting_record_page)"


@pytest.mark.timeout(240)
def test_the_reviewed_list_only_names_jobs_that_still_page_by_offset() -> None:
    assert {key: count for key, (count, _why) in OFFSET_PAGED.items()} == dict(_found()), "a job moved to a keyset (or one read was removed): update OFFSET_PAGED"


BYPASSES = {
    "a keyword": "async def job(g):\n    await g.get_documents_paginated('c', skip=n, limit=5)\n",
    "a positional skip": "async def job(g):\n    await g.get_documents_paginated('c', n, 5)\n",
    "a ** unpack": "async def job(g):\n    await g.get_documents_paginated('c', **{'skip': n})\n",
    "another offset method": "async def job(g):\n    await g.get_records_by_status(org_id='o', connector_id='c', status_filters=None, offset=n)\n",
    "another method, positional": "async def job(g):\n    await g.get_records_by_status('o', 'c', None, 100, n)\n",
    "a * unpack": "async def job(g):\n    await g.get_documents_paginated(*args)\n",
    "an alias": "async def job(g):\n    read = g.get_documents_paginated\n    await read('c', skip=n)\n",
    "a raw SKIP statement": "async def job(g):\n    await g.execute_query('MATCH (n) RETURN n SKIP $k LIMIT 5')\n",
    "a lowercase skip in Cypher": "async def job(g):\n    await g.execute_query('match (n) return n skip $k limit 5')\n",
    "an AQL two-argument LIMIT": "async def job(g):\n    await g.execute_aql('FOR d IN c LIMIT @n, 100 RETURN d')\n",
    "getattr by name": "async def job(g):\n    read = getattr(g, 'get_documents_paginated')\n    await read('c', skip=n)\n",
    "an interpolated AQL LIMIT offset": "async def job(g, offset, limit):\n    await g.execute_aql(f'FOR d IN c LIMIT {offset}, {limit} RETURN d')\n",
    "a raw SKIP in an f-string statement": "async def job(g, where):\n    await g.execute_query(f'MATCH (n){where} RETURN n SKIP $k LIMIT 5')\n",
    "a raw OFFSET statement": "def job(c):\n    c.fetch('SELECT x FROM t OFFSET $1')\n",
}
CLEAN = {
    "a key cursor": "async def job(g):\n    await g.get_documents_paginated('c', limit=5, after_key=k)\n",
    "a literal zero": "async def job(g):\n    await g.get_documents_paginated('c', skip=0, limit=5)\n",
    "a keyset method": "async def job(g):\n    await g.get_waiting_record_page('o', 'c', 'QUEUED', k, 5)\n",
    "an AQL one-argument LIMIT": "async def job(g):\n    await g.execute_aql('FOR d IN c LIMIT @n RETURN d')\n",
    "a log line that says skip": "def job(log):\n    log.warning('could not read the page, so skip it and return')\n",
    "a docstring that says SKIP": 'async def job(g):\n    """No SKIP here."""\n',
}


@pytest.mark.parametrize("name", sorted(BYPASSES))
def test_each_way_of_adding_an_offset_read_is_caught(name: str) -> None:
    assert sum(offset_reads(BYPASSES[name], paged_methods()).values()) == 1


@pytest.mark.parametrize("name", sorted(CLEAN))
def test_a_keyset_read_is_not_taken_for_an_offset_one(name: str) -> None:
    assert not offset_reads(CLEAN[name], paged_methods())


def test_a_second_offset_read_in_an_allowed_function_is_a_new_finding() -> None:
    """The reviewed list allows a call site, not a function: two reads in one function count two."""
    source = "async def job(g):\n    await g.get_documents_paginated('c', skip=a)\n    await g.get_documents_paginated('d', skip=b)\n"
    assert offset_reads(source, paged_methods())[("job", "call get_documents_paginated")] == 2
