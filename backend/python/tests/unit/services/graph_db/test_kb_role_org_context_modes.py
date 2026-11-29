"""``get_user_kb_permission`` and ``get_user_app_ids`` under the two org-context modes, on both graph engines (no database).

Both take an ``org_id``, so the provider checks it against the bound org like every org-scoped call. In ``enforce`` (the default) a call with no
org bound, or under the system scope, raises ``MissingOrgContext`` and one for another org than the bound one raises ``OrgMismatch``: it never
answers. In ``shadow`` (a migration escape hatch) such a call is logged and let through, and with no org at all the answer is no role / no apps.
Either way the call fails closed.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import (
    MissingOrgContext,
    OrgContext,
    OrgMismatch,
    bind,
    system,
)
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

pytestmark = pytest.mark.asyncio


def _neo4j() -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = MagicMock()
    p.client.execute_query = AsyncMock(side_effect=lambda q, **k: [{"role": "OWNER", "app_id": "a1"}])
    return p


def _arango() -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
    p.http_client = MagicMock()
    p.http_client.execute_aql = AsyncMock(return_value=["OWNER"])
    p.execute_query = AsyncMock(return_value=["a1"])
    return p


ENGINES = pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])


async def _both(p, org: str | None) -> tuple[object, object]:
    return (await p.get_user_kb_permission("kb1", "u1", org_id=org), await p.get_user_app_ids("u1", org_id=org))


@ENGINES
async def test_enforce_refuses_a_call_with_no_org_bound(make, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    p = make()
    with pytest.raises(MissingOrgContext):
        await p.get_user_kb_permission("kb1", "u1", org_id="org-A")
    with pytest.raises(MissingOrgContext):
        await p.get_user_app_ids("u1", org_id="org-A")


@ENGINES
async def test_enforce_refuses_the_system_scope_and_another_org(make, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    p = make()
    with system("test"):
        with pytest.raises(MissingOrgContext):
            await p.get_user_kb_permission("kb1", "u1", org_id="org-A")
        with pytest.raises(MissingOrgContext):
            await p.get_user_app_ids("u1", org_id="org-A")
    with bind(OrgContext("org-A", None, "job", "job:t", "t")):
        with pytest.raises(OrgMismatch):
            await p.get_user_kb_permission("kb1", "u1", org_id="org-B")
        with pytest.raises(OrgMismatch):
            await p.get_user_app_ids("u1", org_id="org-B")


@ENGINES
async def test_enforce_answers_for_the_bound_org(make, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    p = make()
    with bind(OrgContext("org-A", None, "job", "job:t", "t")):
        assert await _both(p, "org-A") == ("OWNER", ["a1"])
        assert await _both(p, None) == ("OWNER", ["a1"])          # no explicit org: the bound one


@ENGINES
async def test_shadow_lets_an_explicit_org_through_without_a_bound_context_and_no_org_gets_nothing(make, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")
    p = make()
    assert await _both(p, "org-A") == ("OWNER", ["a1"])
    p = make()
    assert await _both(p, None) == (None, [])                    # nothing to scope to: no role, no apps
