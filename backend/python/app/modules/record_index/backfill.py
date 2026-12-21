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
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from app.models.entities import parse_source_attributes
from app.modules.record_index.access import resolve_access
from app.modules.record_index.document import BuildNotes, build_document
from app.services.vector_db.membership import of_other_org

if TYPE_CHECKING:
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
    after: str | None = None
    notes: BuildNotes = field(default_factory=BuildNotes)


def _version(row: dict[str, Any], doc: dict[str, Any] | None) -> int:
    for raw in (row.get("version"), (doc or {}).get("version")):
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return 0


class RecordIndexBackfill:
    def __init__(
        self, graph_provider: Any, index: RecordIndex, checkpoints: CheckpointStore, *,  # noqa: ANN401
        catalog: AttributeCatalog | None = None, projector: ScopeProjector | None = None,
        page_size: int = PAGE_SIZE, max_pages: int = MAX_PAGES_PER_RUN,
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
            page = await self._graph.page_records_for_vector_membership_backfill(
                connector_id, report.after, self._page_size,
            )
            if page and not await self._write_page(org_id, page, report, cid):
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

    async def _write_page(self, org_id: str, page: list[dict[str, Any]], report: BackfillReport, cid: str) -> bool:
        own = [r for r in page if not of_other_org(r, org_id)]
        live = [str(r["_key"]) for r in own if not r.get("isDeleted")]
        gone = [str(r["_key"]) for r in own if r.get("isDeleted")]
        documents: list[RecordIndexDocument] = []
        if live:
            # Without raise_on_error a failed read answers [], which reads as every live record deleted.
            docs = {str(d.get("_key") or d.get("id")): d
                    for d in await self._graph.get_records_by_record_ids(live, org_id, raise_on_error=True)}
            # Imported here: the access module pulls in the search stack, which this module's importers do not need.
            from app.modules.retrieval.entity_permissions import AdmittedIds

            # A backfill has no asker: the index stores each record's access payload and every read checks it.
            rows = await self._graph.get_record_query_rows(
                org_id, admitted=AdmittedIds.for_system_job(org_id, live), pushdown={},
            )
            access = await resolve_access(self._graph, org_id, list(docs.values()), projector=self._projector,
                                          correlation_id=cid)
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
        written = await self._index.upsert(documents)
        if not written.completed:
            return False
        removed = await self._index.delete(org_id, sorted(set(gone)))
        if not removed.completed:
            return False
        report.written += written.written
        report.deleted += removed.written
        return True
