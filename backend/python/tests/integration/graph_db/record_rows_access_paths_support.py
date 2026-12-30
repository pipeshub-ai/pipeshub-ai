"""Record rows on every access path the gate honours: rows must hold exactly the documents ``check_access`` admits.

Each case adds a second Collection (or app-level connector) ``kbx`` with three uploads, and exactly one way for the
reader to reach it (``record_filter_access_paths_support.add_kbx``): a direct permission, a group's, a role's, the
org's, a user-app relation, an app-level connector, an access limit, the reader as creator with only a user-app relation
left, or none. For each case and each scope (no scope, the Collection as ``kb``, as ``apps``) the rows are the base
world's documents (unscoped only) plus the uploads ``check_access`` admits: never one more, never one fewer, and the total
says the same.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from app.modules.record_rows.engine import RowsRequest, compute_rows
from app.modules.record_rows.ext import NO_ROWS_EXT
from tests.integration.graph_db import record_filter_access_paths_support as paths
from tests.unit.modules.retrieval.people_oracle import token

if TYPE_CHECKING:
    from tests.integration.graph_db.title_store_support import Store

BASE_RECORDS = ("rfap-c0", "rfap-c1", "rfap-c2", "rfap-c3", "rfap-k0")


def _body(store: Store, scope: str) -> dict[str, Any]:
    return {"limit": 50} if scope == "unscoped" else {"filters": {scope: [paths.kbx(store.org(paths.ORG))]}, "limit": 50}


async def _rows(store: Store, scope: str) -> tuple[list[str], int]:
    org = store.org(paths.ORG)
    with store.scope(paths.ORG):
        req = RowsRequest.parse(_body(store, scope), NO_ROWS_EXT)
        answer = await compute_rows(store.provider, NO_ROWS_EXT, req, org_id=org, user_id=token(paths.READER),
                                    config_service=None, deadline=time.monotonic() + 120)
    assert answer["nextCursor"] is None, "every document fits one page of these worlds"
    return sorted(r["recordId"] for r in answer["rows"]), answer["total"]


async def check_rows_on_access_path(store: Store, variant: str) -> str:
    """Rows equal ``check_access``'s model for the Collection reached through ``variant``, on every scope."""
    world = paths.base_world()
    diffs: list[str] = []
    await store.load(world)
    try:
        await paths.add_kbx(store, variant)
        admitted = await paths._admitted(store)
        assert admitted in ([], sorted(paths.UPLOADS)), f"{store.kind} {variant}: check_access admitted part of a Collection"
        if variant == "none":
            assert not admitted, f"{store.kind} none: check_access admitted {admitted} with no path"
        for scope in paths.SCOPES:
            want = sorted([*(BASE_RECORDS if scope == "unscoped" else ()), *admitted])
            got, total = await _rows(store, scope)
            if got != want or total != len(want):
                diffs.append(f"{variant} {scope}: rows {got} (total {total}) != check_access's {want}")
    finally:
        await store.clear(world)
        await paths.clear_kbx(store)
    assert not diffs, f"{store.kind}:\n" + "\n".join(diffs)
    return f"{store.kind} {variant}: rows hold the {len(admitted)} of {len(paths.UPLOADS)} uploads check_access admits"


__all__ = ["check_rows_on_access_path"]
