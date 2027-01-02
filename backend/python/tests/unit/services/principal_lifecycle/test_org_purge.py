"""One pass of a deleted org's purge: refused for a live org, busy while anything is still running, the graph last, and
a dry run that only counts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, ProgressStatus
from app.connectors.services.connector_intents import ConnectorIntentStore
from app.connectors.sources.local_repo import store as local_repo_store
from app.modules.indexing.deleted_org import ORG_DELETED_REASON
from app.services.graph_db.common.utils import NOBODYS_ORG
from app.services.principal_lifecycle import org_purge
from app.services.principal_lifecycle.org_purge import OrgPurgeDeps, purge_org
from app.services.principal_lifecycle.purge_results import (
    org_requested_key,
    org_result_key,
    write_org,
)
from tests.support.config_double import bridge_cas_class

if TYPE_CHECKING:
    from pathlib import Path

KB = Connectors.KNOWLEDGE_BASE.value
_WAITING = (ProgressStatus.QUEUED.value, ProgressStatus.IN_PROGRESS.value)


class Graph:
    """``in_flight``: one record in progress (a run may be live). ``queued``: keys of records waiting with no run."""

    def __init__(
        self, *, org: dict | None, apps: list[dict] = (), in_flight: bool = False, pages: list[int] = (0,),
        queued: list[str] = (),
    ) -> None:
        self.org = org
        self.apps = list(apps)
        self.records: list[dict] = [{"_key": k, "indexingStatus": ProgressStatus.QUEUED.value} for k in queued]
        if in_flight:
            self.in_flight = True
        self.pages = list(pages)
        self.nodes_left = 0
        self.calls: list[str] = []
        self.refuse_updates = False
        #: The orgs that link an app; one not named here is linked by this org only.
        self.links: dict[str, list[str]] | None = {}

    @property
    def in_flight(self) -> bool:
        return any(r["indexingStatus"] in _WAITING for r in self.records)

    @in_flight.setter
    def in_flight(self, value: bool) -> None:
        self.records = [r for r in self.records if r["_key"] != "stuck-IN_PROGRESS" and (value or r["indexingStatus"] not in _WAITING)]
        if value:
            self.records.append({"_key": "stuck-IN_PROGRESS", "indexingStatus": ProgressStatus.IN_PROGRESS.value})

    def _matching(self, filters: dict) -> list[dict]:
        wanted = {k: v for k, v in filters.items() if k != "orgId"}
        return [r for r in self.records if all(r.get(k) == v for k, v in wanted.items())]

    async def get_document(self, key, collection, raise_on_error=False) -> dict | None:
        assert raise_on_error
        if collection == CollectionNames.APPS.value:
            return next((dict(a) for a in self.apps if a["_key"] == key), None)
        assert collection == CollectionNames.ORGS.value
        return self.org

    async def has_nodes_by_filters(self, collection, filters) -> bool:
        self.calls.append("in_flight")
        return bool(self._matching(filters))

    async def get_documents_paginated(self, collection, *, limit, filters, raise_on_error, skip=0, **_kw) -> list[dict]:
        assert collection == CollectionNames.RECORDS.value and raise_on_error
        return [dict(r) for r in self._matching(filters)[skip:skip + limit]]

    async def get_edges_to_node(self, node_id, collection, *, raise_on_error) -> list[dict]:
        assert collection == CollectionNames.ORG_APP_RELATION.value and raise_on_error
        if self.links is None:
            raise RuntimeError("the links cannot be read")
        return [{"from_id": org} for org in self.links.get(node_id.partition("/")[2], ["o1"])]

    async def get_edges_from_node(self, node_id, collection, *, raise_on_error) -> list[dict]:
        assert node_id.startswith("organizations/") and collection == CollectionNames.ORG_APP_RELATION.value and raise_on_error
        return [{"_to": f"apps/{a['_key']}"} for a in self.apps]

    async def update_node(self, key, collection, updates) -> bool:
        if collection == CollectionNames.APPS.value:
            assert set(updates) == {"orgId"}
            next(a for a in self.apps if a["_key"] == key).update(updates)
            return not self.refuse_updates
        assert collection == CollectionNames.RECORDS.value
        self.calls.append("settle")
        if self.refuse_updates:
            return False
        for r in self.records:
            if r["_key"] == key:
                r.update(updates)
                return True
        return False

    async def get_org_apps(self, org_id, *, active_only, raise_on_error) -> list[dict]:
        assert not active_only and raise_on_error and self.org is not None
        return list(self.apps)

    async def get_nodes_by_filters(self, collection, filters, raise_on_error=False) -> list[dict]:
        assert collection == CollectionNames.APPS.value and filters == {"orgId": "o1"} and raise_on_error
        self.calls.append("apps_by_org")
        return list(self.apps)

    async def delete_org_data_page(self, org_id, budget) -> int:
        self.calls.append("graph_page")
        return self.pages.pop(0) if self.pages else 0

    async def purge_deletion_log(self, org_id) -> int:
        self.calls.append("deletion_log_purge")
        return 0

    async def count_org_nodes(self, org_id) -> int:
        return self.nodes_left


@bridge_cas_class  # the code writes with update_config; the fake keeps what it saved
class Config:
    def __init__(self, keys: dict | None = None) -> None:
        self.keys = dict(keys or {})

    async def list_keys_in_directory(self, directory) -> list[str]:
        return [k for k in self.keys if k.startswith(directory)]

    async def get_config(self, key, use_cache=False, **_kw) -> Any:  # noqa: ANN401
        return self.keys.get(key)

    async def delete_config(self, key) -> bool:
        return self.keys.pop(key, None) is not None

    async def set_config(self, key, value, **_kw) -> bool:
        self.keys[key] = value
        return True


def _deps(graph: Graph, tmp_path: Path, config: Config | None = None) -> tuple[OrgPurgeDeps, list[str]]:
    order: list[str] = []

    def step(name: str, result: Any = None) -> Any:  # noqa: ANN401
        async def run(*_a: object, **_kw: object) -> Any:  # noqa: ANN401
            order.append(name)
            return result
        return run

    kb_service = MagicMock()
    kb_service._mark_deleting = AsyncMock(side_effect=step("kb_mark", ("ACTIVE",)))
    kb_service.finish_delete = AsyncMock(side_effect=step("kb_delete", {"success": True}))
    deps = OrgPurgeDeps(
        logger=MagicMock(),
        graph=graph,
        config_service=config or Config(),
        kb_service=kb_service,
        release_storage=step("kb_release", True),
        registry=MagicMock(),
        vector_db=MagicMock(),
        entity_store=None,
        purge_paid_results=step("paid"),
        request_connector_delete=AsyncMock(side_effect=step("connector_delete")),
        remove_org_kv=step("kv"),
        local_repo_base=tmp_path,
    )
    return deps, order


@pytest.fixture(autouse=True)
def vectors(monkeypatch) -> dict:
    seen = {"deleted": 0}

    async def delete(*_a: object, **_kw: object) -> None:
        seen["deleted"] += 1

    async def count(*_a: object, **_kw: object) -> int:
        return 0

    monkeypatch.setattr(org_purge, "delete_org_vectors", delete)
    monkeypatch.setattr(org_purge, "count_org_vectors", count)
    return seen


@pytest.mark.asyncio
async def test_refused_when_org_active(tmp_path, vectors) -> None:
    graph = Graph(org={"_key": "o1", "isActive": True})
    deps, order = _deps(graph, tmp_path)
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "refused"
    graph.org = {"_key": "o1"}  # never marked inactive by the delete either
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "refused"
    assert order == [] and vectors["deleted"] == 0 and "graph_page" not in graph.calls


@pytest.mark.asyncio
async def test_busy_while_indexing(tmp_path) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, in_flight=True)
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "busy" and result["reason"] == "indexing" and order == []


HOUR_MS = 3600 * 1000


def _clock(monkeypatch, start: int) -> list[int]:
    now = [start]
    monkeypatch.setattr(org_purge, "get_epoch_timestamp_in_ms", lambda: now[0])
    return now


@pytest.mark.asyncio
async def test_a_record_stuck_in_the_indexing_queue_holds_the_erase_only_for_the_wait(tmp_path, vectors, monkeypatch) -> None:
    monkeypatch.delenv("ORG_PURGE_INDEXING_WAIT_SECONDS", raising=False)
    now = _clock(monkeypatch, 1_000 * HOUR_MS)
    graph = Graph(org={"_key": "o1", "isActive": False}, in_flight=True, pages=[1, 0])
    config = Config()
    deps, order = _deps(graph, tmp_path, config)

    first = await purge_org(deps, "o1", dry_run=False)
    assert first["state"] == "busy" and first["reason"] == "indexing" and first["waitingSince"] == now[0]
    now[0] += 6 * HOUR_MS - 1
    assert (await purge_org(deps, "o1", dry_run=False))["reason"] == "indexing" and vectors["deleted"] == 0

    now[0] += 1
    went_on = await purge_org(deps, "o1", dry_run=False)
    # The graph sweep removed the stuck records: nothing is in flight any more, and the done waits for a late writer.
    graph.in_flight = False
    assert vectors["deleted"] == 1 and "graph_page" in graph.calls
    assert went_on["state"] == "busy" and went_on["reason"] == "indexingSettle"
    assert went_on["indexingSkipped"] == ["stuck-IN_PROGRESS"]
    deps.logger.warning.assert_called()

    now[0] += HOUR_MS
    assert (await purge_org(deps, "o1", dry_run=False))["reason"] == "indexingSettle"
    assert vectors["deleted"] == 2, "each settle pass removes what a late write left"
    now[0] += 2 * HOUR_MS
    done = await purge_org(deps, "o1", dry_run=False)
    assert done["state"] == "done" and done["indexingSkipped"] == ["stuck-IN_PROGRESS"]
    assert org_purge.indexing_wait_key("o1") not in config.keys


@pytest.mark.asyncio
async def test_the_wait_is_configurable_and_a_dry_run_notes_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ORG_PURGE_INDEXING_WAIT_SECONDS", "60")
    now = _clock(monkeypatch, 1_000 * HOUR_MS)
    graph = Graph(org={"_key": "o1", "isActive": False}, in_flight=True)
    config = Config()
    deps, _ = _deps(graph, tmp_path, config)
    dry = await purge_org(deps, "o1", dry_run=True)
    assert dry["state"] == "dryRun" and dry["counts"]["indexingInFlight"] == 1 and config.keys == {}
    await purge_org(deps, "o1", dry_run=False)
    now[0] += 60_000
    assert (await purge_org(deps, "o1", dry_run=False))["reason"] != "indexing"


@pytest.mark.asyncio
async def test_records_that_leave_the_queue_in_time_need_no_settle(tmp_path, vectors, monkeypatch) -> None:
    now = _clock(monkeypatch, 1_000 * HOUR_MS)
    graph = Graph(org={"_key": "o1", "isActive": False}, in_flight=True)
    config = Config()
    deps, _ = _deps(graph, tmp_path, config)
    await purge_org(deps, "o1", dry_run=False)
    graph.in_flight = False
    now[0] += HOUR_MS
    done = await purge_org(deps, "o1", dry_run=False)
    assert done["state"] == "done" and "indexingSkipped" not in done
    assert org_purge.indexing_wait_key("o1") not in config.keys


@pytest.mark.asyncio
async def test_queued_records_with_no_run_do_not_hold_the_erase(tmp_path, vectors) -> None:
    """No run has a queued record: the pass marks it not indexed and goes on, with no wait and no settle window."""
    graph = Graph(org={"_key": "o1", "isActive": False}, queued=["q1", "q2"])
    config = Config()
    deps, _ = _deps(graph, tmp_path, config)

    done = await purge_org(deps, "o1", dry_run=False)

    assert done["state"] == "done" and "indexingSkipped" not in done and vectors["deleted"] == 1
    assert [(r["indexingStatus"], r["reason"]) for r in graph.records] == [
        (ProgressStatus.AUTO_INDEX_OFF.value, ORG_DELETED_REASON)
    ] * 2
    assert org_purge.indexing_wait_key("o1") not in config.keys


@pytest.mark.asyncio
async def test_queued_records_of_an_org_with_no_node_are_reached_when_node_asked(tmp_path, vectors) -> None:
    graph = Graph(org=None, queued=["q1"])
    config = Config({org_requested_key("o1"): {"at": 1}})
    deps, _ = _deps(graph, tmp_path, config)

    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "done"
    assert graph.records[0]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value


@pytest.mark.asyncio
async def test_a_record_in_progress_still_waits_and_a_dry_run_marks_nothing(tmp_path, vectors) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, in_flight=True, queued=["q1"])
    deps, _ = _deps(graph, tmp_path)

    assert (await purge_org(deps, "o1", dry_run=True))["state"] == "dryRun" and "settle" not in graph.calls
    busy = await purge_org(deps, "o1", dry_run=False)

    assert busy["state"] == "busy" and busy["reason"] == "indexing" and vectors["deleted"] == 0
    assert {r["_key"]: r["indexingStatus"] for r in graph.records} == {
        "q1": ProgressStatus.AUTO_INDEX_OFF.value, "stuck-IN_PROGRESS": ProgressStatus.IN_PROGRESS.value,
    }


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_marked_leaves_the_pass_waiting(tmp_path, vectors) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, queued=["q1"])
    graph.refuse_updates = True
    deps, _ = _deps(graph, tmp_path)

    busy = await purge_org(deps, "o1", dry_run=False)

    assert busy["state"] == "busy" and busy["reason"] == "indexing"
    deps.logger.warning.assert_called()


@pytest.mark.asyncio
async def test_busy_while_connector_deletes_pending(tmp_path) -> None:
    apps = [{"_key": "c1", "type": "Drive"}, {"_key": "c2", "type": "Jira", "status": "DELETING"}, {"_key": "kb", "type": KB}]
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=apps)
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result == {**result, "state": "busy", "reason": "connectors", "pending": 2}
    # Only the one not already being deleted is asked for; nothing else ran.
    assert [c.args[1]["_key"] for c in deps.request_connector_delete.await_args_list] == ["c1"]
    assert order == ["connector_delete"] and "graph_page" not in graph.calls


@pytest.mark.parametrize("in_graph", [False, True])
@pytest.mark.asyncio
async def test_what_names_no_org_and_another_org_links_too_is_not_erased(tmp_path, vectors, in_graph) -> None:
    apps = [{"_key": "own", "type": "Drive"}, {"_key": "ownKb", "type": KB}, {"_key": "shared", "type": "Drive"}, {"_key": "sharedKb", "type": KB}]
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=apps)
    graph.links = {"shared": ["o1", "o2"], "sharedKb": ["o2", "o1"]}
    deps, _ = _deps(graph, tmp_path)

    assert (await purge_org(deps, "o1", dry_run=True))["counts"]["connectors"] == 1
    assert not any("orgId" in a for a in graph.apps), "a dry run writes nothing"
    first = await purge_org(deps, "o1", dry_run=False, connectors_in_graph=in_graph)

    assert {a["_key"] for a in graph.apps if a.get("orgId") == "o1"} == {"own", "ownKb"}
    # Left to nobody before this org's link goes: linked by the other org alone, it would become that org's.
    assert [a["orgId"] for a in graph.apps if a["_key"].startswith("shared")] == [NOBODYS_ORG, NOBODYS_ORG]
    if not in_graph:
        assert first["reason"] == "connectors" and first["pending"] == 1
        assert [c.args[1]["_key"] for c in deps.request_connector_delete.await_args_list] == ["own"]
        graph.apps = [a for a in graph.apps if a["_key"] != "own"]
        first = await purge_org(deps, "o1", dry_run=False)
    assert first["state"] == "done"
    assert [c.args[0] for c in deps.kb_service._mark_deleting.await_args_list] == ["ownKb"]
    assert [c.args[1] for c in deps.kb_service.finish_delete.await_args_list] == ["ownKb"]


@pytest.mark.parametrize("in_graph", [False, True])
@pytest.mark.parametrize("unread", [True, False])
@pytest.mark.asyncio
async def test_nothing_is_deleted_when_the_links_cannot_be_read_or_an_app_cannot_be_marked(tmp_path, vectors, in_graph, unread) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=[{"_key": "c1", "type": "Drive"}, {"_key": "kb", "type": KB}])
    if unread:
        graph.links = None
    else:
        graph.refuse_updates = True
    deps, order = _deps(graph, tmp_path)

    assert (await purge_org(deps, "o1", dry_run=False, connectors_in_graph=in_graph))["state"] == "failed"
    assert order == [] and vectors["deleted"] == 0 and "graph_page" not in graph.calls


@pytest.mark.asyncio
async def test_order_graph_last(tmp_path, vectors) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=[{"_key": "kb", "type": KB}], pages=[5, 3, 0])
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "done" and result["graphRemoved"] == 8 and result["graph"] == 0
    assert order == ["kb_mark", "kb_delete", "kb_release", "paid", "kv"]
    # a delete after the graph step must not leave rows of an org nothing lists again
    assert graph.calls[-1] == "deletion_log_purge" and graph.calls.count("deletion_log_purge") == 1
    assert vectors["deleted"] == 1
    assert graph.calls[-5:-1] == ["in_flight", "graph_page", "graph_page", "graph_page"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("released", "state"), [(None, "busy"), (False, "failed")], ids=["still running", "failed"])
async def test_a_pass_waits_for_files_storage_still_deletes_and_has_not_failed(tmp_path, released, state) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=[{"_key": "kb", "type": KB}])
    deps, order = _deps(graph, tmp_path)
    deps.release_storage = AsyncMock(return_value=released)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == state and result.get("reason") == ("storage" if released is None else None)
    assert order == ["kb_mark", "kb_delete"] and "graph_page" not in graph.calls


@pytest.mark.asyncio
async def test_the_edition_hook_runs_only_once_done(tmp_path) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, in_flight=True)
    deps, _ = _deps(graph, tmp_path)
    deps.extension = MagicMock(erase_kv=AsyncMock(return_value=0), after_done=AsyncMock())
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "busy"
    deps.extension.after_done.assert_not_awaited()
    graph.in_flight = False
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "done"
    deps.extension.after_done.assert_awaited_once_with("o1")


@pytest.mark.asyncio
async def test_graph_budget_ends_a_pass_busy(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(org_purge, "GRAPH_BUDGET", 10)
    graph = Graph(org={"_key": "o1", "isActive": False}, pages=[6, 6, 6])
    deps, _ = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "busy" and result["reason"] == "graph" and result["graphRemoved"] == 12


@pytest.mark.asyncio
async def test_dry_run_counts_only(tmp_path, vectors) -> None:
    (tmp_path / "o1" / "u1").mkdir(parents=True)
    (tmp_path / "o1" / "u1" / "f").write_bytes(b"12345")
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=[{"_key": "c1", "type": "Drive"}, {"_key": "kb", "type": KB}])
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=True)
    assert result["state"] == "dryRun"
    assert result["counts"] == {
        "connectors": 1, "knowledgeBases": 1, "graph": 0, "vector": 0, "localRepoBytes": 5, "indexingInFlight": 0,
    }
    assert order == [] and vectors["deleted"] == 0 and "graph_page" not in graph.calls
    assert (tmp_path / "o1").exists()


@pytest.mark.asyncio
async def test_dry_run_reports_while_indexing(tmp_path, vectors) -> None:
    """Records of the org being indexed made the dry run answer busy, so it never reported its counts."""
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=[{"_key": "c1", "type": "Drive"}], in_flight=True)
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=True)
    assert result["state"] == "dryRun"
    assert result["counts"]["connectors"] == 1 and result["counts"]["indexingInFlight"] == 1
    assert order == [] and vectors["deleted"] == 0 and "graph_page" not in graph.calls
    deps.request_connector_delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_repo_org_dir_removed(tmp_path) -> None:
    (tmp_path / "o1" / "u1").mkdir(parents=True)
    (tmp_path / "o10").mkdir()
    graph = Graph(org={"_key": "o1", "isActive": False})
    deps, _ = _deps(graph, tmp_path)
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "done"
    assert not (tmp_path / "o1").exists() and (tmp_path / "o10").exists()


@pytest.mark.asyncio
async def test_local_repo_org_dir_removed_off_the_event_loop(tmp_path, monkeypatch) -> None:
    threads: list[object] = []
    real = org_purge.asyncio.to_thread

    async def to_thread(fn, *args):  # noqa: ANN202
        threads.append(fn)
        return await real(fn, *args)

    monkeypatch.setattr(org_purge.asyncio, "to_thread", to_thread)
    deps, _ = _deps(Graph(org={"_key": "o1", "isActive": False}), tmp_path)
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "done"
    assert threads == [local_repo_store.remove_org_dir]


@pytest.mark.asyncio
async def test_intents_of_org_cleared_others_kept(tmp_path) -> None:
    keys = {
        "/services/storageRelease/pending/o1/c1/r": {"orgId": "o1", "connectorId": "c1"},
        "/services/storageRelease/unconfirmed/o1/c1/noted": {"orgId": "o1", "connectorId": "c1"},
        "/services/entityCleanup/pending/o1/c2/r": {"orgId": "o1", "connectorId": "c2"},
        "/services/lateWriteSweep/pending/o2/c3/r": {"orgId": "o2", "connectorId": "c3"},
    }
    config = Config(keys)
    deps, _ = _deps(Graph(org={"_key": "o1", "isActive": False}), tmp_path, config)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["intentsCleared"] == 2
    # The entity cleanup stays for the indexing service; another org's intent stays.
    assert sorted(config.keys) == ["/services/entityCleanup/pending/o1/c2/r", "/services/lateWriteSweep/pending/o2/c3/r"]


@pytest.mark.asyncio
async def test_rerun_resumes_and_a_finished_org_is_done(tmp_path) -> None:
    graph = Graph(org=None)
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "done" and result["graph"] == 0 and order == []


@pytest.mark.asyncio
async def test_a_pass_can_leave_the_connectors_to_the_graph_sweep(tmp_path) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=[{"_key": "c1", "type": "Drive"}])
    deps, _ = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False, connectors_in_graph=True)
    assert result["state"] == "done"
    deps.request_connector_delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_guard_holds_for_every_caller(tmp_path, vectors) -> None:
    graph = Graph(org={"_key": "o1", "isActive": True}, apps=[{"_key": "c1", "type": "Drive"}])
    deps, order = _deps(graph, tmp_path, Config({org_requested_key("o1"): {"at": 1}}))
    result = await purge_org(deps, "o1", dry_run=False, connectors_in_graph=True)
    assert result["state"] == "refused" and order == [] and vectors["deleted"] == 0 and "graph_page" not in graph.calls


@pytest.mark.asyncio
async def test_no_org_node_with_data_left_is_refused_unless_node_asked(tmp_path, vectors) -> None:
    (tmp_path / "o1").mkdir()
    graph = Graph(org=None, apps=[{"_key": "kb", "type": KB}])
    graph.nodes_left = 7
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "refused" and result["reason"] == "noOrgNode" and result["graph"] == 7
    assert order == [] and vectors["deleted"] == 0 and "graph_page" not in graph.calls and (tmp_path / "o1").exists()


@pytest.mark.asyncio
async def test_no_org_node_runs_every_step_when_node_asked(tmp_path, vectors) -> None:
    (tmp_path / "o1").mkdir()
    graph = Graph(org=None, apps=[{"_key": "c1", "type": "Drive"}, {"_key": "kb", "type": KB}])
    graph.nodes_left = 7
    deps, order = _deps(graph, tmp_path, Config({org_requested_key("o1"): {"at": 1}}))
    # The connectors are found by org id and deleted the normal way first.
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "busy" and result["reason"] == "connectors" and "apps_by_org" in graph.calls
    graph.apps = [{"_key": "kb", "type": KB}]
    graph.pages = [7, 0]
    graph.nodes_left = 0
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "done"
    assert order == ["connector_delete", "kb_mark", "kb_delete", "kb_release", "paid", "kv"]
    assert vectors["deleted"] == 1 and not (tmp_path / "o1").exists()


@pytest.mark.asyncio
async def test_never_done_with_data_left(tmp_path, monkeypatch) -> None:
    async def count(*_a: object, **_kw: object) -> int:
        return 3

    monkeypatch.setattr(org_purge, "count_org_vectors", count)
    graph = Graph(org={"_key": "o1", "isActive": False})
    deps, _ = _deps(graph, tmp_path)
    deps.extension = MagicMock(erase_kv=AsyncMock(return_value=0), after_done=AsyncMock())
    result = await purge_org(deps, "o1", dry_run=False)
    assert (result["state"], result["reason"], result["vector"]) == ("busy", "residual", 3)
    deps.extension.after_done.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failure_is_the_failed_result(tmp_path) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False})
    deps, _ = _deps(graph, tmp_path)
    deps.purge_paid_results = AsyncMock(side_effect=RuntimeError("redis down"))
    result = await purge_org(deps, "o1", dry_run=False)
    assert (result["state"], result["error"]) == ("failed", "RuntimeError")


@pytest.mark.asyncio
async def test_result_written_under_the_global_prefix() -> None:
    config = Config()
    await write_org(config, "o1", {"state": "done"})
    assert config.keys == {"/services/janitor/orgPurge/results/o1": {"state": "done"}}
    assert org_result_key("o1") == "/services/janitor/orgPurge/results/o1"
    config.set_config = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError):
        await write_org(config, "o1", {"state": "done"})


@pytest.mark.asyncio
async def test_clear_for_org_keeps_other_orgs() -> None:
    config = Config({"/d/o1/c1/r": {"orgId": "o1", "connectorId": "c1"}, "/d/o2/c2/r": {"orgId": "o2", "connectorId": "c2"}})
    assert await ConnectorIntentStore("/d/", RuntimeError, "x").clear_for_org(config, "o1") == 1
    assert list(config.keys) == ["/d/o2/c2/r"]


def test_remove_org_dir_validates_the_segment(tmp_path) -> None:
    with pytest.raises(local_repo_store.StoreError):
        local_repo_store.remove_org_dir("..", tmp_path)
    assert local_repo_store.remove_org_dir("o1", tmp_path) is False
    assert local_repo_store.org_dir_bytes("o1", tmp_path) == 0


@pytest.mark.asyncio
async def test_org_named_global_keys_removed_others_kept(tmp_path) -> None:
    keys = {
        "/services/vectordb/embedding_epoch/org_o1abc_records/current": {},
        "/services/vectordb/embedding_epoch/org_o1abc_records/tokens/t1": {},
        "/services/vectordb/embedding_epoch/org_o2abc_records/current": {},
        "/services/vectordb/embedding_epoch/shared_records/current": {},
        "/services/indexing/pointsRepair/o1abc": {},
        "/services/indexing/pointsRepair/o2abc": {},
        "/services/vectordb/embedding_pin/org_o1abc_records": {},
        "/services/vectordb/embedding_pin/records/o1abc": {},
        "/services/vectordb/embedding_pin/records/o2abc": {},
        "/services/vectordb/embedding_pin/records": {},
    }
    config = Config(keys)
    deps, _ = _deps(Graph(org={"_key": "o1abc", "isActive": False}), tmp_path, config)
    assert (await purge_org(deps, "o1abc", dry_run=False))["state"] == "done"
    assert sorted(config.keys) == [
        "/services/indexing/pointsRepair/o2abc",
        "/services/vectordb/embedding_epoch/org_o2abc_records/current",
        "/services/vectordb/embedding_epoch/shared_records/current",
        "/services/vectordb/embedding_pin/records",
        "/services/vectordb/embedding_pin/records/o2abc",
    ]


@pytest.mark.asyncio
async def test_every_org_keyed_key_is_erased_and_another_orgs_kept(tmp_path) -> None:
    keys = {
        "/services/storageMigration/flatToHierarchical/o1abc": {"done": True},
        "/services/storageMigration/flatToHierarchical/o2abc": {"done": True},
        "/services/demoData/o1abc/workspace": {"enabled": False},
        "/services/demoData/o1abc/users/u1": {"include": True},
        "/services/demoData/o2abc/workspace": {"enabled": True},
        "/services/agentHarness/credentials/o1abc/users/u1/anthropic": {},
        "/services/agentHarness/credentials/o2abc/users/u2/anthropic": {},
        "/services/agentHarness/credentialKeys": {},
    }
    config = Config(keys)
    deps, _ = _deps(Graph(org={"_key": "o1abc", "isActive": False}), tmp_path, config)
    assert (await purge_org(deps, "o1abc", dry_run=False))["state"] == "done"
    assert sorted(config.keys) == [
        "/services/agentHarness/credentialKeys",
        "/services/agentHarness/credentials/o2abc/users/u2/anthropic",
        "/services/demoData/o2abc/workspace",
        "/services/storageMigration/flatToHierarchical/o2abc",
    ]


@pytest.mark.asyncio
async def test_the_session_end_records_are_left_to_node_and_a_store_refusing_them_does_not_fail_the_pass(tmp_path) -> None:
    # Node writes them and its org erase removes them; a store that refuses this service those keys (or any delete of
    # them) must not stop the pass.
    keys = {
        "/services/platform/sessionEnded/o1abc/u1": {"at": 1, "type": "LOGOUT"},
        "/services/platform/sessionEnded/o1abc/_org": {"at": 1, "type": "ORG REMOVED"},
    }
    touched: list[str] = []

    class RefusingSessionEnds(Config):
        async def list_keys_in_directory(self, directory) -> list[str]:
            if directory.startswith("/services/platform/sessionEnded/"):
                touched.append(directory)
                raise PermissionError("not this service's keys")
            return await super().list_keys_in_directory(directory)

        async def delete_config(self, k) -> bool:
            if k.startswith("/services/platform/sessionEnded/"):
                touched.append(k)
                return False
            return await super().delete_config(k)

    config = RefusingSessionEnds(keys)
    deps, _ = _deps(Graph(org={"_key": "o1abc", "isActive": False}), tmp_path, config)
    result = await purge_org(deps, "o1abc", dry_run=False)
    assert result["state"] == "done"
    assert touched == []
    assert sorted(config.keys) == sorted(keys)


@pytest.mark.asyncio
async def test_which_connection_was_last_used_is_left_to_node(tmp_path) -> None:
    # The query service writes it; a connectors login that may not delete it must not stop the pass.
    from app.agents.agent_loop.connection_guard import USED_DIRECTORY, _used_path

    keys = {_used_path("o1abc", "user:u1", "jira"): {"instanceId": "i", "at": 1}}
    touched: list[str] = []

    class Refusing(Config):
        async def list_keys_in_directory(self, directory) -> list[str]:
            if directory.startswith(USED_DIRECTORY):
                touched.append(directory)
            return await super().list_keys_in_directory(directory)

        async def delete_config(self, k) -> bool:
            if k.startswith(USED_DIRECTORY):
                touched.append(k)
                return False
            return await super().delete_config(k)

    config = Refusing(keys)
    deps, _ = _deps(Graph(org={"_key": "o1abc", "isActive": False}), tmp_path, config)
    result = await purge_org(deps, "o1abc", dry_run=False)
    assert result["state"] == "done"
    assert touched == []
    assert sorted(config.keys) == sorted(keys)


# Keys named by an org that something other than ``delete_org_global_keys`` removes, with what.
_ORG_KEYS_REMOVED_ELSEWHERE = {
    "/services/mcp/user-instances/": "remove_org_kv (MCP lifecycle)",
    "/services/toolset-user-instances/": "remove_org_kv (personal toolsets)",
    "/services/janitor/orgPurge/indexingWait/": "purge_org, once the pass is done",
    "/services/janitor/orgPurge/projectorQuiesce/": "purge_org, once the pass is done",
    "/services/janitor/orgPurge/results/": "Node's org erase, once the org is erased",
    "/services/janitor/orgPurge/requested/": "Node's org erase, once the org is erased",
    "/services/janitor/userPurge/results/": "Node's user purge, which reads it",
    "/services/storageRelease/handover/": "they expire after 10 minutes",
    "/services/storageRelease/unconfirmed/": "purge_org (_clear_intents)",
    # Read here only: Node writes the session ends and its org erase removes them.
    "/services/platform/sessionEnded/": "Node's org erase",
    # Written here by the query service, which the connectors login may not delete.
    "/services/agents/connections-used/": "Node's org erase",
    # Read here only: Node writes the bindings and erases them.
    "/services/controlPlane/bindings/": "Node",
    "/services/controlPlane/credentials/": "Node",
}


def _org_keyed_writes() -> dict[str, str]:
    """Every ``/services/...`` key an f-string in ``app/`` names by an org, as the prefix before the org, with where.
    A ``{CONSTANT}`` at the start of the f-string is resolved from the same module."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[4] / "app"
    fstring = re.compile(r"""f(["'])((?:(?!\1).)*?\{(?:org_id|org|orgId)\}(?:(?!\1).)*)\1""")
    found: dict[str, str] = {}
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in fstring.finditer(text):
            body = match.group(2)
            head = re.match(r"\{([A-Z][A-Z0-9_]*)\}", body)
            if head:
                const = re.search(rf"""^{head.group(1)}\s*(?::[^=]+)?=\s*["']([^"']*)["']""", text, re.M)
                if const is None:
                    continue
                body = const.group(1) + body[head.end():]
            prefix = re.split(r"\{(?:org_id|org|orgId)\}", body, maxsplit=1)[0]
            if prefix.startswith("/services/"):
                found.setdefault(prefix, f"{path.relative_to(root.parent)}")
    return found


def test_every_key_written_under_an_org_is_erased_with_it() -> None:
    from app.services.principal_lifecycle.org_purge import org_keyed_directories

    writes = _org_keyed_writes()
    # The scan finds the writers it is meant to cover.
    assert "/services/storageMigration/flatToHierarchical/" in writes
    assert "/services/indexing/pointsRepair/" in writes
    covered = (*org_keyed_directories(), *_ORG_KEYS_REMOVED_ELSEWHERE)
    missed = {prefix: where for prefix, where in writes.items() if prefix not in covered}
    assert not missed, f"keys named by an org that the org erase leaves: {missed}"



def test_the_record_index_projectors_state_is_erased_with_the_org() -> None:
    # Its keys (projector_state.py) are built from a joined path the write scan above does not read, so name them here.
    from app.modules.record_index.projector_state import PROJECTOR_ROOT
    from app.services.principal_lifecycle.org_purge import org_keyed_directories

    assert f"{PROJECTOR_ROOT}/" in org_keyed_directories()

class _RecordIndexOnly:
    """A vector store whose only data of the org is in the record index, which the collection registry does not list."""

    def __init__(self, docs: dict[str, int], *, late: int = 0) -> None:
        self.docs, self.late = docs, late

    def record_index(self) -> _RecordIndexOnly:
        return self

    def record_index_writer(self) -> None:
        return None

    async def collection_exists(self, name: str) -> bool:
        return False

    async def delete_org(self, org_id: str) -> Any:  # noqa: ANN401
        from app.services.vector_db.record_index import WriteOutcome

        self.docs[org_id] = self.late  # ``late``: documents a writer still in flight added back
        return WriteOutcome(completed=True, status="completed")

    async def count_org(self, org_id: str) -> int:
        return self.docs.get(org_id, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [0, 2])
async def test_an_erase_removes_the_record_index_documents_and_is_done_only_when_none_are_left(
    tmp_path, monkeypatch, late: int,
) -> None:
    from app.services.vector_db import org_delete

    monkeypatch.setattr(org_purge, "delete_org_vectors", org_delete.delete_org_vectors)
    monkeypatch.setattr(org_purge, "count_org_vectors", org_delete.count_org_vectors)
    graph = Graph(org={"_key": "o1", "isActive": False})
    deps, _ = _deps(graph, tmp_path)
    store = _RecordIndexOnly({"o1": 5, "o2": 4}, late=late)
    deps.vector_db = store
    deps.registry = MagicMock(list_managed_collections=AsyncMock(return_value=[]),
                              resolve_write_collection=MagicMock(return_value="shared"))
    deps.extension = MagicMock(erase_kv=AsyncMock(return_value=0), after_done=AsyncMock())
    assert (await purge_org(deps, "o1", dry_run=True))["counts"]["vector"] == 5
    result = await purge_org(deps, "o1", dry_run=False)
    assert store.docs["o2"] == 4
    if late:
        assert (result["state"], result["reason"], result["vector"]) == ("busy", "residual", late)
    else:
        assert result["state"] == "done" and store.docs["o1"] == 0


@pytest.mark.asyncio
async def test_the_orgs_version_time_lanes_go_before_its_connectors(tmp_path, monkeypatch) -> None:
    """The demand lanes of the org's connectors (ids of records waiting for a version-time read) are dropped first, also
    for connectors already being deleted and when the graph sweep takes the connectors; never the knowledge bases'."""
    from app.services.principal_lifecycle import org_purge

    apps = [{"_key": "c1", "type": "Drive"}, {"_key": "c2", "type": "Jira", "status": "DELETING"}, {"_key": "kb", "type": KB}]
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=apps)
    deps, order = _deps(graph, tmp_path)

    async def dropped(connector_ids: list[str]) -> bool:
        order.append(f"lanes:{','.join(connector_ids)}")
        return True

    monkeypatch.setattr(org_purge, "drop_version_time_demand", dropped)
    await purge_org(deps, "o1", dry_run=False)
    assert order[:2] == ["lanes:c1,c2", "connector_delete"]
    order.clear()
    await purge_org(deps, "o1", dry_run=False, connectors_in_graph=True)
    assert order[0] == "lanes:c1,c2"


# ---- the record-index projector ---------------------------------------------------------------------------------------


class _Writer:
    def __init__(self, serves_readers: bool) -> None:
        self.serves_readers = serves_readers

    def capabilities(self) -> Any:  # noqa: ANN401
        return MagicMock(serves_readers=self.serves_readers)


def _projector_on(monkeypatch, deps: OrgPurgeDeps, *, serves_readers: bool) -> None:
    from app.modules.record_index import projector
    from app.services.graph_db import attr_rev

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    monkeypatch.setattr(projector, "RECORD_INDEX_V2_WRITE", True)
    deps.vector_db = MagicMock(record_index_writer=MagicMock(return_value=_Writer(serves_readers)))


@pytest.mark.asyncio
async def test_the_purge_waits_for_the_projector_to_quiesce_before_it_deletes_vectors(tmp_path, vectors, monkeypatch) -> None:
    now = _clock(monkeypatch, 1_000 * HOUR_MS)
    graph = Graph(org={"_key": "o1", "isActive": False}, pages=[0])
    config = Config()
    deps, _ = _deps(graph, tmp_path, config)
    _projector_on(monkeypatch, deps, serves_readers=True)

    first = await purge_org(deps, "o1", dry_run=False)
    assert (first["state"], first["reason"], first["waitingSince"]) == ("busy", "projector", now[0])
    assert vectors["deleted"] == 0 and "graph_page" not in graph.calls
    now[0] += org_purge.ORG_PURGE_PROJECTOR_QUIESCE_S * 1000 - 1
    assert (await purge_org(deps, "o1", dry_run=False))["reason"] == "projector" and vectors["deleted"] == 0
    now[0] += 1
    done = await purge_org(deps, "o1", dry_run=False)
    assert done["state"] == "done" and vectors["deleted"] == 1
    assert org_purge.projector_quiesce_key("o1") not in config.keys


@pytest.mark.asyncio
async def test_a_quiesce_started_by_another_pass_after_the_read_keeps_its_start(tmp_path, vectors, monkeypatch) -> None:
    now = _clock(monkeypatch, 1_000 * HOUR_MS)
    earlier = now[0] - 1_000
    key = org_purge.projector_quiesce_key("o1")

    class StaleFirstRead(Config):
        stale = True

        async def get_config(self, key_, use_cache=False, **_kw) -> Any:  # noqa: ANN401
            if key_ == key and self.stale:
                self.stale = False
                return None  # read before the other pass stored its start
            return await super().get_config(key_, use_cache, **_kw)

    config = StaleFirstRead({key: {"since": earlier}})
    deps, _ = _deps(Graph(org={"_key": "o1", "isActive": False}, pages=[0]), tmp_path, config)
    _projector_on(monkeypatch, deps, serves_readers=True)

    first = await purge_org(deps, "o1", dry_run=False)
    assert (first["reason"], first["waitingSince"]) == ("projector", earlier)
    assert config.keys[key] == {"since": earlier}


@pytest.mark.asyncio
@pytest.mark.parametrize("switched", [True, False])
async def test_no_wait_when_no_writer_serves_readers(tmp_path, vectors, monkeypatch, switched: bool) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, pages=[0])
    deps, _ = _deps(graph, tmp_path)
    _projector_on(monkeypatch, deps, serves_readers=not switched)
    if not switched:
        from app.modules.record_index import projector

        monkeypatch.setattr(projector, "RECORD_INDEX_V2_WRITE", False)
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "done" and vectors["deleted"] == 1


def test_the_erase_and_the_projector_read_one_predicate() -> None:
    from app.services.principal_lifecycle.org_state import org_node_erasable

    assert org_node_erasable(None) and org_node_erasable({"isActive": False})
    assert not org_node_erasable({"isActive": True}) and not org_node_erasable({})


@pytest.mark.asyncio
@pytest.mark.parametrize("org", [{"_key": "o1", "isActive": False}, None], ids=["erased", "already_done"])
async def test_projector_state_a_late_pass_saves_after_the_directory_walk_is_gone_at_done(tmp_path, org) -> None:
    from app.modules.record_index.projector_state import PROJECTOR_ROOT

    graph = Graph(org=org)
    config = Config()
    late = f"{PROJECTOR_ROOT}/o1/deletions/memory"
    real_page = graph.delete_org_data_page

    async def page_after_a_late_save(org_id, budget) -> int:
        config.keys[late] = {"since": 5}
        return await real_page(org_id, budget)

    graph.delete_org_data_page = page_after_a_late_save  # type: ignore[method-assign]
    if org is None:
        config.keys[late] = {"since": 5}
    deps, _ = _deps(graph, tmp_path, config)
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "done"
    assert late not in config.keys
@pytest.mark.asyncio
async def test_the_graph_stays_while_files_of_a_custom_source_are_left(tmp_path, vectors, monkeypatch) -> None:
    remove = AsyncMock(return_value=False)
    monkeypatch.setattr(org_purge.source_removals, "remove_org_sources", remove)
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=[{"_key": "kb", "type": KB}], pages=[5, 0])
    deps, _ = _deps(graph, tmp_path)

    result = await purge_org(deps, "o1", dry_run=False)

    assert (result["state"], result["reason"]) == ("busy", "sourceFiles")
    assert "graph_page" not in graph.calls and vectors["deleted"] == 0
    assert remove.await_args.args[2:] == ("o1", [])
