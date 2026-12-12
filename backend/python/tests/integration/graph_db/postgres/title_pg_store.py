"""A PostgreSQL store for the real-store search suites: each load writes the oracle world into orgs of its own."""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from tests.integration.graph_db.people_candidates_support import with_org_ids
from tests.integration.graph_db.postgres.pg_support import copy_kg_of_org
from tests.unit.modules.retrieval.people_oracle import seed_into

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    from tests.unit.modules.retrieval.people_world import World


class PgStore:
    kind = "postgres"

    def __init__(self, provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> None:
        self.provider, self.org_ctx = provider, org_ctx
        self.org_ids: dict[str, str] = {}

    async def load(self, world: World) -> None:
        self.org_ids = {org: uuid.uuid4().hex[:24] for org in world.orgs}
        await seed_into(self.provider, with_org_ids(world, self.org_ids), org_scope=self.org_ctx)
        # The knowledge hub lists a connector from kg once its copy is finished; a world whose copy never ran is "still being prepared"
        for org in self.org_ids.values():
            await copy_kg_of_org(self.provider._db, org)

    async def clear(self, world: World) -> None:
        """Nothing to clear: the next load writes into orgs of its own."""

    def org(self, org: str) -> str:
        return self.org_ids[org]

    def scope(self, org: str) -> AbstractContextManager[object]:
        return self.org_ctx(self.org_ids[org])
