"""The late-write sweep removes what indexing writes for a connector after its delete, until it stops."""

from __future__ import annotations

import json
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.storage_cleanup import StorageReleaseResult
from app.connectors.services.late_write_sweep import (
    GIVE_UP_MS,
    GRACE_MS,
    PENDING_DIRECTORY,
    QUIET_MS,
    RETRY_CAP_MS,
    RETRY_MS,
    STALE_MS,
    LateWriteSweeper,
    LateWriteSweepIntentError,
    list_pending_late_write_sweeps,
    record_pending_late_write_sweep,
    retry_delay_ms,
)
from app.core.org_context import current_org_id
from app.utils.encryption.encryption_service import SecretUnavailable


@pytest.fixture(autouse=True)
def _one_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys these tests can name: each delete request's entry is stored as ``r``."""
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r"))

NOW = 30 * 24 * 60 * 60 * 1000
ORG, CONNECTOR = "org1", "conn1"
KEY = f"{PENDING_DIRECTORY}{ORG}/{CONNECTOR}/r"


class Config:
    """The KV store as the connectors service sees it: full keys listed, a missing key's delete refused."""

    def __init__(self) -> None:
        self.kv: dict[str, object] = {}
        self.read_error: Exception | None = None

    async def get_config(self, key, default=None, use_cache=True, *, raise_on_error=False, **_kw) -> object:
        if self.read_error is not None:
            # As ConfigurationService: a store failure reads as the default unless asked to raise.
            if raise_on_error:
                raise self.read_error
            return default
        return self.kv.get(key, default)

    async def set_config(self, key, value, **_kw) -> bool:
        self.kv[key] = value
        return True

    async def create_config_if_absent(self, key, value, **_kw) -> bool:
        # Through set_config, so a double that refuses writes refuses this one too.
        return key not in self.kv and await self.set_config(key, value)

    async def update_config(self, key, mutate, *, default=None, **_kw) -> bool:
        # As ConfigurationService: a read that fails raises, never a write over what could not be read.
        if self.read_error is not None:
            raise self.read_error
        return await self.set_config(key, mutate(self.kv.get(key, default)))

    async def delete_config(self, key) -> bool:
        return self.kv.pop(key, None) is not None

    async def list_keys_in_directory(self, directory) -> list[str]:
        return [k for k in self.kv if k.startswith(directory)]


class Graph:
    """``passes`` are what each sweep pass returns, (removed, left), or an exception to raise."""

    def __init__(self, app: dict | None = None, passes: list | None = None, groups: list | Exception = ()) -> None:
        self.app = app
        self.passes = list(passes or [])
        self.groups = groups
        self.swept_in: list[str | None] = []
        self.swept_groups: list[list[str]] = []
        self.read_in: list[str | None] = []
        self.records: list[str] = []
        self.record_deletes: list[str] = []
        self.record_delete_fails = False
        self.processor_orgs: list[str] = []
        self.forgotten: list[str] = []
        self.forget_error: Exception | None = None
        self.nodes: dict[str, list[str]] = {}  # late nodes that are not records, by collection
        self.nodes_fail_in: str | None = None
        self.sync_points: list[str] = []  # their keys; one named "kept..." is spared by the bulk delete
        self.late_links, self.links = 0, [ORG]

    async def get_documents_paginated(self, collection, limit, filters=None, sort_field=None, after_key=None, **kw) -> list:
        assert filters == {"connectorId": CONNECTOR} and sort_field == "_key" and kw["raise_on_error"] is True
        return [{"_key": k} for k in sorted(self.nodes.get(collection, [])) if k > after_key][:limit]

    async def delete_nodes_and_edges(self, keys, collection, **_kw) -> None:
        if collection == self.nodes_fail_in:
            raise RuntimeError("timeout")
        self.nodes[collection] = [k for k in self.nodes[collection] if k not in keys]

    async def delete_sync_points_by_connector_id(self, connector_id, **_kw) -> tuple[int, bool]:
        assert connector_id == CONNECTOR
        if self.nodes_fail_in == "syncPoints":
            return 0, False
        spared = [k for k in self.sync_points if k.startswith("kept")]
        deleted, self.sync_points = len(self.sync_points) - len(spared), spared
        return deleted, True

    async def remove_sync_point(self, key, collection, **_kw) -> None:
        self.sync_points.remove(key)

    async def delete_edges_of_nodes(self, node_ids, edge_collections, **_kw) -> tuple[int, list[str]]:
        assert node_ids == [f"apps/{CONNECTOR}"] and edge_collections == ["userAppRelation"]
        links, self.late_links = self.late_links, 0
        return links, []

    async def remove_authenticated_as(self, connector_id, **_kw) -> bool:
        assert connector_id == CONNECTOR
        return False

    async def get_document(self, key, collection, **_kw) -> object:
        if collection == "linkStates":
            return None
        self.read_in.append(current_org_id())
        if isinstance(self.app, Exception):
            raise self.app
        return self.app

    async def get_edges_to_node(self, *_a: object, **_kw: object) -> list:
        return [{"from_id": org} for org in self.links]

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, transaction=None, **_kw) -> list:
        assert filters == {"connectorId": CONNECTOR}
        if collection == "syncPoints":
            return [{"syncPointKey": k} for k in self.sync_points]
        if collection == "records":
            return [{"_key": r} for r in self.records if r not in self.record_deletes]
        assert collection == "recordGroups"
        if isinstance(self.groups, Exception):
            raise self.groups
        return [{"_key": g} for g in self.groups]

    async def on_records_deleted_cascade(self, record_ids, connector_id, cascade_children=True, within_folder_id=None, *,
                                         include_trashed_roots=False, soft_delete=None, **_kw) -> dict:
        """The records processor's delete (the fake processor is the graph): hard, trashed roots included."""
        assert not self.swept_in  # records go before the block sweep of the same pass
        assert connector_id == CONNECTOR and include_trashed_roots is True and soft_delete is False
        self.processor_orgs.append(current_org_id())
        if self.record_delete_fails:
            return {"success": False}
        self.record_deletes.extend(record_ids)
        return {"success": True, "successfully_deleted": len(record_ids)}

    async def kh_scope_forget(self, connector_id: str) -> None:
        if self.forget_error is not None:
            raise self.forget_error
        self.forgotten.append(connector_id)

    async def sweep_deleted_connector_writes(self, connector_id: str, record_group_ids=()) -> tuple[int, int]:
        assert connector_id == CONNECTOR
        self.swept_in.append(current_org_id())
        self.swept_groups.append(list(record_group_ids))
        result = self.passes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def sweeper(graph: Graph, config: Config, *, now: int = NOW, leader: bool = True) -> LateWriteSweeper:
    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=leader))
    async def processor_for(org_id: str) -> Graph:
        assert org_id == ORG
        return graph
    return LateWriteSweeper(logger=MagicMock(), graph_provider=graph, config_service=config, lock=lock,
                            processor_for=processor_for, now_ms=lambda: now)


async def recorded(*, age_ms: int, **fields: object) -> Config:
    config = Config()
    await record_pending_late_write_sweep(config, Graph(), org_id=ORG, connector_id=CONNECTOR, now_ms=NOW - age_ms)
    config.kv[KEY] = {**config.kv[KEY], **fields}
    return config


def intent(config: Config) -> dict | None:
    return config.kv.get(KEY)  # type: ignore[return-value]


@pytest.mark.asyncio
async def test_within_the_grace_the_delete_is_left_to_sweep_for_itself() -> None:
    config, graph = await recorded(age_ms=GRACE_MS - 1), Graph(passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {}
    assert graph.swept_in == []


@pytest.mark.asyncio
async def test_rows_written_after_the_delete_are_removed_and_the_watch_goes_on() -> None:
    config, graph = await recorded(age_ms=GRACE_MS + 1), Graph(passes=[(3, 0)])
    s = sweeper(graph, config)

    assert await s.tick() == {"swept": 1}

    assert graph.swept_in == [ORG]  # the pass runs in the intent's org
    kept = intent(config)
    assert kept["lastFoundAt"] == NOW and kept["attempts"] == 1 and kept["nextAttemptAt"] == NOW + RETRY_MS
    s.logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_every_pass_sweeps_the_groups_read_before_the_delete() -> None:
    """Links written late carry a record group and no connector; the groups are gone after the delete."""
    config = Config()
    await record_pending_late_write_sweep(
        config, Graph(groups=["rg1", "", "rg2", "rg1"]), org_id=ORG, connector_id=CONNECTOR,
        now_ms=NOW - GRACE_MS - 1,
    )
    graph = Graph(passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {"swept": 1}
    assert graph.swept_groups == [["rg1", "rg2"]]


@pytest.mark.asyncio
async def test_a_retried_delete_keeps_the_groups_the_first_attempt_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first attempt may have removed some groups before it failed; their links still need sweeping."""
    config = Config()
    await record_pending_late_write_sweep(config, Graph(groups=["rg1", "rg2"]), org_id=ORG, connector_id=CONNECTOR)
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r2"))
    await record_pending_late_write_sweep(config, Graph(groups=["rg2"]), org_id=ORG, connector_id=CONNECTOR)
    [pending] = await list_pending_late_write_sweeps(config)
    assert sorted(pending["recordGroupIds"]) == ["rg1", "rg2"]


@pytest.mark.asyncio
async def test_the_groups_of_a_large_connector_are_saved_in_entries_every_settings_store_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    """etcd refuses a request over 1.5 MB: in one entry, the groups of 20,000 chat threads stopped every delete."""
    request = count()
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex=f"r{next(request)}"))
    groups = [f"{i:08x}-1111-4222-8333-444455556666" for i in range(20_000)]
    config = Config()

    await record_pending_late_write_sweep(config, Graph(groups=groups), org_id=ORG, connector_id=CONNECTOR, now_ms=NOW - GRACE_MS - 1)

    # Values are stored encrypted, as hex: twice their size.
    assert max(2 * len(json.dumps(value)) for value in config.kv.values()) < 1_000_000
    graph = Graph(passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {"swept": 1}
    assert [sorted(swept) for swept in graph.swept_groups] == [groups]


@pytest.mark.asyncio
async def test_an_earlier_intent_that_cannot_be_read_keeps_the_groups_it_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    """The next attempt has an entry of its own, so nothing is rewritten from an unknown earlier value."""
    config = Config()
    await record_pending_late_write_sweep(config, Graph(groups=["rg1"]), org_id=ORG, connector_id=CONNECTOR)
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r2"))
    config.read_error = ConnectionError("store down")
    await record_pending_late_write_sweep(config, Graph(), org_id=ORG, connector_id=CONNECTOR)
    config.read_error = None
    [pending] = await list_pending_late_write_sweeps(config)
    assert pending["recordGroupIds"] == ["rg1"]


@pytest.mark.asyncio
async def test_groups_that_cannot_be_read_refuse_the_delete() -> None:
    config = Config()
    with pytest.raises(LateWriteSweepIntentError):
        await record_pending_late_write_sweep(config, Graph(groups=RuntimeError("timeout")), org_id=ORG, connector_id=CONNECTOR)
    assert intent(config) is None


@pytest.mark.asyncio
async def test_a_pass_that_removes_only_links_restarts_the_quiet_clock() -> None:
    config = await recorded(age_ms=QUIET_MS * 2, recordGroupIds=["rg1"])
    assert await sweeper(Graph(passes=[(1, 0)]), config).tick() == {"swept": 1}
    assert intent(config)["lastFoundAt"] == NOW


@pytest.mark.asyncio
async def test_a_zero_count_alone_does_not_end_the_watch() -> None:
    """A writer from before the delete may still commit: the intent stays until QUIET_MS without writes."""
    config, graph = await recorded(age_ms=QUIET_MS - 1), Graph(passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {"swept": 1}
    assert intent(config) is not None


@pytest.mark.asyncio
async def test_the_watch_ends_once_nothing_has_been_written_for_the_quiet_period() -> None:
    config, graph = await recorded(age_ms=QUIET_MS), Graph(passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {"cleared": 1}
    assert await list_pending_late_write_sweeps(config) == []


@pytest.mark.asyncio
async def test_the_quiet_period_counts_from_the_last_rows_found() -> None:
    config = await recorded(age_ms=QUIET_MS + 10, lastFoundAt=NOW - QUIET_MS + 1)
    assert await sweeper(Graph(passes=[(0, 0)]), config).tick() == {"swept": 1}
    assert intent(config) is not None


@pytest.mark.asyncio
async def test_rows_left_after_the_pass_keep_the_watch_whatever_its_age() -> None:
    config = await recorded(age_ms=QUIET_MS * 2)
    assert await sweeper(Graph(passes=[(5, 2)]), config).tick() == {"swept": 1}
    assert intent(config)["lastFoundAt"] == NOW


@pytest.mark.asyncio
async def test_the_watch_survives_a_restart() -> None:
    """The intent is all the state there is: a new process picks the watch up where it was."""
    config = await recorded(age_ms=GRACE_MS + 1)
    assert await sweeper(Graph(passes=[(4, 0)]), config).tick() == {"swept": 1}

    later = NOW + QUIET_MS
    assert await sweeper(Graph(passes=[(0, 0)]), config, now=later).tick() == {"cleared": 1}
    assert intent(config) is None


@pytest.mark.asyncio
async def test_a_pass_not_due_yet_waits() -> None:
    config, graph = await recorded(age_ms=GRACE_MS + 1, nextAttemptAt=NOW + 1), Graph(passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {}
    assert graph.swept_in == []


@pytest.mark.asyncio
async def test_a_failed_pass_is_retried_with_backoff() -> None:
    config = await recorded(age_ms=GRACE_MS + 1, attempts=2)
    assert await sweeper(Graph(passes=[RuntimeError("store down")]), config).tick() == {"retrying": 1}
    kept = intent(config)
    assert kept["attempts"] == 3 and kept["nextAttemptAt"] == NOW + retry_delay_ms(2)


@pytest.mark.asyncio
async def test_a_failed_pass_is_not_a_quiet_one() -> None:
    """A write conflict raises on Arango, so the pass that fails is the sign a writer is still there."""
    config = await recorded(age_ms=QUIET_MS - 1)
    assert await sweeper(Graph(passes=[RuntimeError("write-write conflict")]), config).tick() == {"retrying": 1}
    assert intent(config)["lastFoundAt"] == NOW

    due = intent(config)["nextAttemptAt"]
    assert await sweeper(Graph(passes=[(0, 0)]), config, now=due).tick() == {"swept": 1}
    kept = intent(config)
    assert kept is not None and kept["lastFoundAt"] == NOW


@pytest.mark.asyncio
async def test_the_app_is_read_in_the_intents_org() -> None:
    """The loop runs with no ambient org; a store that scopes every read by org refuses one outside it."""
    config, graph = await recorded(age_ms=GRACE_MS + 1), Graph(passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {"swept": 1}
    assert graph.read_in == [ORG]


@pytest.mark.asyncio
async def test_passes_that_fail_for_a_week_are_given_up_on() -> None:
    """A pass that always raises restarts the quiet clock each time, so only the age of the delete can end it."""
    config = await recorded(age_ms=GIVE_UP_MS, lastFoundAt=NOW - 1)
    s = sweeper(Graph(passes=[RuntimeError("not implemented on this store")]), config)
    assert await s.tick() == {"given_up": 1}
    assert intent(config) is None
    s.logger.error.assert_called_once()


@pytest.mark.asyncio
async def test_a_failed_app_read_never_passes_for_a_gone_app() -> None:
    config, graph = await recorded(age_ms=GRACE_MS + 1), Graph(app=RuntimeError("timeout"), passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {"retrying": 1}
    assert graph.swept_in == []


@pytest.mark.asyncio
async def test_a_connector_that_still_exists_is_never_swept() -> None:
    config, graph = await recorded(age_ms=STALE_MS - 1), Graph(app={"_key": CONNECTOR}, passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {}
    assert graph.swept_in == [] and intent(config) is not None


@pytest.mark.asyncio
async def test_the_intent_of_a_delete_that_was_undone_is_dropped_once_stale() -> None:
    config, graph = await recorded(age_ms=STALE_MS), Graph(app={"_key": CONNECTOR}, passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {"dropped": 1}
    assert graph.swept_in == [] and intent(config) is None


@pytest.mark.asyncio
async def test_a_connector_still_being_deleted_keeps_its_intent() -> None:
    """A KB stuck DELETING is finished by the storage release; its writes are swept after."""
    config = await recorded(age_ms=STALE_MS * 3)
    graph = Graph(app={"_key": CONNECTOR, "status": "DELETING"}, passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {}
    assert graph.swept_in == [] and intent(config) is not None


@pytest.mark.asyncio
async def test_writes_that_never_stop_are_given_up_on_after_a_week() -> None:
    config = await recorded(age_ms=GIVE_UP_MS)
    s = sweeper(Graph(passes=[(2, 1)]), config)
    assert await s.tick() == {"given_up": 1}
    assert intent(config) is None
    s.logger.error.assert_called_once()


@pytest.mark.asyncio
async def test_another_replica_holding_the_lease_sweeps_instead() -> None:
    config, graph = await recorded(age_ms=QUIET_MS), Graph(passes=[(0, 0)])
    assert await sweeper(graph, config, leader=False).tick() == {"not_leader": 1}
    assert graph.swept_in == []


def test_passes_back_off_to_an_hour() -> None:
    assert [retry_delay_ms(n) for n in range(6)] == [RETRY_MS * 2 ** n for n in range(4)] + [RETRY_CAP_MS] * 2


@pytest.mark.parametrize("names", ["org2", None])
@pytest.mark.asyncio
async def test_an_intent_never_sweeps_or_settles_another_orgs_connector(names: str | None) -> None:
    graph = Graph(app={"_key": CONNECTOR, "orgId": names, "status": "DELETING"})
    graph.links = [ORG, "org2"]
    config = await recorded(age_ms=STALE_MS - 1)
    assert await sweeper(graph, config).tick() == {}
    assert graph.swept_in == [] and intent(config) is not None

    stale = await recorded(age_ms=STALE_MS + 1)
    assert await sweeper(graph, stale).tick() == {"dropped": 1}
    assert graph.swept_in == [] and intent(stale) is None


@pytest.mark.asyncio
async def test_another_orgs_pending_sweep_is_neither_replaced_nor_merged() -> None:
    config = await recorded(age_ms=GRACE_MS, recordGroupIds=["theirs"])
    theirs = config.kv[KEY]
    await record_pending_late_write_sweep(config, Graph(), org_id="org2", connector_id=CONNECTOR, now_ms=NOW)
    assert config.kv[KEY] == theirs
    assert config.kv[f"{PENDING_DIRECTORY}org2/{CONNECTOR}/r"]["recordGroupIds"] == []


@pytest.mark.asyncio
async def test_a_delete_recorded_while_a_sweep_runs_stays_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    config = await recorded(age_ms=QUIET_MS + 1)
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r2"))

    class Deleting(Graph):
        async def sweep_deleted_connector_writes(self, connector_id: str, record_group_ids: object = ()) -> tuple[int, int]:
            await record_pending_late_write_sweep(config, Graph(), org_id=ORG, connector_id=CONNECTOR, now_ms=NOW)
            return 0, 0

    assert await sweeper(Deleting(), config).tick() == {"cleared": 1}
    assert [i["requestedAt"] for i in await list_pending_late_write_sweeps(config)] == [NOW]


@pytest.mark.asyncio
async def test_an_intent_that_cannot_be_read_is_skipped_and_the_others_still_run() -> None:
    """After a key change one unreadable intent must not stall every other connector's sweep; it stays stored."""
    config = await recorded(age_ms=GRACE_MS + 1)
    broken = f"{PENDING_DIRECTORY}{ORG}/conn0/r"
    config.kv[broken] = "ciphertext"
    real_get = config.get_config

    async def get_config(key, *args, **kwargs) -> object:
        if key == broken:
            raise SecretUnavailable(key, "tag_failure")
        return await real_get(key, *args, **kwargs)

    config.get_config = get_config  # type: ignore[method-assign]
    assert [i["connectorId"] for i in await list_pending_late_write_sweeps(config)] == [CONNECTOR]
    assert await sweeper(Graph(passes=[(4, 0)]), config).tick() == {"swept": 1}
    assert broken in config.kv


@pytest.mark.asyncio
async def test_records_a_straggling_sync_wrote_after_the_delete_are_removed_before_the_blocks() -> None:
    config, graph = await recorded(age_ms=GRACE_MS + 1), Graph(passes=[(1, 0)])
    graph.records = ["late1", "late2"]
    s = sweeper(graph, config)

    assert await s.tick() == {"swept": 1}

    assert graph.record_deletes == ["late1", "late2"] and graph.swept_in == [ORG]
    assert graph.processor_orgs == [ORG], "the record delete runs once, as the org"
    assert intent(config)["lastFoundAt"] == NOW  # found something: the quiet clock restarts
    assert s.logger.warning.call_args.args[1] == 3


@pytest.mark.asyncio
async def test_a_late_record_not_deleted_keeps_the_intent_and_holds_nothing_else_back() -> None:
    config, graph = await recorded(age_ms=QUIET_MS * 2), Graph(passes=[(0, 0)])
    graph.records, graph.record_delete_fails = ["late1"], True
    graph.nodes = {"groups": ["g1"]}

    assert await sweeper(graph, config).tick() == {"retrying": 1}

    assert graph.swept_in == [ORG] and graph.nodes == {"groups": []} and intent(config) is not None


LATE_NODES = ("recordGroups", "groups", "roles", "sourceAccounts")


@pytest.mark.asyncio
@pytest.mark.parametrize("collection", LATE_NODES)
async def test_what_a_straggling_sync_wrote_beside_its_records_is_removed_page_by_page(
    collection: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing else removes them once the app is gone, and finding any restarts the quiet clock."""
    monkeypatch.setattr("app.connectors.services.late_write_sweep._DELETE_BATCH", 2)
    config, graph = await recorded(age_ms=QUIET_MS * 2), Graph(passes=[(0, 0)])
    graph.nodes = {collection: [f"n{i}" for i in range(5)]}
    s = sweeper(graph, config)

    assert await s.tick() == {"swept": 1}

    assert graph.nodes == {collection: []}
    assert intent(config)["lastFoundAt"] == NOW and s.logger.warning.call_args.args[1] == 5


@pytest.mark.asyncio
async def test_late_sync_points_go_with_the_ones_a_full_sync_carries_over() -> None:
    config, graph = await recorded(age_ms=QUIET_MS * 2), Graph(passes=[(0, 0)])
    graph.sync_points = ["cursor-1", "cursor-2", "kept-engine"]
    s = sweeper(graph, config)
    assert await s.tick() == {"swept": 1}
    assert graph.sync_points == [] and s.logger.warning.call_args.args[1] == 3


def test_the_link_reconcilers_row_has_the_name_the_sweep_looks_for() -> None:
    link_catchup = pytest.importorskip("app.connectors.core.base.data_processor.link_catchup")
    assert link_catchup.cursor_id(CONNECTOR) == f"catchup:{CONNECTOR}"


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["groups", "syncPoints"])
async def test_nodes_that_cannot_be_deleted_keep_the_intent_and_hold_nothing_else_back(failing: str) -> None:
    config, graph = await recorded(age_ms=QUIET_MS * 2), Graph(passes=[(0, 0)])
    graph.nodes, graph.sync_points = {c: ["n1"] for c in LATE_NODES}, ["cursor"]
    graph.nodes_fail_in, graph.late_links = failing, 1

    assert await sweeper(graph, config).tick() == {"retrying": 1}

    left = {c for c, keys in {**graph.nodes, "syncPoints": graph.sync_points}.items() if keys}
    assert left == {failing} and graph.late_links == 0
    assert graph.swept_in == [ORG] and graph.forgotten == [CONNECTOR] and intent(config) is not None


@pytest.mark.asyncio
async def test_every_pass_drops_the_kh_scope_a_failed_forget_at_delete_left() -> None:
    config, graph = await recorded(age_ms=GRACE_MS + 1), Graph(passes=[(0, 0)])
    assert await sweeper(graph, config).tick() == {"swept": 1}
    assert graph.forgotten == [CONNECTOR]


@pytest.mark.asyncio
async def test_a_failed_kh_scope_forget_keeps_the_intent_for_retry() -> None:
    config, graph = await recorded(age_ms=GRACE_MS + 1), Graph(passes=[(0, 0)])
    graph.forget_error = RuntimeError("neo4j timeout")
    assert await sweeper(graph, config).tick() == {"retrying": 1}
    assert intent(config) is not None


@pytest.mark.asyncio
async def test_stored_files_written_after_the_release_are_released_and_the_watch_goes_on() -> None:
    """An indexing run in flight at the delete stores a record's content after the connector's storage was released."""
    config, graph = await recorded(age_ms=QUIET_MS * 2), Graph(passes=[(0, 0)])
    released: list[tuple[str, str, str | None]] = []

    async def release_storage(org_id: str, connector_id: str) -> int:
        released.append((org_id, connector_id, current_org_id()))
        return 3

    s = sweeper(graph, config)
    s.release_storage = release_storage
    assert await s.tick() == {"swept": 1}
    assert released == [(ORG, CONNECTOR, ORG)]
    assert intent(config)["lastFoundAt"] == NOW


@pytest.mark.asyncio
async def test_each_pass_settles_the_conversation_text_the_delete_left() -> None:
    """After a crash nothing else would before a day has passed. It says nothing about writers: the clock goes on."""
    config, graph = await recorded(age_ms=QUIET_MS), Graph(passes=[(0, 0)])
    s = sweeper(graph, config)
    s.settle_conversations = AsyncMock(return_value=None)
    assert await s.tick() == {"cleared": 1}
    s.settle_conversations.assert_awaited_once_with(ORG, CONNECTOR)


@pytest.mark.asyncio
async def test_a_late_storage_release_waits_for_the_pending_one_and_a_failed_one_is_retried() -> None:
    from app.connectors.services import late_write_sweep
    from app.connectors.services.storage_release import (
        PENDING_DIRECTORY as STORAGE_RELEASE_PENDING,
    )

    calls: list[tuple[str, str]] = []
    outcome = StorageReleaseResult(completed=True, deleted=3)

    class Helper:
        def __init__(self, *_a: object) -> None:
            pass

        async def release_connector_storage(self, org_id: str, connector_id: str) -> StorageReleaseResult:
            calls.append((org_id, connector_id))
            return outcome

        async def close(self) -> None:
            pass

    config = Config()
    # An intent an earlier version kept unscoped still holds the release back.
    config.kv[f"{STORAGE_RELEASE_PENDING}{CONNECTOR}"] = {"orgId": ORG, "connectorId": CONNECTOR, "requestedAt": NOW}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("app.connectors.core.base.data_processor.storage_cleanup.StorageCleanupHelper", Helper)
        assert await late_write_sweep.release_late_storage(MagicMock(), Graph(), config, ORG, CONNECTOR) == 0
        assert calls == []
        config.kv.clear()
        assert await late_write_sweep.release_late_storage(MagicMock(), Graph(), config, ORG, CONNECTOR) == 3
        assert calls == [(ORG, CONNECTOR)]
        outcome.completed, outcome.running = False, True
        assert await late_write_sweep.release_late_storage(MagicMock(), Graph(), config, ORG, CONNECTOR) == 1
        outcome.running = False
        with pytest.raises(RuntimeError):
            await late_write_sweep.release_late_storage(MagicMock(), Graph(), config, ORG, CONNECTOR)


@pytest.mark.asyncio
async def test_what_a_late_sync_kept_in_the_connectors_settings_is_a_late_write_too() -> None:
    config, graph = await recorded(age_ms=QUIET_MS * 2), Graph(passes=[(0, 0)])
    s = sweeper(graph, config)
    s.forget_settings = AsyncMock(return_value=2)
    assert await s.tick() == {"swept": 1}
    s.forget_settings.assert_awaited_once_with(ORG, CONNECTOR)
    assert intent(config)["lastFoundAt"] == NOW


@pytest.mark.asyncio
async def test_the_loop_takes_late_settings_from_the_orgs_own_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """Where a connector keeps its state. The lease of a delete whose last steps still run is not a late setting."""
    from app.connectors.services import late_write_sweep, storage_release

    monkeypatch.setattr(storage_release, "_revoke_vendor_grants", AsyncMock())
    monkeypatch.setattr(late_write_sweep, "exists_in_any_org", AsyncMock(return_value=False))
    monkeypatch.setattr(late_write_sweep.MessagingUtils, "_get_redis_config", AsyncMock())
    monkeypatch.setattr(late_write_sweep, "VectorMembershipBackfillLeaderLock", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr(late_write_sweep, "LateWriteSweeper", made := MagicMock(return_value=AsyncMock()))
    shared, orgs_own = Config(), Config()
    mine, others = f"/services/connectors/{CONNECTOR}/", "/services/connectors/another/syncState"
    owed = f"/services/connectors/gitlab/owed/account/{ORG}/{CONNECTOR}/repository"
    orgs_own.kv = {f"{mine}syncState": {"at": 1}, f"{mine}deleteLease": {"owner": "x"}, others: {"at": 1}, owed: {"snapshot": 1}}
    settings_of = AsyncMock(return_value=orgs_own)
    with pytest.raises(StopAsyncIteration):
        await late_write_sweep.run_late_write_sweep_loop(
            SimpleNamespace(logger=MagicMock, config_service=lambda: shared, messaging_producer=AsyncMock()), Graph(),
            config_service_for=settings_of, sleep=AsyncMock(side_effect=[None]),
        )
    forget = made.call_args.kwargs["forget_settings"]
    assert await forget(ORG, CONNECTOR) == 2
    settings_of.assert_awaited_once_with(ORG)
    assert f"{mine}syncState" not in orgs_own.kv and owed not in orgs_own.kv and others in orgs_own.kv
    orgs_own.kv[f"{mine}deleteLease"] = {"owner": "x"}
    assert await forget(ORG, CONNECTOR) == 0 and f"{mine}deleteLease" in orgs_own.kv


@pytest.mark.asyncio
@pytest.mark.parametrize("kept_by", ["its release is pending", "another org holds the id", "the store keeps the key"])
async def test_settings_are_left_to_whoever_owns_them(kept_by: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.services import late_write_sweep, storage_release

    monkeypatch.setattr(storage_release, "_revoke_vendor_grants", AsyncMock())
    monkeypatch.setattr(late_write_sweep, "exists_in_any_org", AsyncMock(return_value="another org" in kept_by))
    config, state = Config(), f"/services/connectors/{CONNECTOR}/syncState"
    if "pending" in kept_by:
        await storage_release.record_pending_storage_release(config, org_id=ORG, connector_id=CONNECTOR, now_ms=NOW)
    config.kv[state] = {"at": 1}
    forget = late_write_sweep.forget_late_settings(MagicMock(), Graph(), config, None, ORG, CONNECTOR)
    if "store" in kept_by:
        config.delete_config = AsyncMock(return_value=False)
        with pytest.raises(RuntimeError, match="late settings"):
            await forget
    else:
        assert await forget == 0
    assert state in config.kv


@pytest.mark.asyncio
async def test_each_pass_on_a_gone_connector_sends_its_vector_cleanup_again() -> None:
    """An indexing run in flight at the delete writes its chunk and entity points after the delete's purge ran."""
    config, graph = await recorded(age_ms=GRACE_MS + 1), Graph(passes=[(0, 0)])
    sent: list[tuple[str, str, str | None]] = []

    async def republish(org_id: str, connector_id: str) -> None:
        sent.append((org_id, connector_id, current_org_id()))

    s = sweeper(graph, config)
    s.republish_cleanup = republish
    assert await s.tick() == {"swept": 1}
    assert sent == [(ORG, CONNECTOR, ORG)]


@pytest.mark.asyncio
async def test_a_vector_cleanup_not_sent_keeps_the_intent_for_retry() -> None:
    config, graph = await recorded(age_ms=QUIET_MS * 2), Graph(passes=[(0, 0)])

    async def republish(org_id: str, connector_id: str) -> None:
        raise ConnectionError("broker down")

    s = sweeper(graph, config)
    s.republish_cleanup = republish
    assert await s.tick() == {"retrying": 1}
    assert intent(config) is not None


@pytest.mark.asyncio
async def test_a_connector_still_being_deleted_gets_no_vector_cleanup_from_the_sweep() -> None:
    config = await recorded(age_ms=GRACE_MS + 1)
    graph = Graph(app={"_key": CONNECTOR, "status": "DELETING"}, passes=[(0, 0)])
    republish = AsyncMock()
    s = sweeper(graph, config)
    s.republish_cleanup = republish
    assert await s.tick() == {}
    republish.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_republished_cleanup_is_the_connector_scoped_embeddings_and_entities_purge() -> None:
    from app.config.constants.arangodb import EventTypes
    from app.connectors.services.late_write_sweep import republish_vector_cleanup

    producer = SimpleNamespace(send_message=AsyncMock())
    await republish_vector_cleanup(producer, ORG, CONNECTOR)
    sent = [c.kwargs for c in producer.send_message.await_args_list]
    assert [m["topic"] for m in sent] == ["record-events", "record-events"]
    assert [m["message"]["eventType"] for m in sent] == [
        EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value, EventTypes.DELETE_CONNECTOR_ENTITIES.value,
    ]
    assert all(m["message"]["payload"]["orgId"] == ORG and m["message"]["payload"]["connectorId"] == CONNECTOR for m in sent)

    producer.send_message.side_effect = ConnectionError("broker down")
    with pytest.raises(ConnectionError):
        await republish_vector_cleanup(producer, ORG, CONNECTOR)




@pytest.mark.asyncio
async def test_a_late_storage_release_waits_while_the_delete_recorded_its_release() -> None:
    """The delete records its storage release under the org and connector; the late sweep must see that one."""
    from app.connectors.services import late_write_sweep
    from app.connectors.services.storage_release import (
        clear_pending_storage_release,
        read_pending_storage_release,
        record_pending_storage_release,
    )

    calls: list[tuple[str, str]] = []

    class Helper:
        def __init__(self, *_a: object) -> None:
            pass

        async def release_connector_storage(self, org_id: str, connector_id: str) -> StorageReleaseResult:
            calls.append((org_id, connector_id))
            return StorageReleaseResult(completed=True, deleted=2)

        async def close(self) -> None:
            pass

    config = Config()
    await record_pending_storage_release(config, org_id=ORG, connector_id=CONNECTOR, now_ms=NOW)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("app.connectors.core.base.data_processor.storage_cleanup.StorageCleanupHelper", Helper)
        assert await late_write_sweep.release_late_storage(MagicMock(), Graph(), config, ORG, CONNECTOR) == 0
        assert calls == []
        intent = await read_pending_storage_release(config, ORG, CONNECTOR)
        assert await clear_pending_storage_release(config, intent)
        assert await late_write_sweep.release_late_storage(MagicMock(), Graph(), config, ORG, CONNECTOR) == 2
        assert calls == [(ORG, CONNECTOR)]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["graph", "storage", "vectors", "storage+vectors"])
async def test_each_step_of_a_pass_runs_whatever_another_did_and_any_failure_keeps_the_intent(failing: str) -> None:
    """A storage release that keeps failing (an older storage service, a holder with no path) must not hold back the
    vector cleanup for the week the intent lives, nor the other way round."""
    config = await recorded(age_ms=QUIET_MS * 2)
    graph = Graph(passes=[RuntimeError("graph down") if "graph" in failing else (0, 0)])
    ran: list[str] = []

    async def release_storage(org_id: str, connector_id: str) -> int:
        ran.append("storage")
        if "storage" in failing:
            raise RuntimeError("relocate route missing")
        return 0

    async def republish(org_id: str, connector_id: str) -> None:
        ran.append("vectors")
        if "vectors" in failing:
            raise ConnectionError("broker down")

    s = sweeper(graph, config)
    s.release_storage, s.republish_cleanup = release_storage, republish
    assert await s.tick() == {"retrying": 1}
    assert ran == ["storage", "vectors"]
    assert intent(config) is not None
