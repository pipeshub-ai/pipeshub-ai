"""The daily clean-up of dashboards' reports (``app/services/janitor/tasks/dashboard_reports.py``) on real Neo4j and PostgreSQL servers,
the stores it removes on: what nobody can open goes, and a graph that holds less than it should costs nothing.

The reports are made and kept as in ``test_report_access_real_backends.py``. Storage's list and the consumer of removals are
fakes. That it does nothing on another store is in ``unit/services/janitor/tasks/test_dashboard_reports.py``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.models.entities import LifecycleStatus
from app.services.artifact_registry.versioning import REPORTS_FOLDER, VersionManager
from app.services.janitor.tasks import dashboard_reports
from app.services.janitor.tasks.dashboard_reports import DashboardReportsTask
from tests.integration.graph_db.test_dashboard_tiles_real_backends import (  # noqa: F401 - `store` is a fixture
    store,
)
from tests.integration.graph_db.test_report_access_real_backends import Kept, keeping
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.services.janitor.support import DAY, NOW, make_ctx

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [
    pytest.mark.integration, pytest.mark.timeout(1200),
    pytest.mark.parametrize("store", ["neo4j", "postgres", "postgres_kg"], indirect=True),
]


class CleanUp:
    """The daily clean-up of the world's organisation, day by day. Storage's list and the consumer of its removals are fakes."""

    def __init__(self, kept: Kept, monkeypatch: pytest.MonkeyPatch) -> None:
        async def orgs(_graph: object) -> list[str]:
            return [kept.world.org]

        monkeypatch.setattr(dashboard_reports, "org_ids", orgs)
        # The name only lets it work (``STORES``); which server it works on is the ``store`` of the case.
        monkeypatch.setenv("DATA_STORE", "neo4j")
        self.kept, self.now, self.seen = kept, NOW, {}
        self.said: list[logging.LogRecord] = []
        self.logger = logging.Logger("clean-up")
        handler = logging.Handler(logging.WARNING)
        handler.emit = self._note  # type: ignore[method-assign]
        self.logger.addHandler(handler)
        self.task = DashboardReportsTask(blobs=kept.blobs, storage=lambda _: self, producer=lambda _: self)  # type: ignore[arg-type, return-value]

    async def page_kb_uploads(self, *_: Any, prefix: str, **__: Any) -> tuple[list[dict[str, Any]], None]:  # noqa: ANN401
        return [{"_id": i} for i, d in self.kept.blobs.documents.items() if f"artifacts/{d['folder']}".startswith(prefix)], None

    async def send_messages(self, _topic: str, messages: list[tuple[str, dict[str, Any]]]) -> list[bool]:
        return [bool(await self.kept.blobs.purge_document(org, i)) for org, e in messages for i in e["payload"]["documentIds"]]

    def _note(self, record: logging.LogRecord) -> None:
        self.said.append(record)

    async def one_day(self) -> int:
        self.said = []
        deleted = 0
        while True:
            ctx = make_ctx(self.kept.graph, cursor=self.seen)
            ctx.now_ms = self.now
            ctx.logger = self.logger
            result = await self.task.run_batch(ctx)
            assert result.failed == 0
            deleted, self.seen = deleted + result.deleted, result.cursor or {}
            if not result.more:
                self.now += DAY
                return deleted


async def test_the_daily_clean_up_takes_what_was_made_from_a_record_that_is_gone(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Nobody was told of the deletion: that record was never indexed. And a file that no record names goes with it."""
    async with keeping(store, tickets("a", 2)) as kept:
        whole = await kept.make(TICKETS, {"field": "container", "in": ["c-team"]})
        hurt = await kept.make(TICKETS)
        await kept.graph.update_node(kept.world.id("a-000"), C.RECORDS.value, {"isDeleted": True, "deletedAtTimestamp": 2})
        lost = (await kept.blobs.save_versioned_artifact_to_storage(
            org_id=kept.world.org, conversation_id=REPORTS_FOLDER, file_name="x.json", file_bytes=b"{}",
            content_type="application/json"))["documentId"]
        clean_up = CleanUp(kept, monkeypatch)
        assert await clean_up.one_day() == 0 and lost in kept.blobs.documents
        assert await clean_up.one_day() == 1 and lost not in kept.blobs.documents
        assert len(kept.blobs.documents) == 2
        await kept.graph.delete_nodes_and_edges([kept.world.id("a-000")], C.RECORDS.value)
        assert (await clean_up.one_day(), len(kept.blobs.documents)) == (0, 2)
        assert (await clean_up.one_day(), len(kept.blobs.documents)) == (2, 0)
        for report in (whole, hurt):
            doc = await kept.graph.get_document(report.artifact_id, C.ARTIFACTS.value)
            assert doc is not None and doc["lifecycleStatus"] == LifecycleStatus.SOURCE_REMOVED.value
        assert await clean_up.one_day() == 0


async def test_a_report_whose_making_ended_between_two_writes_is_taken_whole(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """The process ends before each write of the graph in turn, so nothing is taken back. Before the last one it is a report."""

    class EndedError(BaseException):
        pass

    async def nothing(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(VersionManager, "_take_back", nothing)
    async with keeping(store, tickets("a", 2)) as kept:
        whole = await kept.make(TICKETS)
        clean_up = CleanUp(kept, monkeypatch)
        real = kept.graph
        for at in range(4):
            writes: list[str] = []

            class Ends:
                def __getattr__(self, name: str) -> object:
                    call = getattr(real, name)
                    if name not in ("batch_upsert_nodes", "batch_create_edges"):
                        return call

                    async def write(*args: Any, **more: Any) -> object:  # noqa: ANN401
                        if len(writes) == at:  # noqa: B023
                            raise EndedError
                        writes.append(name)  # noqa: B023
                        return await call(*args, **more)
                    return write

            kept.graph = Ends()  # type: ignore[assignment]
            with pytest.raises(EndedError):
                await kept.make(TICKETS)
            kept.graph = real
            assert (len(writes), len(kept.blobs.documents)) == (at, 2)
            is_one = at == 3
            assert await clean_up.one_day() == 0
            assert (await clean_up.one_day(), len(kept.blobs.documents)) == (0 if is_one else 1, 2 if is_one else 1), at
        artifacts = await kept.graph.get_documents_paginated(
            C.ARTIFACTS.value, limit=50, filters={"orgId": kept.world.org}, sort_field="_key", raise_on_error=True)
        assert len(artifacts) == 2
        assert await kept.opens(whole, w.ADMIN)


async def test_a_report_without_its_maker_stays_while_anybody_can_open_it(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """The maker's account is removed from the graph with all its edges. Somebody it was shared with still opens it."""
    async with keeping(store, tickets("a", 2)) as kept:
        of_nobody, shared = await kept.make(TICKETS), await kept.make(TICKETS)
        assert await kept.share(shared, w.RESTRICTED) == 1
        clean_up = CleanUp(kept, monkeypatch)
        await kept.graph.delete_nodes_and_edges([kept.world.id(w.ADMIN)], C.USERS.value)
        assert [await clean_up.one_day() for _ in range(3)] == [0, 1, 0]
        assert await kept.graph.get_document(of_nobody.artifact_id, C.ARTIFACTS.value) is None
        assert await kept.opens(shared, w.RESTRICTED)
        assert (await kept.shown(shared, w.RESTRICTED))["tiles"]
        # The last one who was given it has it taken away: nobody can open it any more.
        await kept.unset_report(shared, w.RESTRICTED)
        assert not await kept.opens(shared, w.RESTRICTED)
        assert [await clean_up.one_day() for _ in range(2)] == [0, 1]
        assert kept.blobs.documents == {}


async def test_a_graph_that_lacks_a_whole_kind_of_things_costs_no_file(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Two files that no record names are no large share, so what stops it is that the graph holds no report, or no app."""

    async def lose_a_file() -> None:
        _ = await kept.blobs.save_versioned_artifact_to_storage(
            org_id=kept.world.org, conversation_id=REPORTS_FOLDER, file_name="x.json", file_bytes=b"{}",
            content_type="application/json")

    async with keeping(store, tickets("a", 2)) as kept:
        clean_up = CleanUp(kept, monkeypatch)
        await lose_a_file()
        await lose_a_file()
        for _ in range(3):
            assert await clean_up.one_day() == 0
            assert [(r.getMessage(), r.lacks) for r in clean_up.said] == [
                ("janitor.dashboard_reports_graph_lacks", ["reports", "records of reports"])]
            assert clean_up.said[0].levelno == logging.ERROR
        report = await kept.make(TICKETS)
        assert [await clean_up.one_day() for _ in range(2)] == [0, 2]
        assert len(kept.blobs.documents) == 1
        await lose_a_file()
        assert await clean_up.one_day() == 0
        apps = await kept.graph.get_nodes_by_filters(C.APPS.value, {"orgId": kept.world.org}, raise_on_error=True)
        await kept.graph.delete_nodes_and_edges([str(a.get("id") or a.get("_key")) for a in apps], C.APPS.value)
        for _ in range(3):
            assert await clean_up.one_day() == 0
        assert "apps" in clean_up.said[-1].lacks
        assert len(kept.blobs.documents) == 2
        assert await kept.graph.get_document(report.artifact_id, C.ARTIFACTS.value) is not None


async def test_an_organisation_with_nothing_but_collections_is_cleaned_and_one_that_lost_its_containers_is_not(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    async with keeping(store, tickets("a", 2)) as kept:
        graph, org = kept.graph, {"orgId": kept.world.org}
        _ = await kept.make(TICKETS)
        _ = await kept.blobs.save_versioned_artifact_to_storage(
            org_id=kept.world.org, conversation_id=REPORTS_FOLDER, file_name="x.json", file_bytes=b"{}", content_type="application/json")

        async def held(kind: C) -> list[str]:
            return [str(r.get("id") or r.get("_key")) for r in await graph.get_nodes_by_filters(kind.value, org, raise_on_error=True)]

        await graph.delete_nodes_and_edges(await held(C.RECORD_GROUPS), C.RECORD_GROUPS.value)
        for app in await held(C.APPS):
            assert await graph.update_node(app, C.APPS.value, {"type": "KB"})
        clean_up = CleanUp(kept, monkeypatch)
        # Its records still say that they came from a source.
        for _ in range(2):
            assert (await clean_up.one_day(), [r.lacks for r in clean_up.said]) == (0, [["containers"]])
        for record in await held(C.RECORDS):
            assert await graph.update_node(record, C.RECORDS.value, {"origin": "UPLOAD"})
        assert [(await clean_up.one_day(), clean_up.said) for _ in range(2)] == [(0, []), (1, [])]


@pytest.mark.parametrize("part", ["users", "permissions on records", "other records"])
async def test_a_graph_that_is_partly_empty_costs_a_small_organisation_no_report(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch, part: str,  # noqa: F811
) -> None:
    """Two reports, both given to somebody. For days the graph holds the reports themselves and lacks a part of the rest."""
    async with keeping(store, tickets("a", 2)) as kept:
        reports = [await kept.make(TICKETS), await kept.make(TICKETS)]
        for report in reports:
            assert await kept.share(report, w.RESTRICTED) == 1
        made = {r.artifact_id for r in reports}
        clean_up = CleanUp(kept, monkeypatch)
        assert (await clean_up.one_day(), clean_up.said) == (0, [])

        async def held(kind: C) -> list[str]:
            rows = await kept.graph.get_nodes_by_filters(kind.value, {"orgId": kept.world.org}, raise_on_error=True)
            return [str(r.get("id") or r.get("_key")) for r in rows]

        records = await held(C.RECORDS)
        if part == "users":
            await kept.graph.delete_nodes_and_edges(await held(C.USERS), C.USERS.value)
        elif part == "other records":
            await kept.graph.delete_nodes_and_edges([r for r in records if r not in made], C.RECORDS.value)
        else:
            for record in records:
                _ = await kept.graph.delete_edges_to(record, C.RECORDS.value, C.PERMISSION.value)
        days = [(await clean_up.one_day(), clean_up.said) for _ in range(3)]
        assert [deleted for deleted, _ in days] == [0, 0, 0]
        for _, said in days:
            assert [(r.getMessage(), r.levelno, part in r.lacks) for r in said] == [
                ("janitor.dashboard_reports_graph_lacks", logging.WARNING, True)]
        assert len(kept.blobs.documents) == 2
        for report in reports:
            doc = await kept.graph.get_document(report.artifact_id, C.ARTIFACTS.value)
            assert doc is not None and doc["lifecycleStatus"] != LifecycleStatus.SOURCE_REMOVED.value
