"""Who may read, change or announce "Who can see synced pages" on a Notion team connector: only an admin of its own
organisation. Someone of another organisation, a guessed id, a request that names no organisation and a person who is no
admin change nothing, are told nothing, and send no notice. One exception, for reading only: the person who created the
connector still sees its settings, without its secrets, when they are no longer an admin.

The routes, their own guard (``get_validated_connector_instance``), ConnectorRegistry and ConfigurationService are real,
on an in-memory graph and key-value store. Both organisations share one settings store here, so the routes are the only
thing between them.
"""
from __future__ import annotations

import copy
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api import router as routes
from app.connectors.core.base.user_access import access_mode, is_per_user
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from app.connectors.services.access_mode_change import tell_of_workspace_access
from app.connectors.sources.notion.connector import NotionConnector
from app.services.notification.types import NotificationRecipientRole
from tests.unit.connectors.api.test_router_create_rollback import (
    APPS,
    ORG,
    ORGS,
    USER,
    USERS,
    Graph,
    config,  # noqa: F401 - fixture
    kv,  # noqa: F401 - fixture
)

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

LOG = logging.getLogger("app.test.notion_access_mode_isolation")
OTHER_ORG, OTHER_USER, MEMBER, CREATOR = "org-2", "user-2", "member-1", "creator-1"
CID, GUESSED = "notion-of-org-1", "no-such-connector"
NAME = "Board minutes"
PATH = f"/services/connectors/{CID}/config"
STORED = {
    "auth": {"authType": "API_TOKEN", "apiToken": "t", "connectorScope": "team"},
    "sync": {"selectedStrategy": "MANUAL", "customValues": {"accessMode": "per_user"}},
    "filters": {},
}
OPEN = {"sync": {"customValues": {"accessMode": "workspace"}, "accessMode": "workspace"}}

# who asks, the connector they name, and the answers allowed
OUTSIDERS = {
    "admin-of-another-org": ({"userId": OTHER_USER, "orgId": OTHER_ORG, "role": "admin"}, CID, {404}),
    "creator-now-in-another-org": ({"userId": CREATOR, "orgId": OTHER_ORG, "role": "admin"}, CID, {404}),
    "guessed-id": ({"userId": USER, "orgId": ORG, "role": "admin"}, GUESSED, {404}),
    "empty-org": ({"userId": USER, "orgId": "", "role": "admin"}, CID, {401}),
    "no-org": ({"userId": USER, "role": "admin"}, CID, {401}),
    "no-user": ({"orgId": ORG, "role": "admin"}, CID, {401}),
    "member": ({"userId": MEMBER, "orgId": ORG, "role": "member"}, CID, {403, 404}),
    "no-role": ({"userId": MEMBER, "orgId": ORG}, CID, {403, 404}),
}
SAVES = ["config", "filters-sync", "auth"]


class TwoOrgGraph(Graph):
    """Org-1 owns the connector; org-2 is another organisation on the same store."""

    def __init__(self) -> None:
        super().__init__()
        self.nodes[ORGS][OTHER_ORG] = {"_key": OTHER_ORG}
        self.nodes[USERS].update({u: {"_key": u} for u in (OTHER_USER, MEMBER, CREATOR)})
        self.nodes[APPS][CID] = {
            "_key": CID, "name": NAME, "type": "Notion", "appGroup": "Notion", "orgId": ORG, "scope": "team",
            "createdBy": CREATOR, "authType": "API_TOKEN", "isActive": False, "isConfigured": True,
        }
        self.edges.append({"from_id": ORG, "to_id": CID})

    async def apps_in_org(self, org_id: str, app_ids: list[str]) -> set[str]:
        return {e["to_id"] for e in self.edges if e["from_id"] == org_id and e["to_id"] in app_ids}

    async def get_edges_to_node(self, node_id: str, _collection: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{**e, "_from": f"{ORGS}/{e['from_id']}"} for e in self.edges if node_id.endswith(e["to_id"])]


@pytest.fixture
def registry_class() -> type[ConnectorRegistry]:
    """An edition with its own registry runs these cases on it by overriding this fixture."""
    return ConnectorRegistry


@pytest.fixture
def graph() -> TwoOrgGraph:
    return TwoOrgGraph()


@pytest.fixture
def notices() -> AsyncMock:
    return AsyncMock(return_value=True)


@pytest.fixture
def container(notices: AsyncMock) -> MagicMock:
    made = MagicMock()
    made.logger = MagicMock(return_value=LOG)
    made.connectors_map = {}
    made.connector_notification_service = MagicMock(return_value=SimpleNamespace(publish_notification=notices))
    return made


@pytest.fixture
def registry(registry_class: type[ConnectorRegistry], graph: TwoOrgGraph) -> ConnectorRegistry:
    container = MagicMock()
    container.logger = MagicMock(return_value=LOG)
    container.config_service.return_value.get_config = AsyncMock(return_value={"allowed": True})
    made = registry_class(container)
    made._graph_provider = graph  # type: ignore[assignment]
    made._connectors["Notion"] = {
        **NotionConnector._connector_metadata, "appGroup": "Notion", "scope": ["team"], "supportedAuthTypes": ["API_TOKEN"],
    }
    return made


def _request(user: dict[str, Any], body: dict[str, Any], container: MagicMock, registry: ConnectorRegistry) -> MagicMock:
    request = MagicMock()
    request.state.user = dict(user)
    request.json = AsyncMock(return_value=copy.deepcopy(body))
    request.app.container = container
    request.app.state = SimpleNamespace(connector_registry=registry, graph_provider=registry._graph_provider)
    return request


async def _call(
    action: str, connector_id: str, user: dict[str, Any], body: dict[str, Any],
    config: ConfigurationService, container: MagicMock, registry: ConnectorRegistry,  # noqa: F811
) -> dict[str, Any] | HTTPException:
    """The route's answer, or its refusal."""
    request = _request(user, body, container, registry)
    graph: Any = registry._graph_provider
    with (
        patch.object(routes, "resolve_config_service", return_value=config),
        patch.object(routes, "check_beta_connector_access", AsyncMock(return_value=None)),
        patch.object(routes, "_store_config_action_items", AsyncMock(return_value=None)),
        patch.object(routes, "evict_cached_connector", AsyncMock(return_value=None)),
        patch.object(registry, "update_connector_instance", AsyncMock(return_value={"_key": connector_id})),
    ):
        try:
            if action == "read":
                return await routes.get_connector_instance_config(connector_id, request)
            if action == "create":
                return await routes.create_connector_instance(request, graph)
            if action == "config":
                return await routes.update_connector_instance_config(connector_id, request)
            if action == "auth":
                return await routes.update_connector_instance_auth_config(connector_id, request, graph)
            return await routes.update_connector_instance_filters_sync_config(connector_id, request, graph)
        except HTTPException as refused:
            return refused


def _body(action: str) -> dict[str, Any]:
    # The auth route takes no sync settings; sent along, they must not be stored either.
    return {**OPEN, "auth": {"apiToken": "attacker"}} if action == "auth" else OPEN


@pytest.mark.parametrize("who", OUTSIDERS)
@pytest.mark.parametrize("action", ["read", *SAVES])
async def test_an_outsider_neither_reads_nor_changes_the_setting_and_sends_no_notice(
    action: str, who: str, config: ConfigurationService, container: MagicMock,  # noqa: F811
    registry: ConnectorRegistry, notices: AsyncMock,
) -> None:
    await config.set_config(PATH, copy.deepcopy(STORED))
    user, connector_id, allowed = OUTSIDERS[who]
    answer = await _call(action, connector_id, user, _body(action), config, container, registry)
    assert isinstance(answer, HTTPException), answer
    assert answer.status_code in allowed
    assert NAME not in str(answer.detail) and "per_user" not in str(answer.detail)
    assert await config.get_config(PATH, use_cache=False) == STORED
    assert await config.get_config(f"/services/connectors/{GUESSED}/config", use_cache=False) is None
    notices.assert_not_awaited()


@pytest.mark.parametrize("action", SAVES)
async def test_a_creator_who_is_no_longer_an_admin_cannot_open_the_pages(
    action: str, config: ConfigurationService, container: MagicMock,  # noqa: F811
    registry: ConnectorRegistry, notices: AsyncMock,
) -> None:
    await config.set_config(PATH, copy.deepcopy(STORED))
    user = {"userId": CREATOR, "orgId": ORG, "role": "member"}
    answer = await _call(action, CID, user, _body(action), config, container, registry)
    assert isinstance(answer, HTTPException) and answer.status_code == 403
    assert await config.get_config(PATH, use_cache=False) == STORED
    notices.assert_not_awaited()


async def test_a_creator_who_is_no_longer_an_admin_still_sees_the_settings_without_the_secret(
    config: ConfigurationService, container: MagicMock, registry: ConnectorRegistry, notices: AsyncMock,  # noqa: F811
) -> None:
    """The registry shows a team connector to its creator as well as to admins."""
    stored = copy.deepcopy(STORED)
    stored["auth"]["apiToken"] = "secret-of-the-connector"
    await config.set_config(PATH, stored)
    user = {"userId": CREATOR, "orgId": ORG, "role": "member"}
    answer = await _call("read", CID, user, {}, config, container, registry)
    assert isinstance(answer, dict)
    assert "per_user" in str(answer) and "secret-of-the-connector" not in str(answer)
    notices.assert_not_awaited()


@pytest.mark.parametrize("asker", [OTHER_ORG, ORG])
async def test_a_connector_that_names_no_organisation_answers_only_the_one_it_is_linked_to(
    asker: str, config: ConfigurationService, container: MagicMock,  # noqa: F811
    registry: ConnectorRegistry, graph: TwoOrgGraph,
) -> None:
    """An app document written before connectors named their organisation."""
    await config.set_config(PATH, copy.deepcopy(STORED))
    del graph.nodes[APPS][CID]["orgId"]
    answer = await _call("read", CID, {"userId": USER, "orgId": asker, "role": "admin"}, {}, config, container, registry)
    if asker == ORG:
        assert isinstance(answer, dict)
    else:
        assert isinstance(answer, HTTPException) and answer.status_code == 404


@pytest.mark.parametrize("action", ["config", "filters-sync"])
async def test_the_notice_goes_to_the_organisation_of_the_person_not_one_the_request_names(
    action: str, config: ConfigurationService, container: MagicMock,  # noqa: F811
    registry: ConnectorRegistry, notices: AsyncMock,
) -> None:
    """The control: the same save by an admin of the connector's organisation works, and tells only them."""
    await config.set_config(PATH, copy.deepcopy(STORED))
    body = {**OPEN, "orgId": OTHER_ORG, "recipientUserIds": [OTHER_USER], "connectorId": "another"}
    user = {"userId": USER, "orgId": ORG, "role": "admin"}
    answer = await _call(action, CID, user, body, config, container, registry)
    assert isinstance(answer, dict), (answer.status_code, answer.detail)
    assert access_mode(await config.get_config(PATH, use_cache=False)) == "workspace"
    notices.assert_awaited_once()
    sent = notices.await_args.kwargs
    assert (sent["org_id"], sent["recipient_user_ids"], sent["recipient_roles"]) == (
        ORG, [USER], [NotificationRecipientRole.ADMIN]
    )
    assert sent["payload"] == {"connectorId": CID}
    assert NAME in sent["title"]
    assert OTHER_ORG not in str(sent) and OTHER_USER not in str(sent)


async def test_an_admin_reads_the_mode_through_the_registrys_own_schema(
    config: ConfigurationService, container: MagicMock, registry: ConnectorRegistry,  # noqa: F811
) -> None:
    """The setting is found in what the real registry answers, not only in the connector's own metadata."""
    await config.set_config(PATH, {**STORED, "sync": {"selectedStrategy": "MANUAL"}})
    answer = await _call("read", CID, {"userId": USER, "orgId": ORG, "role": "admin"}, {}, config, container, registry)
    assert isinstance(answer, dict)
    assert answer["config"]["config"]["sync"]["customValues"]["accessMode"] == "workspace"


# ---- create

CREATE = {"connectorType": "Notion", "instanceName": "New Notion", "scope": "team", "authType": "API_TOKEN"}


@pytest.mark.parametrize(("user", "status"), [
    ({"userId": MEMBER, "orgId": ORG, "role": "member"}, 403),
    ({"userId": MEMBER, "orgId": ORG}, 403),
    ({"userId": USER, "orgId": "", "role": "admin"}, 401),
    ({"userId": USER, "role": "admin"}, 401),
    ({"orgId": ORG, "role": "admin"}, 401),
], ids=["member", "no-role", "empty-org", "no-org", "no-user"])
async def test_a_create_that_is_refused_makes_nothing_and_sends_no_notice(
    user: dict[str, Any], status: int, config: ConfigurationService, container: MagicMock,  # noqa: F811
    registry: ConnectorRegistry, graph: TwoOrgGraph, notices: AsyncMock,
) -> None:
    answer = await _call("create", "", user, {**CREATE, "config": OPEN}, config, container, registry)
    assert isinstance(answer, HTTPException) and answer.status_code == status
    assert graph.created == []
    notices.assert_not_awaited()


@pytest.mark.parametrize("sent", [{}, OPEN], ids=["no-choice", "workspace"])
async def test_a_create_that_names_another_organisation_stays_in_the_persons_own(
    sent: dict[str, Any], config: ConfigurationService, container: MagicMock,  # noqa: F811
    registry: ConnectorRegistry, graph: TwoOrgGraph, notices: AsyncMock,
) -> None:
    body = {**CREATE, "config": sent, "orgId": OTHER_ORG}
    answer = await _call("create", "", {"userId": USER, "orgId": ORG, "role": "admin"}, body, config, container, registry)
    assert isinstance(answer, dict), (answer.status_code, answer.detail)
    connector_id = answer["connector"]["connectorId"]
    assert graph.nodes[APPS][connector_id]["orgId"] == ORG
    stored = await config.get_config(f"/services/connectors/{connector_id}/config", use_cache=False)
    assert is_per_user(stored) is (not sent)
    assert [c.kwargs["org_id"] for c in notices.await_args_list] == ([ORG] if sent else [])


# ---- the notice itself

@pytest.mark.parametrize("org_id", ["", None])
async def test_a_notice_without_an_organisation_is_not_sent(
    org_id: str | None, container: MagicMock, notices: AsyncMock,
) -> None:
    """Without one, "admins" would name no organisation's admins, or everyone's."""
    await tell_of_workspace_access(
        container, {"type": "Notion", "name": NAME, "scope": "team"}, connector_id=CID, actor_id=USER, org_id=org_id
    )
    notices.assert_not_awaited()
