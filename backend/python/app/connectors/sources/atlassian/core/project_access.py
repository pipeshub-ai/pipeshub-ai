"""What a Jira sync writes to a project whose access it could not read in full."""

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.atlassian.core.read_outcome import StoredAccessReadError
from app.models.entities import RecordGroup
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import RecordVisibility

if TYPE_CHECKING:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )


async def is_back_from_trash(processor: "DataSourceEntitiesProcessor", connector_id: str, group: RecordGroup) -> bool:
    """Whether a project left the sync and is listed again: everything stored in it is in the trash. The access stored on
    it is from before it left and nothing followed it since, so it is not kept while Jira does not share the present one."""
    external_id = str(group.external_group_id)
    try:
        if await processor.get_records_in_record_group(connector_id, external_id, 1):
            return False
        return bool(await processor.get_records_in_record_group(
            connector_id, external_id, 1, visibility=RecordVisibility.DELETED))
    except Exception as e:
        raise StoredAccessReadError(f"Could not read the records of project {external_id}: {e}") from e


async def with_stored_groups(
    processor: "DataSourceEntitiesProcessor",
    connector_id: str,
    group: RecordGroup,
    permissions: list[Permission],
    *,
    fallback: Permission | None,
    own_accounts: list[tuple[str | None, set[str]]],
    keep_org_grant: bool = False,
) -> tuple[list[Permission], int]:
    """What was read of a project's access plus every group already stored on it, and how many of those were not read.

    An application role only ever grants groups, so after a refused role list any stored group may
    come from it and is kept. People, project roles and everyone else were read, removals included.

    ``fallback`` is the connected account's stand-in grant, for a project with nothing stored: here it is left out,
    and the account keeps the grant it had. ``own_accounts``: who that grant may be stored for, each with their source id
    (None: not known) and addresses in lower case. A grant read for one of them says nothing about another's.

    ``keep_org_grant``: the project still names "any logged-in user", which an earlier version stored as a grant to the
    organisation. One already stored is kept like a group; one is never added where none is stored.
    """
    external_id = str(group.external_group_id)
    collection = CollectionNames.RECORD_GROUPS.value
    try:
        stored = await processor.get_record_group_by_external_id(connector_id, external_id)
        groups = await processor.get_groups_with_permission_to_node(stored.id, collection, raise_on_error=True)
        users = await processor.get_users_with_permission_to_node(stored.id, collection, raise_on_error=True)
        org_stored = keep_org_grant and await processor.org_has_permission_to_node(stored.id, collection)
    except Exception as e:
        raise StoredAccessReadError(f"Could not read the stored access of project {external_id}: {e}") from e
    permissions = [p for p in permissions if p is not fallback]
    for account_id, emails in own_accounts:
        own_stored = next((u.email for u in users if (u.email or "").lower() in emails), None)
        if own_stored and not any(
            p.entity_type == EntityType.USER and (p.email or "").lower() in emails for p in permissions
        ):
            permissions.append(Permission(
                entity_type=EntityType.USER, email=own_stored, external_id=account_id, type=PermissionType.READ,
            ))
    read = {p.external_id for p in permissions if p.entity_type == EntityType.GROUP}
    unread = [g.source_user_group_id for g in groups if g.source_user_group_id not in read]
    kept = [Permission(entity_type=EntityType.GROUP, external_id=group_id, type=PermissionType.READ) for group_id in unread]
    if org_stored and not any(p.entity_type == EntityType.ORG for p in permissions):
        kept.append(Permission(entity_type=EntityType.ORG, external_id="all_licensed_users", type=PermissionType.READ))
    return permissions + kept, len(kept)
