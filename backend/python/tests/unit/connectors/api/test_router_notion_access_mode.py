""""Who can see synced pages" on the Notion team connector, through the real create and save routes.

A new connector starts with only the people who connect their account; one saved before the setting keeps meaning
the workspace; and opening synced pages to the workspace sends one notice. The routes, the connector's own schema
and ConfigurationService are real, on an in-memory key-value store.
"""
from __future__ import annotations

import contextlib
import copy
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors
from app.connectors.api import router as routes
from app.connectors.core.base.user_access import access_mode, is_per_user
from app.connectors.core.registry.connector import ConnectorScope
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from app.connectors.sources.notion.connector import NotionConnector
from app.services.notification.notification_service import NotificationService
from app.services.notification.types import (
    NotificationRecipientRole,
    NotificationType,
)
from tests.unit.connectors.api.test_router_create_rollback import (
    ORG,
    USER,
    Graph,
    config,  # noqa: F401 - fixture
    kv,  # noqa: F401 - fixture
)

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

LOG = logging.getLogger("app.test.notion_access_mode")
NAME = "Team Notion"
SAVES = ["filters-sync", "config"]


@pytest.fixture
def graph() -> Graph:
    return Graph()


@pytest.fixture
def notices() -> AsyncMock:
    return AsyncMock(return_value=True)


def _container(notices: AsyncMock) -> MagicMock:
    container = MagicMock()
    container.logger = MagicMock(return_value=LOG)
    container.connectors_map = {}
    container.connector_notification_service = MagicMock(
        return_value=SimpleNamespace(publish_notification=notices)
    )
    return container


def _registry(graph: Graph) -> ConnectorRegistry:
    container = MagicMock()
    container.logger = MagicMock(return_value=LOG)
    container.config_service.return_value.get_config = AsyncMock(return_value={"allowed": True})
    registry = ConnectorRegistry(container)
    registry._graph_provider = graph  # type: ignore[assignment]
    metadata = NotionConnector._connector_metadata
    registry._connectors["Notion"] = {**metadata, "appGroup": "Notion"}
    registry.get_connector_metadata = AsyncMock(return_value={  # type: ignore[method-assign]
        **metadata, "scope": ["team"], "supportedAuthTypes": ["API_TOKEN"],
    })
    return registry


def _request(body: dict[str, Any], container: MagicMock) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": USER, "orgId": ORG, "role": "admin"}
    request.json = AsyncMock(return_value=copy.deepcopy(body))
    request.app.container = container
    return request


async def _create(
    config: ConfigurationService, graph: Graph, notices: AsyncMock, sent: dict[str, Any] | None,  # noqa: F811
) -> dict[str, Any] | HTTPException:
    body: dict[str, Any] = {"connectorType": "Notion", "instanceName": NAME, "scope": "team", "authType": "API_TOKEN"}
    if sent is not None:
        body["config"] = sent
    request = _request(body, _container(notices))
    request.app.state.connector_registry = _registry(graph)
    with (
        patch.object(routes, "resolve_config_service", return_value=config),
        patch.object(routes, "is_request_admin", return_value=True),
        patch.object(routes, "check_beta_connector_access", AsyncMock(return_value=None)),
        patch.object(routes, "_store_config_action_items", AsyncMock(return_value=None)),
    ):
        try:
            return await routes.create_connector_instance(request, graph)  # type: ignore[arg-type]
        except HTTPException as e:
            return e


def _path(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/config"


async def _created(
    config: ConfigurationService, graph: Graph, notices: AsyncMock, sent: dict[str, Any] | None,  # noqa: F811
) -> tuple[str, dict[str, Any]]:
    answer = await _create(config, graph, notices, sent)
    assert isinstance(answer, dict), (answer.status_code, answer.detail)
    connector_id = answer["connector"]["connectorId"]
    return connector_id, await config.get_config(_path(connector_id), use_cache=False)


async def _stored(config: ConfigurationService, sync: dict[str, Any]) -> str:  # noqa: F811
    """A connector as an earlier release left it."""
    await config.set_config(_path("old-1"), {
        "auth": {"authType": "API_TOKEN", "apiToken": "t", "connectorScope": "team"},
        "sync": sync, "filters": {},
    })
    return "old-1"


async def _save(
    route: str, config: ConfigurationService, notices: AsyncMock, connector_id: str, sync: dict[str, Any],  # noqa: F811
    container: MagicMock | None = None,
) -> None:
    instance = {"_key": connector_id, "type": "Notion", "authType": "API_TOKEN", "isActive": False,
                "scope": "team", "createdBy": "someone-else", "name": NAME}
    registry = AsyncMock()
    registry.update_connector_instance = AsyncMock(return_value=instance)
    registry.get_connector_instance = AsyncMock(return_value=instance)
    registry.get_connector_metadata = AsyncMock(return_value=NotionConnector._connector_metadata)
    request = _request({"sync": sync}, container or _container(notices))
    request.app.state = SimpleNamespace(connector_registry=registry, graph_provider=AsyncMock())
    with (
        patch.object(routes, "resolve_config_service", return_value=config),
        patch.object(routes, "is_request_admin", return_value=True),
        patch.object(routes, "get_validated_connector_instance", AsyncMock(return_value=instance)),
        patch.object(routes, "check_beta_connector_access", AsyncMock(return_value=None)),
    ):
        if route == "config":
            await routes.update_connector_instance_config(connector_id, request)
        else:
            await routes.update_connector_instance_filters_sync_config(connector_id, request, AsyncMock())


def _form(mode: str) -> dict[str, Any]:
    """What the settings form sends: the values twice."""
    return {"selectedStrategy": "MANUAL", "customValues": {"accessMode": mode}, "accessMode": mode}


async def _mode(config: ConfigurationService, connector_id: str) -> str:  # noqa: F811
    return access_mode(await config.get_config(_path(connector_id), use_cache=False))


# ---- new connectors

@pytest.mark.parametrize("sent", [
    {"auth": {"apiToken": "t", "connectorScope": "team"}},  # the setup form
    {"sync": {"selectedStrategy": "MANUAL"}},
    {"sync": {"customValues": {"accessMode": ""}}},
    None,  # an API client that sends no settings
], ids=["setup-form", "sync-without-mode", "blank-mode", "no-config"])
async def test_a_new_connector_stores_connected_people_only(
    config: ConfigurationService, graph: Graph, notices: AsyncMock, sent: dict[str, Any] | None,  # noqa: F811
) -> None:
    connector_id, stored = await _created(config, graph, notices, sent)
    assert stored["sync"]["customValues"]["accessMode"] == "per_user"
    assert is_per_user(stored)
    notices.assert_not_awaited()

    # The sync (which sends the connect invites and keeps the member list) reads the same choice.
    connector = SimpleNamespace(
        scope=ConnectorScope.TEAM.value, connector_name=Connectors.NOTION, connector_id=connector_id,
        config_service=config,
    )
    assert await NotionConnector._load_access_mode(connector) is True  # type: ignore[arg-type]


async def test_a_create_with_no_settings_is_still_reported_unconfigured(
    config: ConfigurationService, graph: Graph, notices: AsyncMock,  # noqa: F811
) -> None:
    answer = await _create(config, graph, notices, None)
    assert answer["connector"]["isConfigured"] is False


async def test_a_new_connector_opened_to_the_workspace_tells_the_person_and_the_admins_once(
    config: ConfigurationService, graph: Graph, notices: AsyncMock,  # noqa: F811
) -> None:
    connector_id, stored = await _created(config, graph, notices, {"sync": {"customValues": {"accessMode": "workspace"}}})
    assert access_mode(stored) == "workspace"
    notices.assert_awaited_once()
    sent = notices.await_args.kwargs
    assert sent["org_id"] == ORG
    assert sent["recipient_user_ids"] == [USER]
    assert sent["recipient_roles"] == [NotificationRecipientRole.ADMIN]
    assert sent["type"] is NotificationType.CONNECTOR_WARNING
    assert NAME in sent["title"] and NAME in sent["message"]
    assert "including pages they can't open in Notion" in sent["message"]
    assert sent["redirect_link"] == f"workspace/connectors/team/?connectorType=Notion&settingsFor={connector_id}"


async def test_a_create_with_an_unknown_mode_is_refused_and_leaves_nothing(
    config: ConfigurationService, graph: Graph, notices: AsyncMock,  # noqa: F811
) -> None:
    answer = await _create(config, graph, notices, {"sync": {"customValues": {"accessMode": "everyone"}}})
    assert isinstance(answer, HTTPException) and answer.status_code == 400
    assert graph.created == []


# ---- saves

@pytest.mark.parametrize("route", SAVES)
async def test_an_old_connector_with_no_choice_stays_the_workspace_and_is_not_announced(
    config: ConfigurationService, notices: AsyncMock, route: str,  # noqa: F811
) -> None:
    connector_id = await _stored(config, {"selectedStrategy": "MANUAL"})
    assert await _mode(config, connector_id) == "workspace"
    await _save(route, config, notices, connector_id, {"selectedStrategy": "MANUAL"})
    stored = await config.get_config(_path(connector_id), use_cache=False)
    assert "accessMode" not in str(stored["sync"])
    assert access_mode(stored) == "workspace"
    await _save(route, config, notices, connector_id, _form("workspace"))  # what the settings form sends for it
    assert await _mode(config, connector_id) == "workspace"
    notices.assert_not_awaited()


@pytest.mark.parametrize("route", SAVES)
async def test_a_save_that_leaves_the_mode_out_keeps_connected_people_only(
    config: ConfigurationService, graph: Graph, notices: AsyncMock, route: str,  # noqa: F811
) -> None:
    connector_id, _ = await _created(config, graph, notices, None)
    await _save(route, config, notices, connector_id, {"customValues": {"batchSize": "10"}})
    stored = await config.get_config(_path(connector_id), use_cache=False)
    assert is_per_user(stored)
    assert stored["sync"]["customValues"]["batchSize"] == "10"
    notices.assert_not_awaited()


@pytest.mark.parametrize("route", SAVES)
async def test_each_change_to_the_workspace_is_announced_once(
    config: ConfigurationService, graph: Graph, notices: AsyncMock, route: str,  # noqa: F811
) -> None:
    connector_id, _ = await _created(config, graph, notices, None)
    await _save(route, config, notices, connector_id, _form("workspace"))
    assert await _mode(config, connector_id) == "workspace"
    notices.assert_awaited_once()
    # The person who saved, not the creator, and the admins.
    assert notices.await_args.kwargs["recipient_user_ids"] == [USER]
    await _save(route, config, notices, connector_id, _form("workspace"))  # resave
    await _save(route, config, notices, connector_id, {"selectedStrategy": "MANUAL"})
    assert notices.await_count == 1
    await _save(route, config, notices, connector_id, _form("per_user"))
    assert await _mode(config, connector_id) == "per_user"
    assert notices.await_count == 1
    await _save(route, config, notices, connector_id, _form("workspace"))
    assert notices.await_count == 2


@pytest.mark.parametrize("route", SAVES)
@pytest.mark.parametrize("broken", ["publish-raises", "no-service"])
async def test_a_notice_that_cannot_be_sent_does_not_fail_the_save(
    config: ConfigurationService, graph: Graph, notices: AsyncMock, route: str, broken: str,  # noqa: F811
) -> None:
    connector_id, _ = await _created(config, graph, notices, None)
    container = _container(notices)
    if broken == "publish-raises":
        kafka = SimpleNamespace(publish_notification=AsyncMock(side_effect=ConnectionError("broker down")))
        container.connector_notification_service.return_value = NotificationService(kafka, LOG)  # type: ignore[arg-type]
    else:
        container.connector_notification_service.side_effect = RuntimeError("not wired")
    await _save(route, config, notices, connector_id, _form("workspace"), container)
    assert await _mode(config, connector_id) == "workspace"


# ---- values the save must not lose or misread

@pytest.mark.parametrize("route", ["config", "auth"])
async def test_replacing_unreadable_settings_stores_connected_people_only(
    config: ConfigurationService, notices: AsyncMock, route: str,  # noqa: F811
) -> None:
    """The stored mode cannot be read, so the replacement must not leave it to the workspace fallback."""
    with (
        patch.object(routes, "_read_for_save", AsyncMock(return_value=({}, True))),
        patch.object(routes, "_require_secrets_entered_again", MagicMock()),
    ):
        if route == "auth":
            await _save_auth(config, notices, "unreadable-1")
        else:
            await _save(route, config, notices, "unreadable-1", {"selectedStrategy": "MANUAL"})
    assert await _mode(config, "unreadable-1") == "per_user"
    notices.assert_not_awaited()


async def _save_auth(config: ConfigurationService, notices: AsyncMock, connector_id: str) -> None:  # noqa: F811
    instance = {"_key": connector_id, "type": "Notion", "authType": "API_TOKEN", "isActive": False,
                "scope": "team", "createdBy": USER, "name": NAME}
    registry = AsyncMock()
    registry.update_connector_instance = AsyncMock(return_value=instance)
    registry.get_connector_metadata = AsyncMock(return_value=NotionConnector._connector_metadata)
    request = _request({"auth": {"apiToken": "t"}}, _container(notices))
    request.app.state = SimpleNamespace(connector_registry=registry, graph_provider=AsyncMock())
    with (
        patch.object(routes, "resolve_config_service", return_value=config),
        patch.object(routes, "is_request_admin", return_value=True),
        patch.object(routes, "get_validated_connector_instance", AsyncMock(return_value=instance)),
        patch.object(routes, "_store_config_action_items", AsyncMock(return_value=None)),
        patch.object(routes, "evict_cached_connector", AsyncMock(return_value=None)),
    ):
        await routes.update_connector_instance_auth_config(connector_id, request, AsyncMock())


@pytest.mark.parametrize(("sync", "shown"), [
    ({"selectedStrategy": "MANUAL"}, "workspace"),
    ({"customValues": {"accessMode": "per_user"}}, "per_user"),
], ids=["saved-without-a-choice", "saved-with-one"])
async def test_reading_the_settings_names_the_mode_in_force_and_stores_nothing(
    config: ConfigurationService, sync: dict[str, Any], shown: str,  # noqa: F811
) -> None:
    """A page loaded before the update fills an unnamed value with the field's new default, then saves it."""
    connector_id = await _stored(config, sync)
    instance = {"_key": connector_id, "type": "Notion", "authType": "API_TOKEN", "scope": "team", "name": NAME}
    registry = AsyncMock()
    registry.get_connector_instance = AsyncMock(return_value=instance)
    registry.get_connector_metadata = AsyncMock(return_value=NotionConnector._connector_metadata)
    request = _request({}, _container(AsyncMock()))
    request.app.state = SimpleNamespace(connector_registry=registry)
    with (
        patch.object(routes, "resolve_config_service", return_value=config),
        patch.object(routes, "is_request_admin", return_value=True),
        patch.object(routes, "check_beta_connector_access", AsyncMock(return_value=None)),
    ):
        answer = await routes.get_connector_instance_config(connector_id, request)
    assert answer["config"]["config"]["sync"]["customValues"]["accessMode"] == shown
    assert (await config.get_config(_path(connector_id), use_cache=False))["sync"] == sync


@pytest.mark.parametrize("route", SAVES)
@pytest.mark.parametrize("held", [
    {"accessMode": "workspace"},
    {"values": {"accessMode": "workspace"}},
    {"accessMode": "workspace", "customValues": {"accessMode": "workspace"}},
], ids=["flat", "values", "flat-and-custom"])
async def test_a_stated_mode_replaces_every_stored_copy(
    config: ConfigurationService, notices: AsyncMock, route: str, held: dict[str, Any],  # noqa: F811
) -> None:
    connector_id = await _stored(config, held)
    await _save(route, config, notices, connector_id, {"customValues": {"accessMode": "per_user"}})
    assert await _mode(config, connector_id) == "per_user"
    assert "workspace" not in str((await config.get_config(_path(connector_id), use_cache=False))["sync"])


@pytest.mark.parametrize("route", SAVES)
@pytest.mark.parametrize("sync", [
    {"customValues": {"accessMode": "Per_User"}},
    {"accessMode": "per_user", "customValues": {"accessMode": "everyone"}},
    {"values": {"accessMode": "nobody"}},
], ids=["wrong-case", "one-of-two-wrong", "values"])
async def test_a_save_naming_an_unknown_mode_is_refused(
    config: ConfigurationService, notices: AsyncMock, route: str, sync: dict[str, Any],  # noqa: F811
) -> None:
    connector_id = await _stored(config, {"customValues": {"accessMode": "per_user"}})
    with pytest.raises(HTTPException) as refused:
        await _save(route, config, notices, connector_id, sync)
    assert refused.value.status_code == 400
    assert await _mode(config, connector_id) == "per_user"
    notices.assert_not_awaited()


async def test_a_filters_sync_save_that_was_not_written_is_not_announced(
    config: ConfigurationService, notices: AsyncMock,  # noqa: F811
) -> None:
    connector_id = await _stored(config, {"customValues": {"accessMode": "per_user"}})
    with patch.object(routes, "_save_if_unchanged", AsyncMock(return_value=False)), contextlib.suppress(HTTPException):
        await _save("filters-sync", config, notices, connector_id, _form("workspace"))
    notices.assert_not_awaited()


async def test_a_replacement_of_unreadable_settings_that_names_the_workspace_is_announced(
    config: ConfigurationService, notices: AsyncMock,  # noqa: F811
) -> None:
    """The stored mode cannot be read, so this may be the change that opens the pages."""
    with (
        patch.object(routes, "_read_for_save", AsyncMock(return_value=({}, True))),
        patch.object(routes, "_require_secrets_entered_again", MagicMock()),
    ):
        await _save("config", config, notices, "unreadable-1", _form("workspace"))
    notices.assert_awaited_once()


@pytest.mark.parametrize("sync", [
    {"accessMode": "per_user", "customValues": {"accessMode": "everyone"}},
    {"accessMode": [], "customValues": {"accessMode": "per_user"}},
    {"accessMode": {}, "customValues": {"accessMode": "per_user"}},
], ids=["unknown", "empty-list", "empty-object"])
async def test_a_create_naming_an_unknown_mode_in_any_copy_is_refused(
    config: ConfigurationService, graph: Graph, notices: AsyncMock, sync: dict,  # noqa: F811
) -> None:
    sent = {"sync": sync}
    answer = await _create(config, graph, notices, sent)
    assert isinstance(answer, HTTPException) and answer.status_code == 400
    assert graph.created == []


@pytest.mark.parametrize("route", SAVES)
@pytest.mark.parametrize(("held", "sent", "kept"), [
    ({"values": {"accessMode": "per_user"}, "customValues": {"accessMode": "workspace"}}, {"values": {}}, "per_user"),
    ({"accessMode": "per_user", "customValues": {"accessMode": "workspace"}}, {"accessMode": ""}, "per_user"),
    ({"values": {"accessMode": "workspace"}, "customValues": {"accessMode": "per_user"}}, {"values": {}}, "workspace"),
], ids=["values-over-custom", "flat-over-custom", "open-stays-open"])
async def test_a_save_that_names_no_mode_does_not_change_the_one_in_force(
    config: ConfigurationService, notices: AsyncMock, route: str,  # noqa: F811
    held: dict[str, Any], sent: dict[str, Any], kept: str,
) -> None:
    connector_id = await _stored(config, held)
    assert await _mode(config, connector_id) == kept
    await _save(route, config, notices, connector_id, sent)
    assert await _mode(config, connector_id) == kept
    notices.assert_not_awaited()


def test_access_mode_still_reads_no_choice_as_the_workspace() -> None:
    """Changing this fallback would remove people's access to connectors saved before the setting."""
    assert access_mode({}) == access_mode({"sync": {}}) == access_mode(None) == "workspace"
