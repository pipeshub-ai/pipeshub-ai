"""``conversationRecordRedaction``: conversations keep no text of a record the graph no longer holds.

A record delete removes its text from the org's conversations and agent journal as it happens: ``deleteRecord``
inline, and a connector or knowledge base delete through the intent it records before its graph cascade
(``app.connectors.services.conversation_redaction_intents``). Each batch first settles the intents a delete could not
settle itself, which name their records whatever the graph holds now.

Then it sweeps for what no delete named: records deleted before this existed, a fork that copied a citation while
its record's redaction ran, and a run that wrote a record's text into its journal after the record's redaction. Per
org, Node lists a page of the records it still holds text of (``/conversations/internal/records/cited``), in three
phases: those its unredacted citations name, those the journal streams begun before the journal's record index name
(Node indexes a batch of those streams per call), and those the record index names. The ones the graph does not hold
are redacted through the same route a delete uses (``app.modules.indexing.conversation_redaction``).

It fails closed: a graph read or a Node call that fails raises, so the runner keeps the cursor and retries, with nothing
redacted. In the sweep, an org whose graph holds no record at all is skipped, not redacted: that is a graph not filled
yet (a store being moved or restored), not every record deleted. A delete's own records are never left to this guard:
its intent names them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import TokenScopes
from app.connectors.services.conversation_redaction_intents import (
    due_entries,
    settle_entry,
)
from app.core.org_context import for_org
from app.modules.indexing.conversation_redaction import (
    gone_record_ids,
    redact_record_text,
)
from app.services.janitor.node_call import NodeTransport, post_to_node
from app.services.janitor.task import BatchResult
from app.services.janitor.tasks.orgs import advance, org_ids, position

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorContext

NAME = "conversationRecordRedaction"
CITED_PATH = "/api/v1/conversations/internal/records/cited"
# Citations Node reads for one page; it answers the distinct record ids among them.
PAGE = 1000
# Delete intents settled per batch, before the sweep's page.
INTENTS_PER_BATCH = 20
# The `source` of each page Node lists, in the order they are walked.
_PHASES = ("citations", "journalIndex", "journal")
_RECORDS = CollectionNames.RECORDS.value


class SweepFailedError(RuntimeError):
    """Node could not answer the sweep; the runner retries the batch from its cursor."""


class ConversationRecordRedactionTask:
    name = NAME
    interval_seconds = 86400.0
    leased = True
    default_enabled = True
    # Live by default: it only removes text of records the graph says are gone, which every read already hides.
    default_dry_run = False
    setting_keys: tuple[str, ...] = ()

    def __init__(self, transport: NodeTransport | None = None, *, page: int = PAGE) -> None:
        self._transport = transport
        self._page = page

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        result = BatchResult()
        # A delete's intent first: a failure raises, and the entry stays for the next attempt.
        due = await due_entries(ctx.raw_config_service, now_ms=ctx.now_ms, limit=INTENTS_PER_BATCH)
        for key, entry in due:
            if ctx.dry_run:
                result.deleted += len(entry.get("recordIds") or [])
                continue
            await settle_entry(ctx.raw_config_service, graph, key, entry, self._transport)
            result.deleted += len(entry.get("recordIds") or [])
        if len(due) >= INTENTS_PER_BATCH and not ctx.dry_run:
            result.cursor = dict(ctx.cursor)
            result.more = True
            return result
        orgs = await org_ids(graph)
        where = position(ctx.cursor, orgs, _PHASES)
        if where is None:
            result.cursor = {}
            return result
        org, phase, after = where
        # A failure raises: the runner keeps the cursor and retries with its backoff. Nothing was redacted, since Node
        # redacts a call's citations last.
        with for_org(org, job=f"janitor.{NAME}"):
            try:
                answer: Any = await post_to_node(
                    ctx.raw_config_service, org, TokenScopes.CONVERSATION_PURGE, CITED_PATH,
                    {"after": after, "limit": self._page, "source": phase}, self._transport,
                )
            except Exception as exc:
                raise SweepFailedError("Node could not list the records it holds text of") from exc
            record_ids = answer.get("recordIds") if isinstance(answer, dict) else None
            nxt = answer.get("next") if isinstance(answer, dict) else None
            if not isinstance(record_ids, list) or not (nxt is None or isinstance(nxt, str)):
                raise SweepFailedError("Node answered no page of cited records")
            result.processed = len(record_ids)
            # An outage is not a deletion: a failed graph read raises, and nothing is redacted.
            gone = await _gone(graph, org, [r for r in record_ids if isinstance(r, str) and r])
            if gone is None:
                result.skipped += len(record_ids)
                ctx.logger.warning("janitor.conversation_redaction.empty_graph", extra={"records": len(record_ids)})
                nxt = None
            elif gone and ctx.dry_run:
                result.deleted += len(gone)
            elif gone:
                await redact_record_text(ctx.raw_config_service, org, gone, self._transport)
                result.deleted += len(gone)
                ctx.logger.info("janitor.conversation_redaction.redacted", extra={"records": len(gone)})

        following = advance(orgs, _PHASES, org, phase, nxt, page_full=nxt is not None)
        result.cursor = following or {}
        result.more = following is not None
        return result


async def _gone(graph: IGraphDBProvider, org: str, record_ids: list[str]) -> list[str] | None:
    """The ids the graph does not hold; None when the org holds no record at all. A failed read raises."""
    gone = await gone_record_ids(graph, record_ids)
    if gone and len(gone) == len(record_ids):
        any_record = await graph.get_documents_paginated(
            _RECORDS, limit=1, filters={"orgId": org}, sort_field="_key", raise_on_error=True,
        )
        if not any_record:
            return None
    return gone


__all__ = ["CITED_PATH", "NAME", "ConversationRecordRedactionTask", "SweepFailedError"]
