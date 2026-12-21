"""Build a connector's record index documents from the graph, resumably.

The backfill walks a connector's records by key, one page at a time. For each
page it reads the record documents (access), the record query rows (core fields
and the source's own attributes), builds the documents and writes them. The
checkpoint moves past a page only once the index reports the write
``completed``: a write still applying (wait timeout) leaves the checkpoint where
it was, so the next run writes that page again. Rewriting a page is harmless;
skipping one is not.

A run stops after ``MAX_PAGES_PER_RUN`` pages and says it is unfinished, so one
large connector never holds a worker; the next run continues from the checkpoint.

**Insert seqlock.** A page's scope parts are computed between two reads of the
connector's app document (structure generation, unsafe mark, pending roots). Equal, and
no root pending: the stamps are trusted. Otherwise a structural change committed while
they were computed, or a subtree is being rewritten, and every document of the page is
inserted on the stale marker (undecided: the graph admits it) until the sweep stamps
it. The scope part is written only when a document is inserted: a document that is
already there takes its attributes, and keeps the scope part the scope jobs own
(`RecordIndex.upsert`). The structure is read a third time once the insert has landed:
a change that committed before it, and whose rewrite found no document yet to restamp,
puts the page's documents on the stale marker before the checkpoint moves.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from app.config.constants.arangodb import CollectionNames
from app.models.entities import parse_source_attributes
from app.modules.record_index.access import resolve_access
from app.modules.record_index.document import BuildNotes, build_document
from app.modules.record_index.scope_target import micros_now
from app.services.permissions.pending import parse
from app.services.permissions.scope_fields import ScopeFields
from app.services.permissions.structure_generation import (
    PENDING_KEY,
    UNSAFE_KEY,
    same_mark,
    structure_generation_of,
    unsafe_mark,
)
from app.services.vector_db.membership import of_other_org
from app.services.vector_db.scope_steps import NO_STEPS, ScopeSteps

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.modules.record_index.catalog import AttributeCatalog
    from app.services.permissions.projector import ScopeProjector
    from app.services.vector_db.record_index import RecordIndex, RecordIndexDocument

logger = logging.getLogger(__name__)

PAGE_SIZE = 200
MAX_PAGES_PER_RUN = 50
#: The graph reads a backfill page needs beyond those every store serves.
GRAPH_READS = ("get_record_query_rows",)


class BackfillUnavailable(RuntimeError):
    """The graph store cannot serve what a backfill reads; nothing was written."""


def unavailable_reason(graph_provider: Any) -> str | None:  # noqa: ANN401
    """Why ``graph_provider`` cannot feed a backfill, or None when it can."""
    serves = getattr(graph_provider, "serves", None)
    missing = [m for m in GRAPH_READS if serves is not None and not serves(m)]
    return f"the graph store does not serve {', '.join(missing)}" if missing else None


class CheckpointStore(Protocol):
    async def load(self, org_id: str, connector_id: str) -> dict[str, Any]: ...

    async def save(self, org_id: str, connector_id: str, checkpoint: dict[str, Any]) -> None: ...


class RunStatus(str, Enum):
    DONE = "done"
    UNFINISHED = "unfinished"  # stopped at the page budget; continue later
    WRITE_PENDING = "write_pending"  # the index had not finished a write; that page is retried


@dataclass
class BackfillReport:
    connector_id: str
    status: RunStatus
    pages: int = 0
    written: int = 0
    deleted: int = 0
    legacy: int = 0
    #: documents written `legacy` because the connector changed, or had a root pending, while their scope part was computed
    unsettled: int = 0
    after: str | None = None
    notes: BuildNotes = field(default_factory=BuildNotes)


def _version(row: dict[str, Any], doc: dict[str, Any] | None) -> int:
    for raw in (row.get("version"), (doc or {}).get("version")):
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return 0


def _settled(before: tuple[int | None, object, bool] | None, after: tuple[int | None, object, bool] | None) -> bool:
    """Whether stamps computed between the two structure reads are trusted: both read, the same generation and unsafe mark, no root pending."""
    return (before is not None and after is not None and before[0] == after[0] and same_mark(before[1], after[1])
            and not before[2] and not after[2])


class RecordIndexBackfill:
    def __init__(
        self, graph_provider: Any, index: RecordIndex, checkpoints: CheckpointStore, *,  # noqa: ANN401
        catalog: AttributeCatalog | None = None, projector: ScopeProjector | None = None,
        page_size: int = PAGE_SIZE, max_pages: int = MAX_PAGES_PER_RUN,
        now: Callable[[], int] = micros_now, steps: ScopeSteps = NO_STEPS,
    ) -> None:
        reason = unavailable_reason(graph_provider)
        if reason is not None:
            raise BackfillUnavailable(reason)
        self._graph = graph_provider
        self._index = index
        self._checkpoints = checkpoints
        self._catalog = catalog
        self._projector = projector
        self._page_size = page_size
        self._max_pages = max_pages
        self._now = now
        self._steps = steps

    async def run_connector(self, org_id: str, connector_id: str, *, restart: bool = False) -> BackfillReport:
        cid = uuid.uuid4().hex[:12]
        checkpoint = {} if restart else await self._checkpoints.load(org_id, connector_id)
        report = BackfillReport(connector_id, RunStatus.DONE, after=checkpoint.get("after"))
        if checkpoint.get("done") and not restart:
            logger.debug("record index backfill %s: connector %s already done", cid, connector_id)
            return report
        if restart:
            # Saved first: a restart whose first page fails would otherwise leave the old checkpoint, and a finished
            # one would answer the next run DONE without retrying that page.
            await self._checkpoints.save(org_id, connector_id, {"after": None, "done": False})
        logger.info("record index backfill %s: connector %s starts after %s", cid, connector_id, report.after or "the start")
        await self._index.ensure_collection()
        while report.pages < self._max_pages:
            await self._steps.reached("record_index.page", connector_id)
            page = await self._graph.page_records_for_vector_membership_backfill(
                connector_id, report.after, self._page_size,
            )
            if page and not await self._write_page(org_id, connector_id, page, report, cid):
                report.status = RunStatus.WRITE_PENDING
                logger.warning("record index backfill %s: connector %s page after %s not completed; retried next run",
                               cid, connector_id, report.after or "the start")
                return report
            if page:
                report.after = str(page[-1]["_key"])
                report.pages += 1
            # A page shorter than asked for is the last one: the source is exhausted.
            done = len(page) < self._page_size
            await self._checkpoints.save(org_id, connector_id, {"after": report.after, "done": done})
            logger.debug("record index backfill %s: page %d of %s written up to %s",
                         cid, report.pages, connector_id, report.after)
            if done:
                logger.info("record index backfill %s: connector %s done (%d written, %d deleted, %d legacy)",
                            cid, connector_id, report.written, report.deleted, report.legacy)
                return report
        report.status = RunStatus.UNFINISHED
        logger.info("record index backfill %s: connector %s paused after %d pages at %s",
                    cid, connector_id, report.pages, report.after)
        return report

    async def _structure(self, connector_id: str) -> tuple[int | None, object, bool] | None:
        """What a stamp is trusted against: the connector's structure generation, its unsafe mark, and whether a root is pending. None when
        the app document cannot say (never "nothing changed")."""
        app = await self._graph.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) or {}
        try:
            pending, mark = bool(parse(app.get(PENDING_KEY))), unsafe_mark(app.get(UNSAFE_KEY))
        except ValueError:      # (PendingUnreadable is one)
            return None
        generation = structure_generation_of(app)
        return None if generation is None else (generation, mark, pending)

    async def _write_page(self, org_id: str, connector_id: str, page: list[dict[str, Any]], report: BackfillReport, cid: str) -> bool:
        own = [r for r in page if not of_other_org(r, org_id)]
        live = [str(r["_key"]) for r in own if not r.get("isDeleted")]
        gone = [str(r["_key"]) for r in own if r.get("isDeleted")]
        documents: list[RecordIndexDocument] = []
        trusted = False
        before, fence = await self._structure(connector_id), self._now()
        if live:
            # Without raise_on_error a failed read answers [], which reads as every live record deleted.
            docs = {str(d.get("_key") or d.get("id")): d
                    for d in await self._graph.get_records_by_record_ids(live, org_id, raise_on_error=True)}
            rows = await self._graph.get_record_query_rows(org_id, record_ids=live, pushdown={})
            access = await resolve_access(self._graph, org_id, list(docs.values()), projector=self._projector,
                                          correlation_id=cid)
            trusted = _settled(before, await self._structure(connector_id))
            if not trusted:
                marker = ScopeFields.stale().to_payload()
                for key in access.payloads:
                    access.payloads[key] = {**access.payloads[key], **marker}
                report.unsettled += len(access.payloads)
            report.legacy += len(access.legacy)
            gone.extend(access.skipped)
            for row in rows:
                key = str(row["_key"])
                if key not in access.payloads:
                    continue
                documents.append(build_document(
                    row, org_id=org_id, record_version=_version(row, docs.get(key)), access=access.payloads[key],
                    catalog=self._catalog, notes=report.notes,
                    source_attributes=parse_source_attributes(row.get("sourceAttributes")),
                ))
            gone.extend(k for k in live if k not in docs)
        written = await self._index.upsert(documents, fence=fence)
        if not written.completed:
            return False
        if documents and trusted and not _settled(before, await self._structure(connector_id)):
            # A change that committed after the second read, with a rewrite that finished before these documents existed, found nothing to
            # restamp: they hold stamps computed before it, and nothing else will redo them. The marker lands over any fence.
            marked = await self._index.write_scope(org_id, {d.record_id: ScopeFields.stale().to_payload() for d in documents}, fence=None)
            if not marked.completed:
                return False
            report.unsettled += len(documents)
        removed = await self._index.delete(org_id, sorted(set(gone)))
        if not removed.completed:
            return False
        report.written += written.written
        report.deleted += removed.written
        return True
