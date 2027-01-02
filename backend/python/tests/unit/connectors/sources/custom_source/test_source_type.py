"""The custom source as a connector type: how one is made, and everything that must leave it alone."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import edition_services
from app.config.constants.arangodb import AccessLimit, CollectionNames, PermissionModel
from app.connectors.api import router as routes
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.permission_sync_gate import gated
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from app.connectors.core.sync.sync_coordinator import Admission, SyncLease
from app.connectors.services.event_service import EventService
from app.connectors.sources.custom_source import connector as custom
from app.connectors.sources.custom_source import credentials, watch
from app.connectors.sources.custom_source.connector import (
    CustomSourceConnector,
    check_every_source,
    check_until_done,
    settle_sources,
)
from app.connectors.sources.custom_source.model import CustomSourceEdition
from app.connectors.sources.localKB.connector import KnowledgeBaseConnector
from app.modules.agents import knowledge_scope

if TYPE_CHECKING:
    from collections.abc import Iterator

TYPE = "Custom Source"
APPS, GROUPS = CollectionNames.APPS.value, CollectionNames.GROUPS.value


@pytest.fixture(autouse=True)
def _users_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """What closes a source is seen where groups cannot be written. A test that needs another edition sets its own."""
    edition = replace(edition_services.custom_source_edition(), groups=None)
    monkeypatch.setattr(edition_services, "custom_source_edition", lambda: edition)


def source(**over: object) -> dict:
    return {"_key": "src", "type": TYPE, "orgId": "org-1", "scope": "team", "ingestMode": "push", "isActive": True, **over}


# -- the connector class ------------------------------------------------------------------------


def test_the_type_is_registered_with_record_level_access_and_nothing_to_sync() -> None:
    assert ConnectorFactory.get_connector_class("customsource") is CustomSourceConnector
    metadata = CustomSourceConnector._connector_metadata
    assert metadata["name"] == TYPE
    assert metadata["connectorScopes"] == ["team"]
    assert metadata["supportedAuthTypes"] == ["NONE"]
    config = metadata["config"]
    assert config["permissionModel"] == PermissionModel.RECORD_LEVEL.value
    assert config["supportsSync"] is False and config["hideConnector"] is False
    assert not issubclass(CustomSourceConnector, KnowledgeBaseConnector)


def test_a_full_sync_of_it_can_unlink_nothing() -> None:
    connector = CustomSourceConnector.__new__(CustomSourceConnector)

    assert connector.full_sync_coverage().lists_everything is False


def test_no_licence_state_gates_it() -> None:
    assert gated(source()) is False


# -- creation -----------------------------------------------------------------------------------


class Store:
    """What creating an instance writes, and nothing else."""

    def __init__(self, fail_at: str | None = None) -> None:
        self.apps: dict[str, dict] = {}
        self.org_edges: list[dict] = []
        self.team_edges: list[tuple[str, str]] = []
        self.fail_at = fail_at

    def _step(self, name: str) -> None:
        if self.fail_at == name:
            raise KeyboardInterrupt(name)  # as a killed process: no handler runs

    async def get_document(self, key: str, collection: str, **_: object) -> dict | None:
        return {"_key": key} if collection != APPS else self.apps.get(key)

    async def batch_upsert_nodes(self, documents: list[dict], collection: str, **_: object) -> bool:
        self._step("node")
        for doc in documents:
            self.apps[doc["_key"]] = dict(doc)
        return True

    async def batch_create_edges(self, edges: list[dict], collection: str, **_: object) -> bool:
        self._step("org_edge")
        self.org_edges += edges
        return True

    async def ensure_team_app_edge(self, connector_id: str, org_id: str, **_: object) -> None:
        self._step("team_edge")
        self.team_edges.append((org_id, connector_id))


async def create(store: Store, connector_type: str = TYPE) -> dict | None:
    container = MagicMock()
    container.logger.return_value = logging.getLogger("test.registry")
    registry = ConnectorRegistry(container)
    registry.register_connector(CustomSourceConnector)
    registry._graph_provider = store
    registry._check_name_uniqueness = AsyncMock(return_value=True)
    with patch("app.connectors.core.registry.connector_registry.assign_lane_to_new_connector", AsyncMock()):
        return await registry.create_connector_instance_on_configuration(
            connector_type, "CRM", "team", "admin", "org-1", is_admin=True, selected_auth_type="NONE",
            raise_on_error=True,
        )


async def test_a_new_source_is_a_push_source_that_keeps_its_records_and_holds_no_credential() -> None:
    store = Store()

    instance = await create(store)

    stored = store.apps[instance["_key"]]
    assert stored["ingestMode"] == "push"
    assert stored["recordsWhenOff"] == "keep"
    assert stored["vectorMembershipBackfilled"] is True
    assert stored["permissionModel"] == PermissionModel.RECORD_LEVEL.value
    assert stored["isActive"] is True
    assert stored["orgId"] == "org-1"
    assert not stored.get("ingestCredentials")
    assert store.team_edges == [("org-1", instance["_key"])]
    assert "secret" not in str(instance).lower()


@pytest.mark.parametrize("step", ["node", "org_edge", "team_edge"])
async def test_a_process_killed_while_creating_leaves_no_source_that_takes_content(step: str) -> None:
    store = Store(fail_at=step)

    with pytest.raises(KeyboardInterrupt):
        await create(store)

    for app in store.apps.values():
        assert not app.get("ingestCredentials")


async def test_a_source_whose_access_could_not_be_set_is_not_left_behind() -> None:
    store = Store()
    store.ensure_team_app_edge = AsyncMock(side_effect=ConnectionError("down"))
    discard = AsyncMock()

    with patch.object(ConnectorRegistry, "discard_connector_instance", discard), pytest.raises(ConnectionError):
        await create(store)

    discard.assert_awaited_once()


# -- start-up -----------------------------------------------------------------------------------


class Graph:
    def __init__(self, groups: list[dict] | None = None) -> None:
        self.groups = groups or []

    async def get_documents_paginated(self, collection: str, *, limit: int, filters: dict, raise_on_error: bool) -> list:
        assert collection == GROUPS and raise_on_error and set(filters) == {"orgId", "connectorId"}
        return [g for g in self.groups if all(g.get(k) == v for k, v in filters.items())][:limit]


def a_processor() -> AsyncMock:
    """Over a store where no earlier text waits."""
    processor = AsyncMock(spec=DataSourceEntitiesProcessor)
    processor.data_store_provider = SimpleNamespace(execute_in_transaction=AsyncMock(return_value=0))
    return processor


async def settle(documents: list[dict], groups: list[dict] | None = None) -> AsyncMock:
    processor = a_processor()
    await settle_sources(processor, Graph(groups), "org-1", documents)
    return processor


async def test_a_limit_to_the_creator_is_cleared_and_access_is_per_record_again() -> None:
    processor = await settle([source(accessLimit=AccessLimit.CREATOR.value)])

    processor.clear_access_limit.assert_awaited_once_with("src", PermissionModel.RECORD_LEVEL)


@pytest.mark.parametrize(
    "document",
    [
        source(),
        source(accessLimit=AccessLimit.NONE.value),
        source(accessLimit=AccessLimit.ORG.value),
        {**source(accessLimit=AccessLimit.CREATOR.value), "type": "Drive"},
    ],
    ids=["open", "closed", "org", "other-type"],
)
async def test_no_other_limit_and_no_other_type_is_touched(document: dict) -> None:
    processor = await settle([document])

    processor.clear_access_limit.assert_not_awaited()
    processor.close_for_resync.assert_not_awaited()


@pytest.mark.parametrize(
    ("document", "groups"),
    [
        (source(), [{"orgId": "org-1", "connectorId": "src"}]),
        (source(orgGrantsAllowed=True), []),
        (source(accessLimit=AccessLimit.CREATOR.value, orgGrantsAllowed=True), []),
    ],
    ids=["groups", "org-grants", "groups-and-creator-limit"],
)
async def test_a_source_that_holds_what_cannot_be_revoked_here_is_closed(document: dict, groups: list) -> None:
    processor = await settle([document], groups)

    processor.close_for_resync.assert_awaited_once_with("src", {"resyncReason": "shared_access"})
    processor.clear_access_limit.assert_not_awaited()


@pytest.mark.parametrize("closing_fails", [True, False])
async def test_a_source_the_start_up_check_cannot_close_is_counted(closing_fails: bool) -> None:
    processor = a_processor()
    processor.close_for_resync.side_effect = ConnectionError("down")
    if closing_fails:
        processor.close_until_checked.side_effect = ConnectionError("down")
    before = watch.metrics_snapshot()[watch.CLOSE_FAILED][0][1]

    assert await settle_sources(processor, Graph(), "org-1", [source(orgGrantsAllowed=True)]) == ["src"]

    assert watch.metrics_snapshot()[watch.CLOSE_FAILED][0][1] - before == (1 if closing_fails else 0)


async def test_one_source_that_cannot_be_settled_does_not_leave_the_next_open() -> None:
    processor = a_processor()
    processor.close_for_resync.side_effect = [ConnectionError("down"), True]

    pending = await settle_sources(processor, Graph(), "org-1", [
        source(orgGrantsAllowed=True), source(_key="two", orgGrantsAllowed=True),
    ])

    assert pending == ["src"]
    assert [c.args[0] for c in processor.close_for_resync.await_args_list] == ["src", "two"]
    processor.close_until_checked.assert_awaited_once_with("src")


class Flaky(Graph):
    """A graph of custom sources. ``fail`` maps a read ("orgs", "apps", "groups") to how often it fails (-1: always)."""

    def __init__(self, documents: list[dict], held: list[dict] | None = None, *, in_orgs: tuple = ("org-1",), **fail: int) -> None:
        super().__init__(held)
        self.documents, self.orgs, self.fail = {d["_key"]: d for d in documents}, in_orgs, fail
        self.reads: dict[str, int] = {"orgs": 0, "apps": 0, "groups": 0}

    def _read(self, what: str) -> None:
        self.reads[what] += 1
        failures = self.fail.get(what, 0)
        if failures < 0 or self.reads[what] <= failures:
            raise ConnectionError("down")

    async def get_all_orgs(self, *, active: bool, raise_on_error: bool) -> list:
        assert not active and raise_on_error, "every org, and a failed list is not an empty one"
        self._read("orgs")
        return [{"_key": org} for org in self.orgs]

    async def get_nodes_by_filters(self, collection: str, filters: dict, *, raise_on_error: bool) -> list:
        assert collection == APPS and raise_on_error
        self._read("apps")
        return [dict(d) for d in self.documents.values() if d.get("orgId") == filters["orgId"]]

    async def get_documents_paginated(self, *args: object, **kwargs: object) -> list:
        self._read("groups")
        return await super().get_documents_paginated(*args, **kwargs)


CLOSED_UNTIL_CHECKED = {"accessLimit": AccessLimit.NONE.value, "accessCheckPending": True}


def limiting(graph: Flaky) -> AsyncMock:
    """A processor whose writes are seen by the next read."""
    processor = a_processor()

    async def close(key: str) -> None:
        graph.documents[key].update(CLOSED_UNTIL_CHECKED)

    async def reopen(key: str, _model: PermissionModel, *, only_unshared: bool) -> bool:
        graph.documents[key].update(accessLimit=None, accessCheckPending=None)
        return True

    processor.close_until_checked.side_effect = close
    processor.reopen_after_check.side_effect = reopen
    return processor


def stores(graph: Flaky, processor: AsyncMock) -> tuple:
    async def open_graph() -> Flaky:
        return graph

    async def open_processor(org_id: str) -> AsyncMock:
        assert org_id in graph.orgs
        return processor

    return open_graph, open_processor


@pytest.fixture(autouse=True)
def _a_process_that_just_started(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(credentials, "sources_listed", False)
    credentials.unconfirmed.clear()
    yield
    credentials.unconfirmed.clear()


async def test_a_check_that_fails_once_closes_the_source_and_opens_it_again_without_a_restart() -> None:
    graph = Flaky([source(orgId="org-1")], groups=1)
    processor = limiting(graph)

    assert not await check_every_source(*stores(graph, processor))

    assert CLOSED_UNTIL_CHECKED.items() <= graph.documents["src"].items()
    assert credentials.sources_listed
    assert credentials.unconfirmed == {"src"}

    await asyncio.wait_for(check_until_done(*stores(graph, processor), first_wait=0), 5)

    assert graph.documents["src"]["accessLimit"] is None
    assert not credentials.unconfirmed


@pytest.mark.parametrize("read", ["orgs", "apps"])
async def test_no_push_gets_in_until_every_orgs_sources_have_been_listed(read: str) -> None:
    graph = Flaky([source(orgId="org-1", orgGrantsAllowed=True)], **{read: 1})
    processor = limiting(graph)

    assert not await check_every_source(*stores(graph, processor))
    assert not credentials.sources_listed
    processor.close_for_resync.assert_not_awaited()

    await asyncio.wait_for(check_until_done(*stores(graph, processor), first_wait=0), 5)

    assert credentials.sources_listed
    processor.close_for_resync.assert_awaited_once_with("src", {"resyncReason": "shared_access"})


async def test_an_org_that_cannot_be_listed_does_not_keep_the_others_from_being_checked() -> None:
    graph = Flaky([source(orgId="org-2", orgGrantsAllowed=True)], in_orgs=("org-1", "org-2"), apps=1)
    processor = limiting(graph)

    assert not await check_every_source(*stores(graph, processor))

    assert not credentials.sources_listed
    processor.close_for_resync.assert_awaited_once_with("src", {"resyncReason": "shared_access"})


async def test_one_source_whose_check_fails_does_not_keep_the_next_closed() -> None:
    graph = Flaky([source(orgId="org-1", **CLOSED_UNTIL_CHECKED),
                   source(orgId="org-1", _key="two", **CLOSED_UNTIL_CHECKED)], groups=1)
    processor = limiting(graph)

    assert not await check_every_source(*stores(graph, processor))

    assert graph.documents["src"]["accessCheckPending"]
    assert graph.documents["two"]["accessLimit"] is None
    assert credentials.unconfirmed == {"src"}


async def test_a_check_that_fails_for_ever_keeps_the_source_closed_and_is_tried_with_growing_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = Flaky([source(orgId="org-1")], groups=-1)
    processor = limiting(graph)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 9:
            raise asyncio.CancelledError

    monkeypatch.setattr(custom.asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await check_until_done(*stores(graph, processor))

    assert waits == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    assert graph.reads["groups"] == 8
    assert CLOSED_UNTIL_CHECKED.items() <= graph.documents["src"].items()
    processor.reopen_after_check.assert_not_awaited()


async def test_a_source_closed_by_an_earlier_process_opens_once_its_check_succeeds() -> None:
    processor = await settle([source(**CLOSED_UNTIL_CHECKED)])
    processor.reopen_after_check.assert_awaited_once_with("src", PermissionModel.RECORD_LEVEL, only_unshared=True)


@pytest.mark.parametrize("limit", [AccessLimit.CREATOR.value, AccessLimit.ORG.value, None])
async def test_a_source_marked_as_unchecked_under_another_limit_is_cleared(limit: str | None) -> None:
    """A release that does not know the mark writes its own limit over the closed state: the mark must still end."""
    processor = await settle([source(accessLimit=limit, accessCheckPending=True)])

    processor.clear_access_limit.assert_awaited_once_with("src", PermissionModel.RECORD_LEVEL)
    processor.reopen_after_check.assert_not_awaited()


@pytest.mark.parametrize("state", [CLOSED_UNTIL_CHECKED, {"accessLimit": AccessLimit.CREATOR.value}], ids=["closed", "creator"])
async def test_nothing_is_opened_while_earlier_texts_cannot_be_hidden(state: dict) -> None:
    """Opening lets people in who may not have the text an item had before."""
    processor = a_processor()
    processor.data_store_provider.execute_in_transaction.side_effect = ConnectionError("down")

    assert await settle_sources(processor, Graph(), "org-1", [source(**state)]) == ["src"]

    processor.clear_access_limit.assert_not_awaited()
    processor.reopen_after_check.assert_not_awaited()
    processor.close_until_checked.assert_awaited_once_with("src")


async def test_a_source_that_could_not_be_reopened_is_tried_again() -> None:
    processor = a_processor()
    processor.reopen_after_check.return_value = False

    pending = await settle_sources(processor, Graph(), "org-1", [source(**CLOSED_UNTIL_CHECKED)])

    assert pending == ["src"]
    assert credentials.unconfirmed == {"src"}


async def test_a_source_that_was_closed_while_unconfirmed_and_holds_groups_is_closed_for_good() -> None:
    processor = await settle([source(**CLOSED_UNTIL_CHECKED)], [{"orgId": "org-1", "connectorId": "src"}])
    processor.close_for_resync.assert_awaited_once_with("src", {"resyncReason": "shared_access"})
    processor.reopen_after_check.assert_not_awaited()


async def _not_now() -> bool:
    return False


async def _unreadable() -> bool:
    raise ConnectionError("the lock could not be read")


@pytest.mark.parametrize("hook", [_not_now, _unreadable])
async def test_a_pending_source_is_opened_over_shared_grants_only_while_they_can_be_written(
    hook: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    edition = CustomSourceEdition(
        capabilities=AsyncMock(), on_create=AsyncMock(), groups=object(), shared_access_current=hook)
    monkeypatch.setattr(edition_services, "custom_source_edition", lambda: edition)

    processor = await settle([source(**CLOSED_UNTIL_CHECKED)], [{"orgId": "org-1", "connectorId": "src"}])

    processor.reopen_after_check.assert_awaited_once_with("src", PermissionModel.RECORD_LEVEL, only_unshared=True)
    processor.close_for_resync.assert_not_awaited()


@pytest.mark.parametrize("limit", [AccessLimit.CREATOR.value, None])
async def test_no_other_limit_is_cleared_over_shared_grants_that_cannot_be_written_now(
    limit: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    edition = CustomSourceEdition(
        capabilities=AsyncMock(), on_create=AsyncMock(), groups=object(), shared_access_current=_not_now)
    monkeypatch.setattr(edition_services, "custom_source_edition", lambda: edition)

    processor = await settle(
        [source(accessLimit=limit, accessCheckPending=True)], [{"orgId": "org-1", "connectorId": "src"}])

    processor.clear_access_limit.assert_not_awaited()
    processor.close_until_checked.assert_awaited_once_with("src")


@pytest.mark.parametrize(
    "document",
    [{**source(orgId="org-1"), "type": "Drive"}, source(orgId="org-2"), None],
    ids=["other-type", "other-org", "removed"],
)
async def test_the_pass_touches_only_a_custom_source_of_the_org(document: dict | None) -> None:
    graph = Flaky([document] if document else [])
    processor = limiting(graph)

    assert await check_every_source(*stores(graph, processor))

    assert not processor.mock_calls


async def test_stores_that_cannot_be_opened_leave_every_push_refused() -> None:
    async def down(*_: object) -> None:
        raise ConnectionError("down")

    assert not await check_every_source(down, down)
    assert not await check_every_source(stores(Flaky([source(orgId="org-1")]), AsyncMock())[0], down)
    assert not credentials.sources_listed


async def test_the_registry_checks_the_sources_apart_from_its_own_reads_and_tries_again_in_the_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ConnectorRegistry(MagicMock())
    registry.container.data_store = AsyncMock()
    graph = Flaky([source(orgId="org-1")], groups=-1)
    graph.get_all_documents = AsyncMock(side_effect=ConnectionError("down"))
    processor = limiting(graph)
    monkeypatch.setattr(registry, "_get_graph_provider", AsyncMock(return_value=graph))
    monkeypatch.setattr(processor_module, "DataSourceEntitiesProcessor", MagicMock(return_value=processor))

    assert not await registry.sync_with_database()  # as before: the connector list could not be read

    assert CLOSED_UNTIL_CHECKED.items() <= graph.documents["src"].items()
    (task,) = registry._retries
    task.cancel()


async def test_a_check_that_fails_leaves_the_start_of_the_other_connectors_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ConnectorRegistry(MagicMock())
    graph = AsyncMock()

    async def orgs(*, active: bool, raise_on_error: bool = False) -> list:
        if raise_on_error:  # the check's own list fails; the registry's does not
            raise ConnectionError("down")
        return [{"_key": "org-1"}]

    graph.get_all_orgs = orgs
    monkeypatch.setattr(registry, "_get_graph_provider", AsyncMock(return_value=graph))
    monkeypatch.setattr(registry, "_sync_org_with_database", AsyncMock())
    monkeypatch.setattr(registry, "_report_install_affected", AsyncMock())

    assert await registry.sync_with_database()

    registry._sync_org_with_database.assert_awaited_once_with(graph, "org-1")
    assert not credentials.sources_listed
    (task,) = registry._retries
    task.cancel()


# -- nothing syncs it ---------------------------------------------------------------------------


class Coordinator:
    def __init__(self) -> None:
        self.lease: SyncLease | None = None
        self.spawn = AsyncMock()
        self.end = AsyncMock()

    async def begin(self, connector_id: str, **_: object) -> tuple[Admission, SyncLease]:
        self.lease = SyncLease(connector_id, "tok", 1)
        return Admission.GRANTED, self.lease


@pytest.mark.parametrize(
    ("event", "full"), [("customsource.start", False), ("customsource.resync", True), ("drive.resync", True)],
    ids=["start", "full-resync", "resync-naming-another-type"],
)
async def test_no_event_starts_a_sync_of_it(event: str, full: bool) -> None:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value=source(pendingFullSync=True))
    service = EventService(MagicMock(spec=logging.Logger), MagicMock(), graph)
    service._ensure_connector = AsyncMock()
    coordinator = Coordinator()

    with (
        patch("app.connectors.services.event_service.get_coordinator", return_value=coordinator),
        patch.object(service, "_schedule_drain"),
    ):
        handled = await service.process_event(event, {"orgId": "org-1", "connectorId": "src", "fullSync": full})

    assert handled is True
    service._ensure_connector.assert_not_awaited()
    graph.delete_sync_points_by_connector_id.assert_not_awaited()
    coordinator.spawn.assert_not_awaited()
    coordinator.end.assert_awaited_once()


async def test_it_is_in_no_schedule() -> None:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value=source())
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": "SCHEDULED"}})

    state = await routes._connector_schedule_state("src", graph, lambda _org: config, MagicMock())

    assert state["sync"] == {}


# -- the create, config and toggle routes -------------------------------------------------------


def create_request(body: dict) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "admin", "orgId": "org-1", "role": "admin"}
    request.json = AsyncMock(return_value=body)
    registry = AsyncMock()
    registry.get_connector_metadata = AsyncMock(return_value={
        "scope": ["team"], "supportedAuthTypes": ["NONE"], "config": {},
    })
    registry.create_connector_instance_on_configuration = AsyncMock(return_value={"_key": "src"})
    registry._normalize_connector_name = MagicMock(return_value="customsource")
    registry._get_beta_connector_names = MagicMock(return_value=[])
    request.app.state.connector_registry = registry
    return request


def body(**extra: object) -> dict:
    return {"connectorType": TYPE, "instanceName": "CRM", "scope": "team", "authType": "NONE", **extra}


async def post(request: MagicMock, *, flag: bool = True, stores: bool = True) -> dict | int:
    graph = AsyncMock()
    graph.get_account_type = AsyncMock(return_value="individual")
    with (
        patch.object(routes, "is_custom_sources_enabled", AsyncMock(return_value=flag)),
        patch.object(routes, "resolve_config_service", return_value=AsyncMock()),
        patch.object(routes, "check_beta_connector_access", AsyncMock()),
        patch.object(routes.UploadStorage, "can_store", AsyncMock(return_value=stores)) as asked,
    ):
        try:
            return await routes.create_connector_instance(request, graph)
        except HTTPException as e:
            if not stores:
                asked.assert_awaited_once_with("org-1")
                return e.detail
            return e.status_code


async def test_no_source_is_made_where_storage_cannot_keep_its_content() -> None:
    request = create_request(body())

    refused = await post(request, stores=False)

    assert refused["reasonCode"] == "not_supported_yet"
    assert all(place in refused["message"] for place in ("S3", "Azure", "local disk"))
    request.app.state.connector_registry.create_connector_instance_on_configuration.assert_not_awaited()


@pytest.mark.parametrize("extra", [{}, {"mode": "push"}])
async def test_a_source_is_created_without_any_secret(extra: dict) -> None:
    with patch("app.connectors.sources.custom_source.doors.open_soon") as open_people:
        answer = await post(create_request(body(**extra)))

    assert [call.args[-1] for call in open_people.call_args_list] == ["org-1"], "the people who were here before it"
    assert answer["connector"]["connectorId"] == "src"
    assert "secret" not in str(answer).lower()


@pytest.mark.parametrize(
    ("extra", "flag", "status"),
    [
        ({}, False, 404),
        ({"mode": "pull"}, True, 400),
        ({"mode": "Push"}, True, 400),
        ({"mode": 1}, True, 400),
        ({"config": {"sync": {"selectedStrategy": "SCHEDULED"}}}, True, 400),
    ],
    ids=["flag-off", "pull", "unknown-mode", "not-text", "sync-settings"],
)
async def test_what_is_refused_leaves_no_instance(extra: dict, flag: bool, status: int) -> None:
    request = create_request(body(**extra))

    assert await post(request, flag=flag) == status
    request.app.state.connector_registry.create_connector_instance_on_configuration.assert_not_awaited()


def stored_request(payload: dict) -> MagicMock:
    request = create_request(payload)
    registry = request.app.state.connector_registry
    registry.get_connector_instance = AsyncMock(return_value={
        "_key": "src", "type": TYPE, "authType": "NONE", "scope": "team", "createdBy": "admin",
        "isActive": True, "isConfigured": True,
    })
    return request


@pytest.mark.parametrize(
    "call", [routes.update_connector_instance_filters_sync_config, routes.update_connector_instance_config],
    ids=["filters-sync", "config"],
)
async def test_sync_settings_cannot_be_saved_on_it(call) -> None:
    request = stored_request({"sync": {"selectedStrategy": "SCHEDULED"}})
    config = AsyncMock()

    with (
        patch.object(routes, "resolve_config_service", return_value=config),
        patch.object(routes, "check_beta_connector_access", AsyncMock()),
        pytest.raises(HTTPException) as refused,
    ):
        await call("src", request, AsyncMock())

    assert refused.value.status_code == 400 and "not synced" in refused.value.detail
    config.set_config.assert_not_awaited()
    config.update_config.assert_not_awaited()


async def test_a_full_sync_cannot_be_asked_for_by_turning_it_on() -> None:
    request = stored_request({"type": "sync", "enabled": True, "fullSync": True})

    with (
        patch.object(routes, "get_org_or_503", AsyncMock(return_value={"_key": "org-1"})),
        patch.object(routes, "check_beta_connector_access", AsyncMock()),
        pytest.raises(HTTPException) as refused,
    ):
        await routes.toggle_connector_instance("src", request, AsyncMock())

    assert refused.value.status_code == 400 and "not synced" in refused.value.detail
    request.app.container.messaging_producer.send_message.assert_not_called()


@pytest.mark.parametrize(("active", "event"), [(True, "appDisabled"), (False, "appEnabled")], ids=["pause", "resume"])
async def test_it_is_paused_and_resumed_by_the_toggle_of_every_connector(active: bool, event: str) -> None:
    request = stored_request({"type": "sync", "enabled": not active})
    registry = request.app.state.connector_registry
    registry.get_connector_instance.return_value |= {"isActive": active, "appGroup": "Custom"}
    request.app.container.messaging_producer.send_message = AsyncMock(return_value=True)
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"_key": "src", "type": TYPE, "orgId": "org-1", "isActive": active})

    with (
        patch.object(routes, "get_org_or_503", AsyncMock(return_value={"_key": "org-1"})),
        patch.object(routes, "check_beta_connector_access", AsyncMock()),
        patch.object(routes, "resolve_config_service", return_value=AsyncMock()),
        patch.object(routes, "_ensure_connector_initialized", AsyncMock()),
    ):
        answer = await routes.toggle_connector_instance("src", request, graph)

    assert answer["success"] is True
    sent = request.app.container.messaging_producer.send_message.await_args_list
    assert [c.kwargs["message"]["eventType"] for c in sent] == [event]


# -- what an agent that runs for everyone may search --------------------------------------------


APPS_OF_ORG = [
    {"_key": "src", "name": "CRM", "scope": "team", "type": TYPE, "createdBy": "admin"},
    {"_key": "s3", "name": "Bucket", "scope": "team", "type": "S3", "createdBy": "admin"},
]


@pytest.mark.parametrize(
    ("bound", "licensed", "kept"),
    [(False, False, ["s3"]), (True, False, ["src", "s3"]), (False, True, ["s3"])],
    ids=["unbound-unlicensed", "bound", "licensed"],
)
async def test_an_unbound_agent_does_not_search_it_as_its_creator(bound, licensed, kept) -> None:
    with patch.object(knowledge_scope, "fetch_user_connector_instances", AsyncMock(return_value=APPS_OF_ORG)):
        found = await knowledge_scope.service_account_knowledge(
            AsyncMock(), [{"connectorId": a["_key"], "type": a["type"]} for a in APPS_OF_ORG], "admin", "org-1",
            logging.getLogger("t"), bound=bound, licensed=licensed,
        )

    assert [k["connectorId"] for k in found] == kept


@pytest.mark.parametrize("licensed", [False, True], ids=["unlicensed", "licensed"])
async def test_it_cannot_be_given_to_such_an_agent(licensed: bool) -> None:
    from app.api.routes.agent import (
        InvalidRequestError,
        _assert_service_account_knowledge,
    )

    graph = SimpleNamespace(get_org_apps=AsyncMock(return_value=APPS_OF_ORG))
    asked = AsyncMock(return_value=licensed)

    with pytest.raises(InvalidRequestError, match="decided item by item") as refused:
        await _assert_service_account_knowledge(["src", "s3"], graph, "org-1", "admin", bound=False, licensed=asked)

    assert "CRM" in str(refused.value) and "Bucket" not in str(refused.value)
    asked.assert_not_awaited()
    await _assert_service_account_knowledge(["src", "s3"], graph, "org-1", "admin", bound=True, licensed=asked)


@pytest.mark.parametrize(
    ("app", "answer", "expected_of_the_write"),
    [
        ({}, True, {"accessLimit": None, "accessCheckPending": None}),
        ({"accessLimit": AccessLimit.CREATOR.value}, True, {"accessLimit": "CREATOR", "accessCheckPending": None}),
        (CLOSED_UNTIL_CHECKED, True, None),
        ({"accessLimit": AccessLimit.NONE.value}, False, None),
    ],
    ids=["open", "limited", "closed-already", "closed-for-good"],
)
async def test_closing_writes_only_over_what_it_read(app: dict, answer: bool, expected_of_the_write: dict | None) -> None:
    """A source closed for good between the read and the write must not be marked to be opened again, so the write
    is conditional on the mark too, and there is none where the source is closed already."""
    graph = AsyncMock()
    graph.get_document.return_value = {"_key": "src", **app}
    tx = GraphTransactionStore(graph, "txn")

    assert await tx.close_app_until_checked("src") is answer

    if expected_of_the_write is None:
        graph.update_node_fields_if_match.assert_not_awaited()
    else:
        assert graph.update_node_fields_if_match.await_args.args[3] == expected_of_the_write


@pytest.mark.parametrize("close", [
    lambda tx: tx.close_app_until_checked("src"),
    lambda tx: tx.close_app_for_resync("src", {"resyncRequired": True}),
], ids=["until-checked", "for-resync"])
async def test_closing_leaves_the_stored_model_alone(close) -> None:
    """NONE lets nobody in whatever the model says; writing another one would have every record worked out again."""
    graph = AsyncMock()
    graph.get_document.return_value = {"_key": "src", "permissionModel": "RECORD_LEVEL"}

    assert await close(GraphTransactionStore(graph, "txn"))

    written = graph.update_node_fields_if_match.await_args.args[2]
    assert written["accessLimit"] == AccessLimit.NONE.value
    assert "permissionModel" not in written
