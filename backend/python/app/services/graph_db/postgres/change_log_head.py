"""The oldest change of an organisation's change log that is still waiting to be projected."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.graph_db.postgres.provider import PostgresGraphProvider


async def read_change_log_head(provider: PostgresGraphProvider, org_id: str) -> int | None:
    """The id at the head of the org's log, or None when it is empty. The org must be the bound one."""
    async def read(tx) -> int | None:  # noqa: ANN001
        return await tx.fetchval(
            "/* pipeshub:kg.change_log_head */ SELECT min(id) FROM kg.graph_changes WHERE org_id = $1", org_id)

    return await provider._q(read, None)  # the one way to run a read under the bound org
