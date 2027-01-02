"""The daily clean-up of dashboards' reports: which lose their content, which files go, that nothing goes the first day it is
seen gone, and that a look-up that fails, or a graph that holds less than it should, takes nothing."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.models.entities import ArtifactType, LifecycleStatus
from app.services.artifact_registry.versioning import REPORTS_FOLDER
from app.services.janitor import runner as runner_module
from app.services.janitor.kb_abandoned_uploads import LINK_CHECK_BATCH
from app.services.janitor.runner import Outcome
from app.services.janitor.state import state_key
from app.services.janitor.tasks import dashboard_reports as task_module
from app.services.janitor.tasks.dashboard_reports import (
    REPORTS_PAGE,
    REPORTS_PREFIX,
    DashboardReportsTask,
)
from tests.unit.services.janitor.support import DAY, NOW, FakeGraph, make_ctx
from tests.unit.services.janitor.test_janitor_runner import (
    _Clock,
    _Config,
    _Lock,
    _runner,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.services.graph_db.conditions import EdgeSpec
    from app.services.janitor.task import BatchResult

HOUR = 3_600_000
REPORT, REMOVED = ArtifactType.DASHBOARD_SNAPSHOT.value, LifecycleStatus.SOURCE_REMOVED.value


@pytest.fixture(autouse=True)
def _on_a_store_it_removes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STORE", "neo4j")


class Graph(FakeGraph):
    """Also the look-ups by id. ``asked`` are the sizes of the lists it was asked for."""

    def __init__(self, orgs: list[str] | None = None) -> None:
        super().__init__(orgs)
        self.asked: list[int] = []

    async def get_nodes_by_field_in(
        self, collection: str, field_name: str, field_values: list[str], return_fields: list[str] | None = None, *,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        self._check(f"look up {collection}")
        assert (field_name, raise_on_error) == ("id", True)
        self.asked.append(len(field_values))
        found = [self.docs.get(collection, {}).get(i) for i in field_values]
        return [{"id": d["_key"]} if return_fields == ["id"] else {**d, "id": d["_key"]} for d in found if d]

    async def get_documents_paginated(self, collection: str, **said: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        assert said.get("raise_on_error") is True
        return await super().get_documents_paginated(collection, **said)

    async def get_linked_document_ids(self, doc_ids: list[str], *, org_id: str | None = None) -> set[str]:
        self._check("links")
        return {d["externalRecordId"] for d in self.docs.get("records", {}).values()
                if d.get("orgId") == org_id and d.get("externalRecordId") in doc_ids}

    async def get_records_by_external_ids(self, org_id: str, ids: list[str], connector_names: list[str]) -> list[dict[str, str]]:
        self._check("the record of a file")
        return [{"id": d["_key"], "externalRecordId": d["externalRecordId"], "connectorName": d["connectorName"]}
                for d in self.docs.get("records", {}).values()
                if d.get("orgId") == org_id and d.get("externalRecordId") in ids and d.get("connectorName") in connector_names
                and not d.get("isDeleted")]

    async def keys_with_edges(self, collection: str, keys: list[str], *, match: Sequence[EdgeSpec]) -> set[str]:
        self._check("who was given it")
        (spec,) = match
        assert spec.direction == "in"
        ends = {t for c, f, t in self.edges if c == spec.collection and spec.other_collection in (None, f.partition("/")[0])}
        return {k for k in keys if f"{collection}/{k}" in ends}

    def report(
        self, key: str, sources: list[str], org: str = "org-a", kind: str = REPORT, *, named: bool = False,
        written: Sequence[str] = ("records", "artifacts", "permission"),
    ) -> None:
        entry = {"version": 1, "runId": "", "taskId": "dashboard-report", "sourceRecordIds": None if named else sources,
                 "namedRecordIds": sources if named else None}
        if "records" in written:
            self.put("records", key, orgId=org, recordType="ARTIFACT", externalRecordId=f"file-{key}", connectorName="CODING_SANDBOX")
        if "artifacts" in written:
            self.put("artifacts", key, orgId=org, artifactType=kind, lifecycleStatus="PUBLISHED", provenance=json.dumps([entry]))
        if "permission" in written:
            self.link("permission", "users/ada", f"records/{key}")

    def closed(self) -> set[str]:
        return {k for k, d in self.docs.get("artifacts", {}).items() if d["lifecycleStatus"] == REMOVED}


class Files:
    """Storage: the files of the reports by organisation, and those that were removed; also who is told of files no record names."""

    def __init__(self, files: dict[str, dict[str, int]] | None = None, *, page: int = 100) -> None:
        self.files, self.page = files or {}, page
        self.removed: list[str] = []
        self.fail_on: set[str] = set()
        self.refuses = False

    async def purge_document(self, org_id: str, document_id: str) -> int:
        if document_id in self.fail_on:
            raise ConnectionError("storage")
        self.removed.append(document_id)
        return int(self.files.get(org_id, {}).pop(document_id, None) is not None)

    async def page_kb_uploads(
        self, org_id: str, *, created_after: int, created_before: int, after: dict[str, str] | None, scan: int, prefix: str,
    ) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
        if org_id in self.fail_on:
            raise ConnectionError("storage")
        assert (prefix, created_after) == (REPORTS_PREFIX, 0)
        assert scan
        ids = [i for i in sorted(self.files.get(org_id, {})) if after is None or i > after["afterId"]]
        shown = ids[:self.page]
        return ([{"_id": i} for i in shown if self.files[org_id][i] < created_before],
                {"afterPath": "p", "afterId": shown[-1]} if len(ids) > self.page else None)

    async def send_messages(self, topic: str, messages: list[tuple[str, dict[str, Any]]]) -> list[bool]:
        """The consumer looks at the links again (``recheck``) before it removes; here it does so at once."""
        assert topic == "record-events"
        if self.refuses:
            return [False] * len(messages)
        for org, event in messages:
            assert (event["payload"]["orgId"], event["payload"]["recheck"]) == (org, "anyLink")
            for document in event["payload"]["documentIds"]:
                _ = await self.purge_document(org, document)
        return [True] * len(messages)


class Janitor:
    """The task day by day, each day with what the last one left in the store and nothing else."""

    def __init__(self, graph: Graph, files: Files | None = None) -> None:
        self.graph, self.files = graph, files or Files()
        self.config = _Config()
        self.kept: dict[str, Any] = {}
        self.now = NOW
        self.skipped = 0

    def task(self) -> DashboardReportsTask:
        return DashboardReportsTask(
            blobs=self.files, storage=lambda _ctx: self.files, producer=lambda _ctx: self.files)  # type: ignore[arg-type, return-value]

    async def batch(self, *, dry_run: bool = False) -> BatchResult:
        ctx = make_ctx(self.graph, cursor=self.kept, dry_run=dry_run, config=self.config)
        ctx.now_ms = self.now
        result = await self.task().run_batch(ctx)
        if result.cursor is not None:
            self.kept = json.loads(json.dumps(result.cursor))
        return result

    async def run(self, *, dry_run: bool = False, then: Callable[[], object] | None = None) -> tuple[int, int]:
        """One run to its end, then a day passes: how many were removed, and how many could not be looked at."""
        deleted = failed = self.skipped = 0
        for _ in range(500):
            result = await self.batch(dry_run=dry_run)
            deleted, failed, self.skipped = deleted + result.deleted, failed + result.failed, self.skipped + result.skipped
            if not result.more:
                self.now += DAY
                if then:
                    _ = then()
                return deleted, failed
        raise AssertionError("the walk never ends")

    async def days(self, *, dry_run: bool = False) -> tuple[int, int]:
        """What the second day takes; the first takes nothing."""
        deleted, failed = await self.run(dry_run=dry_run)
        assert deleted == 0
        assert self.files.removed == []
        assert self.graph.closed() == set()
        again = await self.run(dry_run=dry_run)
        return again[0], failed + again[1]


def _world(orgs: list[str] | None = None, *, whole: int = 0) -> Graph:
    """``whole`` reports beside those of the case, so that what is gone in it is no large share. Each organisation has what every
    one has that made a report: people, an app, a container, and a record beside its reports that somebody is given."""
    graph = Graph(orgs)
    for key in ("r1", "r2", "r3"):
        graph.put("records", key, orgId="org-a", recordType="FILE")
    for n, org in enumerate(orgs or ["org-a"], 1):
        graph.put("recordGroups", f"c{n}", orgId=org)
        graph.put("apps", f"a{n}", orgId=org)
        graph.link("permission", "users/ada", f"recordGroups/c{n}")
        graph.put("users", f"u{n}", orgId=org)
        graph.put("records", f"other-{n}", orgId=org, recordType="FILE")
        graph.link("permission", "users/ada", f"records/other-{n}")
    for n in range(whole):
        graph.report(f"whole-{n:03}", ["r1"])
    return graph


@pytest.mark.parametrize("named", [False, True], ids=["may-be-shared", "for-its-maker-only"])
async def test_a_report_with_a_source_that_is_gone_loses_its_content(named: bool) -> None:
    graph = _world()
    graph.report("whole", ["r1", "r2", "c1", "a1"], named=named)
    graph.report("record-gone", ["r1", "gone"], named=named)
    graph.report("container-gone", ["r1", "c-gone"], named=named)
    janitor = Janitor(graph)
    assert await janitor.days() == (2, 0)
    assert graph.closed() == {"record-gone", "container-gone"}
    assert sorted(janitor.files.removed) == ["file-container-gone", "file-record-gone"]
    # The next day there is nothing to do, and what stays says nothing of how large it was.
    assert await janitor.run() == (0, 0)
    assert janitor.kept["seen"] == {}
    assert (graph.docs["artifacts"]["record-gone"]["contentHash"], graph.docs["artifacts"]["record-gone"]["sizeInBytes"]) == (None, 0)


async def test_what_is_in_the_trash_is_not_gone_and_other_files_are_not_looked_at() -> None:
    graph = _world(["org-a", "org-b"])
    graph.docs["records"]["r1"]["isDeleted"] = True
    graph.report("of-trash", ["r1", "r2"])
    graph.report("a-chat-file", ["gone"], kind="DOCUMENT")
    graph.report("of-another", ["r3"], org="org-b")
    # A report in the trash can come back, and its file with it.
    graph.report("in-the-trash", ["r1"])
    graph.docs["records"]["in-the-trash"]["isDeleted"] = True
    assert await Janitor(graph, Files({"org-a": {"file-in-the-trash": 0}})).days() == (0, 0)


async def test_one_of_2500_sources_and_every_page_of_reports() -> None:
    graph = _world()
    many = [f"s-{n:04}" for n in range(2500)]
    for key in many:
        graph.put("records", key, orgId="org-a")
    graph.report("large", [*many, "gone"])
    for n in range(2 * REPORTS_PAGE + 1):
        graph.report(f"p-{n:02}", ["gone" if n % REPORTS_PAGE == 0 else "r1"])
    assert await Janitor(graph).days() == (4, 0)
    assert graph.closed() == {"large", "p-00", f"p-{REPORTS_PAGE}", f"p-{2 * REPORTS_PAGE}"}
    assert max(graph.asked) <= task_module.IDS_AT_ONCE


async def test_a_large_report_whose_sources_are_all_there_stays() -> None:
    """More ids than one look-up takes, in each kind of place: none of them reads as gone."""
    graph, ids = _world(), []
    for collection in ("records", "recordGroups", "apps"):
        for n in range(task_module.IDS_AT_ONCE + 1):
            graph.put(collection, key := f"{collection}-{n:04}", orgId="org-a")
            ids.append(key)
    graph.report("large", ids)
    assert await Janitor(graph).days() == (0, 0)


async def test_a_report_of_another_organisation_is_looked_at_in_its_own_turn_and_once() -> None:
    graph = _world(["org-a", "org-b"])
    graph.report("theirs", ["gone"], org="org-b")
    janitor = Janitor(graph)
    assert await janitor.run() == (0, 0)
    assert {o: list(s["reports"]) for o, s in janitor.kept["seen"].items()} == {"org-b": ["theirs"]}
    assert await janitor.run() == (1, 0)


async def test_a_report_whose_record_is_of_another_organisation_is_refused_and_not_said_to_be_removed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    graph = _world()
    graph.report("theirs", ["gone"])
    graph.docs["records"]["theirs"]["orgId"] = "org-b"
    janitor = Janitor(graph)
    with caplog.at_level(logging.INFO, logger="test.janitor"):
        assert await janitor.days() == (0, 1)
    assert (graph.closed(), janitor.files.removed) == (set(), [])
    said = {r.message for r in caplog.records}
    assert "janitor.dashboard_report_refused" in said and "janitor.dashboard_report_removed" not in said


@pytest.mark.parametrize("store", ["neo4j", "postgres", "Postgres"])
async def test_it_removes_on_these_stores(monkeypatch: pytest.MonkeyPatch, store: str) -> None:
    monkeypatch.setenv("DATA_STORE", store)
    graph = _world()
    graph.report("one", ["gone"])
    assert await Janitor(graph).days() == (1, 0)


@pytest.mark.parametrize("store", ["arangodb", "ArangoDB", "", "another", None])
async def test_on_any_other_store_it_reads_and_removes_nothing_and_says_so_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, store: str | None,
) -> None:
    graph = _world()
    graph.report("one", ["gone"])
    janitor = Janitor(graph, Files({"org-a": {"lost": 0}}))
    assert await janitor.run() == (0, 0)
    # No name at all is ArangoDB, as GraphDBProviderFactory reads it.
    _ = monkeypatch.delenv("DATA_STORE") if store is None else monkeypatch.setenv("DATA_STORE", store)
    task = janitor.task()
    monkeypatch.setattr(janitor, "task", lambda: task)
    graph.fail_on = {"get_all_orgs"}
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="test.janitor"):
        for dry_run in (False, True, False):
            assert await janitor.run(dry_run=dry_run) == (0, 0)
            assert janitor.kept == {}
    assert [(r.message, r.graph_store) for r in caplog.records] == [
        ("janitor.dashboard_reports_not_on_this_store", "arangodb" if store is None else store.lower())]
    assert (graph.closed(), janitor.files.removed) == (set(), [])
    # Back on a store it removes on, the two days start anew.
    graph.fail_on = set()
    monkeypatch.setenv("DATA_STORE", "postgres")
    assert await janitor.days() == (2, 0)


# What is seen twice


async def test_a_source_that_comes_back_between_the_runs_starts_the_two_days_anew() -> None:
    graph = _world()
    graph.report("one", ["r1", "r2"])
    janitor = Janitor(graph)
    away = graph.docs["records"].pop("r1")
    assert await janitor.run(then=lambda: graph.docs["records"].update(r1=away)) == (0, 0)
    assert await janitor.run(then=lambda: graph.docs["records"].pop("r1")) == (0, 0)
    assert janitor.kept["seen"] == {}
    assert await janitor.run() == (0, 0)
    assert await janitor.run() == (1, 0)


async def test_another_source_that_is_gone_the_next_day_is_seen_for_the_first_time() -> None:
    graph = _world()
    graph.report("one", ["r1", "r2"])
    janitor = Janitor(graph)
    first = graph.docs["records"].pop("r2")

    def the_other_way_round() -> None:
        graph.docs["records"]["r2"] = first
        del graph.docs["records"]["r1"]

    assert await janitor.run(then=the_other_way_round) == (0, 0)
    # With one more gone beside it, the one that was seen before still counts.
    assert await janitor.run(then=lambda: graph.docs["records"].pop("r2")) == (0, 0)
    assert await janitor.run() == (1, 0)


async def test_a_second_run_on_the_same_day_takes_nothing() -> None:
    graph = _world()
    graph.report("one", ["gone"])
    janitor = Janitor(graph)
    assert await janitor.run() == (0, 0)
    janitor.now -= 1
    assert await janitor.run() == (0, 0)
    assert await janitor.run() == (1, 0)


async def test_a_run_that_ends_in_the_middle_goes_on_where_it_was_and_one_that_stopped_for_long_looks_again() -> None:
    """The process ends after a batch; what the store holds is all there is. It ended between the look and the taking."""
    for stopped, taken in ((HOUR, {"one"}), (3 * DAY, set())):
        graph = _world()
        graph.report("one", ["r1"])
        away = graph.docs["records"].pop("r1")
        janitor = Janitor(graph)
        assert await janitor.run() == (0, 0)
        assert (await janitor.batch()).deleted == 0
        assert janitor.kept["phase"] == "takeReports"
        janitor.now += stopped
        if not taken:
            graph.docs["records"]["r1"] = away
        _ = await janitor.run()
        assert graph.closed() == taken


async def test_what_was_whole_in_a_run_that_failed_later_starts_anew(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_module, "REPORTS_PAGE", 1)
    graph = _world()
    graph.report("a-one", ["r1"])
    graph.report("b-two", ["r2"])
    janitor = Janitor(graph)
    away = graph.docs["records"].pop("r1")
    assert await janitor.run() == (0, 0)
    graph.docs["records"]["r1"] = away
    assert (await janitor.batch()).failed == 0
    graph.fail_on = {"get_documents_paginated"}
    assert await janitor.run() == (0, 1)
    graph.fail_on = set()
    del graph.docs["records"]["r1"]
    assert await janitor.run() == (0, 0)
    assert await janitor.run() == (1, 0)


async def test_a_look_that_failed_half_way_takes_nothing_of_what_it_saw(monkeypatch: pytest.MonkeyPatch) -> None:
    """How large a share is gone is not known then."""
    monkeypatch.setattr(task_module, "REPORTS_PAGE", 1)
    graph = _world(whole=2)
    graph.report("a-one", ["gone"])
    janitor = Janitor(graph)
    assert await janitor.run() == (0, 0)
    assert (await janitor.batch()).failed == 0
    graph.fail_on = {"get_documents_paginated"}
    assert await janitor.run() == (0, 1)
    graph.fail_on = set()
    assert await janitor.run() == (1, 0)


async def test_after_a_long_stop_the_share_is_weighed_again() -> None:
    """It looked while one of ten was gone, and goes on days later over a graph in which nothing is left of their sources."""
    graph = _world(whole=9)
    graph.report("one", ["gone"])
    janitor = Janitor(graph)
    assert await janitor.run() == (0, 0)
    assert (await janitor.batch()).more
    assert janitor.kept["phase"] == "takeReports"
    janitor.now += 3 * DAY
    del graph.docs["records"]["r1"]
    assert await janitor.run() == (0, 0)
    assert graph.closed() == set()


async def test_what_came_back_after_the_look_is_not_taken() -> None:
    graph = _world()
    graph.report("one", ["gone"])
    files = Files({"org-a": {"lost": 0}})
    janitor = Janitor(graph, files)
    assert await janitor.run() == (0, 0)
    while (await janitor.batch()).more and janitor.kept["phase"] != "takeReports":
        pass
    graph.put("records", "gone", orgId="org-a")
    while (await janitor.batch()).more and janitor.kept["phase"] != "takeFiles":
        pass
    graph.put("records", "late", orgId="org-a", externalRecordId="lost")
    assert await janitor.run() == (0, 0)
    assert (graph.closed(), files.removed, janitor.kept["seen"]) == (set(), [], {})


async def test_two_processes_share_what_was_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first sees it, another takes it a day later, and one that has no lease does nothing."""
    graph = _world()
    graph.report("one", ["gone"])
    files, store, clock = Files(), _Config(), _Clock()
    free = _Lock()
    monkeypatch.setattr(runner_module, "janitor_lock", lambda *_: free)

    async def tick(*, live: bool = True) -> str:
        task = DashboardReportsTask(blobs=files, storage=lambda _: files, producer=lambda _: files)  # type: ignore[arg-type, return-value]
        runner = _runner(task, settings={"tasks": {"dashboardReports": {"dryRun": False}}} if live else {}, raw=store, clock=clock)
        runner.graph_provider = graph
        return await runner.tick(task)

    assert await tick() == Outcome.FINISHED
    assert list(store.values[state_key("dashboardReports")]["cursor"]["seen"]["org-a"]["reports"]) == ["one"]
    assert await tick() == Outcome.NOT_DUE
    clock.now += DAY / 1000
    free.acquire = False
    assert await tick() != Outcome.FINISHED
    assert graph.closed() == set()
    free.acquire = True
    # Switched back: it says what it would take, and leaves it. What it saw on that day does not count when it takes again.
    assert await tick(live=False) == Outcome.FINISHED
    assert store.values[state_key("dashboardReports")]["lastCounts"]["deleted"] == 1
    for closed in (set(), {"one"}):
        assert graph.closed() == set()
        clock.now += DAY / 1000
        assert await tick() == Outcome.FINISHED
        assert graph.closed() == closed


# A graph that holds less than it should


@pytest.mark.parametrize("many", [1, 2, 5])
async def test_a_graph_that_answers_with_nothing_costs_no_file(caplog: pytest.LogCaptureFixture, many: int) -> None:
    """However few there are: two are no large share."""
    files = Files({"org-a": {f"file-{n}": 0 for n in range(many)}})
    janitor = Janitor(Graph(), files)
    with caplog.at_level(logging.INFO, logger="test.janitor"):
        for _ in range(4):
            assert await janitor.run() == (0, 0)
    assert (files.removed, janitor.skipped) == ([], many)
    (said, *_) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert (said.message, said.org_id, said.what, said.gone, said.looked_at) == (
        "janitor.dashboard_reports_graph_lacks", "org-a", "files", many, many)
    assert said.lacks == [
        "reports", "records of reports", "containers", "apps", "permissions", "users", "permissions on records", "other records"]


async def test_an_organisation_the_graph_no_longer_knows_loses_nothing() -> None:
    graph = _world()
    graph.report("one", ["gone"])
    files = Files({"org-a": {"file-one": 0, "lost": 0}})
    janitor = Janitor(graph, files)
    assert await janitor.run() == (0, 0)
    graph.orgs = []
    assert await janitor.run() == (0, 0)
    assert janitor.kept["seen"] == {}
    graph.orgs = ["org-a"]
    assert await janitor.run() == (0, 0)
    assert files.removed == []


@pytest.mark.parametrize("when", ["from the first day", "from the second", "once it is looked at"])
@pytest.mark.parametrize("lost", ["artifacts", "records", "recordGroups", "apps", "permission"])
async def test_a_small_organisation_loses_nothing_while_a_kind_of_its_things_is_not_there(
    lost: str, when: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """One report made of everything, one that lacks a source, and a file no record names: never more than two are gone."""
    graph = _world()
    graph.report("whole", ["r1", "c1", "a1"])
    graph.report("one", ["gone"])
    files = Files({"org-a": {"file-whole": 0, "lost": 0}})
    janitor = Janitor(graph, files)

    def lose() -> None:
        if lost == "permission":
            graph.edges = [e for e in graph.edges if e[0] != lost]
        else:
            graph.docs[lost] = {}

    if when == "from the first day":
        lose()
    assert await janitor.run() == (0, 0)
    if when == "once it is looked at":
        while (await janitor.batch()).more and janitor.kept["phase"] != "takeReports":
            pass
    lose()
    with caplog.at_level(logging.ERROR, logger="test.janitor"):
        assert await janitor.run() == (0, 0)
        assert await janitor.run() == (0, 0)
    assert (files.removed, graph.closed()) == ([], set())
    said = [r for r in caplog.records if r.message == "janitor.dashboard_reports_graph_lacks"]
    assert said and all({"artifacts": "reports", "records": "records of reports", "recordGroups": "containers", "apps": "apps",
                         "permission": "permissions"}[lost] in r.lacks for r in said)


def _collections_alone(graph: Graph) -> None:
    graph.docs["recordGroups"] = {}
    for app in graph.docs["apps"].values():
        app["type"] = "KB"
    for record in graph.docs["records"].values():
        record["origin"] = "UPLOAD"


@pytest.mark.parametrize("more", [0, 3])
async def test_an_organisation_with_nothing_but_collections_is_cleaned_too(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, more: int,
) -> None:
    """A collection is an app without a container, so nothing is wrong with such a graph."""
    monkeypatch.setattr(task_module, "SIGNS", 2)
    graph = _world(whole=2)
    for n in range(more):
        graph.put("apps", f"b{n}", orgId="org-a")
    _collections_alone(graph)
    files = Files({"org-a": {"file-whole-000": 0, "file-whole-001": 0, "lost": 0}})
    with caplog.at_level(logging.WARNING, logger="test.janitor"):
        assert await Janitor(graph, files).days() == (1, 0)
    assert (files.removed, caplog.records) == (["lost"], [])


@pytest.mark.parametrize("left", ["an app past the first page", "a record that came from a source"])
async def test_containers_are_missed_where_anything_says_that_there_were_some(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, left: str,
) -> None:
    monkeypatch.setattr(task_module, "SIGNS", 2)
    graph = _world(whole=2)
    for n in range(3):
        graph.put("apps", f"b{n}", orgId="org-a")
    _collections_alone(graph)
    if left.startswith("an app"):
        graph.docs["apps"]["b2"]["type"] = "JIRA"
    else:
        graph.docs["records"]["r3"]["origin"] = "CONNECTOR"
    files = Files({"org-a": {"lost": 0}})
    with caplog.at_level(logging.WARNING, logger="test.janitor"):
        assert await Janitor(graph, files).days() == (0, 0)
    assert files.removed == []
    assert caplog.records and all(r.lacks == ["containers"] for r in caplog.records)


async def test_what_was_gone_from_a_graph_that_lacked_a_kind_is_seen_for_the_first_time_after_it() -> None:
    graph = _world(whole=1)
    files = Files({"org-a": {"lost": 0}})
    janitor = Janitor(graph, files)
    apps = graph.docs.pop("apps")
    assert await janitor.run(then=lambda: graph.docs.update(apps=apps)) == (0, 0)
    assert await janitor.run() == (0, 0)
    assert await janitor.run() == (1, 0)


@pytest.mark.parametrize("many", [1, 2])
@pytest.mark.parametrize("lost", ["users", "permissions on records", "other records"])
async def test_a_small_organisation_loses_nothing_while_half_of_a_kind_is_not_there(
    lost: str, many: int, caplog: pytest.LogCaptureFixture,
) -> None:
    """Its people, what they are given of single records, or all that was synced: the reports themselves are all there."""
    graph = _world()
    for n in range(many):
        graph.report(f"whole-{n}", ["r1"])
    files = Files({"org-a": {f"file-whole-{n}": 0 for n in range(many)} | {"lost": 0}})
    janitor = Janitor(graph, files)
    assert await janitor.run() == (0, 0)
    if lost == "users":
        # A store that keeps no edge without both its ends loses with them what they were given.
        graph.docs["users"] = {}
        graph.edges = [e for e in graph.edges if not e[2].startswith("records/")]
    elif lost == "other records":
        graph.docs["records"] = {k: d for k, d in graph.docs["records"].items() if d["recordType"] == "ARTIFACT"}
    else:
        graph.edges = [e for e in graph.edges if not e[2].startswith("records/")]
    for _ in range(3):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="test.janitor"):
            assert await janitor.run() == (0, 0)
        # Once a run, though its reports and its files are both looked at.
        (said,) = caplog.records
        assert (said.levelno, said.message, lost in said.lacks) == (logging.WARNING, "janitor.dashboard_reports_graph_lacks", True)
    assert (files.removed, graph.closed(), len(graph.docs["artifacts"])) == ([], set(), many)


async def test_a_record_that_is_no_artifact_is_looked_for_beyond_the_first_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """An organisation can have many more reports than one page holds, and all of them before its first other record."""
    monkeypatch.setattr(task_module, "SIGNS", 2)
    graph = _world()
    for key in ("a-0", "a-1", "a-2", "a-3"):
        graph.report(key, ["r1"])
    graph.report("one", ["gone"])
    assert await Janitor(graph).days() == (1, 0)
    monkeypatch.setattr(task_module, "SIGN_PAGES", 1)
    graph.report("two", ["gone"])
    janitor = Janitor(graph)
    assert [await janitor.run() for _ in range(3)] == [(0, 0)] * 3


async def test_what_was_not_there_on_a_day_between_is_seen_for_the_first_time_again() -> None:
    """Gone on the first day, not in the graph's list on the second, gone again on the third: no two looks that follow each other."""
    graph = _world(whole=1)
    graph.report("one", ["gone"])
    janitor = Janitor(graph)
    assert await janitor.run() == (0, 0)
    away = graph.docs["artifacts"].pop("one")
    assert await janitor.run() == (0, 0)
    graph.docs["artifacts"]["one"] = away
    assert await janitor.run() == (0, 0)
    assert graph.closed() == set()
    assert await janitor.run() == (1, 0)


async def test_a_graph_put_back_from_an_older_copy_costs_nothing() -> None:
    """Today's reports have a file and no record, those of yesterday lack a source. The right graph is back three days later."""
    graph = _world(whole=20)
    for n in range(4):
        graph.report(f"today-{n}", ["r1"])
    files = Files({"org-a": {f"file-{k}": 0 for k in graph.docs["artifacts"]}})
    janitor = Janitor(graph, files)
    assert await janitor.run() == (0, 0)
    right = {c: dict(d) for c, d in graph.docs.items()}
    for n in range(4):
        del graph.docs["records"][f"today-{n}"], graph.docs["artifacts"][f"today-{n}"]
    del graph.docs["records"]["r1"]
    for _ in range(3):
        assert await janitor.run() == (0, 0)
    graph.docs = right
    assert await janitor.run() == (0, 0)
    assert (graph.closed(), files.removed, janitor.kept["seen"]) == (set(), [], {})


async def test_a_record_left_out_of_a_move_closes_no_large_share_of_the_reports(caplog: pytest.LogCaptureFixture) -> None:
    """Somebody accepted that ``r2`` is not copied, and every third report names it."""
    graph = _world(whole=20)
    for n in range(10):
        graph.report(f"names-it-{n}", ["r1", "r2"])
    del graph.docs["records"]["r2"]
    janitor = Janitor(graph)
    with caplog.at_level(logging.WARNING, logger="test.janitor"):
        assert await janitor.days() == (0, 0)
        assert await janitor.run() == (0, 0)
    assert [(r.what, r.gone, r.looked_at) for r in caplog.records] == [("reports", 10, 30)] * 3


async def test_after_a_run_that_stopped_for_too_many_the_two_days_start_anew() -> None:
    graph = _world(whole=10)
    for n in range(4):
        graph.report(f"names-it-{n}", ["gone"])
    janitor = Janitor(graph)
    assert await janitor.run() == (0, 0)
    assert janitor.kept["seen"] == {}
    for n in range(3):
        del graph.docs["artifacts"][f"names-it-{n}"]
    assert await janitor.run() == (0, 0)
    assert await janitor.run() == (1, 0)


@pytest.mark.parametrize(("of", "gone", "taken"), [(2, 2, 2), (3, 3, 0), (20, 2, 2), (29, 3, 0), (30, 3, 3), (50, 5, 5), (50, 6, 0)])
async def test_how_large_a_share_may_go(of: int, gone: int, taken: int) -> None:
    graph = _world(whole=of - gone)
    for n in range(gone):
        graph.report(f"gone-{n}", ["gone"])
    assert await Janitor(graph).days() == (taken, 0)


async def test_no_more_is_remembered_and_taken_than_a_run_can_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_module, "SEEN_OF_ONE", 3)
    monkeypatch.setattr(task_module, "SEEN_OF_ALL", 4)
    monkeypatch.setattr(task_module, "TAKEN_AT_ONCE", 2)
    graph = _world(["org-a", "org-b"], whole=95)
    for n in range(5):
        graph.report(f"gone-{n}", ["gone"])
    for n in range(2):
        graph.report(f"theirs-{n}", ["gone"], org="org-b")
    janitor = Janitor(graph)
    assert await janitor.run() == (0, 0)
    assert {o: len(s["reports"]) for o, s in janitor.kept["seen"].items()} == {"org-a": 3, "org-b": 1}
    taken = 0
    for _ in range(6):
        deleted, failed = await janitor.run()
        assert (deleted <= 4, failed) == (True, 0)
        taken += deleted
    assert (taken, len(graph.closed())) == (7, 7)


# What fails


@pytest.mark.parametrize(
    "fails", ["look up records", "look up recordGroups", "look up apps", "get_documents_paginated", "who was given it"])
async def test_a_look_up_that_fails_is_no_missing_source(fails: str) -> None:
    graph = _world()
    graph.report("whole", ["r1", "c1", "a1"])
    graph.report("record-gone", ["gone"])
    janitor = Janitor(graph)
    assert await janitor.run() == (0, 0)
    graph.fail_on = {fails}
    deleted, failed = await janitor.run()
    assert (deleted, failed > 0, graph.closed()) == (0, True, set())
    graph.fail_on = set()
    # Seen on the first day and on this one.
    assert await janitor.run() == (1, 0)
    assert graph.closed() == {"record-gone"}


async def test_a_source_that_was_there_only_on_a_day_nothing_could_be_read_is_still_gone_for_the_second_time() -> None:
    """Nobody saw it there, and it is not there when the content goes."""
    graph = _world()
    graph.report("one", ["r1"])
    janitor = Janitor(graph)
    away = graph.docs["records"].pop("r1")
    assert await janitor.run() == (0, 0)
    graph.docs["records"]["r1"] = away
    graph.fail_on = {"look up records"}
    assert (await janitor.run())[0] == 0
    graph.fail_on = set()
    del graph.docs["records"]["r1"]
    assert await janitor.run() == (1, 0)
    assert graph.closed() == {"one"}


@pytest.mark.parametrize("provenance", ["not json", 7, None, "[]", '[{"version": 1, "sourceRecordIds": [["no", "id"]]}]'])
async def test_one_report_that_cannot_be_read_holds_back_no_other(provenance: object) -> None:
    graph = _world()
    graph.report("a-broken-one", ["gone"])
    graph.docs["artifacts"]["a-broken-one"]["provenance"] = provenance
    graph.report("record-gone", ["gone"])
    janitor = Janitor(graph)
    assert await janitor.days() == (1, 0)
    assert janitor.skipped == 1
    assert graph.closed() == {"record-gone"}


async def test_storage_that_keeps_a_file_leaves_the_report_for_the_next_day() -> None:
    graph = _world()
    graph.report("one", ["gone"])
    graph.report("two", ["gone"])
    janitor = Janitor(graph)
    janitor.files.fail_on = {"file-one"}
    assert await janitor.days() == (1, 1)
    assert graph.closed() == {"two"}
    janitor.files.fail_on = set()
    assert await janitor.run() == (1, 0)
    assert graph.closed() == {"one", "two"}


# Files, and reports that were not written to their end


async def test_a_file_that_no_record_names_goes_once_it_is_old_enough() -> None:
    old, young = NOW - 25 * HOUR, NOW + DAY - 23 * HOUR
    graph = _world(["org-a", "org-b"])
    graph.report("kept", ["r1"])
    graph.report("theirs", ["r1"], org="org-b")
    files = Files({"org-a": {"file-kept": old, "lost-1": old, "lost-2": old, "just-made": young}, "org-b": {"lost-3": old}}, page=1)
    assert await Janitor(graph, files).days() == (3, 0)
    assert sorted(files.removed) == ["lost-1", "lost-2", "lost-3"]


async def test_files_past_the_first_look_up_are_looked_at_too() -> None:
    """One page of files, more than one look-up takes: those that no record names go, wherever they lie."""
    graph, many = _world(), 2 * LINK_CHECK_BATCH + 1
    names = [f"file-{n:04}" for n in range(many)]
    lost = {names[0], names[LINK_CHECK_BATCH], names[-1]}
    for name in set(names) - lost:
        graph.report(name.removeprefix("file-"), ["r1"])
    files = Files({"org-a": dict.fromkeys(names, 0)}, page=many)
    assert await Janitor(graph, files).days() == (len(lost), 0)
    assert set(files.removed) == lost


@pytest.mark.parametrize("written", [(), ("records",), ("records", "artifacts")], ids=["nothing", "the-record", "no-owner"])
async def test_a_report_whose_making_broke_off_goes_whole(written: tuple[str, ...]) -> None:
    """The process ended between two writes, so nothing was taken back, and nobody can open what is there."""
    graph = _world()
    graph.report("whole", ["r1"])
    graph.report("half", ["r1"], written=written)
    files = Files({"org-a": {"file-whole": 0, "file-half": 0}})
    janitor = Janitor(graph, files)
    assert await janitor.days() == (1, 0)
    assert files.removed == ["file-half"]
    assert (graph.has("records", "half"), graph.has("artifacts", "half")) == (False, False)
    assert (graph.has("records", "whole"), graph.closed()) == (True, set())
    assert await janitor.run() == (0, 0)


@pytest.mark.parametrize("reader", ["users/bob", "teams/sales", "organizations/org-a"])
async def test_a_report_without_its_maker_stays_as_long_as_somebody_is_given_it(reader: str) -> None:
    graph = _world()
    graph.report("shared", ["r1"], written=("records", "artifacts"))
    graph.link("permission", reader, "records/shared")
    janitor = Janitor(graph, Files({"org-a": {"file-shared": 0}}))
    assert await janitor.days() == (0, 0)
    graph.edges.pop()
    assert await janitor.days() == (1, 0)
    assert janitor.files.removed == ["file-shared"]


async def test_a_report_nobody_was_given_goes_whole_though_a_source_is_gone_too() -> None:
    graph = _world(whole=1)
    graph.report("half", ["a-source"], written=("records", "artifacts"))
    janitor = Janitor(graph, Files({"org-a": {"file-half": 0}}))
    assert await janitor.days() == (1, 0)
    assert (graph.has("records", "half"), graph.has("artifacts", "half"), janitor.files.removed) == (False, False, ["file-half"])


async def test_a_report_nobody_was_given_that_is_of_another_organisation_is_refused(caplog: pytest.LogCaptureFixture) -> None:
    graph = _world(whole=1)
    graph.report("theirs", ["r1"], written=("records", "artifacts"))
    graph.docs["records"]["theirs"]["orgId"] = "org-b"
    janitor = Janitor(graph)
    with caplog.at_level(logging.INFO, logger="test.janitor"):
        assert await janitor.days() == (0, 1)
    said = {r.message for r in caplog.records}
    assert "janitor.dashboard_report_refused" in said and "janitor.dashboard_report_removed" not in said
    assert graph.has("artifacts", "theirs")


async def test_a_record_that_is_no_report_stays_while_somebody_is_given_it() -> None:
    """Its file can still be asked for by the record."""
    graph = _world(whole=1)
    graph.report("half", ["r1"], written=("records", "permission"))
    janitor = Janitor(graph, Files({"org-a": {"file-half": 0}}))
    assert await janitor.days() == (0, 0)
    graph.edges.pop()
    assert await janitor.days() == (1, 0)
    assert not graph.has("records", "half")


async def test_a_file_the_consumer_was_not_told_of_waits_for_the_next_day() -> None:
    files = Files({"org-a": {"lost": 0}})
    files.refuses = True
    janitor = Janitor(_world(whole=1), files)
    assert await janitor.days() == (0, 1)
    files.refuses = False
    assert await janitor.run() == (1, 0)
    assert files.removed == ["lost"]


@pytest.mark.parametrize("fails", ["links", "the record of a file", "look up artifacts", "the list"])
async def test_a_file_stays_while_it_is_not_known_who_names_it(fails: str) -> None:
    graph = _world(["org-a", "org-b"])
    graph.report("half", ["r1"], written=["records"])
    graph.report("whole", ["r1"])
    graph.report("theirs", ["r1"], org="org-b")
    files = Files({"org-a": {"file-half": 0, "lost": 0}, "org-b": {"lost-too": 0}})
    janitor = Janitor(graph, files)
    assert await janitor.run() == (0, 0)
    if fails == "the list":
        # The other organisation has its turn all the same.
        files.fail_on = {"org-a"}
        assert await janitor.run() == (1, 1)
        assert files.removed == ["lost-too"]
    else:
        graph.fail_on = {fails}
        _ = await janitor.run()
        assert not {"file-half", "lost"} & set(files.removed)


async def test_a_dry_run_says_what_it_would_remove_and_leaves_it(caplog: pytest.LogCaptureFixture) -> None:
    graph = _world()
    graph.report("record-gone", ["gone"])
    files = Files({"org-a": {"lost": 0}})
    janitor = Janitor(graph, files)
    with caplog.at_level(logging.INFO, logger="test.janitor"):
        assert await janitor.days(dry_run=True) == (2, 0)
        assert await janitor.run(dry_run=True) == (2, 0)
    assert (graph.closed(), files.removed) == (set(), [])
    assert {(r.what, r.gone, r.due, r.dry_run) for r in caplog.records if r.message == "janitor.dashboard_reports_gone"} == {
        ("reports", 1, 0, True), ("files", 1, 0, True), ("reports", 1, 1, True), ("files", 1, 1, True)}
    said = {r.message for r in caplog.records}
    assert "janitor.dashboard_report_would_be_removed" in said and "janitor.dashboard_report_removed" not in said
    # The days of a dry run do not count: whoever switches it on has a day to read what is due.
    assert await janitor.run() == (0, 0)
    assert await janitor.run() == (2, 0)


@pytest.mark.parametrize("kept_from", ["a dry run", "a build that did not say"])
async def test_a_dry_run_that_ended_between_the_look_and_the_taking_is_not_gone_on_with(kept_from: str) -> None:
    graph = _world()
    graph.report("one", ["gone"])
    janitor = Janitor(graph)
    assert await janitor.run(dry_run=True) == (0, 0)
    assert (await janitor.batch(dry_run=True)).more
    assert janitor.kept["phase"] == "takeReports"
    if kept_from != "a dry run":
        del janitor.kept["dryRun"]
    janitor.now += HOUR
    _ = await janitor.batch()
    assert (janitor.kept["phase"], janitor.kept["started"]) == ("takeReports", janitor.now)
    assert await janitor.run() == (0, 0)
    assert await janitor.run() == (1, 0)


def test_it_looks_where_reports_are_stored_and_nowhere_else() -> None:
    """Storage lists what lies below the prefix, by the folder of a file: never a file in the folder itself."""
    assert f"artifacts/{REPORTS_FOLDER}".startswith(REPORTS_PREFIX)
    assert REPORTS_PREFIX.endswith("/reports/")
    assert DashboardReportsTask.default_dry_run is True
