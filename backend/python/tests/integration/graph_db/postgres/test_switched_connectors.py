"""The connectors switched to `scopes`, read from their app documents on PostgreSQL (`currency.switched_connectors`): the organisation's apps (by
its org-to-app edges) whose mode is the switched `scopes` the mode route writes, and no other organisation's.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import uuid

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.permissions.currency import (
    MODE_KEY,
    SWITCHED_SCOPES,
    switched_connectors,
)

pytestmark = pytest.mark.integration


async def _apps(pg_provider, org: str, apps: dict[str, str | None]) -> None:
    """The organisation's apps, each linked by its org-to-app edge, with the given mode (None: no mode). `scopes` is stored as the mode route
    writes it; `unmarked` is a plain `scopes` (an older release's route, a hand edit)."""
    def doc(k: str, m: str | None) -> dict:
        if m is None:
            return {"_key": k}
        if m == "unmarked":
            return {"_key": k, MODE_KEY: "scopes"}
        return {"_key": k, MODE_KEY: SWITCHED_SCOPES if m == "scopes" else m}

    await pg_provider.batch_upsert_nodes([doc(k, m) for k, m in apps.items()], CollectionNames.APPS.value)
    await pg_provider.batch_create_edges([{"from_collection": CollectionNames.ORGS.value, "from_id": org, "to_collection": CollectionNames.APPS.value,
                                           "to_id": k} for k in apps], CollectionNames.ORG_APP_RELATION.value)


async def test_the_switched_connectors_are_the_organisation_s_apps_whose_mode_is_exactly_scopes(pg_provider, org_ctx) -> None:
    org, other = uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]
    with org_ctx(other):
        await _apps(pg_provider, other, {"x1": "scopes"})
    with org_ctx(org):
        await _apps(pg_provider, org, {"c1": "scopes", "c2": "scopes", "c3": "legacy", "c4": "Scopes", "c5": " scopes", "c6": None,
                                     "c7": "unmarked"})
        # not another org's x1, not a value that is not exactly `scopes`, not a `scopes` the switch did not write
        assert await switched_connectors(pg_provider, org) == {"c1", "c2"}
        assert await pg_provider.update_node("c1", CollectionNames.APPS.value, {MODE_KEY: "legacy"})
        assert await switched_connectors(pg_provider, org) == {"c2"}            # a rollback leaves the set at the next read
        # an older release's route writes the mode alone: coming back to `scopes` that way leaves the earlier switch out
        assert await pg_provider.update_node("c1", CollectionNames.APPS.value, {MODE_KEY: "scopes"})
        assert await switched_connectors(pg_provider, org) == {"c2"}
    with org_ctx(other):
        assert await switched_connectors(pg_provider, other) == {"x1"}
