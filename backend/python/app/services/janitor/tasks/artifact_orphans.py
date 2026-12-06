"""``artifactOrphans``: artifacts of conversations that no longer exist at all.

A chat delete keeps the session until its purge, which erases the artifacts with it; a session removed some other way
(before purges did that) left its artifacts behind. Per org, a page of artifact nodes is grouped by conversation and
Node is asked which of those conversations exist, deleted ones included. Only a conversation Node does not know, and
whose artifacts in the page are older than ``orphanGraphNodeMinAgeDays``, has its artifacts erased (stored bytes, then
graph). A Node error stops the batch with nothing deleted. Artifacts without a conversation belong to their owner and
are left. Ships in dry run.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import TokenScopes
from app.core.org_context import for_org
from app.services.artifact_registry.erasure import ArtifactEraser, BlobPurger
from app.services.janitor.node_call import NodeTransport, post_to_node
from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult, JanitorContext
from app.services.janitor.tasks.orgs import advance, org_ids, position

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

NAME = "artifactOrphans"
ORPHAN_AGE_ENV = "ORPHAN_MIN_AGE_SECONDS"
PATH = "/api/v1/conversations/internal/exists"
PAGE = 500
# One conversation's artifacts are erased a page at a time; a conversation with more waits for the next run.
ERASE_ROUNDS = 20
_ARTIFACTS = CollectionNames.ARTIFACTS.value
_RECORDS = CollectionNames.RECORDS.value
_PHASES = (_ARTIFACTS,)
# Node's session ids; any other id is not Node's to answer for, so it is never taken as missing.
_SESSION_ID = re.compile(r"^[0-9a-fA-F]{24}$")


class ArtifactOrphansTask:
    name = NAME
    interval_seconds = 86400.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ("orphanGraphNodeMinAgeDays",)

    def __init__(self, transport: NodeTransport | None = None, blobs: BlobPurger | None = None) -> None:
        self._transport = transport
        self._blobs = blobs

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            return BatchResult()
        orgs = await org_ids(graph)
        where = position(ctx.cursor, orgs, _PHASES)
        if where is None:
            return BatchResult(cursor={})
        org, phase, after = where
        seconds = env_seconds(ORPHAN_AGE_ENV, ctx.settings.env)
        cutoff = ctx.now_ms - (int(seconds * 1000) if seconds is not None else ctx.settings.age_ms("orphanGraphNodeMinAgeDays"))

        result = BatchResult()
        with for_org(org, job=f"janitor.{NAME}"):
            page = await graph.get_documents_paginated(
                phase, limit=PAGE, filters={"orgId": org}, sort_field="_key", after_key=after, raise_on_error=True,
            )
            result.processed = len(page)
            by_conversation: dict[str, list[str]] = {}
            for doc in page:
                conversation, key = doc.get("conversationId"), _key(doc)
                if key and isinstance(conversation, str) and _SESSION_ID.match(conversation):
                    by_conversation.setdefault(conversation, []).append(key)
            if by_conversation:
                try:
                    answer: Any = await post_to_node(
                        ctx.raw_config_service, org, TokenScopes.CONVERSATION_PURGE, PATH,
                        {"ids": sorted(by_conversation)}, self._transport,
                    )
                    existing = answer.get("existing") if isinstance(answer, dict) else None
                    if not isinstance(existing, list):
                        raise ValueError("no list of existing conversations")
                except Exception as exc:
                    # The stored cursor stays, so the next run asks about this page again.
                    result.failed += 1
                    ctx.logger.warning("janitor %s: org %s: Node could not say which chats exist: %s", NAME, org, type(exc).__name__)
                    return result
                for conversation in sorted(set(by_conversation) - set(existing)):
                    if not await _all_older(graph, by_conversation[conversation], cutoff):
                        result.skipped += 1
                        continue
                    if ctx.dry_run:
                        result.deleted += len(by_conversation[conversation])
                        ctx.logger.info(
                            "janitor %s dry-run: would erase the artifacts of missing chat %s of org %s",
                            NAME, conversation, org,
                        )
                        continue
                    result.deleted += await self._erase(ctx, graph, org, conversation)

        last = _key(page[-1]) if page else None
        nxt = advance(orgs, _PHASES, org, phase, last, page_full=len(page) == PAGE)
        result.cursor = nxt or {}
        result.more = nxt is not None
        return result

    async def _erase(self, ctx: JanitorContext, graph: IGraphDBProvider, org: str, conversation: str) -> int:
        if self._blobs is None:
            from app.modules.transformers.blob_storage import BlobStorage

            self._blobs = BlobStorage(logger=ctx.logger, config_service=ctx.raw_config_service, graph_provider=graph)
        eraser = ArtifactEraser(graph, self._blobs)
        erased = 0
        for _ in range(ERASE_ROUNDS):
            report = await eraser.erase_conversation(org, conversation)
            erased += report.artifacts
            if not report.remaining:
                break
        ctx.logger.info("janitor %s: erased %d artifact(s) of missing chat %s of org %s", NAME, erased, conversation, org)
        return erased


async def _all_older(graph: IGraphDBProvider, keys: list[str], cutoff: int) -> bool:
    """Whether every artifact was created before ``cutoff``; one whose record is gone counts as old."""
    for key in keys:
        record = await graph.get_document(key, _RECORDS, raise_on_error=True)
        created = (record or {}).get("createdAtTimestamp")
        if record and (not isinstance(created, int | float) or isinstance(created, bool) or created >= cutoff):
            return False
    return True


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


__all__ = ["NAME", "PATH", "ArtifactOrphansTask"]
