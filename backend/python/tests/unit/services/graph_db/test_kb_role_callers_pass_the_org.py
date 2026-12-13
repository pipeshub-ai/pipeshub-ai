"""Every caller of ``get_user_kb_permission`` outside the graph layer passes the org it knows, so none depends on a bound org context.

The store here answers OWNER only when asked in org A, as a graph does that holds the user, the collection and the team in org A. No org
is bound in the context: a caller that did not pass its org would get nothing, and one that passed another org gets nothing too.
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.modules.agents.knowledge_scope import admit_caller_project_collections

pytestmark = pytest.mark.asyncio


class _Store:
    """OWNER for ``org-A`` and nothing for any other org (or none)."""

    def __init__(self) -> None:
        self.asked: list[str | None] = []

    async def get_user_kb_permission(self, kb_id: str, user_id: str, transaction: str | None = None, *, org_id: str | None = None) -> str | None:
        self.asked.append(org_id)
        return "OWNER" if org_id == "org-A" else None


def _no_context() -> None:
    from app.core.org_context import peek
    assert peek() is None or peek().kind == "system"


async def test_the_project_collection_admission_passes_the_org(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_context()
    store = _Store()
    store.get_nodes_by_field_in = AsyncMock(side_effect=lambda coll, field, ids, return_fields=None: [
        {"id": i, "type": "KB", "isHidden": True, "orgId": "org-A"} for i in ids])
    monkeypatch.setattr("app.modules.agents.knowledge_scope.get_caller_user", AsyncMock(return_value={"_key": "u1"}))
    log = logging.getLogger("t")
    assert await admit_caller_project_collections(store, kb_ids=["kb1"], caller_user_id="m1", org_id="org-A", logger=log) == ["kb1"]
    assert await admit_caller_project_collections(store, kb_ids=["kb1"], caller_user_id="m1", org_id="org-B", logger=log) == []


async def test_the_listing_role_stamp_passes_the_org() -> None:
    _no_context()
    store = _Store()
    service = KnowledgeHubService.__new__(KnowledgeHubService)
    service.graph_provider = store
    rows = [{"origin": "COLLECTION", "nodeType": "record", "connectorId": "kb1"}]
    await service._stamp_collection_roles(rows, "u1", "org-A")
    other = [{"origin": "COLLECTION", "nodeType": "record", "connectorId": "kb1"}]
    await service._stamp_collection_roles(other, "u1", "org-B")
    assert rows[0]["userRole"] == "OWNER" and other[0].get("userRole") is None


async def test_the_collection_write_gate_prefers_the_org_passed_in() -> None:
    _no_context()
    store = _Store()
    store.get_user_by_user_id = AsyncMock(return_value={"_key": "u1", "orgId": "org-A"})
    service = KnowledgeBaseService.__new__(KnowledgeBaseService)
    service.graph_provider, service.logger = store, MagicMock()
    key, role, err = await service._resolve_user_and_kb_access("kb1", "m1", org_id="org-A")
    assert (key, role, err) == ("u1", "OWNER", None)
    key, role, err = await service._resolve_user_and_kb_access("kb1", "m1", org_id="org-B")
    assert err is not None and err["code"] == 404 and store.asked[0] == "org-A" and store.asked[1] == "org-B"


def test_no_caller_outside_the_graph_layer_leaves_the_org_out() -> None:
    """Static guard over ``app/``: each call passes ``org_id`` (the providers' own internal calls are covered by their own tests)."""
    app_dir = Path(__file__).resolve().parents[4] / "app"
    bare: list[str] = []
    for path in sorted(app_dir.rglob("*.py")):
        rel = path.relative_to(app_dir).as_posix()
        if rel.startswith("services/graph_db/") or rel == "harness/knowledge/graph.py":
            continue
        source = path.read_text(encoding="utf-8-sig")
        # A call names the method in its text: parsing only those files keeps this inside the shard's timeout.
        if "get_user_kb_permission" not in source:
            continue
        bare.extend(
            f"{rel}:{node.lineno}"
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "get_user_kb_permission"
            and not any(k.arg == "org_id" for k in node.keywords)
        )
    assert bare == []
