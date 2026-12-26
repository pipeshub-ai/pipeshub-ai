"""Background walks over the organizations, on PostgreSQL, in an org that holds an extracted (external) organization: such an
organization is a node inside its org, not an org, so a walk neither pages through it nor binds work to its id.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_ADMIN_URL, PG_POOLER=none.
"""
from __future__ import annotations

import logging
import os
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app import platform_events
from app.core.org_context import system
from app.migrations.workspace_admin_link_migration import (
    WorkspaceAdminLinkMigrationService,
)

from .test_workspace_admin_link_pg import _Config, _small_links, _small_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]


@pytest.fixture
async def org_and_extracted(pg_provider, pg_db, org_ctx) -> AsyncIterator[tuple[str, str]]:
    """One org with two listed connector links, and one organization extracted from its documents."""
    org, extracted = uuid.uuid4().hex[:24], f"ext-{uuid.uuid4().hex[:20]}"
    await _small_org(pg_provider, org_ctx, org)
    with org_ctx(org):
        await pg_provider.create_organization_if_absent(org, {"id": extracted, "name": "Acme Corp", "normalizedName": "acme corp"})
    yield org, extracted
    with org_ctx(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@pytest.fixture
def statements() -> Iterator[list[str]]:
    """The site of every statement run while the test runs (the ``db.statement.completed`` event)."""
    seen: list[str] = []
    unsubscribe = platform_events.on("db.statement.completed", lambda _name, p: seen.append(p.get("site") or ""))
    yield seen
    unsubscribe()


async def _org_nodes(external: bool) -> int:
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return await con.fetchval("SELECT count(*) FROM graph.nodes WHERE coll = 'organizations' AND (doc @> '{\"isExternal\": true}') = $1", external)
    finally:
        await con.close()


async def test_the_sweeps_org_list_reads_the_orgs_and_not_the_extracted_organizations(pg_provider, org_and_extracted, statements) -> None:
    org, extracted = org_and_extracted
    assert await _org_nodes(True) >= 1
    pages = await _org_nodes(False) // 1000 + 1        # one read per page of 1,000 orgs; the last page is short
    with system("test"):
        statements.clear()
        listed = await pg_provider._sweep_orgs()
    assert org in listed and extracted not in listed
    assert statements.count("graph.system_orgs") == pages, statements


async def test_the_link_removal_runs_once_for_the_org_and_never_under_an_extracted_organization(
    pg_provider, org_ctx, org_and_extracted, statements, monkeypatch, caplog
) -> None:
    org, extracted = org_and_extracted
    real_orgs = pg_provider.get_all_orgs

    async def these(**kw: object) -> list[dict]:       # this test's org and organization only: the database is shared
        return [o for o in await real_orgs(**kw) if (o.get("_key") or o.get("id")) in (org, extracted)]
    monkeypatch.setattr(pg_provider, "get_all_orgs", these)
    caplog.set_level(logging.INFO)
    log = logging.getLogger("external-org-walks-it")

    statements.clear()
    result = await WorkspaceAdminLinkMigrationService(pg_provider, _Config(), log).migrate()

    assert [r.getMessage() for r in caplog.records if r.name == log.name and r.levelno >= logging.ERROR] == []
    assert result == {"success": True, "removed": 1}
    assert statements.count("graph.remove_listed_authenticator_links") == 1, statements
    assert await _small_links(pg_provider, org_ctx, org) == ["a1"]          # the listed connector's link is gone, the other stays
