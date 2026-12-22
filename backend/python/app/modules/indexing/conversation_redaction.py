"""A deleted record's text in stored conversations, removed through the Node API.

Conversations keep text of the records an answer used: each citation's passage, block text and record name, and the
tool results of the answer's activity transcript. Once a record is deleted none of it may stay. Node's
``/conversations/internal/records/redact`` keeps each citation's id, place and record id and removes the rest, and
empties the tool results of every answer that cited or read the record, forks' copies included.

A record delete (``deleteRecord``) asks for its own record and raises on a failure, so the broker redelivers. A
connector or knowledge base delete records its ids before its graph cascade and settles them after it
(``app.connectors.services.conversation_redaction_intents``). The route is idempotent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import TokenScopes
from app.exceptions.indexing_exceptions import IndexingError
from app.services.janitor.node_call import NodeTransport, post_to_node

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

REDACT_PATH = "/api/v1/conversations/internal/records/redact"
# Marks the records of a redaction whose expired approvals this caller settled finished (`finish` in its answer).
FINISH_PATH = "/api/v1/conversations/internal/records/finish"
# The most record ids the route takes in one call (`REDACT_RECORDS_MAX` in Node).
MAX_RECORD_IDS_PER_CALL = 200
# Record ids read back from the graph in one call.
GRAPH_PAGE = 1000


def _unique(record_ids: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(r for r in record_ids if isinstance(r, str) and r))


async def redact_record_text(
    config_service: ConfigurationService,
    org_id: str,
    record_ids: Iterable[str],
    transport: NodeTransport | None = None,
) -> int:
    """Removes the records' text from the org's stored conversations; how many citations it changed.

    Raises :class:`IndexingError` (redelivered) when Node could not be asked or did not answer 200.
    """
    ids = _unique(record_ids)
    changed = 0
    for i in range(0, len(ids), MAX_RECORD_IDS_PER_CALL):
        try:
            answer = await post_to_node(
                config_service, org_id, TokenScopes.CONVERSATION_PURGE, REDACT_PATH,
                {"recordIds": ids[i:i + MAX_RECORD_IDS_PER_CALL]}, transport,
            )
        except Exception as exc:
            raise IndexingError(
                "The conversation text of deleted records was not removed",
                details={"org_id": org_id, "records": len(ids), "error_type": type(exc).__name__},
            ) from exc
        if isinstance(answer, dict) and isinstance(answer.get("citations"), int):
            changed += answer["citations"]
        # Saved calls whose cards Node cleared as expired: no later answer may run them. Node leaves the records
        # unfinished (`finish`) until they are settled here, so a failure before the finish below is redacted again by
        # a redelivery or the sweep, which names the same calls again.
        settled = answer.get("approvals") if isinstance(answer, dict) else None
        request = answer.get("finish") if isinstance(answer, dict) else None
        approval_ids = [
            a["approvalId"] for a in (settled if isinstance(settled, list) else [])
            if isinstance(a, dict) and isinstance(a.get("approvalId"), str) and a["approvalId"]
        ]
        if approval_ids:
            from app.agents.agent_loop.tool_approvals import expire_claims

            await expire_claims(config_service, approval_ids)
        if isinstance(request, str) and request:
            try:
                await post_to_node(
                    config_service, org_id, TokenScopes.CONVERSATION_PURGE, FINISH_PATH,
                    {"recordIds": ids[i:i + MAX_RECORD_IDS_PER_CALL], "request": request}, transport,
                )
            except Exception as exc:
                raise IndexingError(
                    "The conversation text of deleted records was not marked removed",
                    details={"org_id": org_id, "records": len(ids), "error_type": type(exc).__name__},
                ) from exc
    return changed


async def gone_record_ids(graph: IGraphDBProvider, record_ids: Iterable[str]) -> list[str]:
    """The ids the graph does not hold (a trashed record is still held). A failed read raises: an outage is not a
    deletion."""
    ids = _unique(record_ids)
    held: set[str] = set()
    for i in range(0, len(ids), GRAPH_PAGE):
        held |= await graph.get_existing_keys(CollectionNames.RECORDS.value, ids[i:i + GRAPH_PAGE])
    return [r for r in ids if r not in held]


__all__ = ["MAX_RECORD_IDS_PER_CALL", "REDACT_PATH", "gone_record_ids", "redact_record_text"]
