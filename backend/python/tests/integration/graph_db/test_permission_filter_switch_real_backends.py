"""The switch to `scopes` on a real graph store: the mode route's one write lands the mode, a new unsafe mark and the switch's marker together, so a
connector whose last pass is current is not current after the switch, and is current (and served) again only once a pass that started after the
switch has recorded the mark it read. A switch away clears the marker.

  NEO4J_IT_URI=bolt://localhost:17687 pytest tests/integration/graph_db/test_permission_filter_switch_real_backends.py -m integration
  ARANGO_IT_URL=http://localhost:18529 pytest tests/integration/graph_db/test_permission_filter_switch_real_backends.py -m integration
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.api import router as r
from app.core import org_context
from app.services.permissions.access_status import filter_state
from app.services.permissions.currency import (
    MODE_KEY,
    SWITCHED_SCOPES,
    StampCurrency,
    app_is_current,
    effective_mode,
)
from app.services.permissions.mode import ENV_ACL_FILTER_MODE, AclFilterMode
from app.services.permissions.scope_fields import (
    SCOPE_FIELDS_VERSION,
    current_scope_generation,
)
from app.services.permissions.structure_generation import UNSAFE_KEY
from app.services.vector_db.scope_backfill import BACKFILL_KEYS, DONE
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("permission-filter-switch-it")
APPS = CollectionNames.APPS.value
K = BACKFILL_KEYS


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "kh_perm_write"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    disconnect = getattr(provider, "disconnect", None)
    if disconnect is not None:
        await disconnect()


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_ACL_FILTER_MODE, "shadow")
    monkeypatch.setenv("VECTOR_DB_TYPE", "pgvector")


async def _connector(graph: object, org_id: str) -> str:
    """An app document whose last pass finished and is current (it read no unsafe mark)."""
    connector_id, now = f"slack-{uuid.uuid4().hex[:10]}", get_epoch_timestamp_in_ms()
    assert await graph.batch_upsert_nodes(
        [{"id": connector_id, "orgId": org_id, "name": "Slack", "type": Connectors.SLACK_WORKSPACE.value, "appGroup": "Slack", "scope": "team",
          "isActive": True, "createdBy": "admin", "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=APPS)
    assert await graph.update_node(connector_id, APPS, {K["state"]: DONE, K["version"]: SCOPE_FIELDS_VERSION,
                                                       K["generation"]: current_scope_generation(), K["structure_generation"]: 0})
    return connector_id


async def _switch(graph: object, org_id: str, connector_id: str, mode: str) -> int:
    """The route, as an admin of the connector calls it; how many writes it made to the app document."""
    req = MagicMock()
    req.state.user = {"userId": "admin", "orgId": org_id, "role": "admin"}
    req.app.state.connector_registry.get_connector_instance = AsyncMock(return_value={"id": connector_id})
    real, writes = graph.update_node, []

    async def counted(*args: object, **kwargs: object) -> bool:
        writes.append(args)
        return await real(*args, **kwargs)

    graph.update_node = counted
    try:
        with org_context.for_org(org_id, job="test"):
            await r.set_permission_filter(connector_id, r.PermissionFilterRequest(mode=mode), req, graph)
    finally:
        del graph.update_node
    return len(writes)


async def _app(graph: object, connector_id: str) -> dict:
    return dict(await graph.get_document(connector_id, APPS, raise_on_error=True) or {})


async def test_a_switch_to_scopes_is_one_write_and_trusts_only_a_pass_that_started_after_it(graph: object) -> None:
    org_id = uuid.uuid4().hex[:24]
    connector_id = await _connector(graph, org_id)
    try:
        currency = StampCurrency(graph)
        assert app_is_current(await _app(graph, connector_id))

        assert await _switch(graph, org_id, connector_id, "scopes") == 1
        app = await _app(graph, connector_id)
        mark = app[UNSAFE_KEY]
        assert app[MODE_KEY] == SWITCHED_SCOPES and mark
        assert effective_mode(app, AclFilterMode.SHADOW) is AclFilterMode.SCOPES
        assert not app_is_current(app)                                         # the pass from before the switch
        assert await currency.read([connector_id], default=AclFilterMode.SHADOW) == (frozenset(), frozenset())

        assert await graph.update_node(connector_id, APPS, {K["unsafe"]: None})   # a pass that read the document before the switch ends
        assert not app_is_current(await _app(graph, connector_id))
        assert await graph.update_node(connector_id, APPS, {K["unsafe"]: mark})   # one that started after it
        assert app_is_current(await _app(graph, connector_id))
        assert (await currency.read([connector_id], default=AclFilterMode.SHADOW))[0] == {connector_id}

        assert await _switch(graph, org_id, connector_id, "legacy") == 1
        app = await _app(graph, connector_id)
        assert app[MODE_KEY] == "legacy"
        assert await graph.update_node(connector_id, APPS, {MODE_KEY: "scopes"})  # an older release's route writes the mode alone
        app = await _app(graph, connector_id)
        assert app_is_current(app) and effective_mode(app, AclFilterMode.SHADOW) is AclFilterMode.LEGACY
        assert await currency.read([connector_id], default=AclFilterMode.SHADOW) == (frozenset(), frozenset())

        assert await _switch(graph, org_id, connector_id, "scopes") == 1           # switched again: a new mark, one more pass
        app = await _app(graph, connector_id)
        assert app[MODE_KEY] == SWITCHED_SCOPES and app[UNSAFE_KEY] != mark and not app_is_current(app)
    finally:
        await graph.delete_nodes([connector_id], APPS)


@pytest.mark.parametrize("away", ["legacy", "inherit"])
async def test_a_scopes_an_older_route_wrote_after_leaving_a_switch_is_not_trusted(graph: object, away: str) -> None:
    """An older release's route writes the mode alone. Leaving a switched `scopes` and coming back to it that way must not leave the earlier
    switch vouching for the return."""
    org_id = uuid.uuid4().hex[:24]
    connector_id = await _connector(graph, org_id)
    try:
        assert await _switch(graph, org_id, connector_id, "scopes") == 1
        mark = (await _app(graph, connector_id))[UNSAFE_KEY]
        assert await graph.update_node(connector_id, APPS, {K["unsafe"]: mark})   # a pass that started after the switch
        currency = StampCurrency(graph)
        assert (await currency.read([connector_id], default=AclFilterMode.SHADOW))[0] == {connector_id}
        assert await graph.update_node(connector_id, APPS, {MODE_KEY: away})
        assert await graph.update_node(connector_id, APPS, {MODE_KEY: "scopes"})
        app = await _app(graph, connector_id)
        assert app_is_current(app) and effective_mode(app, AclFilterMode.SHADOW) is AclFilterMode.LEGACY
        assert filter_state(app, AclFilterMode.SHADOW, store_serves=True)["blockers"] == ["switch_again"]
        assert await currency.read([connector_id], default=AclFilterMode.SHADOW) == (frozenset(), frozenset())
    finally:
        await graph.delete_nodes([connector_id], APPS)
