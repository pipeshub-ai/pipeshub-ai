"""A deactivated user's connectors: their personal ones stop syncing, and the org's connector ids for per-user cleanup."""

from __future__ import annotations

import logging
from typing import Any

from app.config.constants.arangodb import CollectionNames, Connectors, ConnectorScopes
from app.utils.time_conversion import get_epoch_timestamp_in_ms

logger = logging.getLogger(__name__)

_APPS = CollectionNames.APPS.value
_KB = Connectors.KNOWLEDGE_BASE.value


def _key(doc: dict[str, Any]) -> str | None:
    key = doc.get("id") or doc.get("_key")
    return str(key) if key else None


async def personal_connectors_of(graph: Any, org_id: str, user_id: str) -> list[dict[str, Any]]:  # noqa: ANN401
    """The user's personal connectors, on or off; their knowledge bases are not connectors."""
    apps = await graph.get_nodes_by_filters(
        _APPS, {"orgId": org_id, "createdBy": user_id, "scope": ConnectorScopes.PERSONAL.value}, raise_on_error=True,
    )
    return [a for a in apps if a.get("type") != _KB and _key(a)]


async def org_connector_ids(graph: Any, org_id: str) -> list[str]:  # noqa: ANN401
    """Every connector of the org, knowledge bases left out."""
    apps = await graph.get_nodes_by_filters(_APPS, {"orgId": org_id}, raise_on_error=True)
    return [k for a in apps if a.get("type") != _KB and (k := _key(a))]


async def disable_personal_connectors(graph: Any, producer: Any, org_id: str, user_id: str) -> int:  # noqa: ANN401
    """One ``appDisabled`` per personal connector still on, keyed by the connector, so each stops on its own
    (``_handle_app_disabled`` writes it off and stops the sync). They stay off if the user is restored. Returns how
    many were sent; a failed send raises, so the deactivation is retried."""
    sent = 0
    for app in await personal_connectors_of(graph, org_id, user_id):
        if not app.get("isActive"):
            continue
        connector_id = _key(app)
        accepted = await producer.send_message(
            topic="entity-events",
            message={
                "eventType": "appDisabled",
                "payload": {
                    "orgId": org_id,
                    "appGroup": app.get("appGroup"),
                    "appGroupId": app.get("appGroupId"),
                    "connectorId": connector_id,
                    "apps": [str(app.get("type", "")).replace(" ", "").lower()],
                    "scope": app.get("scope"),
                },
                "timestamp": get_epoch_timestamp_in_ms(),
            },
            key=connector_id,
        )
        if accepted is False:
            raise RuntimeError(f"appDisabled for connector {connector_id} was not sent")
        sent += 1
    if sent:
        logger.info("Turned off %d personal connector(s) of a deactivated user", sent)
    return sent
