"""A connector or OAuth app save whose store write fails in an outage answers 503 + Retry-After, not a 500 without a cause.

``set_config`` and the registry's instance writes answer False/None for a failed write unless the caller asks them to
raise; these routes ask, so the store's error reaches the route's catch-all as the cause of its 500 and the request
layer answers 503. A store that answers False without raising, and a bug in the same write, keep today's 500.
The real ConfigurationService runs on the create harness's in-memory KV, and the real ConnectorRegistry on its graph,
except where a route row stubs the registry with one that answers as the real one does.
"""
from __future__ import annotations

import copy
import logging
import secrets
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.configuration_service import (
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.connectors.api import router as routes
from app.connectors.core.constants import ConnectorStateKeys
from app.utils.user_lookup import await_or_503
from app.utils.user_messages import action_failed, not_found
from tests.support.log_capture import assert_text_free, failure_line
from tests.unit.api.test_catchall_outage_503 import _answer
from tests.unit.connectors.api.test_router_config_read_outage import (
    _request as _settings_request,
)
from tests.unit.connectors.api.test_router_config_read_outage import (
    _route_patches,  # noqa: F401 - fixture
)
from tests.unit.connectors.api.test_router_create_rollback import (
    APPS,
    APPS_PATH,
    KV,
    LOG,
    MAYBE_KEPT_APP,
    NAME,
    ORG,
    SHARED_APP,
    USER,
    Graph,
    _body,
    _registry,
)
from tests.unit.connectors.api.test_router_full_config_save_links_oauth_app import (
    OAUTH_APPS_PATH,
    _linked_store,
)
from tests.unit.connectors.api.test_router_full_config_save_links_oauth_app import (
    _save as _save_full_config,
)
from tests.unit.connectors.api.test_router_toggle_sequence import (
    _graph,
    _instance,
    _request,
)
from tests.unit.connectors.api.test_router_update_auth import _base_instance

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

Answer = tuple[int, dict[str, str], object]
SETTINGS_PATH = "/services/connectors/conn1/config"
# A compare-and-set write the store could not confirm answers the store's own 503, whatever the route.
STORE_DOWN = ConfigStoreUnavailable("").detail


@pytest.fixture
async def kv(monkeypatch: pytest.MonkeyPatch) -> KV:
    monkeypatch.setenv("SECRET_KEY", secrets.token_hex(32))
    store = KV()
    await store.create_key("/services/endpoints", {"frontend": {"publicEndpoint": "https://pipeshub.example"}})
    return store


@pytest.fixture
async def config(kv: KV) -> ConfigurationService:
    service = ConfigurationService(LOG, kv)
    yield service
    await service.close()


def _assert_503(answer: Answer, detail: str) -> None:
    status, headers, body = answer
    assert (status, body) == (503, {"detail": detail})
    assert headers.get("retry-after") == "5"


def _assert_500(answer: Answer, detail: str | None = None) -> None:
    status, headers, body = answer
    assert status == 500, (status, body)
    assert "retry-after" not in headers
    if detail is not None:
        assert body == {"detail": detail}


def _write_down(kv: KV, path: str) -> None:
    kv.fail_write = lambda key, _n: key == path


def _write_answers_false(kv: KV, path: str) -> None:
    write, swap = kv.create_key, kv.compare_and_set

    async def create_key(key: str, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        return False if key == path else await write(key, *args, **kwargs)

    async def compare_and_set(key: str, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        return False if key == path else await swap(key, *args, **kwargs)

    kv.create_key = create_key  # type: ignore[method-assign]
    kv.compare_and_set = compare_and_set  # type: ignore[method-assign]


def _write_bug(kv: KV, path: str) -> None:
    write, swap = kv.create_key, kv.compare_and_set

    async def create_key(key: str, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        if key == path:
            raise KeyError("orgId")
        return await write(key, *args, **kwargs)

    async def compare_and_set(key: str, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        if key == path:
            raise KeyError("orgId")
        return await swap(key, *args, **kwargs)

    kv.create_key = create_key  # type: ignore[method-assign]
    kv.compare_and_set = compare_and_set  # type: ignore[method-assign]


def _registry_answer(failure: BaseException) -> Callable[..., Awaitable[None]]:
    """The registry's instance write in an outage: it raises when the caller asks, else answers None, as the real one."""
    async def update(*_a: object, **kw: object) -> None:
        if kw.get("raise_on_error"):
            raise failure
    return update


async def _registry_refuses(*_a: object, **_kw: object) -> None:
    """Not found or no access: None, asked or not."""


def _admin_request(body: dict[str, Any] | None = None) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": USER, "orgId": ORG, "role": "admin"}
    request.json = AsyncMock(return_value=copy.deepcopy(body or {}))
    request.app.container.logger = MagicMock(return_value=LOG)
    request.app.container.connectors_map = {}
    return request


# ---- the OAuth app routes: the whole app list is one config write

async def _seed_apps(kv: KV) -> None:
    await kv.create_key(APPS_PATH, [copy.deepcopy(SHARED_APP)])


def _delete_app(config: ConfigurationService, app_id: str = "app-1") -> Awaitable[object]:
    async def call() -> object:
        with patch.object(routes, "forbid_inherited_oauth_mutation", AsyncMock(return_value=None)):
            return await routes.delete_oauth_config("Drive", app_id, _admin_request(), config)
    return call()


def _create_app(config: ConfigurationService) -> Awaitable[object]:
    body = {"oauthInstanceName": "New app", "config": {"clientId": "cid", "clientSecret": "sec"}}
    return routes.create_oauth_config("Drive", _admin_request(body), config)


def _update_app(config: ConfigurationService) -> Awaitable[object]:
    async def call() -> object:
        request = _admin_request({"config": {"clientId": "cid2", "clientSecret": "sec2"}})
        with patch.object(routes, "forbid_inherited_oauth_mutation", AsyncMock(return_value=None)):
            return await routes.update_oauth_config("Drive", "app-1", request, config)
    return call()


APP_ROUTES: dict[str, tuple[Callable[[ConfigurationService], Awaitable[object]], str, str]] = {
    "delete": (_delete_app, action_failed("delete this sign-in app"), "Failed to delete OAuth configuration"),
    "create": (_create_app, action_failed("save this sign-in app"), "Failed to save OAuth configuration"),
    "update": (_update_app, action_failed("save this sign-in app"), "Failed to update OAuth configuration"),
}


@pytest.mark.parametrize("route", list(APP_ROUTES))
async def test_an_app_route_whose_list_write_fails_in_an_outage_answers_503_and_keeps_the_list(
    kv: KV, config: ConfigurationService, route: str,
) -> None:
    await _seed_apps(kv)
    _write_down(kv, APPS_PATH)
    call, _, _ = APP_ROUTES[route]
    _assert_503(await _answer(call(config)), STORE_DOWN)
    assert kv.saved(APPS_PATH) == [SHARED_APP]


@pytest.mark.parametrize("route", list(APP_ROUTES))
async def test_an_app_route_whose_store_answers_false_is_a_conflict(kv: KV, config: ConfigurationService, route: str) -> None:
    """A compare-and-set the store answers False lost to another write: 409, and the list is not replaced."""
    await _seed_apps(kv)
    _write_answers_false(kv, APPS_PATH)
    call, _, _ = APP_ROUTES[route]
    status, _, body = await _answer(call(config))
    assert (status, body["detail"]["code"]) == (409, "CONFIG_CONFLICT"), body


async def test_an_app_delete_whose_write_hits_a_bug_stays_500(kv: KV, config: ConfigurationService) -> None:
    await _seed_apps(kv)
    _write_bug(kv, APPS_PATH)
    _assert_500(await _answer(_delete_app(config)), action_failed("delete this sign-in app"))


async def test_an_app_delete_of_an_app_not_there_stays_404(kv: KV, config: ConfigurationService) -> None:
    await _seed_apps(kv)
    status, _, _ = await _answer(_delete_app(config, "no-such-app"))
    assert status == 404


async def test_an_app_create_whose_write_landed_before_its_answer_was_lost_answers_503(
    kv: KV, config: ConfigurationService,
) -> None:
    """The route cannot tell a write that landed from one that did not: it answers 503, and a retry may find the name taken."""
    await _seed_apps(kv)
    kv.lost_reply = lambda key, _n: key == APPS_PATH
    _assert_503(await _answer(_create_app(config)), STORE_DOWN)
    assert [app["oauthInstanceName"] for app in kv.saved(APPS_PATH)] == ["Shared Drive app", "New app"]


# ---- connector create: the OAuth app write and the instance write

class WriteDownGraph(Graph):
    """The create harness's graph, plus the instance update; ``update_failure`` / ``upsert_failure`` raise from the write,
    after it committed when ``upsert_lands`` (its answer was lost)."""

    def __init__(self, *, with_connector: bool = True) -> None:
        super().__init__()
        self.update_failure: BaseException | None = None
        self.upsert_failure: BaseException | None = None
        self.upsert_lands = False
        if with_connector:
            self.add_connector("c1")
            self.nodes[APPS]["c1"]["type"] = "Drive"

    async def update_node(self, key: str, collection: str, updates: dict[str, Any], **_: Any) -> bool:  # noqa: ANN401
        if self.update_failure is not None:
            raise self.update_failure
        self.nodes[collection][key].update(updates)
        return True

    async def batch_upsert_nodes(self, docs: list[dict[str, Any]], collection: str, **kw: Any) -> bool:  # noqa: ANN401
        if self.upsert_failure is not None:
            if self.upsert_lands:
                await super().batch_upsert_nodes(docs, collection, **kw)
            raise self.upsert_failure
        return await super().batch_upsert_nodes(docs, collection, **kw)


def _instance_reads(graph: WriteDownGraph, failure: BaseException) -> None:
    """The instance's own read (the check after a lost write) raises ``failure``; the org read still answers."""
    read = graph.get_document

    async def get_document(key: str, collection: str, **kw: Any) -> Any:  # noqa: ANN401
        if collection == APPS:
            raise failure
        return await read(key, collection, **kw)

    graph.get_document = get_document  # type: ignore[method-assign]


async def _create_connector(config: ConfigurationService, graph: Graph, body: dict[str, Any] | None = None) -> object:
    request = _admin_request(body or _body())
    request.app.state.connector_registry = _registry(graph)
    with (
        patch.object(routes, "resolve_config_service", return_value=config),
        patch.object(routes, "check_beta_connector_access", AsyncMock(return_value=None)),
        patch.object(routes, "_store_config_action_items", AsyncMock(return_value=None)),
    ):
        return await routes.create_connector_instance(request, graph)  # type: ignore[arg-type]


async def test_a_create_whose_app_write_fails_in_an_outage_answers_503_and_leaves_no_connector(
    kv: KV, config: ConfigurationService,
) -> None:
    _write_down(kv, APPS_PATH)
    graph = Graph()
    _assert_503(await _answer(_create_connector(config, graph)), MAYBE_KEPT_APP)
    assert graph.connectors() == []


async def test_a_create_whose_app_write_hits_a_bug_stays_500(kv: KV, config: ConfigurationService) -> None:
    _write_bug(kv, APPS_PATH)
    graph = Graph()
    _assert_500(await _answer(_create_connector(config, graph)), MAYBE_KEPT_APP)
    assert graph.connectors() == []


@pytest.mark.parametrize("outage", [ConnectionError("graph down"), TimeoutError()], ids=["connection", "timeout"])
async def test_a_create_whose_instance_write_fails_in_an_outage_answers_503(
    config: ConfigurationService, outage: BaseException,
) -> None:
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure = outage
    _assert_503(await _answer(_create_connector(config, graph)), action_failed("set up this connector"))
    assert graph.connectors() == []


async def test_a_create_whose_instance_write_landed_before_its_answer_was_lost_answers_503_and_a_retry_creates_it(
    config: ConfigurationService,
) -> None:
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure, graph.upsert_lands = ConnectionError("graph down"), True
    _assert_503(await _answer(_create_connector(config, graph)), action_failed("set up this connector"))
    assert graph.connectors() == []
    graph.upsert_failure = None
    status, _, body = await _answer(_create_connector(config, graph))
    assert status == 200, body


@pytest.mark.parametrize("failing", ["read", "delete"])
async def test_a_create_whose_lost_instance_write_cannot_be_checked_or_removed_stays_500(
    config: ConfigurationService, failing: str,
) -> None:
    """The node may be there, holding the name: a 503 would invite a retry that answers "name already used"."""
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure, graph.upsert_lands = ConnectionError("graph down"), True
    if failing == "read":
        _instance_reads(graph, ConnectionError("graph down again"))
    else:
        graph.delete_answer = ConnectionError("graph down again")
    _assert_500(await _answer(_create_connector(config, graph)), routes._CREATED_BUT_NOT_SAVED)
    assert graph.deleted == ([] if failing == "read" else graph.created)


async def test_a_create_whose_instance_write_hits_a_bug_stays_500(config: ConfigurationService) -> None:
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure = KeyError("orgId")
    _assert_500(await _answer(_create_connector(config, graph)), action_failed("set up this connector"))


async def test_a_create_with_a_taken_name_stays_400(config: ConfigurationService) -> None:
    graph = WriteDownGraph()  # holds "My Drive" already
    status, _, body = await _answer(_create_connector(config, graph, _body(instanceName=NAME)))
    assert status == 400, body


# ---- rename (the real registry's instance write)

async def _rename(graph: WriteDownGraph, name: str = "Renamed Drive") -> object:
    request = _admin_request({"instanceName": name})
    registry = _registry(graph)
    registry.get_connector_instance = AsyncMock(return_value=copy.deepcopy(graph.nodes[APPS]["c1"]))
    request.app.state.connector_registry = registry
    with patch.object(routes, "check_beta_connector_access", AsyncMock(return_value=None)):
        return await routes.update_connector_instance_name("c1", request, graph)  # type: ignore[arg-type]


@pytest.mark.parametrize("outage", [ConnectionError("graph down"), TimeoutError()], ids=["connection", "timeout"])
async def test_a_rename_whose_write_fails_in_an_outage_answers_503(outage: BaseException) -> None:
    graph = WriteDownGraph()
    graph.update_failure = outage
    _assert_503(await _answer(_rename(graph)), action_failed("rename this connector"))


async def test_a_rename_whose_write_hits_a_bug_stays_500() -> None:
    graph = WriteDownGraph()
    graph.update_failure = KeyError("orgId")
    _assert_500(await _answer(_rename(graph)), action_failed("rename this connector"))


async def test_a_rename_of_a_connector_gone_since_its_read_answers_404() -> None:
    graph = WriteDownGraph()
    request = _admin_request({"instanceName": "Renamed Drive"})
    registry = _registry(graph)
    registry.get_connector_instance = AsyncMock(return_value=copy.deepcopy(graph.nodes[APPS]["c1"]))
    del graph.nodes[APPS]["c1"]
    request.app.state.connector_registry = registry
    with patch.object(routes, "check_beta_connector_access", AsyncMock(return_value=None)):
        status, _, body = await _answer(routes.update_connector_instance_name("c1", request, graph))  # type: ignore[arg-type]
    assert (status, body) == (404, {"detail": not_found("This connector")})


async def test_a_rename_to_a_taken_name_stays_400_and_a_healthy_one_renames() -> None:
    graph = WriteDownGraph()
    graph.add_connector("c2", "Taken")
    status, _, body = await _answer(_rename(graph, "Taken"))
    assert status == 400, body
    status, _, _ = await _answer(_rename(graph))
    assert status == 200 and graph.nodes[APPS]["c1"]["name"] == "Renamed Drive"


# ---- toggle: the instance write in (sync) or out of (agent) the toggle's transaction

async def _toggle(kind: str, update: Callable[..., Awaitable[None]]) -> tuple[Answer, Any]:
    request, graph = _request({"type": kind}), _graph()
    registry = request.app.state.connector_registry
    registry.get_connector_instance = AsyncMock(return_value=_instance())
    registry.update_connector_instance = AsyncMock(side_effect=update)
    with (
        patch.object(routes, "check_beta_connector_access", AsyncMock()),
        patch.object(routes, "evict_cached_connector", AsyncMock()),
    ):
        answer = await _answer(routes.toggle_connector_instance("c1", request, graph_provider=graph))
    return answer, graph


@pytest.mark.parametrize("kind", ["sync", "agent"])
async def test_a_toggle_whose_write_fails_in_an_outage_answers_503_not_404(kind: str) -> None:
    answer, graph = await _toggle(kind, _registry_answer(ConnectionError("graph down")))
    _assert_503(answer, action_failed("turn this connector on or off"))
    if kind == "sync":
        graph.rollback_transaction.assert_awaited_once_with("txn1")
        graph.commit_transaction.assert_not_awaited()


@pytest.mark.parametrize("kind", ["sync", "agent"])
async def test_a_toggle_the_registry_refuses_stays_404_without_the_connector_name(kind: str) -> None:
    (status, _, body), _ = await _toggle(kind, _registry_refuses)
    assert (status, body) == (404, {"detail": not_found("This connector")})


# ---- connector settings: the config write, then the instance write

def _auth(request: MagicMock) -> Awaitable[object]:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"scope": "personal"})
    return routes.update_connector_instance_auth_config("conn1", request, graph)


SETTINGS: dict[str, tuple[Callable[[MagicMock], Awaitable[object]], dict[str, Any], str]] = {
    "auth": (_auth, {"auth": {"authType": "OAUTH"}}, action_failed("save this connector's sign-in details")),
    "config": (lambda r: routes.update_connector_instance_config("conn1", r), {"sync": {"selectedStrategy": "MANUAL"}},
               action_failed("save this connector's settings")),
    "filters-sync": (lambda r: routes.update_connector_instance_filters_sync_config("conn1", r, graph_provider=AsyncMock()),
                     {"sync": {"selectedStrategy": "MANUAL"}}, action_failed("save what this connector syncs")),
}


async def _save_settings(config: ConfigurationService, route: str, update: Callable[..., Awaitable[None]] | None = None) -> Answer:
    call, body, _ = SETTINGS[route]
    request = _settings_request(config, body)
    if update is not None:
        request.app.state.connector_registry.update_connector_instance = AsyncMock(side_effect=update)
    return await _answer(call(request))


@pytest.mark.usefixtures("_route_patches")
@pytest.mark.parametrize("route", ["auth", "config", "filters-sync"])
async def test_a_settings_save_whose_config_write_fails_in_an_outage_answers_503(
    kv: KV, config: ConfigurationService, route: str,
) -> None:
    _write_down(kv, SETTINGS_PATH)
    _assert_503(await _save_settings(config, route), STORE_DOWN)


@pytest.mark.usefixtures("_route_patches")
@pytest.mark.parametrize("route", ["auth", "config", "filters-sync"])
async def test_a_settings_save_whose_store_answers_false_is_a_conflict(kv: KV, config: ConfigurationService, route: str) -> None:
    _write_answers_false(kv, SETTINGS_PATH)
    status, _, body = await _save_settings(config, route)
    assert (status, body["detail"]["code"]) == (409, "CONFIG_CONFLICT"), body


@pytest.mark.usefixtures("_route_patches")
@pytest.mark.parametrize("route", list(SETTINGS))
@pytest.mark.parametrize("outage", [ConnectionError("graph down"), TimeoutError()], ids=["connection", "timeout"])
async def test_a_settings_save_whose_instance_write_fails_in_an_outage_answers_503(
    config: ConfigurationService, route: str, outage: BaseException,
) -> None:
    _assert_503(await _save_settings(config, route, _registry_answer(outage)), SETTINGS[route][2])


GONE = (404, {"detail": not_found("This connector")})


@pytest.mark.usefixtures("_route_patches")
@pytest.mark.parametrize("route", list(SETTINGS))
async def test_a_settings_save_the_registry_refuses_answers_404(config: ConfigurationService, route: str) -> None:
    """The registry answers None only for an instance that is gone or no longer the caller's: a store failure raises."""
    status, _, body = await _save_settings(config, route, _registry_refuses)
    assert (status, body) == GONE


@pytest.mark.usefixtures("_route_patches")
@pytest.mark.parametrize("route", ["filters-sync", "config"])
async def test_a_filters_change_the_registry_refuses_answers_404_and_saves_nothing(
    kv: KV, config: ConfigurationService, route: str,
) -> None:
    """The full sync owed is written before the filters, so a gone instance refuses the save before it lands."""
    request = _settings_request(config, {"filters": {"sync": {"values": {"folders": ["new-folder"]}}}})
    request.app.state.connector_registry.update_connector_instance = AsyncMock(side_effect=_registry_refuses)
    status, _, body = await _answer(SETTINGS[route][0](request))
    assert (status, body) == GONE
    assert kv.saved(SETTINGS_PATH) is None


@pytest.mark.usefixtures("_route_patches")
@pytest.mark.parametrize("route", list(SETTINGS))
async def test_a_settings_save_saves(kv: KV, config: ConfigurationService, route: str) -> None:
    status, _, body = await _save_settings(config, route)
    assert status == 200, body
    assert kv.saved(SETTINGS_PATH)



@pytest.mark.usefixtures("_route_patches")
async def test_a_filters_change_whose_instance_write_fails_in_an_outage_still_marks_the_full_sync_on_its_retry(
    config: ConfigurationService,
) -> None:
    """The 503 invites the same request again: it must still see the filter change and ask for the full sync."""
    call, _, detail = SETTINGS["filters-sync"]
    body = {"filters": {"sync": {"values": {"folders": ["new-folder"]}}}}
    first = _settings_request(config, body)
    first.app.state.connector_registry.update_connector_instance = AsyncMock(
        side_effect=_registry_answer(ConnectionError("graph down")),
    )
    _assert_503(await _answer(call(first)), detail)
    retry = _settings_request(config, body)
    status, _, answer = await _answer(call(retry))
    assert status == 200, answer
    first_write = retry.app.state.connector_registry.update_connector_instance.call_args_list[0].kwargs["updates"]
    assert first_write == {ConnectorStateKeys.PENDING_FULL_SYNC: True}


@pytest.mark.usefixtures("_route_patches")
@pytest.mark.parametrize("route", ["filters-sync", "config"])
async def test_a_sync_that_clears_the_full_sync_before_the_new_filters_land_leaves_it_owed(
    kv: KV, config: ConfigurationService, route: str,
) -> None:
    """An enable racing the save starts a run that sees the flag, clears it and reads the old filters."""
    app: dict[str, Any] = {}

    async def update(*_a: object, updates: dict[str, Any], **_kw: object) -> dict[str, Any]:
        app.update(updates)
        return app

    swap = kv.compare_and_set

    owed_when_the_run_started: list[object] = []

    async def compare_and_set(key: str, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        if key == SETTINGS_PATH:
            owed_when_the_run_started.append(app.get(ConnectorStateKeys.PENDING_FULL_SYNC))
            app[ConnectorStateKeys.PENDING_FULL_SYNC] = False  # the racing run's start write
        return await swap(key, *args, **kwargs)

    kv.compare_and_set = compare_and_set  # type: ignore[method-assign]
    call = SETTINGS[route][0]
    request = _settings_request(config, {"filters": {"sync": {"values": {"folders": ["new-folder"]}}}})
    request.app.state.connector_registry.update_connector_instance = AsyncMock(side_effect=update)
    status, _, body = await _answer(call(request))
    assert status == 200, body
    assert kv.saved(SETTINGS_PATH)["filters"]["sync"]["values"]["folders"] == ["new-folder"]
    assert owed_when_the_run_started == [True]
    assert app[ConnectorStateKeys.PENDING_FULL_SYNC] is True


@pytest.mark.usefixtures("_route_patches")
async def test_a_filters_sync_save_without_a_filter_change_owes_no_full_sync(config: ConfigurationService) -> None:
    request = _settings_request(config, SETTINGS["filters-sync"][1])
    status, _, body = await _answer(SETTINGS["filters-sync"][0](request))
    assert status == 200, body
    for call in request.app.state.connector_registry.update_connector_instance.call_args_list:
        assert ConnectorStateKeys.PENDING_FULL_SYNC not in call.kwargs["updates"]

# ---- a settings save that signs the connector out is not safe to send again

@pytest.fixture
def _api_token_patches() -> Any:  # noqa: ANN401
    instance = _base_instance(authType="API_TOKEN")
    with (
        patch.object(routes, "get_validated_connector_instance", AsyncMock(return_value=instance)),
        patch.object(routes, "_get_and_validate_connector_instance", AsyncMock(return_value=instance)),
        patch.object(routes, "_validate_connector_permissions"),
        patch.object(routes, "_require_valid_auth_config"),
        patch.object(routes, "check_beta_connector_access", AsyncMock()),
    ):
        yield


async def _change_credentials(kv: KV, config: ConfigurationService, update: Callable[..., Awaitable[None]] | None) -> Answer:
    await kv.create_key(SETTINGS_PATH, {"auth": {"authType": "API_TOKEN", "apiToken": "old"}, "credentials": {"x": 1}})
    request = _settings_request(config, {"auth": {"authType": "API_TOKEN", "apiToken": "new"}})
    if update is not None:
        request.app.state.connector_registry.update_connector_instance = AsyncMock(side_effect=update)
    return await _answer(routes.update_connector_instance_config("conn1", request))


@pytest.mark.usefixtures("_api_token_patches")
async def test_a_credentials_change_whose_instance_write_fails_in_an_outage_stays_500(
    kv: KV, config: ConfigurationService,
) -> None:
    """The new credentials are stored, the sign-out is not: a retry would see no change and leave the connector active."""
    answer = await _change_credentials(kv, config, _registry_answer(ConnectionError("graph down")))
    _assert_500(answer, action_failed("save this connector's settings"))
    assert kv.saved(SETTINGS_PATH)["auth"]["apiToken"] == "new"


@pytest.mark.usefixtures("_api_token_patches")
async def test_a_credentials_change_whose_config_write_answer_was_lost_stays_500(kv: KV, config: ConfigurationService) -> None:
    kv.lost_reply = lambda key, n: key == SETTINGS_PATH and n == 2  # the seed is write 1
    _assert_500(await _change_credentials(kv, config, None), action_failed("save this connector's settings"))


async def _org_edge_read_down(*_a: object, **_kw: object) -> None:
    """The instance update of a connector saved without orgId: its org edge read fails, and the registry raises the 503."""
    async def read() -> None:
        raise ConnectionError("graph down")
    await await_or_503(read())


@pytest.mark.usefixtures("_api_token_patches")
async def test_a_credentials_change_whose_org_edge_read_fails_after_the_save_stays_500(
    kv: KV, config: ConfigurationService,
) -> None:
    """The 503 the edge read raises would invite a retry that sees no change and skips the sign-out."""
    _assert_500(await _change_credentials(kv, config, _org_edge_read_down), action_failed("save this connector's settings"))
    assert kv.saved(SETTINGS_PATH)["auth"]["apiToken"] == "new"


@pytest.mark.usefixtures("_route_patches")
async def test_a_settings_save_without_a_credentials_change_keeps_the_org_edge_reads_503(config: ConfigurationService) -> None:
    status, headers, _ = await _save_settings(config, "config", _org_edge_read_down)
    assert (status, headers.get("retry-after")) == (503, "5")


@pytest.mark.usefixtures("_api_token_patches")
async def test_a_credentials_change_of_a_connector_gone_since_its_read_answers_404(kv: KV, config: ConfigurationService) -> None:
    """The retry-unsafe branch turns only a 5xx into its own 500: the 404 for a gone instance passes through."""
    status, _, body = await _change_credentials(kv, config, _registry_refuses)
    assert (status, body) == GONE


@pytest.mark.usefixtures("_api_token_patches")
async def test_a_credentials_change_the_registry_refuses_with_a_4xx_keeps_it(kv: KV, config: ConfigurationService) -> None:
    async def refuse(*_a: object, **_kw: object) -> None:
        raise HTTPException(status_code=403, detail="no")
    status, _, body = await _change_credentials(kv, config, refuse)
    assert (status, body) == (403, {"detail": "no"})



async def test_a_new_secret_whose_app_write_answer_was_lost_stays_500() -> None:
    """The named app may hold the new secret: a retry sees no change, so it would skip the sign-out."""
    store = _linked_store()
    write = store.set_config

    async def set_config(path: str, value: object, **kw: object) -> bool:
        await write(path, value, **kw)
        if path == OAUTH_APPS_PATH:
            raise ConnectionError("kv down")
        return True

    store.set_config = set_config  # type: ignore[method-assign]
    body = {"auth": {"oauthConfigId": "app-1", "clientSecret": "new-secret"}}
    _assert_500(await _answer(_save_full_config(store, body, scope="team")))
    assert store.apps()[0]["config"]["clientSecret"] == "new-secret"

# ---- every catch-all logs one line without the store's error text (the user's rule)

async def _outage_create(kv: KV, config: ConfigurationService) -> Answer:
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure = ConnectionError("graph down")
    return await _answer(_create_connector(config, graph))


async def _outage_rename(kv: KV, config: ConfigurationService) -> Answer:
    graph = WriteDownGraph()
    graph.update_failure = ConnectionError("graph down")
    return await _answer(_rename(graph))


async def _outage_toggle(kv: KV, config: ConfigurationService) -> Answer:
    answer, _ = await _toggle("agent", _registry_answer(ConnectionError("graph down")))
    return answer


def _outage_settings(route: str) -> Callable[[KV, ConfigurationService], Awaitable[Answer]]:
    async def call(kv: KV, config: ConfigurationService) -> Answer:
        return await _save_settings(config, route, _registry_answer(ConnectionError("graph down")))
    return call


def _outage_app(route: str) -> Callable[[KV, ConfigurationService], Awaitable[Answer]]:
    async def call(kv: KV, config: ConfigurationService) -> Answer:
        await _seed_apps(kv)
        _write_down(kv, APPS_PATH)
        return await _answer(APP_ROUTES[route][0](config))
    return call


CATCH_ALLS: dict[str, tuple[Callable[[KV, ConfigurationService], Awaitable[Answer]], str]] = {
    "create": (_outage_create, "graph down"),
    "auth_config": (_outage_settings("auth"), "graph down"),
    "filters_sync": (_outage_settings("filters-sync"), "graph down"),
    "config": (_outage_settings("config"), "graph down"),
    "rename": (_outage_rename, "graph down"),
    "toggle": (_outage_toggle, "graph down"),
    "oauth_app_create": (_outage_app("create"), "kv down"),
    "oauth_app_update": (_outage_app("update"), "kv down"),
    "oauth_app_delete": (_outage_app("delete"), "kv down"),
}


@pytest.mark.usefixtures("_route_patches")
@pytest.mark.parametrize("op", list(CATCH_ALLS))
async def test_a_save_in_an_outage_logs_one_line_without_the_store_text(
    kv: KV, config: ConfigurationService, caplog: pytest.LogCaptureFixture, op: str,
) -> None:
    call, store_text = CATCH_ALLS[op]
    with caplog.at_level(logging.DEBUG):
        status, _, _ = await call(kv, config)
    assert status == 503
    if not op.startswith("oauth_app_"):  # an app list write's outage is the store's own 503, logged by the request layer
        assert failure_line(caplog.records, "connector.route.failed", "unavailable", logging.WARNING, store_text)["op"] == op
    assert_text_free(caplog.records, store_text)
    assert not [r for r in caplog.records if getattr(r, "event_name", None) == "config.set.failed"]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
