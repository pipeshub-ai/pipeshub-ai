"""A stand-in group's move to its person, with a record it was granted gone, in the trash or made again: PostgreSQL, which can keep a grant
whose node is gone. The scenario is ``group_move_support``; the Neo4j and ArangoDB twin is ``test_group_move_real_backends.py``."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import current_org_id
from tests.integration.graph_db import group_move_support as scenario

if TYPE_CHECKING:
    from app.core.db import Tx

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", scenario.CASES)
async def test_the_group_goes_and_its_person_keeps_what_is_there(pg_provider: Any, pg_db: Any, case: str) -> None:  # noqa: ANN401
    async def drop(keys: list[str]) -> None:      # the records only: their grants stay behind
        async def go(tx: Tx) -> None:
            await tx.execute("DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])", current_org_id(), keys)
        await pg_db.run(go, write=True)
    await scenario.the_group_goes_and_its_person_keeps_what_is_there(pg_provider, drop, case)
