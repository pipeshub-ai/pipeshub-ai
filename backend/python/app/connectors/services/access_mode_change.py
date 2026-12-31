"""A connector's "Who can see synced pages" setting across saves: the default a new connector gets, a
save that leaves it out, and the notice when it opens to the source's workspace members."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.connectors.core.base.user_access import (
    ACCESS_MODE_FIELD,
    ACCESS_MODE_PER_USER,
    ACCESS_MODE_WORKSPACE,
    access_mode,
    is_per_user,
)
from app.services.notification.types import (
    NotificationOrigin,
    NotificationRecipientRole,
    NotificationSeverity,
    NotificationType,
)

logger = logging.getLogger(__name__)

# The settings are already saved; a slow broker must not hold the answer.
_NOTICE_TIMEOUT_S = 10.0


def _states_a_mode(config: object) -> bool:
    """Whether the sync config says a mode, read where ``access_mode`` reads it."""
    sync = config.get("sync") if isinstance(config, dict) else None
    if not isinstance(sync, dict):
        return False
    return any(
        isinstance(source, dict) and source.get(ACCESS_MODE_FIELD)
        for source in (sync, sync.get("values"), sync.get("customValues"))
    )


def _write_mode(config: dict[str, Any], mode: str) -> None:
    sync = config.get("sync")
    sync = dict(sync) if isinstance(sync, dict) else {}
    values = sync.get("customValues")
    sync["customValues"] = {**(values if isinstance(values, dict) else {}), ACCESS_MODE_FIELD: mode}
    config["sync"] = sync


def new_connector_mode(metadata: dict[str, Any], config: dict[str, Any]) -> str | None:
    """For a connector being created: the mode it starts in, written into ``config`` when the request names
    none, so it never rests on ``access_mode``'s fallback (which keeps connectors saved before the setting
    as they were). None for a connector type without the setting. ``ValueError`` for an unknown mode."""
    fields = ((metadata.get("config") or {}).get("sync") or {}).get("customFields") or []
    field = next((f for f in fields if isinstance(f, dict) and f.get("name") == ACCESS_MODE_FIELD), None)
    if field is None:
        return None
    if not _states_a_mode(config):
        _write_mode(config, field.get("defaultValue") or ACCESS_MODE_PER_USER)
    mode = access_mode(config)
    if mode not in (ACCESS_MODE_PER_USER, ACCESS_MODE_WORKSPACE):
        raise ValueError(f"{ACCESS_MODE_FIELD} must be {ACCESS_MODE_PER_USER} or {ACCESS_MODE_WORKSPACE}")
    return mode


def keep_access_mode(stored: object, new: dict[str, Any]) -> None:
    """A save that leaves the mode out keeps the stored one. ``sync.customValues`` is replaced as a whole,
    so without this it would fall back to the workspace."""
    if _states_a_mode(stored) and not _states_a_mode(new):
        _write_mode(new, access_mode(stored))


def opened_to_workspace(stored: object, new: dict[str, Any]) -> bool:
    return is_per_user(stored if isinstance(stored, dict) else None) and not is_per_user(new)


async def tell_of_workspace_access(
    container: Any,  # noqa: ANN401 - the app container
    instance: dict[str, Any],
    *,
    connector_id: str,
    actor_id: str,
    org_id: str | None,
) -> None:
    """Tells the person and the admins that synced pages are open to the source's workspace members.
    Never raises: the settings are already saved."""
    try:
        if not org_id:
            return
        source = instance.get("type") or ""
        name = instance.get("name") or source
        await asyncio.wait_for(
            container.connector_notification_service().publish_notification(
                org_id=org_id,
                origin=NotificationOrigin.CONNECTOR,
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=f"{name}: {source} workspace members can see synced pages",
                message=(
                    f"Everyone whose email matches a member of the {source} workspace will be able to search "
                    f"every page {name} syncs, including pages they can't open in {source}. To change this, "
                    f"open the connector's settings."
                ),
                redirect_link=(
                    f"workspace/connectors/{instance.get('scope') or 'team'}/"
                    f"?connectorType={source}&settingsFor={connector_id}"
                ),
                payload={"connectorId": connector_id},
                recipient_user_ids=[actor_id],
                recipient_roles=[NotificationRecipientRole.ADMIN],
            ),
            timeout=_NOTICE_TIMEOUT_S,
        )
    except Exception:
        logger.warning("Could not send the workspace access notice of connector %s", connector_id, exc_info=True)
