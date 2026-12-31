"""``conversationRecordRedaction``: conversations keep no text of a record the graph no longer holds.

A record delete removes its text from the org's conversations and agent journal as it happens: ``deleteRecord``
inline, and a connector or knowledge base delete through the intent it records before its graph cascade
(``app.connectors.services.conversation_redaction_intents``). Each batch first settles a page of the intents a delete
could not settle itself (their records' text, or their stored model results), which name their records whatever the graph
holds now, in key order from where the last page ended; it then sweeps a page too, so intents that stay due while their
delete runs never hold the sweep back.

Then it sweeps for what no delete named: records deleted before this existed, a record delete whose redaction ran out
of retries, a fork that copied a citation while its record's redaction ran, and a run that wrote a record's text into
its journal after the record's redaction. Per org, Node lists a page of the records its unredacted citations name
(``/conversations/internal/records/cited``), then of those its answers read without citing them
(``/conversations/internal/records/read``, from their ``sourcesRead``), then those the journal streams begun before the
journal's record index name (Node indexes a batch of those streams per call), then those the record index names (both
``cited`` with a ``source``); the ones the graph does not hold are redacted through the same route a delete uses
(``app.modules.indexing.conversation_redaction``).

What an answer read, and the journal, also name record groups and apps: a listing shows them, and a record's header says
where it is. One the graph holds is no deleted record: nothing that names it is redacted, and a redaction asked for it before
(earlier releases took it for a deleted record) is taken back, or Node would go on redacting the answers that name it as
runs are admitted and chats copied. Once a container is deleted its id is in no collection, as a deleted record's is, and what names it is
redacted: nothing tells the two apart, and a deleted record's text must go.

It fails closed: a graph read or a Node call that fails raises, so the runner keeps the cursor and
retries, with nothing redacted. In the sweep, an org whose graph holds no record at all is skipped, not redacted: that is
a graph not filled yet (a store being moved or restored), except the records a redaction was already asked for (Node
keeps them: the org's last records were deleted, and a run still going wrote their text after, cited or only read). A
delete's own records and containers are never left to this guard: its intent names them.

A cited record no delete ever asked to redact was deleted before deletes did so. Emptying those answers cannot be undone,
so the sweep only counts them (``skipped``) until an admin sets this task's ``dryRun`` switch to false (or
``JANITOR_CONVERSATION_RECORD_REDACTION_DRY_RUN=false``) or runs the operator command. Until then every read hides an answer
that cites a record the graph does not hold. The other walks leave such a record too, since redacting it empties the answers
that cite it; they stay live for every other record: no read hides an answer from its asker for a record it read without
citing it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import TokenScopes
from app.connectors.services.conversation_redaction_intents import (
    due_entries,
    settle_entry,
)
from app.connectors.services.paid_results_cleanup import PURGE_SECONDS
from app.core.org_context import for_org
from app.modules.indexing.conversation_redaction import (
    container_ids,
    gone_record_ids,
    redact_record_text,
)
from app.services.janitor.node_call import NodeTransport, post_to_node
from app.services.janitor.task import BatchResult
from app.services.janitor.tasks.orgs import advance, org_ids, position
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorContext

NAME = "conversationRecordRedaction"
CITED_PATH = "/api/v1/conversations/internal/records/cited"
READ_PATH = "/api/v1/conversations/internal/records/read"
REDACTED_PATH = "/api/v1/conversations/internal/records/redacted"
UNFINISHED_PATH = "/api/v1/conversations/internal/records/unfinished"
WITHDRAW_PATH = "/api/v1/conversations/internal/records/withdraw"
# Record ids Node is asked about in one call (`REDACT_RECORDS_MAX`).
REDACTED_PAGE = 200
# Citations Node reads for one page; it answers the distinct record ids among them.
PAGE = 1000
# Answers Node reads for one page of the records they read (`READ_RECORD_ROWS_MAX` in Node).
READ_PAGE = 500
# Requested records Node reads for one page of the unfinished redactions (`UNFINISHED_RECORDS_MAX` in Node).
UNFINISHED_PAGE = 1000
# Delete intents settled per batch, before the sweep's page.
INTENTS_PER_BATCH = 20
# The records unredacted citations name, then those answers read without citing (`sourcesRead`): an answer's tool
# results can hold a record it never cites. Then the agent journal's: its older streams indexed, then its record index.
_PHASES = ("citations", "readers", "journalIndex", "journal")
# The records whose redaction a request left unfinished, or an older release finished before a later step existed: a
# walk of its own, first in every run, so a discovery page that keeps failing never holds them back. Then the finished
# ones, only to take back those of a container: no text need name it any more, and no other walk finds it then.
_REQUESTED = ("unfinished", "finished")
_PATHS = {
    "citations": CITED_PATH, "readers": READ_PATH, "journalIndex": CITED_PATH, "journal": CITED_PATH,
    "unfinished": UNFINISHED_PATH, "finished": UNFINISHED_PATH,
}
# The journal phases ask the cited route for another `source`.
_SOURCES = {"journalIndex": "journalIndex", "journal": "journal"}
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

    def __init__(
        self, transport: NodeTransport | None = None, *, page: int = PAGE, read_page: int = READ_PAGE,
        only_org: str | None = None, redact_unasked: bool = False,
    ) -> None:
        self._transport = transport
        # The operator command's: a person asked for the whole sweep, the cited records no delete asked for included.
        self._redact_unasked = redact_unasked
        self._pages = {
            "citations": page, "readers": read_page, "journalIndex": page, "journal": page,
            "unfinished": UNFINISHED_PAGE, "finished": UNFINISHED_PAGE,
        }
        # The operator command's `--org`: this org's intents and records only, never another's by a cursor's fallback.
        self._only_org = only_org

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        result = BatchResult()
        cursor = dict(ctx.cursor or {})
        # The intents' own place (the last key of a full page) and whether this run's sweep already ended: intents
        # still due (a delete still running) never hold the sweep back, and every later intent is reached.
        intents_after = cursor.pop("intents", None)
        swept = cursor.pop("swept", None) is True
        # A dry run changes nothing, so it counts every intent once, page by page, and then no more ("counted").
        counted = cursor.pop("counted", None) is True and ctx.dry_run
        more_intents: str | None = None
        # A delete's intents first, in every live batch, so one a delete could not settle never waits for a long sweep
        # to end: a failure raises, and the entry stays for the next attempt.
        if not counted:
            due = await due_entries(
                ctx.raw_config_service, now_ms=ctx.now_ms, limit=INTENTS_PER_BATCH, org_id=self._only_org,
                after=intents_after if isinstance(intents_after, str) else None,
            )
            clock = asyncio.get_running_loop().time
            stop, settled = clock() + PURGE_SECONDS, 0
            for key, entry in due:
                result.deleted += await settle_entry(
                    ctx.raw_config_service, graph, key, entry, self._transport, dry_run=ctx.dry_run,
                )
                settled += 1
                if clock() >= stop:
                    break      # a slow storage purge: the rest go in the next batch, inside the runner's limit for one
            if settled < len(due) or settled >= INTENTS_PER_BATCH:
                more_intents = due[settled - 1][0]
        # A cursor already in the discovery walk, from a release without the unfinished walk, is past it.
        unfinished = cursor.pop("unfinished", True if "org" in cursor else None)
        if swept:
            following = None
        elif unfinished is not True:
            walked = await self._sweep_page(
                ctx, graph, unfinished if isinstance(unfinished, dict) else {}, result, _REQUESTED,
            )
            following = {**cursor, "unfinished": walked if walked is not None else True}
        else:
            discovered = await self._sweep_page(ctx, graph, cursor, result, _PHASES)
            following = {**discovered, "unfinished": True} if discovered is not None else None
        if more_intents is not None:
            result.cursor = {**(following or {"swept": True}), "intents": more_intents}
            result.more = True
        else:
            result.cursor = {**following, **({"counted": True} if ctx.dry_run else {})} if following else {}
            result.more = following is not None
        return result

    async def _sweep_page(
        self, ctx: JanitorContext, graph: IGraphDBProvider, cursor: dict[str, Any], result: BatchResult,
        phases: tuple[str, ...],
    ) -> dict[str, Any] | None:
        """One page of the walk over ``phases`` from ``cursor``; the cursor of the next page, None at the end."""
        orgs = await org_ids(graph)
        if self._only_org is not None:
            orgs = [o for o in orgs if o == self._only_org]
        where = position(cursor, orgs, phases)
        if where is None:
            return None
        org, phase, after = where
        # A failure raises: the runner keeps the cursor and retries with its backoff. Nothing was redacted, since Node
        # redacts a call's citations last.
        with for_org(org, job=f"janitor.{NAME}"):
            try:
                answer: Any = await post_to_node(
                    ctx.raw_config_service, org, TokenScopes.CONVERSATION_PURGE, _PATHS[phase],
                    {"after": after, "limit": self._pages[phase],
                     **({"source": _SOURCES[phase]} if phase in _SOURCES else {}),
                     **({"finished": True} if phase == "finished" else {})},
                    self._transport,
                )
            except Exception as exc:
                if phase == "finished":
                    self._left_for_the_next_run(ctx, result, exc)
                    return advance(orgs, phases, org, phase, None, page_full=False)
                raise SweepFailedError("Node could not list the records it holds text of") from exc
            record_ids = answer.get("recordIds") if isinstance(answer, dict) else None
            nxt = answer.get("next") if isinstance(answer, dict) else None
            if not isinstance(record_ids, list) or not (nxt is None or isinstance(nxt, str)):
                raise SweepFailedError("Node answered no page of records")
            result.processed = len(record_ids)
            ids = [r for r in record_ids if isinstance(r, str) and r]
            # A requested record was deleted (its delete asked for the redaction): it is finished whether or not the
            # graph holds it now, as the delete's own step would. A container's request was an earlier sweep's, never a
            # delete's. Any other: an outage is not a deletion, a failed graph read raises, and nothing is redacted.
            missing = ids if phase in _REQUESTED else await gone_record_ids(graph, ids)
            containers = await container_ids(graph, missing)
            if containers and not ctx.dry_run:
                try:
                    result.deleted += await self._take_back(ctx, graph, org, sorted(containers))
                except Exception as exc:
                    if phase != "finished":
                        raise
                    self._left_for_the_next_run(ctx, result, exc)
            # A finished redaction is not run again: its record may have come back since, with new answers on it.
            gone = [r for r in missing if r not in containers] if phase != "finished" else []
            if gone and phase != "unfinished" and len(missing) == len(record_ids) and not await _holds_a_record(graph, org):
                # An org whose graph holds no record: only the records a redaction was already requested for (its last
                # records' delete) are redacted again, text journaled after it; any other may only be missing from a
                # graph that is being filled.
                unknown = len(gone)
                gone, _ = await self._known_to_node(ctx, org, gone)
                if len(gone) < unknown:
                    result.skipped += unknown - len(gone)
                    ctx.logger.warning(
                        "janitor.conversation_redaction.empty_graph", extra={"records": unknown - len(gone)},
                    )
            if gone and phase != "unfinished" and not ctx.dry_run and self._holds_unasked(ctx):
                asked, cited = await self._known_to_node(ctx, org, gone)
                if held := set(cited) - set(asked):
                    result.skipped += len(held)
                    ctx.logger.warning("janitor.conversation_redaction.held", extra={"records": len(held)})
                    gone = [r for r in gone if r not in held]
            if gone and ctx.dry_run:
                result.deleted += len(gone)
            elif gone:
                await redact_record_text(ctx.raw_config_service, org, gone, self._transport)
                result.deleted += len(gone)
                ctx.logger.info("janitor.conversation_redaction.redacted", extra={"records": len(gone)})

        return advance(orgs, phases, org, phase, nxt, page_full=nxt is not None) or None

    def _holds_unasked(self, ctx: JanitorContext) -> bool:
        """Whether nobody chose that this task also redacts the cited records no delete asked for."""
        return not self._redact_unasked and ctx.settings.task(NAME, default_enabled=True, default_dry_run=True).dry_run

    async def _known_to_node(self, ctx: JanitorContext, org: str, record_ids: list[str]) -> tuple[list[str], list[str]]:
        """The ids a redaction of the org was already asked for, as Node keeps them, and those a citation not yet redacted
        names. Raises when Node cannot answer both."""
        asked: list[str] = []
        cited: list[str] = []
        for i in range(0, len(record_ids), REDACTED_PAGE):
            answer = await self._redacted(ctx, org, record_ids[i:i + REDACTED_PAGE])
            for key, found in (("redacted", asked), ("cited", cited)):
                found.extend(r for r in answer[key] if isinstance(r, str))
        return asked, cited

    async def _redacted(self, ctx: JanitorContext, org: str, record_ids: list[str]) -> dict[str, list[Any]]:
        """What Node keeps of one page of ids: ``redacted``, their ``requests``, and ``cited``."""
        try:
            answer: Any = await post_to_node(
                ctx.raw_config_service, org, TokenScopes.CONVERSATION_PURGE, REDACTED_PATH, {"recordIds": record_ids},
                self._transport,
            )
        except Exception as exc:
            raise SweepFailedError("Node could not say which records it redacted") from exc
        for key in ("redacted", "requests", "cited"):
            if not isinstance(answer, dict) or not isinstance(answer.get(key), list):
                raise SweepFailedError(f"Node answered no list of {key} records")
        return answer

    def _left_for_the_next_run(self, ctx: JanitorContext, result: BatchResult, exc: Exception) -> None:
        """Taking finished redactions back is upkeep: a failure is counted, and the walk goes on, so it never holds back
        another org's unfinished redactions or the walks after it. The next run reads the finished ones again."""
        result.failed += 1
        log_failure(ctx.logger, "janitor.conversation_redaction.not_taken_back", exc, include_error_text=False, level=logging.WARNING)

    async def _take_back(self, ctx: JanitorContext, graph: IGraphDBProvider, org: str, containers: list[str]) -> int:
        """Takes back the redactions asked for these containers, which the graph holds. How many it asked for again."""
        again = 0
        for i in range(0, len(containers), REDACTED_PAGE):
            requests = (await self._redacted(ctx, org, containers[i:i + REDACTED_PAGE]))["requests"]
            if not requests:
                continue
            # The graph is asked again now that the requests are read: one made for a container deleted meanwhile stays.
            # One made after this read stays too: Node takes back only the request it answered.
            live = await container_ids(graph, [r["recordId"] for r in requests])
            taken = [r for r in requests if r["recordId"] in live]
            if not taken:
                continue
            try:
                await post_to_node(
                    ctx.raw_config_service, org, TokenScopes.CONVERSATION_PURGE, WITHDRAW_PATH, {"requests": taken},
                    self._transport,
                )
            except Exception as exc:
                raise SweepFailedError("Node could not take back a redaction") from exc
            ctx.logger.info("janitor.conversation_redaction.withdrawn", extra={"containers": len(taken)})
            # One deleted between the graph's answer and the withdrawal was rightly asked for: it is asked for again.
            asked = [r["recordId"] for r in taken]
            held = await container_ids(graph, asked)
            if deleted := [i for i in asked if i not in held]:
                await redact_record_text(ctx.raw_config_service, org, deleted, self._transport)
                again += len(deleted)
                ctx.logger.info("janitor.conversation_redaction.redacted", extra={"records": len(deleted)})
        return again


async def _holds_a_record(graph: IGraphDBProvider, org: str) -> bool:
    """Whether the graph holds any record of the org. A failed read raises."""
    return bool(await graph.get_documents_paginated(
        _RECORDS, limit=1, filters={"orgId": org}, sort_field="_key", raise_on_error=True,
    ))


__all__ = [
    "CITED_PATH", "NAME", "READ_PATH", "REDACTED_PATH", "UNFINISHED_PATH", "WITHDRAW_PATH",
    "ConversationRecordRedactionTask", "SweepFailedError",
]
