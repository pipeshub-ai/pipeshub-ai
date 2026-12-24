"""``import_nodes`` without a database: who implements it, who may call it, and the input it refuses before any statement.

Its writes are checked on a real PostgreSQL in ``tests/integration/graph_db/postgres/test_graph_import.py``.
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import MissingOrgContext, OrgContext, bind
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.interface.graph_import import GraphImportTarget
from app.services.graph_db.postgres.kg.registry import PROJECTED, WRITERS
from app.services.graph_db.postgres.provider import PostgresGraphProvider

APP = Path(__file__).resolve().parents[4] / "app"
# The copy is the only caller: it replaces whole documents, so a live write through it would drop what the application keeps on a node.
ALLOWED = ("migrations/graph_to_pg/",)


def _callers(root: Path) -> list[str]:
    """Every ``.import_nodes(`` call under ``root`` outside ``ALLOWED``, as ``path:line``."""
    found = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(ALLOWED):
            continue
        found += [f"{rel}:{n.lineno}" for n in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig")))
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "import_nodes"]
    return found


def test_only_the_graph_copy_calls_import_nodes() -> None:
    assert _callers(APP) == [], "import_nodes replaces whole documents: only app/migrations/graph_to_pg/ may call it"


def test_the_call_site_scan_finds_a_call_outside_the_copy(tmp_path: Path) -> None:
    (tmp_path / "migrations" / "graph_to_pg").mkdir(parents=True)
    (tmp_path / "migrations" / "graph_to_pg" / "copy.py").write_text("async def f(t):\n    await t.import_nodes([], 'records')\n")
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "sync.py").write_text("async def f(p):\n    await p.provider.import_nodes(\n        [], 'records')\n")
    assert _callers(tmp_path) == ["services/sync.py:2"]


def test_the_target_is_the_postgres_provider_alone_and_its_writes_are_projected() -> None:
    assert issubclass(PostgresGraphProvider, GraphImportTarget)
    assert not hasattr(IGraphDBProvider, "import_nodes")
    assert WRITERS["import_nodes"] == (PROJECTED, "")


@pytest.fixture
def provider() -> PostgresGraphProvider:
    p = PostgresGraphProvider(logging.getLogger("pg-graph-import"), MagicMock())
    p._q = AsyncMock()      # the one seam every statement goes through
    return p


async def test_an_import_without_an_org_raises(provider: PostgresGraphProvider) -> None:
    with pytest.raises(MissingOrgContext):
        await provider.import_nodes([{"_key": "a1", "name": "Docs"}], "apps")
    provider._q.assert_not_called()


async def test_an_element_that_is_not_a_document_or_has_no_string_id_is_refused(provider: PostgresGraphProvider) -> None:
    with bind(OrgContext("org-1", None, "job", "job:test", "t")):
        refused = await provider.import_nodes(["a1", None, {"_key": 7, "name": "Docs"}, {"name": "no key"}], "apps")
    assert [(r.collection, r.key) for r in refused] == [("apps", None)] * 4
    assert [r.reason for r in refused] == ["the element is not a document (str)", "the element is not a document (NoneType)",
                                           "the document has no string id: 7", "the document has no string id: None"]
    provider._q.assert_not_called()
