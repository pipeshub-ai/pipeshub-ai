"""``dashboardReports``: reports of dashboards that must not keep what they hold, and files of reports nothing leads to.

A deleted record takes the content of every report made from it, when its deletion is handled. What that can't reach:

* A report keeps the ids of all its sources, but the deletion of a record that was never indexed tells nobody. So the sources
  of every report are looked up, and one with a source that is gone loses its bytes, as if the deletion had been told. A source
  in the trash is not gone, nor is one that somebody can't open any more.
* A report whose making broke off can leave a file that no record names, or a record that is no report yet, or a report that
  nobody was given. Nobody can open any of these, and no other deletion finds them: they go whole.

What is gone from the graph can be back tomorrow: the graph can be an older copy put back, or a move to another store can have
left something out. So nothing goes the first time it is seen. When it was first seen is kept with the task's state; it goes when
a run at least a day later finds it the same, and one that is found whole in between starts again. A run that finds more than
a small share of an organisation's reports gone (``MAY_GO``) takes none of them and says so. Two reports are no large share, so
a graph in which a whole kind of the organisation's things is not there (``_lacks``) is told apart first: it takes nothing. That
also keeps a stray file for good where such a kind is truly gone: a file kept too long can be removed later, one removed wrongly
can't be had back. What fails to be looked up is not gone.

By default it only says what it would take (dry run). What was seen on those days does not count once it takes: whoever switches
that on has a day to read what is due.

It works where ``DATA_STORE`` is one of ``STORES``. On any other it reads and removes nothing and says so once a process.

Only what nobody can open goes. A report whose maker was removed stays as long as anybody else is given it.
"""

from __future__ import annotations

import json
import logging
import os
from itertools import batched
from typing import TYPE_CHECKING, Any, Final

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.core.org_context import for_org
from app.models.entities import ArtifactType, LifecycleStatus, RecordType
from app.services.artifact_registry.erasure import ArtifactEraser, BlobPurger
from app.services.artifact_registry.lineage import every_source, parse_provenance
from app.services.graph_db.conditions import EdgeSpec
from app.services.janitor.kb_abandoned_uploads import (
    LOGGED_IDS,
    remove_unlinked,
    unlinked_documents,
)
from app.services.janitor.settings import DAY_MS, HOUR_MS
from app.services.janitor.task import BatchResult, JanitorContext
from app.services.janitor.tasks.orgs import advance, org_ids, position
from app.services.storage_documents import StorageDocuments
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.messaging.interface.producer import IMessagingProducer

NAME = "dashboardReports"
# The graph stores it removes on. Not a setting.
STORES = frozenset({"neo4j", "postgres"})
# What storage lists the files of reports under (``versioning.REPORTS_FOLDER``).
REPORTS_PREFIX = "artifacts/dashboards/reports/"
# A kind of thing is looked at to its end before any of it is taken: only then is it known how large a share is gone.
_REPORTS, _FILES = "reports", "files"
_TAKE = {_REPORTS: "takeReports", _FILES: "takeFiles"}
_PHASES = (_REPORTS, _TAKE[_REPORTS], _FILES, _TAKE[_FILES])
SEEN_TWICE_AFTER_MS: Final = DAY_MS
# Of an organisation's reports, and of its files, no more than this share may be gone at once, and FEW always may.
MAY_GO: Final = 0.10
FEW: Final = 2
# How many of an organisation's reports, and files, and of everybody's together, are remembered as gone. The rest has its turn later.
SEEN_OF_ONE: Final = 200
SEEN_OF_ALL: Final = 2000
# A run that stopped for longer looks at the organisation again before it takes anything.
LOOKED_LATELY_MS: Final = 12 * HOUR_MS
# A report can hold 20,000 ids of its sources.
REPORTS_PAGE = 20
FILES_PAGE = 2000
TAKEN_AT_ONCE = 20
# How many of a kind are read to know that the graph holds that kind, and in how many pages a record that is no artifact is looked for.
SIGNS = 100
SIGN_PAGES = 10
# With none of these an organisation has nothing left, or the graph is empty: an error. Without another kind the graph is not whole.
_NOTHING_LEFT = {"reports", "records of reports", "containers", "apps", "permissions"}
IDS_AT_ONCE = 500
_RECORDS, _ARTIFACTS = CollectionNames.RECORDS.value, CollectionNames.ARTIFACTS.value
_PLACES = (_RECORDS, CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value)
# Why something is gone: the id of a source that is, or of a record that is no report, or one of these.
_NOBODYS: Final = "nobody's"
_UNNAMED: Final = "unnamed"


class _Look:
    """One organisation's turn in a run, as it is kept in the cursor: what was looked at, and what was gone and since when."""

    def __init__(self, cursor: dict[str, Any], org: str, now_ms: int) -> None:
        started = cursor.get("started") if cursor.get("org") == org else None
        self.goes_on = isinstance(started, int) and now_ms - started <= LOOKED_LATELY_MS
        self.started: int = started if self.goes_on else now_ms  # type: ignore[assignment]
        self.now_ms = now_ms
        self.looked, self.gone = (int(cursor.get("looked") or 0), int(cursor.get("gone") or 0)) if self.goes_on else (0, 0)
        self.told_lacks = self.goes_on and cursor.get("toldLacks") is True

    def note(self, seen: dict[str, dict[str, Any]], item: str, why: set[str], room: int) -> None:
        """``item`` was looked at. A thing is only the same one as before if it is gone for the same reason."""
        self.looked += 1
        if not why:
            _ = seen.pop(item, None)
            return
        self.gone += 1
        before = seen.get(item)
        if before is not None and before["why"] in why:
            before["last"] = self.started
        elif before is not None or room > 0:
            # What nobody was given goes whole, so that says more than a source that is gone too.
            seen[item] = {"why": _NOBODYS if _NOBODYS in why else min(why), "first": self.now_ms, "last": self.started}

    @property
    def too_many(self) -> bool:
        return self.gone > FEW and self.gone > self.looked * MAY_GO

    def due(self, seen: dict[str, dict[str, Any]]) -> list[str]:
        return sorted(i for i, s in seen.items() if s["last"] == self.started and self.now_ms - s["first"] >= SEEN_TWICE_AFTER_MS)


class DashboardReportsTask:
    name = NAME
    interval_seconds = 86400.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ("abandonedUploadHours",)

    def __init__(
        self, *, blobs: BlobPurger | None = None, storage: Callable[[JanitorContext], StorageDocuments] | None = None,
        producer: Callable[[JanitorContext], IMessagingProducer | None] | None = None,
    ) -> None:
        self._blobs = blobs
        self._storage = storage or (lambda ctx: StorageDocuments(ctx.raw_config_service, ctx.logger))
        self._producer = producer or (lambda ctx: getattr(ctx.app_container, "messaging_producer", None))
        self._told_store = False

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            return BatchResult()
        # Read as GraphDBProviderFactory does. What was seen is forgotten: it says nothing of the store that comes next.
        if (store := os.getenv("DATA_STORE", "arangodb").lower()) not in STORES:
            if not self._told_store:
                ctx.logger.warning("janitor.dashboard_reports_not_on_this_store", extra={"graph_store": store})
            self._told_store = True
            return BatchResult(cursor={})
        orgs = await org_ids(graph)
        # What a dry run saw, or one that didn't say which it was, is forgotten by the first that takes: it looks from the start.
        cursor = ctx.cursor if ctx.dry_run or ctx.cursor.get("dryRun") is False else {}
        every: dict[str, dict[str, dict[str, Any]]] = {o: s for o, s in (cursor.get("seen") or {}).items() if o in orgs}
        where = position(cursor, orgs, _PHASES)
        if where is None:
            return BatchResult(cursor={"seen": every, "dryRun": ctx.dry_run})
        org, phase, after = where
        look = _Look(cursor, org, ctx.now_ms)
        if not look.goes_on:
            phase, after = _PHASES[0], None
        kind = next(k for k in _TAKE if phase in (k, _TAKE[k]))
        seen = every.setdefault(org, {}).setdefault(kind, {})
        room = min(SEEN_OF_ONE - len(seen), SEEN_OF_ALL - sum(len(s) for of in every.values() for s in of.values()))
        result = BatchResult()
        more: str | None = None
        with for_org(org, job=f"janitor.{NAME}"):
            try:
                if phase == kind:
                    if after is None:
                        look.looked = look.gone = 0
                    more = await (self._reports if kind == _REPORTS else self._files)(ctx, graph, org, after, look, seen, room, result)
                    if more is None:
                        lacks = await _lacks(graph, org) if look.gone else []
                        phase = self._weigh(ctx, org, kind, look, seen, lacks, result)
                else:
                    more = await self._take(ctx, graph, org, kind, after, look, seen, result)
            except Exception as exc:
                # One organisation that can't be read must not hold back those after it. Its rest is looked at tomorrow.
                result.failed += 1
                log_failure(ctx.logger, "janitor.dashboard_reports_unread", exc, include_error_text=False, org_id=org, phase=phase)
                phase = _TAKE[kind]
        nxt = advance(orgs, _PHASES, org, phase, more, page_full=more is not None)
        kept = {o: some for o, of in every.items() if (some := {k: s for k, s in of.items() if s})}
        turn = {"started": look.started, "looked": look.looked, "gone": look.gone, "toldLacks": look.told_lacks}
        result.cursor = {**(nxt or {}), **(turn if nxt and nxt["org"] == org else {}), "seen": kept, "dryRun": ctx.dry_run}
        result.more = nxt is not None
        return result

    async def _reports(
        self, ctx: JanitorContext, graph: IGraphDBProvider, org: str, after: str | None, look: _Look,
        seen: dict[str, dict[str, Any]], room: int, result: BatchResult,
    ) -> str | None:
        page = await graph.get_documents_paginated(
            _ARTIFACTS, limit=REPORTS_PAGE, filters={"orgId": org, "artifactType": ArtifactType.DASHBOARD_SNAPSHOT.value},
            sort_field="_key", after_key=after, raise_on_error=True)
        result.processed += len(page)
        _note(look, seen, await _reports_gone(ctx, graph, org, page, result), room)
        return _key(page[-1]) if len(page) == REPORTS_PAGE else None

    async def _files(
        self, ctx: JanitorContext, graph: IGraphDBProvider, org: str, after: str | None, look: _Look,
        seen: dict[str, dict[str, Any]], room: int, result: BatchResult,
    ) -> str | None:
        # shortcut: every file of a report is listed each day; remember how far an organisation was looked at, as
        # kbAbandonedUploads does, if that gets slow.
        items, more = await self._storage(ctx).page_kb_uploads(
            org, created_after=0, created_before=ctx.now_ms - ctx.settings.age_ms("abandonedUploadHours"),
            after=json.loads(after) if after else None, scan=FILES_PAGE, prefix=REPORTS_PREFIX)
        ids = sorted({str(item["_id"]) for item in items})
        result.processed += len(ids)
        _note(look, seen, await _files_gone(graph, org, ids), room)
        return json.dumps(more) if more else None

    def _weigh(
        self, ctx: JanitorContext, org: str, kind: str, look: _Look, seen: dict[str, dict[str, Any]], lacks: list[str],
        result: BatchResult,
    ) -> str:
        """Everything of a kind was looked at: which phase is over, so that what is due is taken or passed over."""
        for item in [i for i, s in seen.items() if s["last"] != look.started]:
            del seen[item]
        if not look.gone:
            return _TAKE[kind]
        said = {"org_id": org, "what": kind, "looked_at": look.looked, "gone": look.gone, "dry_run": ctx.dry_run}
        if lacks:
            result.skipped += look.gone
            self._not_whole(ctx, look, seen, said, lacks)
            return _TAKE[kind]
        if look.too_many:
            # Forgotten too: once the graph is whole again, or this many are meant to go, the two days start anew.
            seen.clear()
            result.skipped += look.gone
            ctx.logger.error("janitor.dashboard_reports_too_many_gone", extra={**said, "may_go": MAY_GO})
            return _TAKE[kind]
        due = look.due(seen)
        result.skipped += look.gone - len(due)
        ctx.logger.info("janitor.dashboard_reports_gone", extra={
            **said, "remembered": len(seen), "due": len(due), "for_example": due[:LOGGED_IDS]})
        return kind

    @staticmethod
    def _not_whole(ctx: JanitorContext, look: _Look, seen: dict[str, dict[str, Any]], said: dict[str, Any], lacks: list[str]) -> None:
        """Nothing seen in such a graph counts. Said once in an organisation's turn, for its reports and its files."""
        seen.clear()
        if not look.told_lacks:
            level = logging.ERROR if _NOTHING_LEFT.intersection(lacks) else logging.WARNING
            ctx.logger.log(level, "janitor.dashboard_reports_graph_lacks", extra={**said, "lacks": lacks})
        look.told_lacks = True

    async def _take(
        self, ctx: JanitorContext, graph: IGraphDBProvider, org: str, kind: str, after: str | None, look: _Look,
        seen: dict[str, dict[str, Any]], result: BatchResult,
    ) -> str | None:
        due = [i for i in look.due(seen) if after is None or i > after]
        some = due[:TAKEN_AT_ONCE]
        if not some:
            return None
        # Looked up once more: the look that found them can be half a day old.
        if lacks := await _lacks(graph, org):
            result.skipped += len(due)
            self._not_whole(ctx, look, seen, {"org_id": org, "what": kind, "dry_run": ctx.dry_run}, lacks)
            return None
        if kind == _REPORTS:
            gone = await _reports_gone(ctx, graph, org, await graph.get_nodes_by_field_in(_ARTIFACTS, "id", some, raise_on_error=True), result)
        else:
            gone = await _files_gone(graph, org, some)
        eraser = ArtifactEraser(graph, self._purger(ctx, graph))
        unnamed: list[str] = []
        for item in some:
            why = seen[item]["why"]
            if why not in gone.get(item, ()):
                del seen[item]
            elif why == _UNNAMED:
                unnamed.append(item)
            elif kind == _REPORTS and why != _NOBODYS:
                await self._remove(ctx, result, seen, "content", item, org, eraser.take_content, item)
            else:
                await self._remove(ctx, result, seen, "report", item, org, eraser.erase_one, item if why == _NOBODYS else why)
        if unnamed and not ctx.dry_run and not await remove_unlinked(ctx, self._producer(ctx), org, unnamed, task=NAME):
            result.failed += len(unnamed)
        else:
            for item in unnamed:
                self._gone(ctx, result, seen, "file", item, org)
        return some[-1] if len(due) > len(some) else None

    async def _remove(
        self, ctx: JanitorContext, result: BatchResult, seen: dict[str, dict[str, Any]], what: str, item: str, org: str,
        remove: Callable[[str, str], Any], artifact: str,
    ) -> None:
        if not ctx.dry_run:
            try:
                if await remove(org, artifact) is False:
                    result.failed += 1
                    ctx.logger.warning("janitor.dashboard_report_refused", extra={"org_id": org, "what": what, "item_id": item})
                    return
            except Exception as exc:
                result.failed += 1
                log_failure(ctx.logger, "janitor.dashboard_report_kept", exc, include_error_text=False, org_id=org, what=what, item_id=item)
                return
        self._gone(ctx, result, seen, what, item, org)

    @staticmethod
    def _gone(ctx: JanitorContext, result: BatchResult, seen: dict[str, dict[str, Any]], what: str, item: str, org: str) -> None:
        result.deleted += 1
        if not ctx.dry_run:
            del seen[item]
        event = "janitor.dashboard_report_would_be_removed" if ctx.dry_run else "janitor.dashboard_report_removed"
        ctx.logger.info(event, extra={"org_id": org, "what": what, "item_id": item, "dry_run": ctx.dry_run})

    def _purger(self, ctx: JanitorContext, graph: IGraphDBProvider) -> BlobPurger:
        if self._blobs is None:
            from app.modules.transformers.blob_storage import BlobStorage

            self._blobs = BlobStorage(logger=ctx.logger, config_service=ctx.raw_config_service, graph_provider=graph)
        return self._blobs


def _note(look: _Look, seen: dict[str, dict[str, Any]], gone: dict[str, set[str]], room: int) -> None:
    for item, why in gone.items():
        before = len(seen)
        look.note(seen, item, why, room)
        room -= len(seen) - before


async def _reports_gone(
    ctx: JanitorContext, graph: IGraphDBProvider, org: str, docs: list[dict[str, Any]], result: BatchResult,
) -> dict[str, set[str]]:
    """For each report that still holds something, why it must not: nothing for one that is whole. One that can't be read is
    said, passed over and left out: another day won't mend it, and it holds back no other."""
    sources: dict[str, set[str]] = {}
    for doc in docs:
        key = _key(doc)
        if not key or doc.get("lifecycleStatus") == LifecycleStatus.SOURCE_REMOVED.value:
            continue
        # It was written with what it is made from. One that says nothing of it can't be read, not even by its owner.
        if entries := parse_provenance(key, doc.get("provenance")):
            sources[key] = {i for entry in entries for i in every_source(entry)}
        else:
            result.skipped += 1
            ctx.logger.warning("janitor.dashboard_report_unread", extra={"org_id": org, "item_id": key})
    there = await _still_there(graph, _PLACES, set().union(*sources.values()))
    given = await graph.keys_with_edges(_RECORDS, sorted(sources), match=(EdgeSpec(CollectionNames.PERMISSION.value, "in"),))
    return {key: (ids - there) | (set() if key in given else {_NOBODYS}) for key, ids in sources.items()}


async def _lacks(graph: IGraphDBProvider, org: str) -> list[str]:
    """Of what the graph must hold for something of the organisation to be known as gone from it, the kinds of which it holds
    nothing. A source can be a record, a container or an app, and which of them a missing id was isn't known."""

    async def some(collection: str, after: str | None = None, **more: str) -> list[dict[str, Any]]:
        return await graph.get_documents_paginated(
            collection, limit=SIGNS, filters={"orgId": org, **more}, sort_field="_key", after_key=after, raise_on_error=True)

    async def only_collections() -> bool:
        """An organisation with nothing but collections has no container. An app that is none, or a record that came from a source,
        says that there were some."""
        page = apps
        while page:
            if any(row.get("type") != Connectors.KNOWLEDGE_BASE.value for row in page):
                return False
            page = await some(CollectionNames.APPS.value, _key(page[-1])) if len(page) == SIGNS else []
        return bool(apps) and not await some(_RECORDS, origin=OriginTypes.CONNECTOR.value)

    given = (EdgeSpec(CollectionNames.PERMISSION.value, "in"),)
    apps = await some(CollectionNames.APPS.value)
    reports = [_key(row) for row in await some(_ARTIFACTS, artifactType=ArtifactType.DASHBOARD_SNAPSHOT.value)]
    records = await _still_there(graph, (_RECORDS,), set(reports))
    groups = [_key(row) for row in await some(CollectionNames.RECORD_GROUPS.value)]
    record_given = bool(records) and bool(await graph.keys_with_edges(_RECORDS, sorted(records), match=given))
    # Artifacts have records too. They stay when what was synced is lost, and say nothing of it.
    others, after = False, None
    for _ in range(SIGN_PAGES):
        page = await some(_RECORDS, after)
        others = others or any(row.get("recordType") != RecordType.ARTIFACT.value for row in page)
        record_given = record_given or bool(page and await graph.keys_with_edges(_RECORDS, [_key(row) for row in page], match=given))
        if (others and record_given) or len(page) < SIGNS:
            break
        after = _key(page[-1])
    group_given = bool(groups) and bool(await graph.keys_with_edges(CollectionNames.RECORD_GROUPS.value, groups, match=given))
    held = {
        "reports": reports, "records of reports": records, "containers": groups or await only_collections(), "apps": apps,
        "permissions": record_given or group_given, "users": await some(CollectionNames.USERS.value),
        "permissions on records": record_given, "other records": others,
    }
    return [kind for kind, of in held.items() if not of]


async def _files_gone(graph: IGraphDBProvider, org: str, ids: list[str]) -> dict[str, set[str]]:
    """For each file why nothing leads to it: no record names it, or one that is no report and that nobody was given."""
    unnamed = set(await unlinked_documents(graph, org, ids))
    gone: dict[str, set[str]] = {i: {_UNNAMED} if i in unnamed else set() for i in ids}
    named_by: dict[str, set[str]] = {}
    for some in batched([i for i in ids if i not in unnamed], IDS_AT_ONCE):
        for row in await graph.get_records_by_external_ids(org, list(some), [Connectors.CODING_SANDBOX.value]):
            named_by.setdefault(row["externalRecordId"], set()).add(row["id"])
    reports = await _still_there(graph, (_ARTIFACTS,), set().union(*named_by.values()))
    left = set().union(*named_by.values()) - reports
    given = await graph.keys_with_edges(
        _RECORDS, sorted(left), match=(EdgeSpec(CollectionNames.PERMISSION.value, "in"),)) if left else set[str]()
    return gone | {file: records for file, records in named_by.items() if not records & (reports | given)}


async def _still_there(graph: IGraphDBProvider, collections: Iterable[str], ids: set[str]) -> set[str]:
    """Those of ``ids`` that are in one of ``collections``. A failed read raises."""
    there: set[str] = set()
    for collection in collections:
        for some in batched(sorted(ids - there), IDS_AT_ONCE):
            rows = await graph.get_nodes_by_field_in(collection, "id", list(some), return_fields=["id"], raise_on_error=True)
            there |= {_key(row) for row in rows}
    return there & ids


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


__all__ = ["NAME", "REPORTS_PREFIX", "DashboardReportsTask"]
