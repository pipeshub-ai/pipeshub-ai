"""A connector's "Who can see synced pages" setting across saves: the default a new connector gets, a
save that leaves it out, and the notice when it opens to the source's workspace members."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import HTTPException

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


def _sources(config: object) -> list[dict[str, Any]]:
    """The places of a sync config that ``access_mode`` reads, in its order."""
    sync = config.get("sync") if isinstance(config, dict) else None
    if not isinstance(sync, dict):
        return []
    return [s for s in (sync, sync.get("values"), sync.get("customValues")) if isinstance(s, dict)]


def _stated(config: object) -> list[object]:
    """Every mode the sync config says, in ``access_mode``'s order."""
    return [s[ACCESS_MODE_FIELD] for s in _sources(config) if s.get(ACCESS_MODE_FIELD)]


def _refuse_unknown(config: object) -> None:
    # Only null and "" leave the mode out: the form takes an empty list or object for a value.
    given = [s[ACCESS_MODE_FIELD] for s in _sources(config) if s.get(ACCESS_MODE_FIELD) not in (None, "")]
    if any(mode not in (ACCESS_MODE_PER_USER, ACCESS_MODE_WORKSPACE) for mode in given):
        raise HTTPException(
            status_code=400,
            detail=f"{ACCESS_MODE_FIELD} must be {ACCESS_MODE_PER_USER} or {ACCESS_MODE_WORKSPACE}",
        )


def _field(metadata: object) -> dict[str, Any] | None:
    config = metadata.get("config") if isinstance(metadata, dict) else None
    sync = config.get("sync") if isinstance(config, dict) else None
    fields = sync.get("customFields") if isinstance(sync, dict) else None
    return next(
        (f for f in fields or [] if isinstance(f, dict) and f.get("name") == ACCESS_MODE_FIELD), None
    )


def _write_mode(config: dict[str, Any], mode: str) -> None:
    """Writes ``mode`` to ``sync.customValues`` and over every other copy, so no older one is read first."""
    sync = config.get("sync")
    sync = dict(sync) if isinstance(sync, dict) else {}
    values = sync.get("customValues")
    sync["customValues"] = {**(values if isinstance(values, dict) else {}), ACCESS_MODE_FIELD: mode}
    if ACCESS_MODE_FIELD in sync:
        sync[ACCESS_MODE_FIELD] = mode
    if isinstance(sync.get("values"), dict) and ACCESS_MODE_FIELD in sync["values"]:
        sync["values"] = {**sync["values"], ACCESS_MODE_FIELD: mode}
    config["sync"] = sync


def new_connector_mode(metadata: dict[str, Any], config: dict[str, Any]) -> str | None:
    """For a connector being created: the mode it starts in, written into ``config`` when the request names
    none, so it never rests on ``access_mode``'s fallback (which keeps connectors saved before the setting
    as they were). None for a connector type without the setting. An unknown mode in any copy is a 400."""
    field = _field(metadata)
    if field is None:
        return None
    _refuse_unknown(config)
    if not _stated(config):
        _write_mode(config, field.get("defaultValue") or ACCESS_MODE_PER_USER)
    return access_mode(config)


def show_unstated_mode(metadata: object, config: dict[str, Any]) -> dict[str, Any]:
    """The config to answer a read with: a type with the setting and no stored mode names the one in force.
    A form left without one fills in the field's default, and saving that would change the mode. A copy;
    nothing is stored."""
    if _field(metadata) is None or _stated(config):
        return config
    shown = dict(config)
    _write_mode(shown, ACCESS_MODE_WORKSPACE)
    return shown


def keep_access_mode(stored: object, new: dict[str, Any], sent: object) -> None:
    """Settles the mode of a save: ``new`` is ``stored`` merged with the request body ``sent``.

    A stated mode must be known (400) and replaces every copy, since ``access_mode`` reads the first one.
    A save that leaves it out keeps the stored one: ``sync.customValues`` is replaced as a whole.
    """
    _refuse_unknown(sent)
    stated = _stated(sent)
    if stated:
        _write_mode(new, stated[0])
    elif _stated(stored) and (not _stated(new) or access_mode(new) != access_mode(stored)):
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
