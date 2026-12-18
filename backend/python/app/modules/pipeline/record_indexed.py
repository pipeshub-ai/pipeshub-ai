"""Calls the ``record_indexed`` extension hook once a record has become searchable."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

#: Under the sink's landed deadline (``_LANDED_DEADLINE_S``), so on a cancel the hook's own timeout ends it.
RECORD_INDEXED_BUDGET_SECONDS = 5.0


async def run_record_indexed_hook(
    graph_provider: IGraphDBProvider, org_id: str | None, record_id: str, virtual_record_id: str | None,
) -> None:
    """Runs the hook after the record's COMPLETED write, within its own budget. That write has landed and a redelivery
    does not repeat it, so a failure or a timeout is logged and the caller carries on; an outer cancel still goes up."""
    # Here: app.edition_services imports most of the app.
    from app.edition_services import record_indexed

    try:
        async with asyncio.timeout(RECORD_INDEXED_BUDGET_SECONDS):
            await record_indexed(graph_provider, org_id, record_id, virtual_record_id)
    except Exception as exc:
        log_failure(logger, "record_indexed.hook_failed", exc, include_error_text=False, record_id=record_id)
