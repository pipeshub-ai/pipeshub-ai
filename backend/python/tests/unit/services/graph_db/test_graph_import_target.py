"""``import_nodes`` without a database: who implements it, who may call it, and the input it refuses before any statement.

Its writes are checked on a real PostgreSQL in ``tests/integration/graph_db/postgres/test_graph_import.py``.
"""
from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import MissingOrgContext, OrgContext, bind
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.interface.graph_import import (
    GraphImportTarget,
    ImportRefusal,
)
from app.services.graph_db.postgres.kg.registry import PROJECTED, WRITERS
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.support.app_tree import may_contain_name, sources

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

APP = Path(__file__).resolve().parents[4] / "app"
# The copy is the only caller: it replaces whole documents, so a live write through it would drop what the application keeps on a node.
ALLOWED = ("migrations/graph_to_pg/",)


def _callers(root: Path) -> list[str]:
    """Every ``.import_nodes(`` call under ``root`` outside ``ALLOWED``, as ``path:line``."""
    found = []
    for path, text in sources(root):
        rel = path.relative_to(root).as_posix()
        # The rule looks at an attribute name only, so a file that cannot spell it is not parsed.
        if rel.startswith(ALLOWED) or not may_contain_name(text, "import_nodes"):
            continue
        found += [f"{rel}:{n.lineno}" for n in ast.walk(ast.parse(text))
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


class _Tx:
    """Records the import's statements; the held sync points are what the store returns for the key lookup."""
    def __init__(self, held: list[dict]) -> None:
        self.held, self.written = held, []

    async def fetch(self, _sql: str, _org: str, points: list[str]) -> list[dict]:
        return [r for r in self.held if r["point"] in points]

    async def execute(self, _sql: str, _org: str, _coll: str, payload: str) -> None:
        self.written += [r["id"] for r in json.loads(payload)]


async def test_a_sync_point_another_row_holds_is_refused_and_the_rest_written(provider: PostgresGraphProvider) -> None:
    """Readers take the first row of a syncPointKey by id: a copied point beside a stored one of another id, or beside another copied point of
    the same key, would decide which point a connector resumes from."""
    tx = _Tx([{"id": "conn-1/drive", "point": "conn-1/drive"}, {"id": "sp_same", "point": "conn-1/mail"}])

    async def run(go: Callable[[_Tx], Awaitable[list[str]]], _transaction: str | None, *, write: bool) -> list[str]:
        assert write
        return await go(tx)
    provider._q = AsyncMock(side_effect=run)
    points = [{"_key": "sp_a", "syncPointKey": "conn-1/drive"}, {"_key": "sp_same", "syncPointKey": "conn-1/mail"},
              {"_key": "sp_b", "syncPointKey": "conn-1/chat"}, {"_key": "sp_c", "syncPointKey": "conn-1/chat"},
              {"_key": "sp_d", "syncPointKey": "conn-1/files"}]
    with bind(OrgContext("org-1", None, "job", "job:test", "t")):
        refused = await provider.import_nodes(points, "syncPoints")
    reason = "another row holds this syncPointKey; a sync point is one row per key"
    assert refused == [ImportRefusal("syncPoints", k, reason) for k in ("sp_a", "sp_b", "sp_c")]
    assert tx.written == ["sp_d", "sp_same"]      # a re-copy of the stored point's own row is no clash
