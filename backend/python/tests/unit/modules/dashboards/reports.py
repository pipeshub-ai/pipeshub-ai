"""Reports made as the service makes them: the answer from a reference world held in memory, the file in the real artifact
registry over its in-memory graph, whose access check is the world's own."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from app.config.constants.arangodb import CollectionNames
from app.modules.dashboards import source
from app.modules.dashboards.limits import Limits
from app.modules.dashboards.opened import open_report
from app.modules.dashboards.report import Report, make_report, read_report
from app.services.artifact_registry.access import reader_edge
from app.services.artifact_registry.lineage import every_source, parse_provenance
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.unit.modules.dashboards import served
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

    from app.modules.dashboards.contract import Definition, TileRef
    from app.modules.dashboards.plan import QueryRun
    from app.modules.dashboards.result import RunOutcome
    from app.modules.dashboards.viewer import Viewer
    from app.services.artifact_registry.models import ArtifactProvenance

RECORDS, ARTIFACTS, USERS = (c.value for c in (CollectionNames.RECORDS, CollectionNames.ARTIFACTS, CollectionNames.USERS))
PERMISSION = CollectionNames.PERMISSION.value
SHARED_AT = 1_781_000_000_000
TILE = {"title": "Open work", "width": "half", "query": "q"}


@contextlib.contextmanager
def naming_no_record(tiles: Collection[TileRef], *, ends: str | None = None, but: int = 0) -> Iterator[list[tuple[QueryRun, RunOutcome]]]:
    """The runs that serve any of ``tiles`` give their numbers and do not say of which records, ``but`` for so many. They end ``first`` or ``last``
    of all, or as they come. Gives every run and its outcome, in the order they ended."""
    run_it = source.RecordsSource.run
    ended: list[tuple[QueryRun, RunOutcome]] = []
    over = {True: asyncio.Event(), False: asyncio.Event()}

    async def run(self: source.RecordsSource, viewer: Viewer, run: QueryRun, deadline: float) -> RunOutcome:
        silent = not {*tiles}.isdisjoint(run.tiles)
        outcome = await run_it(self, viewer, run, deadline)
        if ends is not None and silent is (ends == "last"):
            await over[not silent].wait()
        if silent and outcome.result is not None:
            outcome.result.matched_ids = frozenset(sorted(outcome.result.matched_ids)[:but])
        ended.append((run, outcome))
        over[silent].set()
        return outcome

    with patch.object(source.RecordsSource, "run", new=run):
        yield ended


@contextlib.contextmanager
def stored_in(blobs: FakeBlobStore) -> Iterator[None]:
    """The bytes of an artifact are read from ``blobs`` instead of over HTTP."""
    async def fetch(*, org_id: str, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
        return await blobs.get_buffer(org_id, storage_document_id, version)

    with patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new=fetch):
        yield


class Registry(FakeGraphProvider):
    """The graph the artifact registry reads. Who may open a record of the world, or a container, the world says; who may open
    an artifact, its own edges."""

    def __init__(self, store: served.Store) -> None:
        super().__init__()
        self.store = store
        for record in store.records.values():
            self.nodes[RECORDS][record.id] = {
                "_key": record.id, "id": record.id, "orgId": w.ORG, "recordType": record.kind, "recordName": record.name}
        for asker in w.ASKERS:
            self.add_user(asker)
            self.users[asker]["orgId"] = w.ORG
            self.nodes[USERS][asker] = {"_key": asker, "userId": asker, "orgId": w.ORG}
            self.access.user(asker, w.ORG)
        self._of_artifacts = self.check_access
        self.check_access = self._check  # type: ignore[method-assign]
        # Record ids nobody opens any more, and those one person lost: (person, record).
        self.lost: set[tuple[str, str]] = set()

    async def _check(self, user_key: str, org_id: str, *, node_ids: Collection[str], **more: Any) -> AccessCheck:  # noqa: ANN401
        ids = list(node_ids)
        own = await self._of_artifacts(user_key, org_id, node_ids=[i for i in ids if i in self.nodes[ARTIFACTS]], **more)
        access = await self.store.get_knowledge_hub_access_v3(user_key, org_id)
        world = await self.store.check_access(user_key, org_id, node_ids=ids, access=access)
        # An app is a place to count in too, for whoever has it; the world's own check is asked about records and containers.
        apps = {w.RECORD_LEVEL_APP, *w.APP_GRANTS.get(user_key, ())}
        live = {i for i in {*world.node_ids, *(apps & {*ids})} if (user_key, i) not in self.lost and not self.nodes[RECORDS].get(i, {}).get("isDeleted")}
        return AccessCheck(node_ids=frozenset({*own.node_ids, *live}))


class Place:
    """One world, and the registry its reports are kept in."""

    def __init__(self, records: list[w.Record], store: served.Store | None = None) -> None:
        self.store = store or served.Store(records)
        self.graph, self.blobs, self.leases = Registry(self.store), FakeBlobStore(), served.Leases()

    async def make(self, definition: Definition, request: t.Request, **flags: bool) -> Report:
        settings = served.config(include_demo=request.demo_on, asker=request.asker, **flags)
        return await make_report(
            definition, lambda: served.viewer(self.store, request, settings), Limits(self.leases), org_id=w.ORG,
            user_id=request.asker, graph=self.graph, blobs=self.blobs, config_service=settings)  # type: ignore[arg-type]

    async def give(self, report: Report, *readers: str) -> None:
        """As if it had been shared while they could open all of it."""
        await self.graph.batch_create_edges(self.edges(report.artifact_id, *readers), PERMISSION)

    @staticmethod
    def edges(report: str, *readers: str) -> list[dict[str, Any]]:
        return [reader_edge(who, report, direct=True, chat=False, now=SHARED_AT) for who in readers]

    async def open(self, report: Report | str, who: str, **flags: bool) -> dict[str, Any]:
        """The report as the service shows it to ``who`` now."""
        settings = served.config(include_demo=True, asker=who, **flags)
        with stored_in(self.blobs):
            return await open_report(
                report if isinstance(report, str) else report.artifact_id,
                lambda: served.viewer(self.store, t.Request(who, demo_on=True), settings), org_id=w.ORG, user_id=who,
                graph=self.graph, blobs=self.blobs)

    async def stored(self, report: Report) -> bytes:
        document = self.graph.nodes[RECORDS][report.artifact_id]["externalRecordId"]
        return await self.blobs.get_buffer(w.ORG, document)

    async def content(self, report: Report) -> dict[str, Any]:
        return read_report(await self.stored(report))

    def made_from(self, report: Report) -> ArtifactProvenance:
        (entry,) = parse_provenance(report.artifact_id, self.graph.nodes[ARTIFACTS][report.artifact_id]["provenance"])
        return entry

    def sources(self, report: Report) -> set[str]:
        return set(every_source(self.made_from(report)))
