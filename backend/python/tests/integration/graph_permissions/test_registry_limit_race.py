"""The startup sweep puts a connector's permission model right from what it read, so a limit set or cleared between that read
and its write must win: the sweep writes only while the limit is the one it read. Needs the throwaway stores of
`docker-compose.yml`."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, PermissionModel
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.registry.connector_registry import ConnectorRegistry

from .fixture_graph import _node, app
from .loaders import arango_shape, load_into_arango, load_into_neo4j

pytestmark = pytest.mark.integration

APPS = CollectionNames.APPS.value
PROCESSOR = "app.connectors.core.base.data_processor.data_source_entities_processor"
RECORD, APP_LEVEL = PermissionModel.RECORD_LEVEL.value, PermissionModel.APP_LEVEL.value


@pytest.fixture(params=["arango", "neo4j"])
def provider(request: pytest.FixtureRequest) -> object:
    return request.getfixturevalue(f"{request.param}_provider")


class _WriteAfterRead:
    """The provider, with one write landing right after the sweep reads the connectors, as a concurrent request's would."""

    def __init__(self, provider: Any, key: str, fields: dict[str, Any]) -> None:  # noqa: ANN401
        self._provider, self._key, self._fields = provider, key, fields

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._provider, name)

    async def get_all_documents(self, collection: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        docs = await self._provider.get_all_documents(collection, *args, **kwargs)
        await self._provider.update_node(self._key, APPS, self._fields)
        return docs


@pytest.mark.parametrize(("stored", "concurrent", "kept"), [
    # a connector opened to the org while it held its type's model; the limit is cleared before the sweep writes APP_LEVEL
    ({"accessLimit": "ORG", "permissionModel": RECORD}, {"accessLimit": None, "permissionModel": RECORD}, (None, RECORD)),
    # an unlimited connector holding APP_LEVEL; it is opened to the org before the sweep writes its type's model
    ({"permissionModel": APP_LEVEL}, {"accessLimit": "ORG", "permissionModel": APP_LEVEL}, ("ORG", APP_LEVEL)),
    # one limited to its creator while the limit still made it app-level: put right, the limit it read is still there
    ({"accessLimit": "CREATOR", "permissionModel": APP_LEVEL}, {"name": "renamed"}, ("CREATOR", RECORD)),
])
async def test_a_limit_set_or_cleared_after_the_sweep_read_keeps_its_model(
    provider, neo4j_settings, arango_settings, monkeypatch, stored: dict, concurrent: dict, kept: tuple,
) -> None:
    suffix = uuid.uuid4().hex[:8]
    org, key = f"org-s-{suffix}", f"drive-{suffix}"
    nodes = [_node("Organization", org, with_org=False, name="A", accountType="enterprise", isActive=True),
             app(key, key, connector="DRIVE", app_group="Test", orgId=org, createdBy=f"c-{suffix}", **stored)]
    if provider.__class__.__name__.startswith("Arango"):
        await load_into_arango(arango_settings, *arango_shape(nodes, []))
    else:
        await load_into_neo4j(neo4j_settings, nodes, [])
    container = MagicMock()
    container.logger.return_value = MagicMock()
    graph = _WriteAfterRead(provider, key, concurrent)
    container.data_store = AsyncMock(return_value=GraphDataStore(MagicMock(), graph))
    monkeypatch.setattr(f"{PROCESSOR}.notify_connector_permissions_changed", AsyncMock())
    registry = ConnectorRegistry(container)
    registry._connectors = {"DRIVE": {"config": {"permissionModel": RECORD}}}

    await registry._sync_org_with_database(graph, org)

    doc = await provider.get_document(key, APPS)
    assert (doc.get("accessLimit"), doc.get("permissionModel")) == kept
