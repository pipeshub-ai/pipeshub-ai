"""Reports of dashboards on real servers (Neo4j, ArangoDB and PostgreSQL): made from what the store counts for a person, kept by
the real artifact registry in the same store, and given only to people for whom that store opens every record in them.

The rules one by one are in ``unit/modules/dashboards/test_report_access.py``. The world is written as in
``test_dashboard_tiles_real_backends.py``, whose docstring says how to start the servers. Only the stored files are a fake.
"""

from __future__ import annotations

import contextlib
import json
import os
from typing import TYPE_CHECKING, Any

import pytest

import app.core.db.uow as uow
from app.config.constants.arangodb import CollectionNames as C
from app.models.entities import LifecycleStatus
from app.modules.dashboards.limits import Limits
from app.modules.dashboards.opened import NoSuchReport, ReportClosed, open_report
from app.modules.dashboards.report import Report, make_report, read_report
from app.modules.retrieval.person_identity import people_of
from app.services.artifact_registry.access import (
    AccessPolicy,
    ArtifactNotFoundError,
    reader_edge,
)
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.artifact_registry.gallery import (
    ArtifactGalleryService,
    ArtifactListQuery,
)
from app.services.artifact_registry.lineage import LineageTracker, every_source
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.sharing import (
    ArtifactSharingService,
    InvalidShareTargetError,
)
from tests.integration.graph_db.postgres.pg_support import OrgBound
from tests.integration.graph_db.test_dashboard_tiles_real_backends import (  # noqa: F401 - `store` is a fixture
    Written,
    roles_are_known,
    store,
    written,
)
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.reports import stored_in
from tests.unit.modules.dashboards.test_report_sources import named_in, opens_place
from tests.unit.modules.dashboards.test_tiles_against_reference import (
    said_by_a_dashboard,
)
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.services.artifact_registry.fakes import FakeBlobStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Which stores: here by name, for the list of files that have a PostgreSQL case (scripts/pg_shared_graph_files.py).
pytestmark = [
    pytest.mark.integration, pytest.mark.timeout(1200),
    pytest.mark.parametrize("store", ["neo4j", "arango", "postgres", "postgres_kg"], indirect=True),
]

# A tenth of the worlds whose tiles are compared (test_dashboard_tiles_real_backends.py): 5 a pull request, 60 fresh ones each night.
WORLDS = max(5, int(os.environ.get("DASHBOARD_WORLDS", "50")) // 10)
SEED = int(os.environ.get("DASHBOARD_SEED", "9300"))
NUMBER = {"type": "number", "title": "Escalations at Initech", "width": "half", "query": "q"}
TABLE = {**NUMBER, "type": "table", "columns": ["title"], "sort": "newest", "rows": 5}


class Kept:
    def __init__(self, world: Written) -> None:
        self.world, self.graph, self.blobs = world, world.graph, FakeBlobStore()

    def actor(self, who: str) -> Actor:
        return Actor(org_id=self.world.org, user_id=self.world.id(who))

    async def make(self, *where: Any, tiles: Sequence[dict[str, Any]] = (NUMBER, TABLE)) -> Report:  # noqa: ANN401
        definition = self.world.asked(served.definition(list(tiles), {"q": where}))
        return await make_report(
            definition, lambda: self.world.viewer(t.Request(w.ADMIN)), Limits(served.Leases()), org_id=self.world.org,
            user_id=self.world.id(w.ADMIN), graph=self.graph, blobs=self.blobs, config_service=served.config())  # type: ignore[arg-type]

    async def stored(self, report: Report) -> bytes:
        record = await self.graph.get_document(report.artifact_id, C.RECORDS.value)
        return await self.blobs.get_buffer(self.world.org, record["externalRecordId"])

    async def opens(self, report: Report, who: str) -> bool:
        """By its id and in the person's own list, which agree."""
        try:
            _ = await AccessPolicy(self.graph).authorize_version(self.actor(who), report.artifact_id)
            opened = True
        except ArtifactNotFoundError:
            opened = False
        listed = await ArtifactGalleryService(self.graph).list(self.actor(who), ArtifactListQuery())
        assert (report.artifact_id in {i.artifact_id for i in listed.items}) is opened
        return opened

    async def share(self, report: Report, *people: str) -> int:
        return await ArtifactSharingService(self.graph).share(
            self.actor(w.ADMIN), report.artifact_id, [self.world.id(p) for p in people])

    async def shown(self, report: Report, who: str) -> dict[str, Any]:
        with stored_in(self.blobs):
            return await open_report(
                report.artifact_id, lambda: self.world.viewer(t.Request(who)), org_id=self.world.org, user_id=self.world.id(who),
                graph=self.graph, blobs=self.blobs)

    async def unset_report(self, report: Report, who: str) -> None:
        assert await self.graph.delete_edge(
            self.world.id(who), C.USERS.value, report.artifact_id, C.RECORDS.value, C.PERMISSION.value)

    async def unset(self, record: str, who: str) -> None:
        assert await self.graph.delete_edge(
            self.world.id(who), C.USERS.value, self.world.id(record), C.RECORDS.value, C.PERMISSION.value)


@contextlib.asynccontextmanager
async def keeping(graph: IGraphDBProvider, records: list[w.Record]) -> AsyncIterator[Kept]:
    async with written(graph, records) as world:
        kept = Kept(world)
        try:
            yield kept
        finally:
            while (await ArtifactEraser(kept.graph, kept.blobs).erase_org(world.org)).remaining:
                pass


async def test_the_sources_are_what_is_shown_and_decide_who_reads_it(store: IGraphDBProvider) -> None:  # noqa: F811
    """Over generated worlds, by the reference: what this store counts for each asker is what their report is made from, and
    whoever it is given to reads it as long as this store opens all of that for them."""
    cases = [c for c in said_by_a_dashboard(SEED, WORLDS + WORLDS // 5 + 1) if roles_are_known(c[0])][:WORLDS]
    assert len(cases) == WORLDS
    wrong: list[Any] = []
    read = 0
    for case, definition in cases:
        by_id = {record.id: record for record in case.records}
        async with keeping(store, case.records) as kept:
            world = kept.world
            for request in case.requests:
                report = await make_report(
                    world.asked(definition), lambda world=world, request=request: world.viewer(request), Limits(served.Leases()), org_id=world.org,
                    user_id=world.id(request.asker), graph=kept.graph, blobs=kept.blobs, config_service=served.config())  # type: ignore[arg-type]
                content = world.said(read_report(await kept.stored(report)))
                (entry,) = await LineageTracker(kept.graph).provenance_of(report.artifact_id)
                sources = {i.removeprefix(f"{world.org}-") for i in every_source(entry)}
                want = {record.id for record in t.count(case.records, case.tile, request).matched} | named_in(case, content)
                if content["tiles"][0]["status"] == "ok" and sources != want:
                    wrong.append((case.seed, request, "sources", sorted(sources ^ want)))
                for reader in w.ASKERS:
                    if reader != request.asker:      # as if it had been shared while they could open all of it
                        await kept.graph.batch_create_edges(
                            [reader_edge(world.id(reader), report.artifact_id, direct=True, chat=False, now=1)], C.PERMISSION.value)
                    opens = all(w.readable(by_id[i], reader) if i in by_id else opens_place(i, reader) for i in sources)
                    given = await kept.opens(report, reader)
                    if given is not (opens and (reader == request.asker or not report.only_for_maker)):
                        wrong.append((case.seed, request, reader, "given", given, sorted(sources)))
                    read += given and reader != request.asker
    assert not wrong, f"{len(wrong)} wrong; the first: {wrong[0]}"
    assert read, "nobody was given a report"


async def test_a_report_opens_with_every_record_in_it(store: IGraphDBProvider) -> None:  # noqa: F811
    async with keeping(store, tickets("a", 3)) as kept:
        world = kept.world
        report = await kept.make(TICKETS)
        assert report.only_for_maker == ()
        (entry,) = await LineageTracker(kept.graph).provenance_of(report.artifact_id)
        assert entry.source_record_ids == sorted(world.id(r.id) for r in tickets("a", 3))
        assert (await kept.opens(report, w.ADMIN), await kept.opens(report, w.RESTRICTED)) == (True, False)

        # The colleague was given none of the tickets.
        with pytest.raises(InvalidShareTargetError, match="Not everyone"):
            await kept.share(report, w.RESTRICTED, w.COLLEAGUE)
        assert (await kept.opens(report, w.RESTRICTED), await kept.opens(report, w.COLLEAGUE)) == (False, False)

        assert await kept.share(report, w.RESTRICTED) == 1
        assert await kept.opens(report, w.RESTRICTED)
        await kept.unset("a-001", w.RESTRICTED)
        assert (await kept.opens(report, w.ADMIN), await kept.opens(report, w.RESTRICTED)) == (True, False)

        doc = await kept.graph.get_document(report.artifact_id, C.ARTIFACTS.value)
        record = await kept.graph.get_document(report.artifact_id, C.RECORDS.value)
        assert "Initech" not in json.dumps([doc, record], default=str)


async def test_a_container_that_is_named_has_to_open_too(store: IGraphDBProvider) -> None:  # noqa: F811
    """The record is shared with the person by itself, its container is not."""
    records = tickets("a", 1, container="c-break", direct=frozenset(w.ASKERS))
    async with keeping(store, records) as kept:
        world = kept.world
        plain, naming = await kept.make(TICKETS), await kept.make(TICKETS, {"field": "container", "in": ["c-break"]})
        sources = [(await LineageTracker(kept.graph).provenance_of(r.artifact_id))[0].source_record_ids for r in (plain, naming)]
        assert sources == [[world.id("a-000")], sorted([world.id("a-000"), world.id("c-break")])]
        assert await kept.share(plain, w.RESTRICTED) == 1
        with pytest.raises(InvalidShareTargetError, match="Not everyone"):
            await kept.share(naming, w.RESTRICTED)


async def test_the_deletion_of_one_of_2500_records_takes_the_content(store: IGraphDBProvider) -> None:  # noqa: F811
    async with keeping(store, tickets("a", 2500)) as kept:
        world = kept.world
        report = await kept.make(TICKETS)
        assert [x["reason"] for x in report.only_for_maker] == ["too_many_records"]
        assert await kept.opens(report, w.ADMIN)
        with pytest.raises(InvalidShareTargetError, match="for you only"):
            await kept.share(report, w.COLLEAGUE)

        eraser, erased, after = ArtifactEraser(kept.graph, kept.blobs), 0, None
        while True:
            page = await eraser.redact_records(world.org, [world.id("a-2499")], [], after=after)
            erased += page.artifacts
            if (after := page.next) is None:
                break
        assert erased == 1 and not kept.blobs.documents
        doc = await kept.graph.get_document(report.artifact_id, C.ARTIFACTS.value)
        assert doc is not None and doc["lifecycleStatus"] == LifecycleStatus.SOURCE_REMOVED.value


async def test_a_place_without_a_name_is_a_source(store: IGraphDBProvider) -> None:  # noqa: F811
    """A ticket whose title shows nothing, above two that the person it is shared with can open."""
    (above,) = tickets("above", 1, direct=frozenset({w.ADMIN}))
    above.name = "\u200b"
    async with keeping(store, [above, *tickets("below", 2, parent=above.id)]) as kept:
        report = await kept.make(TICKETS, {"field": "parent", "in": [above.id]})
        assert report.only_for_maker == ()
        with pytest.raises(InvalidShareTargetError, match="Not everyone"):
            await kept.share(report, w.RESTRICTED)
        assert (await ArtifactEraser(kept.graph, kept.blobs).redact_records(kept.world.org, [kept.world.id(above.id)], [])).artifacts == 1


@pytest.mark.parametrize(("app", "container"), [(w.RECORD_LEVEL_APP, "c-team"), (w.APP_LEVEL_APP, "c-app")])
async def test_an_app_that_is_named_is_a_source(store: IGraphDBProvider, app: str, container: str) -> None:  # noqa: F811
    """As a place to count in, an app stands beside the containers; whoever has it can open the report. The second gives all
    of its records to those who have it, and to nobody else."""
    async with keeping(store, tickets("a", 2, app=app, container=container)) as kept:
        report = await kept.make(TICKETS, {"field": "container", "in": [app]})
        (entry,) = await LineageTracker(kept.graph).provenance_of(report.artifact_id)
        assert kept.world.id(app) in (entry.source_record_ids or ())
        assert await kept.opens(report, w.ADMIN)
        if app == w.RECORD_LEVEL_APP:
            assert await kept.share(report, w.RESTRICTED) == 1
            assert await kept.opens(report, w.RESTRICTED)
        else:
            with pytest.raises(InvalidShareTargetError, match="Not everyone"):
                await kept.share(report, w.RESTRICTED)


async def test_people_are_kept_by_id_and_the_erase_of_one_leaves_no_name(store: IGraphDBProvider) -> None:  # noqa: F811
    """A colleague who was an outsider before they joined: the tickets still hold that node,
    which an erase of the member leaves. What the report holds of them has to be the node that goes."""
    async with keeping(store, tickets("a", 2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])) as kept:
        world, graph = kept.world, kept.graph
        outsider, member = world.id("p-outsider"), world.id(w.COLLEAGUE)
        await graph.batch_upsert_nodes(
            [{"id": outsider, "orgId": world.org, "fullName": "Colleague", "email": world.id("colleague@org.test"),
              "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.PEOPLE.value)
        for n in range(2):
            ticket = world.id(f"a-{n:03d}")
            assert await graph.delete_edge(ticket, C.RECORDS.value, member, C.USERS.value, C.ENTITY_RELATIONS.value)
            await graph.batch_create_entity_relations([
                {"_from": f"{C.RECORDS.value}/{ticket}", "_to": f"{C.PEOPLE.value}/{outsider}", "edgeType": w.ASSIGNEE, "createdAtTimestamp": 1}])

        bar = {**NUMBER, "type": "bar", "group_by": {"person_role": "assignee"}}
        report = await kept.make(TICKETS, {"person": {"role": "assignee", "ids": ["p-outsider"]}}, tiles=[NUMBER, bar])
        stored = await kept.stored(report)
        content = read_report(stored)
        assert content["people"] == [member]
        assert content["tiles"][1]["groups"] == [{"key": member, "count": 2}]
        assert {"kind": "person", "id": member} in content["tiles"][0]["sentence"]
        assert outsider.encode() not in stored and b"olleague@" not in stored and b"Colleague" not in stored

        assert [p.name for p in await people_of(graph, world.org, content["people"])] == ["Colleague"]
        await graph.delete_nodes_and_edges([member], C.USERS.value)
        assert await people_of(graph, world.org, content["people"]) == []


async def test_a_report_is_opened_with_the_names_its_reader_may_see(store: IGraphDBProvider) -> None:  # noqa: F811
    """The colleague is named to whoever can open a ticket that holds them, and is a person to everybody else. Who can't open
    the report is told since when they have it and from whom, never why."""
    people = [w.person_on(w.ASSIGNEE, w.COLLEAGUE)]
    async with keeping(store, tickets("a", 2, people=people)) as kept:
        world = kept.world
        await kept.graph.update_node(world.id(w.ADMIN), C.USERS.value, {"fullName": "Ada Maker"})
        bar = {**NUMBER, "type": "bar", "group_by": {"person_role": "assignee"}}
        report = await kept.make(TICKETS, {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}, tiles=[NUMBER, bar])
        with pytest.raises(NoSuchReport):
            await kept.shown(report, w.RESTRICTED)
        await kept.share(report, w.RESTRICTED)

        async def told(who: str) -> tuple[bool, Any]:
            number, bars = (await kept.shown(report, who))["tiles"]
            return "Colleague" in "".join(word["text"] for word in number["sentence"]), [(g["label"], g["count"]) for g in bars["groups"]]

        for who in (w.ADMIN, w.RESTRICTED):
            assert await told(who) == (True, [("Colleague", 2)])
        for n in range(2):
            assert await kept.graph.delete_edge(
                world.id(f"a-{n:03d}"), C.RECORDS.value, world.id(w.COLLEAGUE), C.USERS.value, C.ENTITY_RELATIONS.value)
        assert await told(w.RESTRICTED) == (False, [(None, 2)])

        for who in (w.ADMIN, w.RESTRICTED):
            await kept.unset("a-001", who)
        refused = {}
        for who in (w.ADMIN, w.RESTRICTED):
            with pytest.raises(ReportClosed) as closed:
                await kept.shown(report, who)
            refused[who] = closed.value
        assert (refused[w.ADMIN].own, refused[w.ADMIN].shared_by) == (True, None)
        assert (refused[w.RESTRICTED].own, refused[w.RESTRICTED].shared_by) == (False, "Ada Maker")
        assert refused[w.RESTRICTED].shared_at


async def test_a_deleted_source_is_told_from_a_closed_one_by_nobody(store: IGraphDBProvider) -> None:  # noqa: F811
    async with keeping(store, tickets("a", 3)) as kept:
        report = await kept.make(TICKETS)
        await kept.share(report, w.RESTRICTED)
        victim = kept.world.id("a-001")

        async def answers() -> list[Any]:
            return [(await kept.opens(report, who), (await ArtifactGalleryService(kept.graph).list(kept.actor(who), ArtifactListQuery())).counts)
                    for who in (w.ADMIN, w.RESTRICTED)]

        for who in (w.ADMIN, w.RESTRICTED):
            await kept.unset("a-001", who)
        closed = await answers()
        await kept.graph.update_node(victim, C.RECORDS.value, {"isDeleted": True, "deletedAtTimestamp": 2})
        trashed = await answers()
        await kept.graph.delete_nodes_and_edges([victim], C.RECORDS.value)
        deleted = await answers()
        assert (await ArtifactEraser(kept.graph, kept.blobs).redact_records(kept.world.org, [victim], [])).artifacts == 1
        assert closed == trashed == deleted == await answers()
        assert not closed[0][0] and not closed[1][0]


async def test_a_statement_that_fails_while_a_report_is_written_leaves_nothing(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Every statement in turn; only of its own one failure, so that what was written can be taken back."""
    client, name = ((uow.Tx, "_run") if isinstance(store, OrgBound) else (store.client, "execute_query") if hasattr(store, "client")
                    else (store.http_client, "execute_aql"))
    real, sent, at = getattr(client, name), 0, -1

    async def one_fails(*args: Any, **more: Any) -> Any:  # noqa: ANN401
        nonlocal sent
        sent += 1
        if sent - 1 == at:
            raise ConnectionError("the server went away")
        return await real(*args, **more)

    monkeypatch.setattr(client, name, one_fails)
    async with keeping(store, tickets("a", 2)) as kept:
        failed = 0
        for at in range(200):
            sent, before = 0, set(kept.blobs.documents)
            try:
                await kept.make(TICKETS)
            except Exception:
                failed += 1
                assert set(kept.blobs.documents) == before, at
            if sent <= at:
                break
        at = -1
        page = await kept.graph.get_documents_paginated(
            C.ARTIFACTS.value, limit=500, filters={"orgId": kept.world.org}, sort_field="_key", raise_on_error=True)
        assert failed and len(page) == len(kept.blobs.documents)
