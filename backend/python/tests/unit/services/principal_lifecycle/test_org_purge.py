"""One pass of a deleted org's purge: refused for a live org, busy while anything is still running, the graph last, and
a dry run that only counts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.services.connector_intents import ConnectorIntentStore
from app.connectors.sources.local_repo import store as local_repo_store
from app.services.principal_lifecycle import org_purge
from app.services.principal_lifecycle.org_purge import OrgPurgeDeps, purge_org
from app.services.principal_lifecycle.purge_results import org_result_key, write_org

if TYPE_CHECKING:
    from pathlib import Path

KB = Connectors.KNOWLEDGE_BASE.value


class Graph:
    def __init__(self, *, org: dict | None, apps: list[dict] = (), in_flight: bool = False, pages: list[int] = (0,)) -> None:
        self.org = org
        self.apps = list(apps)
        self.in_flight = in_flight
        self.pages = list(pages)
        self.calls: list[str] = []

    async def get_document(self, key, collection, raise_on_error=False) -> dict | None:
        assert collection == CollectionNames.ORGS.value and raise_on_error
        return self.org

    async def has_nodes_by_filters(self, collection, filters) -> bool:
        self.calls.append("in_flight")
        return self.in_flight

    async def get_org_apps(self, org_id, *, active_only, raise_on_error) -> list[dict]:
        assert not active_only and raise_on_error
        return list(self.apps)

    async def delete_org_data_page(self, org_id, budget) -> int:
        self.calls.append("graph_page")
        return self.pages.pop(0) if self.pages else 0

    async def count_org_nodes(self, org_id) -> int:
        return 0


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


@pytest.mark.asyncio
async def test_order_graph_last(tmp_path, vectors) -> None:
    graph = Graph(org={"_key": "o1", "isActive": False}, apps=[{"_key": "kb", "type": KB}], pages=[5, 3, 0])
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "done" and result["graphRemoved"] == 8 and result["graph"] == 0
    assert order == ["kb_mark", "kb_delete", "kb_release", "paid", "kv"]
    assert vectors["deleted"] == 1
    assert graph.calls[-4:] == ["in_flight", "graph_page", "graph_page", "graph_page"]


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
    assert result["counts"] == {"connectors": 1, "knowledgeBases": 1, "graph": 0, "vector": 0, "localRepoBytes": 5}
    assert order == [] and vectors["deleted"] == 0 and "graph_page" not in graph.calls
    assert (tmp_path / "o1").exists()


@pytest.mark.asyncio
async def test_local_repo_org_dir_removed(tmp_path) -> None:
    (tmp_path / "o1" / "u1").mkdir(parents=True)
    (tmp_path / "o10").mkdir()
    graph = Graph(org={"_key": "o1", "isActive": False})
    deps, _ = _deps(graph, tmp_path)
    assert (await purge_org(deps, "o1", dry_run=False))["state"] == "done"
    assert not (tmp_path / "o1").exists() and (tmp_path / "o10").exists()


@pytest.mark.asyncio
async def test_intents_of_org_cleared_others_kept(tmp_path) -> None:
    keys = {
        "/services/storageRelease/pending/c1": {"orgId": "o1", "connectorId": "c1"},
        "/services/entityCleanup/pending/c2": {"orgId": "o1", "connectorId": "c2"},
        "/services/lateWriteSweep/pending/c3": {"orgId": "o2", "connectorId": "c3"},
    }
    config = Config(keys)
    deps, _ = _deps(Graph(org={"_key": "o1", "isActive": False}), tmp_path, config)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["intentsCleared"] == 1
    # The entity cleanup stays for the indexing service; another org's intent stays.
    assert sorted(config.keys) == ["/services/entityCleanup/pending/c2", "/services/lateWriteSweep/pending/c3"]


@pytest.mark.asyncio
async def test_rerun_resumes_and_a_finished_org_is_done(tmp_path) -> None:
    graph = Graph(org=None)
    deps, order = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False)
    assert result["state"] == "done" and result["graph"] == 0 and order == []


@pytest.mark.asyncio
async def test_an_edition_pass_can_skip_the_guard_and_the_connector_deletes(tmp_path) -> None:
    graph = Graph(org={"_key": "o1", "isActive": True}, apps=[{"_key": "c1", "type": "Drive"}])
    deps, _ = _deps(graph, tmp_path)
    result = await purge_org(deps, "o1", dry_run=False, require_inactive=False, connectors_in_graph=True)
    assert result["state"] == "done"
    deps.request_connector_delete.assert_not_awaited()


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
    config = Config({"/d/c1": {"orgId": "o1", "connectorId": "c1"}, "/d/c2": {"orgId": "o2", "connectorId": "c2"}})
    assert await ConnectorIntentStore("/d/", RuntimeError, "x").clear_for_org(config, "o1") == 1
    assert list(config.keys) == ["/d/c2"]


def test_remove_org_dir_validates_the_segment(tmp_path) -> None:
    with pytest.raises(local_repo_store.StoreError):
        local_repo_store.remove_org_dir("..", tmp_path)
    assert local_repo_store.remove_org_dir("o1", tmp_path) is False
    assert local_repo_store.org_dir_bytes("o1", tmp_path) == 0
