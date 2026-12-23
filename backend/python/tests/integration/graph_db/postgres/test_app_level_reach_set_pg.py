"""The app-level reach world of ``app_level_reach_support.py`` on PostgreSQL: read whole, an app that opens every record (APP_LEVEL) admits a
member and a record the walk down from the app reaches (``access.records_below_app``) as a set and asks the access check of every other
candidate. The answer equals the check record by record, before and after an edge is removed and a record deleted, and the records the
walk reaches are never handed to the check. Neo4j and ArangoDB: ``test_app_level_reach_set_real_backends.py``. Needs a migrated
database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none."""
from __future__ import annotations

from typing import Any

import pytest

from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres import access as access_module
from app.services.graph_db.postgres import permissions as permissions_module
from tests.permissions.graph import Namespace

from ..app_level_reach_support import (
    DELETED_AT_SOURCE,
    VIEWER,
    findings,
    records,
    world,
)
from .test_conformance import PgLayer, _hex

pytestmark = pytest.mark.integration


async def test_postgres_admits_what_the_walk_from_the_app_reaches_and_asks_the_rest(pg_provider, pg_db, monkeypatch) -> None:
    # the set path reads a whole app only for an app more than a check chunk of the candidates come from: the world is small
    monkeypatch.setattr(permissions_module, "_CHECK_CHUNK", 1)
    walked: list[str] = []
    real_below = access_module.records_below_app

    async def below(tx: Any, org: str, app_id: str, *a: Any, **k: Any) -> set[str]:  # noqa: ANN401
        walked.append(app_id)
        return await real_below(tx, org, app_id, *a, **k)

    monkeypatch.setattr(access_module, "records_below_app", below)
    layer = PgLayer(pg_provider, pg_db)
    w = world()
    await layer.preload([w])
    ns = Namespace(layer._prefix[w])
    org = _hex(ns.org)
    found: list[str] = []
    try:
        with bind(OrgContext(org, None, "job", "job:test", "t")):
            assert await pg_provider.update_node(ns.id(DELETED_AT_SOURCE), "recordGroups", {"isDeletedAtSource": True})
        for changed in (False, True):
            with bind(OrgContext(org, None, "job", "job:test", "t")):
                if changed:
                    assert await pg_provider.delete_edge(ns.id("S"), "recordGroups", ns.id("rev"), "records", "nodeRelations")
                    assert await pg_provider.update_node(ns.id("gone"), "records", {"isDeleted": True})
                handed: list[str] = []
                real = pg_provider._kh_v3_accessible_rows

                async def counted(user: str, org_id: str, ids: list[str], *a: Any,  # noqa: ANN401
                                  real: Any = real, handed: list[str] = handed, **k: Any) -> Any:  # noqa: ANN401
                    handed.extend(ns.local(i) for i in ids)
                    return await real(user, org_id, ids, *a, **k)

                monkeypatch.setattr(pg_provider, "_kh_v3_accessible_rows", counted)
                walked.clear()
                ids = await pg_provider.get_accessible_virtual_record_ids(ns.id(VIEWER), org, raise_on_error=True)
                copies = await pg_provider.get_accessible_virtual_record_copies(ns.id(VIEWER), org)
                monkeypatch.setattr(pg_provider, "_kh_v3_accessible_rows", real)
            assert walked == [ns.id("A")] * 2, f"the set path did not run: {walked}"
            admitted = await layer.admitted(w, VIEWER, records(w))
            for read, got in (("ids", ids), ("copies", {v: rs[0] for v, rs in copies.items()})):
                local = {ns.local(v): ns.local(r) for v, r in got.items()}
                found += [f"{'after' if changed else 'before'} the change, {read}: {f}" for f in findings(local, admitted, handed, changed=changed, asks_ungranted=True)]
        assert not found, "\n".join(found)
    finally:
        await layer.release([w])
