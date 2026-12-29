import re
import uuid
from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING, Annotated, Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from app.agents.capability_sync import sync_capabilities
from app.api.middlewares.auth import (
    require_scopes,
    require_service_token,
    service_token_org,
)
from app.api.middlewares.caller_role import fetch_caller_role
from app.api.request_body import json_object, read_json_object
from app.api.routes.control_plane_directory import directory_events
from app.config.constants.arangodb import CollectionNames
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import OAuthScopes, TokenScopes
from app.config.custom_source_stores import NOT_ON_THIS_STORE, CustomSourcesNotSupported
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import (
    MissingOrgContext,
    SystemContextNotAllowed,
    current_org_id,
)
from app.harness.memory_graph import MAX_PAGE as CHAT_NODE_PAGE
from app.harness.memory_graph import ChatNode, MemoryGraph
from app.services.cache.invalidation_hooks import (
    get_permission_epochs,
    notify_connector_sync_completed,
    notify_kb_records_changed,
    notify_principals_changed,
)
from app.services.graph_db.user_email_identity import GraphUserEmailConflictError
from app.services.permissions.epochs import principal_epoch_key
from app.services.personal_instance_erasure import (
    PersonalDataRemainsError,
    erase_personal_instances,
)
from app.services.principal_lifecycle.project_access import (
    end_project_file_access,
    give_back_project_file_access,
)
from app.utils.error_class import error_text, log_failure
from app.utils.logger import create_logger
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_lookup import caller_node_ensurer, get_user_or_503
from app.utils.user_messages import PEOPLE_GONE, action_failed, not_found

if TYPE_CHECKING:
    from logging import Logger

    from app.connectors.core.base.data_store.data_store import TransactionStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_log = create_logger(__name__)
router = APIRouter(prefix="/api/v1/entity", tags=["Entity"])

MONGO_USER_GRAPH_KEY_LOOKUP_CHUNK_SIZE = 500


_GRAPH_EMAIL = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")


class UserEmailUpdateRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)

    @field_validator("email")
    @classmethod
    def require_mailbox_shape(cls, value: str) -> str:
        email = value.lower().strip()
        if not _GRAPH_EMAIL.fullmatch(email):
            raise ValueError("Invalid email")
        return email


async def get_services(request: Request) -> Dict[str, Any]:
    """Get all required services from the container"""
    container = request.app.container

    # Get services
    graph_provider = request.app.state.graph_provider
    logger = container.logger()

    return {
        "graph_provider": graph_provider,
        "logger": logger,
    }


TEAM_NAME_TAKEN = "A team with this name already exists. Choose a different name."
TEAM_NAME_REQUIRED = "Give the team a name."
ROLE_WRITE_FAILED = action_failed("update these people's roles")
TEAM_CHANGED_MEANWHILE = "Someone else changed this team at the same time. Refresh the page and try again."


def _clean_team_name(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise HTTPException(status_code=400, detail=TEAM_NAME_REQUIRED)
    return raw.strip()


async def _refuse_taken_team_name(
    graph_provider: "IGraphDBProvider",
    org_id: str,
    name: str,
    logger: "Logger",
    exclude_team_id: str | None = None,
) -> None:
    """409 when another team in the org already has this name, ignoring case.

    Best effort: two creates racing each other can both pass, since the graph
    stores have no shared unique constraint we could lean on. A lookup that
    fails lets the write through rather than blocking every team change.
    """
    try:
        clash = await graph_provider.find_team_by_name(
            org_id=org_id, name=name, exclude_team_id=exclude_team_id,
        )
    except Exception as exc:
        logger.warning("Could not check whether team name is taken: %s", error_text(exc))
        return
    if clash:
        raise HTTPException(status_code=409, detail=TEAM_NAME_TAKEN)


async def _authorize_team_change(
    graph_provider: "IGraphDBProvider",
    *,
    team_id: str,
    user_key: str,
    org_id: str | None,
    is_org_admin: bool,
    action: str,
) -> dict | None:
    """The caller's permission edge on the team, once they may change it.

    A team that is not there and a team this caller has nothing to do with get
    the same answer, so the status code cannot be used to discover which team
    ids exist. An administrator may change any team in their own org, and only
    their own: the team document is not org-scoped, so its orgId is checked.
    """
    team = await graph_provider.get_document(team_id, CollectionNames.TEAMS.value)
    permission = await graph_provider.get_edge(
        user_key,
        CollectionNames.USERS.value,
        team_id,
        CollectionNames.TEAMS.value,
        CollectionNames.PERMISSION.value
    )
    admin_of_team_org = is_org_admin and bool(team) and bool(org_id) and team.get("orgId") == org_id
    if not team or not (permission or admin_of_team_org):
        raise HTTPException(status_code=404, detail=not_found("This team"))
    if admin_of_team_org:
        return permission
    # Someone with a role on the team already knows it exists, so telling them
    # they are not the owner gives nothing away and is the honest answer.
    if permission.get("role") != "OWNER":
        raise HTTPException(status_code=403, detail=f"User does not have permission to {action} this team")
    return permission


async def _validate_owner_removal(
    graph_provider,
    team_id: str,
    user_ids_to_remove: list,
    logger,
    transaction: str | None = None,
) -> int:
    """
    Validate that taking the role from owners won't leave the team without one who is active:
    a removed or deactivated owner cannot manage it.
    Raises HTTPException if validation fails; returns how many active owners the removal takes.
    """
    if not user_ids_to_remove:
        return 0
    # The check inside the transaction repeats this decision on every attempt; the early check logs it.
    log = logger.info if transaction is None else logger.debug

    # Get owner removal info using graph provider
    validation_data = await graph_provider.get_team_owner_removal_info(
        team_id=team_id,
        user_ids=user_ids_to_remove,
        transaction=transaction,
    )

    owners_being_removed = validation_data.get("owners_being_removed", [])
    total_owner_count = validation_data.get("total_owner_count", 0)

    active_removed = len(set(owners_being_removed) - set(validation_data.get("inactive_owners", [])))
    if owners_being_removed:
        remaining_owners = total_owner_count - active_removed
        if remaining_owners < 1:
            raise HTTPException(
                status_code=400,
                detail="Cannot remove all owners from the team. At least one owner must remain."
            )
        log(f"Taking {len(owners_being_removed)} Owner(s) from team {team_id} (remaining owners: {remaining_owners})")
    return active_removed


async def _validate_and_filter_owner_updates(
    graph_provider,
    team_id: str,
    valid_user_roles: list,
    logger,
    *,
    removing: Collection[str] = (),
    lowered: Collection[str] = (),
    owners_removed: int = 0,
    transaction: str | None = None,
) -> tuple[list, int]:
    """
    Validate owner role updates and filter out unchanged owners.
    Returns (filtered_updates, total_owner_count).
    Raises HTTPException if validation fails.
    """
    log = logger.info if transaction is None else logger.debug  # as in _validate_owner_removal
    # Get team info, current permissions, and owner count using graph provider
    user_ids_to_check = [ur.get("userId") for ur in valid_user_roles]
    result_data = await graph_provider.get_team_permissions_and_owner_count(
        team_id=team_id,
        user_ids=user_ids_to_check,
        transaction=transaction,
    )

    if not result_data or not result_data.get("team"):
        raise HTTPException(status_code=404, detail="Team not found")

    # Judged as the team will be once this request's removals are made: a removed person has no role left to change.
    current_permissions = {
        user_id: role for user_id, role in result_data.get("permissions", {}).items() if user_id not in removing
    }
    total_owner_count = result_data.get("owner_count", 0) - owners_removed

    # Filter out unchanged Owners and validate
    filtered_updates = []
    owners_being_updated = []

    for user_role in valid_user_roles:
        user_id = user_role.get("userId")
        new_role = user_role.get("role")
        current_role = current_permissions.get(user_id)

        # Skip unchanged Owners (no-op)
        if current_role == 'OWNER' and new_role == 'OWNER':
            continue

        # Track Owners being updated
        if current_role == 'OWNER':
            owners_being_updated.append(user_id)

        filtered_updates.append(user_role)

    # Early exit if no updates needed
    if not filtered_updates:
        log("No user role updates needed (all Owners unchanged)")
        return [], total_owner_count

    # Bulk Operation Prevention: Cannot perform bulk operations on Owner permissions
    if len(filtered_updates) > 1 and owners_being_updated:
        raise HTTPException(
            status_code=400,
            detail="Cannot perform bulk operations on Owner permissions. Please update Owners one at a time."
        )

    # Single Owner Update Validation
    if len(owners_being_updated) == 1 and len(filtered_updates) == 1:
        owner_user_id = owners_being_updated[0]
        owner_update = filtered_updates[0]  # Only one item, so direct access
        if owner_update.get("role") != "OWNER":
            # Owner is being downgraded - check minimum requirement using already fetched count
            # An owner in ``lowered`` is in ``owners_removed`` already.
            counted = owner_user_id not in lowered and owner_user_id not in result_data.get("inactive_owners", [])
            remaining_owners = total_owner_count - (1 if counted else 0)
            if remaining_owners < 1:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot remove all owners from the team. At least one owner must remain."
                )
            log(f"Downgrading Owner {owner_user_id} to {owner_update.get('role')} on team {team_id} (remaining owners: {remaining_owners})")

    return filtered_updates, total_owner_count


async def _owner_rules_allow(
    graph_provider: "IGraphDBProvider",
    team_id: str,
    remove_keys: list,
    valid_user_roles: list,
    logger: "Logger",
    transaction: str | None = None,
    *,
    lowered: Collection[str] = (),
) -> list:
    """The role changes to write, once removing these people and making these changes still leaves the team an active owner.
    ``lowered`` are the people added with a role below OWNER: one who owns the team already loses that role.
    Raises the owner rules' 400s (and 404 for a team that is gone)."""
    owners_removed = await _validate_owner_removal(graph_provider, team_id, [*remove_keys, *lowered], logger, transaction)
    if not valid_user_roles:
        return []
    role_changes, _ = await _validate_and_filter_owner_updates(
        graph_provider, team_id, valid_user_roles, logger,
        removing=set(remove_keys), lowered=lowered, owners_removed=owners_removed, transaction=transaction,
    )
    return role_changes


async def _principals_changed(user_ids: Iterable[str] = ()) -> None:
    """Move the viewer-scope version after a team write, and the permission epoch of each person whose teams it
    changed (`user_ids`, their user ids), so a reader check stored before it is not used after it. Runs in `finally`,
    so it must not raise: with no org bound (`current_org_id` asserts one) the global counter moves, which is wider
    and therefore safe."""
    try:
        org_id: str | None = current_org_id()
    except (MissingOrgContext, SystemContextNotAllowed, AssertionError):
        org_id = None
    await notify_principals_changed(org_id, user_ids=[u for u in user_ids if isinstance(u, str) and u])


# A team's members are read this many at a time before it is deleted, to move each one's permission epoch.
def _member_key(edge: Mapping[str, object]) -> str | None:
    """The graph key of the user a permission edge comes from. ArangoDB names an end ``_from: "users/<key>"``, Neo4j
    ``from_collection`` and ``from_id``; PostgreSQL gives both."""
    users = CollectionNames.USERS.value
    if edge.get("from_id"):
        return str(edge["from_id"]) if edge.get("from_collection") == users else None
    collection, _, key = str(edge.get("_from") or "").partition("/")
    return key if collection == users and key else None


async def _team_member_user_ids(graph_provider: "IGraphDBProvider", team_id: str) -> list[str]:
    """The user ids of a team's members: the users with a permission edge into it, service accounts included.

    Raising: members who could not be read are not none. Taken for none, their epochs would not move when the team
    goes, and each would go on reading what it gave them until the verdicts stored before lapse."""
    edges = await graph_provider.get_edges_to_node(
        f"{CollectionNames.TEAMS.value}/{team_id}", CollectionNames.PERMISSION.value, raise_on_error=True,
    )
    keys = sorted({key for edge in edges or [] if (key := _member_key(edge))})
    if not keys:
        return []
    users = await graph_provider.get_nodes_by_field_in(
        CollectionNames.USERS.value, "id", keys, ["id", "userId"], raise_on_error=True,
    )
    return sorted({str(u["userId"]) for u in users or [] if isinstance(u, dict) and u.get("userId")})


@router.post("/team", dependencies=[Depends(require_scopes(OAuthScopes.TEAM_WRITE))])
async def create_team(request: Request) -> JSONResponse:
    """Create a team"""
    services = await get_services(request)
    graph_provider = services["graph_provider"]
    logger = services["logger"]

    body_dict = json_object(await request.body())

    user_info = {
        "userId": request.state.user.get("userId"),
        "orgId": request.state.user.get("orgId"),
    }
    user = await get_user_or_503(graph_provider, user_info.get("userId"))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    team_name = _clean_team_name(body_dict.get("name"))
    await _refuse_taken_team_name(graph_provider, current_org_id(), team_name, logger)
    # Generate a unique key for the team
    team_key = str(uuid.uuid4())

    team_body = {
        "_key": team_key,
        "name": team_name,
        "description": body_dict.get("description"),
        "createdBy": user['_key'],
        "orgId": user_info.get("orgId"),
        "createdAtTimestamp": get_epoch_timestamp_in_ms(),
        "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
    }

    # Support both new format (userRoles) and legacy format (userIds + role)
    user_roles = body_dict.get("userRoles", [])  # Array of {userId, role}
    if not user_roles and body_dict.get("userIds"):
        # Legacy format: single role for all users
        role = body_dict.get("role", "READER")
        user_roles = [{"userId": uid, "role": role} for uid in body_dict.get("userIds", [])]

    user_team_edges = []
    creator_key = user['_key']
    creator_mongo_id = user_info.get("userId")

    # First, ensure creator always gets OWNER role
    creator_permission = {
        "from_id": creator_key,
        "from_collection": CollectionNames.USERS.value,
        "to_id": team_key,
        "to_collection": CollectionNames.TEAMS.value,
        "type": "USER",
        "role": "OWNER",
        "createdAtTimestamp": get_epoch_timestamp_in_ms(),
        "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
    }
    user_team_edges.append(creator_permission)

    member_mongo_ids = [
        user_role.get("userId")
        for user_role in user_roles
        if user_role.get("userId") and user_role.get("userId") != creator_mongo_id
    ]
    mongo_to_key: dict[str, str] = {}
    if member_mongo_ids:
        try:
            mongo_to_key = await graph_provider.get_graph_user_keys_by_mongo_user_ids(
                member_mongo_ids,
                org_id=user_info.get("orgId"),
                chunk_size=MONGO_USER_GRAPH_KEY_LOOKUP_CHUNK_SIZE,
            )
        except ValueError as exc:
            # the provider names the missing ids; people only need to know who to remove
            logger.warning("Team member lookup failed: %s", error_text(exc))
            raise HTTPException(status_code=400, detail=PEOPLE_GONE) from exc

    for user_role in user_roles:
        mongo_id = user_role.get("userId")
        role = user_role.get("role", "READER")
        if not mongo_id or mongo_id == creator_mongo_id:
            continue
        user_team_edges.append({
            "from_id": mongo_to_key[mongo_id],
            "from_collection": CollectionNames.USERS.value,
            "to_id": team_key,
            "to_collection": CollectionNames.TEAMS.value,
            "type": "USER",
            "role": role,
            "createdAtTimestamp": get_epoch_timestamp_in_ms(),
            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
        })
    # Counts only, as update_team: the body holds the team's name, its description and people's ids.
    logger.info("Creating team %s with %d members", team_key, len(user_team_edges))

    async def write_team(tx_store: "TransactionStore") -> None:
        if not await tx_store.batch_upsert_nodes([team_body], CollectionNames.TEAMS.value):
            raise RuntimeError("Failed to create team")
        if not await tx_store.batch_create_edges(user_team_edges, CollectionNames.PERMISSION.value):
            raise RuntimeError("Failed to create creator permissions")

    # The edges lock the creator's and every member's user node, so two creates can
    # collide. explicit: a failure leaves no team behind on Neo4j either. Every write
    # is keyed by team_key, so the re-run also completes the same team where the node
    # committed on its own (NEO4J_CREATE_TRANSACTIONS=false).
    try:
        await GraphDataStore(logger, graph_provider).execute_idempotent_in_transaction(write_team, explicit=True)
    except Exception as e:
        logger.error(f"Error in create_team: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("create this team")) from e
    finally:
        # Membership edges decide what people can read; the viewer-scope cache version moves with them.
        await _principals_changed([creator_mongo_id, *member_mongo_ids])
    logger.info("Team %s created", team_key)

    # The team is committed by now. The providers answer None to a failed read, and
    # any error response makes the dashboard say "try again", which would create
    # the team a second time; so a failed read-back answers with the team as written.
    try:
        team_with_users = await graph_provider.get_team_with_users(
            team_id=team_key, org_id=user_info.get("orgId"), user_key=user['_key'],
        )
    except Exception as e:
        logger.error(f"Team {team_key} was created but could not be read back: {error_text(e)}", exc_info=True)
        team_with_users = None
    if not team_with_users:
        logger.warning(f"Team {team_key} was created but could not be read back; answering with what was written")
        members = [
            {"id": edge["from_id"], "role": edge["role"], "joinedAt": edge["createdAtTimestamp"],
             "isOwner": edge["role"] == "OWNER"}
            for edge in user_team_edges
        ]
        team_with_users = {
            "id": team_key,
            "name": team_body["name"],
            "description": team_body["description"],
            "createdBy": team_body["createdBy"],
            "orgId": team_body["orgId"],
            "createdAtTimestamp": team_body["createdAtTimestamp"],
            "updatedAtTimestamp": team_body["updatedAtTimestamp"],
            "members": members,
            "memberCount": len(members),
            "canEdit": True,
            "canDelete": True,
            "canManageMembers": True,
        }

    await directory_events(request).team_membership_changed(
        current_org_id(), team_key, [creator_mongo_id, *member_mongo_ids]
    )
    return JSONResponse(
        status_code=200,
        content={
            "status": "success",
            "message": "Team created successfully",
            "data": team_with_users
        }
    )

# Node also calls this to check a team exists when it is added to a project (project:write).
@router.get("/team/{team_id}", dependencies=[Depends(require_scopes(OAuthScopes.TEAM_READ, OAuthScopes.PROJECT_WRITE))])
async def get_team(request: Request, team_id: str) -> JSONResponse:
    """Get a specific team with its users and permissions"""
    services = await get_services(request)
    graph_provider = services["graph_provider"]
    logger = services["logger"]

    user_info = {
        "userId": request.state.user.get("userId"),
        "orgId": request.state.user.get("orgId"),
    }
    user = await get_user_or_503(graph_provider, user_info.get("userId"))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        is_org_admin = await _caller_is_an_administrator(request)
        # Same answer for a team that is not there and one the caller is not
        # in, so team ids cannot be probed. The lookup below is org-scoped,
        # which is what bounds an administrator to their own org.
        if not is_org_admin and not await _caller_is_in_team(graph_provider, user['_key'], team_id):
            raise HTTPException(status_code=404, detail=not_found("This team"))
        result = await graph_provider.get_team_with_users(
            team_id=team_id, org_id=user_info.get("orgId"), user_key=user['_key'],
            include_service_accounts=is_org_admin,
            is_org_admin=is_org_admin,
        )
        if not result:
            raise HTTPException(status_code=404, detail=not_found("This team"))

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Team fetched successfully",
                "team": result
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in get_team: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch team")

@router.put("/team/{team_id}", dependencies=[Depends(require_scopes(OAuthScopes.TEAM_WRITE))])
async def update_team(request: Request, team_id: str) -> JSONResponse:
    """Update a team - OWNER role or org admin. Supports updating name, description, and managing members"""
    services = await get_services(request)
    graph_provider = services["graph_provider"]
    logger = services["logger"]

    user_info = {
        "userId": request.state.user.get("userId"),
        "orgId": request.state.user.get("orgId"),
    }
    user = await get_user_or_503(graph_provider, user_info.get("userId"))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    org_id = current_org_id()
    is_org_admin = await _caller_is_an_administrator(request)
    permission = await _authorize_team_change(
        graph_provider,
        team_id=team_id,
        user_key=user['_key'],
        org_id=org_id,
        is_org_admin=is_org_admin,
        action="update",
    )

    body_dict = json_object(await request.body())

    # Filter out None values to avoid overwriting with null
    updates = {
        "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
    }

    if body_dict.get("name") is not None:
        team_name = _clean_team_name(body_dict.get("name"))
        await _refuse_taken_team_name(graph_provider, org_id, team_name, logger, exclude_team_id=team_id)
        updates["name"] = team_name
    if body_dict.get("description") is not None:
        updates["description"] = body_dict.get("description")

    members_written = False       # the version moves only when a membership write was attempted
    changed_people: set[str] = set()
    try:
        # Handle member additions and removals (Mongo userId on wire; resolve once)
        add_user_roles = body_dict.get("addUserRoles", [])  # Array of {userId, role}
        remove_user_mongo_ids = [
            mid for mid in body_dict.get("removeUserIds", []) if mid
        ]
        update_user_roles = body_dict.get("updateUserRoles", [])  # Array of {userId, role}
        # Support legacy format for backward compatibility
        if not add_user_roles and body_dict.get("addUserIds"):
            default_role = body_dict.get("role", "READER")
            add_user_roles = [{"userId": uid, "role": default_role} for uid in body_dict.get("addUserIds", [])]
        # Counts only: the body holds the team's name, its description and people's ids.
        logger.info(
            "Updating team %s: rename=%s, adding %d, removing %d, changing %d roles", team_id, "name" in updates,
            len(add_user_roles), len(remove_user_mongo_ids), len(update_user_roles),
        )

        unique_mongo_ids: set[str] = set()
        unique_mongo_ids.update(remove_user_mongo_ids)
        for user_role in update_user_roles:
            mongo_id = user_role.get("userId")
            if mongo_id:
                unique_mongo_ids.add(mongo_id)
        for user_role in add_user_roles:
            mongo_id = user_role.get("userId")
            if mongo_id:
                unique_mongo_ids.add(mongo_id)
        changed_people = unique_mongo_ids

        mongo_to_key: dict[str, str] = {}
        if unique_mongo_ids:
            try:
                mongo_to_key = await graph_provider.get_graph_user_keys_by_mongo_user_ids(
                    list(unique_mongo_ids),
                    org_id=user_info.get("orgId"),
                    chunk_size=MONGO_USER_GRAPH_KEY_LOOKUP_CHUNK_SIZE,
                )
            except ValueError as exc:
                logger.warning("Team member lookup failed: %s", error_text(exc))
                raise HTTPException(status_code=400, detail=PEOPLE_GONE) from exc

        # Every check runs before the first write, so a refused request changes nothing.
        remove_graph_keys = [mongo_to_key[mid] for mid in remove_user_mongo_ids]
        valid_user_roles = [
            {
                "userId": mongo_to_key[user_role.get("userId")],
                "role": user_role.get("role"),
            }
            for user_role in update_user_roles
            if user_role.get("userId") and user_role.get("role")
        ]
        if update_user_roles and not valid_user_roles:
            logger.warning("No valid user roles to update")
        # Add users if specified, skipping the caller's own edge so their role is
        # kept; an administrator who is not yet in the team has none to keep.
        caller_mongo_id = user_info.get("userId")
        user_team_edges = []
        for user_role in add_user_roles:
            mongo_id = user_role.get("userId")
            role = user_role.get("role", "READER")
            if not mongo_id or (mongo_id == caller_mongo_id and permission):
                continue
            user_team_edges.append({
                "from_id": mongo_to_key[mongo_id],
                "from_collection": CollectionNames.USERS.value,
                "to_id": team_id,
                "to_collection": CollectionNames.TEAMS.value,
                "type": "USER",
                "role": role,
                "createdAtTimestamp": get_epoch_timestamp_in_ms(),
                "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
            })
        lowered = [str(edge["from_id"]) for edge in user_team_edges if edge["role"] != "OWNER"]
        await _owner_rules_allow(graph_provider, team_id, remove_graph_keys, valid_user_roles, logger, lowered=lowered)

        applied: list[str] = []       # logged once the transaction commits, not for an attempt it rolls back

        async def write_update(tx_store: "TransactionStore") -> None:
            nonlocal members_written
            applied.clear()
            txn = tx_store.txn
            # The team node first: every team edit writes it before anything else, so its write lock (Neo4j, PostgreSQL)
            # or write conflict (ArangoDB) fences the owner rules below against another edit of the same team.
            if not await graph_provider.update_node(team_id, CollectionNames.TEAMS.value, updates, transaction=txn):
                raise HTTPException(status_code=404, detail="Team not found")
            # Judged again on what this attempt commits against: a re-run must not replay a decision another edit has since made wrong.
            role_changes = await _owner_rules_allow(
                graph_provider, team_id, remove_graph_keys, valid_user_roles, logger, txn, lowered=lowered,
            )
            if remove_graph_keys:
                members_written = True
                deleted_list = await graph_provider.delete_team_member_edges(
                    team_id=team_id, user_ids=remove_graph_keys, transaction=txn,
                )
                if deleted_list:
                    applied.append(f"Removed {len(deleted_list)} users from team {team_id}")
            if role_changes:
                members_written = True
                try:
                    updated_permissions = await graph_provider.batch_update_team_member_roles(
                        team_id=team_id,
                        user_roles=role_changes,
                        timestamp=get_epoch_timestamp_in_ms(),
                        transaction=txn,
                    )
                except Exception as e:
                    if graph_provider.is_write_conflict(e):
                        raise  # the transaction's owner runs the whole block again
                    raise HTTPException(status_code=500, detail=ROLE_WRITE_FAILED) from e
                applied.append(f"Updated {len(updated_permissions)} user roles in batch")
            if user_team_edges:
                members_written = True
                # through the store: a team membership is a grant the reaper counts, written under the org's lock (and its members'
                # flagged memberships kept), as create_team writes it
                if await tx_store.batch_create_edges(user_team_edges, CollectionNames.PERMISSION.value):
                    applied.append(f"Added {len(user_team_edges)} users to team {team_id}")

        # One unit: a write that fails partway leaves the team as it was. Each write is keyed by the
        # team and the person, so a re-run after a write conflict ends in the same change.
        # shortcut: NEO4J_CREATE_TRANSACTIONS=false commits each write alone, so a failed one keeps the earlier ones; upgrade if that mode is run on purpose.
        try:
            await GraphDataStore(logger, graph_provider).execute_idempotent_in_transaction(write_update, explicit=True)
        except HTTPException:
            raise
        except Exception as e:
            # The transaction already logged the failure when it rolled back. A write that kept colliding with
            # another edit of the team is a 409 the person can retry, as Node answers its own exhausted writes; the
            # code tells Node's audit it is not the 409 of a taken name.
            if graph_provider.is_write_conflict(e):
                raise HTTPException(
                    status_code=409, detail={"reasonCode": "team_changed_meanwhile", "message": TEAM_CHANGED_MEANWHILE},
                ) from e
            raise HTTPException(status_code=500, detail="Failed to update team") from e
        for line in applied:
            logger.info(line)

        if unique_mongo_ids:
            await directory_events(request).team_membership_changed(current_org_id(), team_id, sorted(unique_mongo_ids))

        # Return updated team with users
        updated_team = await graph_provider.get_team_with_users(
            team_id=team_id, org_id=user_info.get("orgId"), user_key=user['_key'],
            is_org_admin=is_org_admin,
        )

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Team updated successfully",
                "team": updated_team
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in update_team: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update team")
    finally:
        # Members may have been added, removed or re-roled before an error: move the version either way.
        if members_written:
            await _principals_changed(changed_people)

@router.delete("/team/{team_id}", dependencies=[Depends(require_scopes(OAuthScopes.TEAM_WRITE))])
async def delete_team(request: Request, team_id: str) -> JSONResponse:
    """Delete a team and all its permissions - requires OWNER role or org admin"""
    services = await get_services(request)
    graph_provider = services["graph_provider"]
    logger = services["logger"]

    user_info = {
        "userId": request.state.user.get("userId"),
        "orgId": request.state.user.get("orgId"),
    }
    user = await get_user_or_503(graph_provider, user_info.get("userId"))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    org_id = user_info.get("orgId")
    if org_id and team_id == f"all_{org_id}":
        raise HTTPException(status_code=403, detail="The default All team cannot be deleted")

    # Deleting twice is a plain "not found" rather than an apparent permissions
    # failure: deleting a team removes its permission edges with it.
    await _authorize_team_change(
        graph_provider,
        team_id=team_id,
        user_key=user['_key'],
        org_id=org_id,
        is_org_admin=await _caller_is_an_administrator(request),
        action="delete",
    )

    logger.info(f"Deleting team: {team_id}")
    members: list[str] = []
    try:
        # Read before the edges go: each member loses what the team gave them.
        members = await _team_member_user_ids(graph_provider, team_id)
        await graph_provider.delete_all_team_permissions(team_id=team_id)
        # On ArangoDB a plain node delete leaves the team's own grants (team -> record, app,
        # agent) behind, so its edges are removed with it.
        await graph_provider.delete_nodes_and_edges([team_id], CollectionNames.TEAMS.value)
        # No member list: Node drops every cached membership that lists the team.
        await directory_events(request).team_membership_changed(org_id, team_id, [])

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Team deleted successfully",
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in delete_team: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete team")
    finally:
        await _principals_changed(members)

# Node calls this for the caller's own team ids while checking project, conversation and agent access.
@router.get("/user/teams", dependencies=[Depends(require_scopes(
    OAuthScopes.TEAM_READ,
    OAuthScopes.PROJECT_READ,
    OAuthScopes.PROJECT_WRITE,
    OAuthScopes.PROJECT_DELETE,
    OAuthScopes.CONVERSATION_READ,
    OAuthScopes.CONVERSATION_WRITE,
    OAuthScopes.CONVERSATION_CHAT,
    OAuthScopes.AGENT_READ,
    OAuthScopes.AGENT_WRITE,
    OAuthScopes.AGENT_EXECUTE,
))])
async def get_user_teams(
    request: Request,
    search: Optional[str] = Query(None, description="Search teams by name"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(100, ge=1, le=100, description="Number of items per page"),
    created_by: Optional[str] = Query(None, description="Filter by creator Mongo userId"),
    created_after: Optional[int] = Query(None, description="Filter teams created after this timestamp (ms)"),
    created_before: Optional[int] = Query(None, description="Filter teams created before this timestamp (ms)"),
    *,
    members_only: bool = Query(False, alias="membersOnly", description="Only the teams the caller is in, even for an administrator"),
) -> JSONResponse:
    """The teams the current user is a member of; every team in the org for an administrator"""
    services = await get_services(request)
    graph_provider = services["graph_provider"]
    logger = services["logger"]

    user_info = {
        "userId": request.state.user.get("userId"),
        "orgId": request.state.user.get("orgId"),
    }

    user = await get_user_or_503(graph_provider, user_info.get("userId"))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        graph_created_by = created_by
        if created_by:
            creator_user = await get_user_or_503(graph_provider, created_by)
            org_id = user_info.get("orgId")
            creator_org = creator_user.get("orgId") if creator_user else None
            if (
                not creator_user
                or (org_id and creator_org and creator_org != org_id)
            ):
                raise HTTPException(
                    status_code=400,
                    detail=not_found("This person"),
                )
            graph_created_by = creator_user["_key"]

        # An administrator manages every team in the org, so sees them all;
        # anyone else sees the teams they are in. Node's access checks (project,
        # conversation, agent) ask for membersOnly, and a token without team:read is only
        # here for those checks: both get the teams the caller is in, whatever their role.
        caller = request.state.user
        membership_only = members_only or (
            caller.get("isOAuth", False) and OAuthScopes.TEAM_READ.value not in caller.get("oauthScopes", [])
        )
        is_org_admin = not membership_only and await _caller_is_an_administrator(request)
        result_list, total_count = await graph_provider.get_user_teams(
            user_key=user['_key'],
            search=search,
            page=page,
            limit=limit,
            created_by=graph_created_by,
            created_after=created_after,
            created_before=created_before,
            include_service_accounts=is_org_admin,
            org_id=current_org_id(),
            is_org_admin=is_org_admin,
        )

        if not result_list:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "No teams found",
                    "teams": [],
                    "pagination": {
                        "page": page,
                        "limit": limit,
                        "total": total_count,
                        "pages": 0
                    }
                }
            )

        # Calculate total pages
        total_pages = (total_count + limit - 1) // limit

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "User teams fetched successfully",
                "teams": result_list,
                "pagination": {
                    "page": page,
                    "limit": limit,
                    "total": total_count,
                    "pages": total_pages,
                    "hasNext": page < total_pages,
                    "hasPrev": page > 1
                }
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in get_user_teams: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch user teams")

async def _caller_is_an_administrator(request: Request) -> bool:
    """The live role Node reports for the request's own credentials.

    An unconfirmed role reads as "not an administrator". Everywhere this is
    used it only narrows what comes back, so that is the safe answer and the
    request still works — including when the configuration service cannot be
    reached at all, which must not turn a listing into an error.
    """
    try:
        config_service = request.app.container.config_service()
        return (await fetch_caller_role(request, config_service)).is_admin
    except Exception:
        _log.warning("Could not read the caller's role; answering as a member")
        return False


async def _caller_is_in_team(graph_provider: "IGraphDBProvider", user_key: str, team_id: str) -> bool:
    permission = await graph_provider.get_edge(
        user_key,
        CollectionNames.USERS.value,
        team_id,
        CollectionNames.TEAMS.value,
        CollectionNames.PERMISSION.value
    )
    return bool(permission)


async def _may_list_service_accounts(request: Request, *, asked: bool) -> bool:
    """Whether this listing should include machine identities.

    Each row carries the `userId` an agent stores when it is bound to a service
    account, so this is the same question the people list answers
    (`users.controller.ts` `getAllUsers`): only an administrator, and only when
    the caller asks. The role is the live one Node reports for the caller's own
    credentials; an unconfirmed role counts as "not an administrator", which is
    the safe answer here because it only narrows what comes back.
    """
    if not asked:
        return False
    return await _caller_is_an_administrator(request)


# Node's GET /users/graph/list (user:read) is served from here.
@router.get("/user/list", dependencies=[Depends(require_scopes(OAuthScopes.TEAM_READ, OAuthScopes.USER_READ))])
async def get_users(
    request: Request,
    search: Optional[str] = Query(None, description="Search users by name or email"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(100, ge=1, le=100, description="Number of items per page"),
    includeServiceAccounts: Optional[str] = Query(
        None, description="Administrators only: 'true' also lists service accounts",
    ),
) -> JSONResponse:
    """Get all users in the current user's organization with pagination and search"""
    services = await get_services(request)
    graph_provider = services["graph_provider"]
    logger = services["logger"]

    user_info = {
        "userId": request.state.user.get("userId"),
        "orgId": request.state.user.get("orgId"),
    }

    try:
        # Compared to the exact string, as the gateway's own flag is: a query
        # value can arrive as a list, and only "true" opts in.
        include_service_accounts = await _may_list_service_accounts(
            request, asked=includeServiceAccounts == "true",
        )
        # Use interface method to get organization users
        result_list, total_count = await graph_provider.get_organization_users(
            org_id=user_info.get("orgId"),
            search=search,
            page=page,
            limit=limit,
            include_service_accounts=include_service_accounts,
        )
        if not result_list:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "No users found",
                    "users": [],
                    "pagination": {
                        "page": page,
                        "limit": limit,
                        "total": total_count,
                        "pages": 0
                    }
                }
            )

        # Calculate total pages
        total_pages = (total_count + limit - 1) // limit

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Users fetched successfully",
                "users": result_list,
                "pagination": {
                    "page": page,
                    "limit": limit,
                    "total": total_count,
                    "pages": total_pages,
                    "hasNext": page < total_pages,
                    "hasPrev": page > 1
                }
            }
        )
    except Exception as e:
        logger.error(f"Error in get_users: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch users")

@router.get("/team/{team_id}/users", dependencies=[Depends(require_scopes(OAuthScopes.TEAM_READ))])
async def get_team_users(
    request: Request,
    team_id: str,
    search: Optional[str] = Query(None, description="Search members by name or email"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(100, ge=1, le=100, description="Number of members per page")
) -> JSONResponse:
    """Get all users in a specific team - requires MEMBER role"""
    services = await get_services(request)
    graph_provider = services["graph_provider"]
    logger = services["logger"]

    user_info = {
        "userId": request.state.user.get("userId"),
        "orgId": request.state.user.get("orgId"),
    }

    user = await get_user_or_503(graph_provider, user_info.get("userId"))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        is_org_admin = await _caller_is_an_administrator(request)
        if not is_org_admin and not await _caller_is_in_team(graph_provider, user['_key'], team_id):
            raise HTTPException(status_code=404, detail=not_found("This team"))
        result = await graph_provider.get_team_users(
            team_id=team_id,
            org_id=user_info.get("orgId"),
            user_key=user['_key'],
            search=search,
            page=page,
            limit=limit,
            include_service_accounts=is_org_admin,
        )

        if not result:
            raise HTTPException(status_code=404, detail=not_found("This team"))

        total_count = result.get("memberCount", 0)
        total_pages = (total_count + limit - 1) // limit if total_count > 0 else 0

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Team users fetched successfully",
                "team": result,
                "pagination": {
                    "page": page,
                    "limit": limit,
                    "totalCount": total_count,
                    "totalPages": total_pages,
                    "hasNextPage": page < total_pages,
                    "hasPrevPage": page > 1
                }
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in get_team_users: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch team users")


@router.post("/internal/user-node")
async def ensure_user_node_internal(
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.USER_NODE_ENSURE)),
) -> JSONResponse:
    """Write a brand-new caller's graph user for the query service, before its userAdded event arrives here.

    Only for the user and org the service token names (the query service sends its request's verified caller); the
    data is Node's live records of exactly that user and org, so a deleted, disabled or other-org account writes
    nothing.
    """
    org_id, user_id = service_token_org(claims), claims.get("userId")
    if not user_id:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="This route needs a user-bound token")
    ensure = caller_node_ensurer()
    if ensure is None:
        raise HTTPException(status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail="Not ready yet")
    return JSONResponse(status_code=200, content={"written": await ensure(org_id, str(user_id))})


@router.patch(
    "/user/email",
    dependencies=[Depends(require_service_token(TokenScopes.ENTITY_USER_WRITE))],
)
async def update_user_email(
    request: Request,
    body: UserEmailUpdateRequest,
) -> JSONResponse:
    """Set the graph user's email after Mongo has already accepted a verified change."""
    services = await get_services(request)
    graph_provider = services["graph_provider"]
    logger = services["logger"]

    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    email = body.email
    if not user_id or not org_id:
        raise HTTPException(status_code=400, detail="userId and orgId are required")

    try:
        result = await graph_provider.apply_verified_user_email(user_id, org_id, email)
        if not result:
            raise HTTPException(status_code=404, detail="User not found")
        logger.info("Updated graph email for userId %s", user_id)
        for connector_id in result.get("connectorIds", []):
            await notify_connector_sync_completed(connector_id, org_id)
        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "email": result.get("email", email),
                "mergedStubKeys": result.get("mergedStubKeys", []),
            },
        )
    except HTTPException:
        raise
    except CustomSourcesNotSupported as e:
        raise HTTPException(status_code=409, detail=f"{NOT_ON_THIS_STORE} Delete the custom source, then open the link again.") from e
    except GraphUserEmailConflictError as e:
        logger.warning(
            "Graph email conflict for userId %s: %s",
            user_id,
            error_text(e),
        )
        raise HTTPException(
            status_code=409,
            detail="Email already belongs to another login user in the graph",
        ) from e
    except Exception as e:
        logger.error(f"Error updating graph user email: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update user email")


class PushDoorCloseRequest(BaseModel):
    """The accounts about to be switched on again, of the token's org."""

    model_config = ConfigDict(extra="forbid", strict=True)

    userIds: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]] = Field(min_length=1, max_length=500)


@router.post(
    "/internal/push-door/close",
    dependencies=[Depends(require_service_token(TokenScopes.PUSH_DOOR_CLOSE))],
)
async def close_push_doors_route(request: Request, body: PushDoorCloseRequest) -> JSONResponse:
    """Closes what these accounts could open in custom sources; repeating it changes nothing more.

    200 only once the graph is closed and the verdicts saved before are out of use: Node keeps the accounts switched
    off on any other answer.
    """
    org_id = service_token_org(request.state.user)
    try:
        closed, refusal = 0, None
        try:
            closed = await request.app.state.graph_provider.close_push_doors(org_id, body.userIds)
        except CustomSourcesNotSupported:
            refusal = NOT_ON_THIS_STORE     # the verdicts saved before go all the same
        epochs = get_permission_epochs()
        if epochs is None:
            raise RuntimeError("the permission epochs are not ready")
        await epochs.bump([principal_epoch_key(org_id, user_id) for user_id in body.userIds])
    except Exception as e:
        log_failure(_log, "push_door.close_failed", e, include_error_text=False, org_id=org_id)
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail="The accounts could not be closed; try again",
        ) from e
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    return JSONResponse(status_code=200, content={"closed": closed})


class PersonalInstancesEraseRequest(BaseModel):
    """Whose personal instances to erase: one user of the token's org, or (no user) every member's."""

    model_config = ConfigDict(extra="forbid", strict=True)

    userId: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


@router.post(
    "/internal/personal-instances/erase",
    dependencies=[Depends(require_service_token(TokenScopes.PRINCIPAL_ERASE))],
)
async def erase_personal_instances_route(request: Request, body: PersonalInstancesEraseRequest) -> JSONResponse:
    """Erase a deleted user's personal toolset and MCP instances, or every member's of a deleted org (C-14).

    Node's user and org deletion call it before the principal is marked deleted, and again after a
    failure; the org is the token's, never the body's. 503 while any key of the principal remains.
    """
    logger = (await get_services(request))["logger"]
    org_id = service_token_org(request.state.user)
    config_service = request.app.container.config_service()
    try:
        erased = await erase_personal_instances(config_service, org_id, body.userId)
    except PersonalDataRemainsError as e:
        logger.warning("personal_instances.erase_incomplete orgId=%s remaining=%d", org_id, len(e.remaining))
        raise HTTPException(status_code=503, detail="Some of the data could not be erased yet; try again") from e
    except Exception as e:
        logger.error("personal_instances.erase_failed orgId=%s errorType=%s", org_id, type(e).__name__)
        raise HTTPException(status_code=503, detail="The data could not be erased yet; try again") from e
    if body.userId is not None:
        # The control plane drops the user's installations now; a deleted org's go with its stores.
        await sync_capabilities(config_service, org_id)
    return JSONResponse(status_code=200, content=erased)


class ProjectAccessLimitRequest(BaseModel):
    """The most a project gives on its file collection: its people and its teams, each with a role. All required, no org.

    ``ownerGone``: the owner can't be given the files now, as they are gone or deactivated, so no other owner is kept for them."""

    model_config = ConfigDict(extra="forbid", strict=True)

    collectionId: str = Field(min_length=1, max_length=128)
    users: dict[str, Literal["OWNER", "WRITER", "READER"]]
    teams: dict[str, Literal["WRITER", "READER"]]
    ownerGone: bool = False

    @field_validator("users")
    @classmethod
    def _one_owner(cls, users: dict[str, str]) -> dict[str, str]:
        if list(users.values()).count("OWNER") != 1 or "" in users:
            raise ValueError("a project has one owner")
        return users


@router.post(
    "/internal/project-access/limit",
    # The scope Node ends a removed principal's access with: this route, too, can only take access away.
    dependencies=[Depends(require_service_token(TokenScopes.PRINCIPAL_ERASE))],
)
async def limit_project_access_route(request: Request) -> JSONResponse:
    """Bring the grants on a project's file collection down to what the project gives; it never adds one or raises a role.

    Node's background check calls it, for people who don't have to be signed in or active. The org is the token's, never the
    body's: a collection of another org, or one that holds no project's files, answers as a missing one. A body that doesn't say
    who may open the files is refused: it never means nobody or everybody.
    """
    services = await get_services(request)
    logger = services["logger"]
    org_id = service_token_org(request.state.user)
    try:
        body = ProjectAccessLimitRequest.model_validate(await read_json_object(request))
    except ValidationError as e:
        raise HTTPException(status_code=400, detail="The body must name the collection, its people with their roles and its teams") from e
    # An owner who is gone keeps what lower role they hold.
    users = {u: "WRITER" if body.ownerGone and role == "OWNER" else role for u, role in body.users.items()}
    try:
        limited = await services["graph_provider"].limit_project_files_access(body.collectionId, org_id, users, body.teams)
    except Exception as e:
        logger.error("project_access.limit_failed orgId=%s errorType=%s", org_id, type(e).__name__)
        raise HTTPException(status_code=503, detail="The access could not be limited yet; try again") from e
    if limited is None:
        # Not a 404, which a service without this route answers too.
        return JSONResponse(status_code=200, content={"found": False})
    if limited["closed"] or limited["lowered"]:
        await notify_kb_records_changed(body.collectionId, scope_org=org_id)
        logger.info("project_access.limited orgId=%s closed=%d lowered=%d", org_id, limited["closed"], limited["lowered"])
    return JSONResponse(status_code=200, content={"found": True, **limited})


class ProjectAccessEndRequest(BaseModel):
    """Whose own access to project files ends, the collections of the projects that stay theirs, and whether the account
    is about to come back. Those have no default: a caller that could not tell must not have an owner's access taken. What
    was given at ``givenBefore`` (epoch ms) or later stays. With ``only`` it ends on those collections alone, an empty list
    being none."""

    model_config = ConfigDict(extra="forbid", strict=True)

    userId: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    keep: list[str]
    restore: bool
    givenBefore: int | None = Field(default=None, gt=0)
    only: list[str] | None = None


class ProjectAccessTaken(BaseModel):
    """The person's own access to one collection: the role of their grant and whether they were a member of it."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=128)
    role: str | None = Field(pattern=r"^[A-Z]{1,32}$")
    listed: bool


class ProjectAccessGiveBackRequest(BaseModel):
    """Whose access comes back, and what was taken."""

    model_config = ConfigDict(extra="forbid", strict=True)

    userId: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    taken: list[ProjectAccessTaken]


@router.post(
    "/internal/project-access/end",
    dependencies=[Depends(require_service_token(TokenScopes.PRINCIPAL_ERASE))],
)
async def end_project_access_route(request: Request, body: ProjectAccessEndRequest) -> JSONResponse:
    """Take a person's own access to the hidden file collections of projects, except those in ``keep``.

    Node calls it before it removes an account and before it restores one, and again after a failure. The org is the
    token's, never the body's; a user that org does not have answers as one with nothing to take.
    """
    services = await get_services(request)
    logger = services["logger"]
    org_id = service_token_org(request.state.user)
    try:
        taken = await end_project_file_access(
            services["graph_provider"], request.app.container.config_service(), org_id, body.userId, keep=body.keep,
            restore=body.restore, given_before=body.givenBefore, only=body.only,
        )
    except Exception as e:
        logger.error("project_access.end_failed orgId=%s userId=%s errorType=%s", org_id, body.userId, type(e).__name__)
        raise HTTPException(status_code=503, detail="The access could not be ended yet; try again") from e
    logger.info("project_access.ended orgId=%s userId=%s collections=%d", org_id, body.userId, len(taken))
    return JSONResponse(status_code=200, content={"closed": len(taken), "taken": taken})


@router.post(
    "/internal/project-access/give-back",
    dependencies=[Depends(require_service_token(TokenScopes.PRINCIPAL_ERASE))],
)
async def give_back_project_access_route(request: Request, body: ProjectAccessGiveBackRequest) -> JSONResponse:
    """Give a person back what ``/internal/project-access/end`` took, as their account was not removed after all.

    The org is the token's; a user or a collection that org does not have gets nothing. What the person was given since
    stays as it is.
    """
    services = await get_services(request)
    logger = services["logger"]
    org_id = service_token_org(request.state.user)
    try:
        given = await give_back_project_file_access(
            services["graph_provider"], org_id, body.userId, [t.model_dump() for t in body.taken],
        )
    except Exception as e:
        logger.error("project_access.give_back_failed orgId=%s userId=%s errorType=%s", org_id, body.userId, type(e).__name__)
        raise HTTPException(status_code=503, detail="The access could not be given back yet; try again") from e
    logger.info("project_access.given_back orgId=%s userId=%s collections=%d", org_id, body.userId, given)
    return JSONResponse(status_code=200, content={"given": given})


_CHAT_RECORD_ID = r"^chat:[A-Za-z0-9_-]{1,128}$"
_CHAT_NODES_MAX = 500


class MemoryChatNodeIn(BaseModel):
    """A chat record's node: its id and dates, nothing of its content."""

    model_config = ConfigDict(extra="forbid", strict=True)

    recordId: str = Field(pattern=_CHAT_RECORD_ID)
    createdAt: int | None = None
    lastActivityAt: int | None = None


class MemoryChatNodesSync(BaseModel):
    """What Node's memory reconciliation brings in line: nodes to write and chat record ids to remove. No org."""

    model_config = ConfigDict(extra="forbid", strict=True)

    put: list[MemoryChatNodeIn] = Field(default_factory=list, max_length=_CHAT_NODES_MAX)
    remove: list[str] = Field(default_factory=list, max_length=_CHAT_NODES_MAX)

    @field_validator("remove")
    @classmethod
    def _chat_ids(cls, ids: list[str]) -> list[str]:
        if any(re.fullmatch(_CHAT_RECORD_ID, i) is None for i in ids):
            raise ValueError("remove names chat record ids only")
        return ids


_CHAT_NODES_UNAVAILABLE = "The memory graph could not be reached; try again"


@router.get(
    "/internal/memory/chat-nodes",
    dependencies=[Depends(require_service_token(TokenScopes.MEMORY_GRAPH))],
)
async def memory_chat_node_ids_route(
    request: Request,
    after: str | None = Query(default=None, pattern=_CHAT_RECORD_ID),
    limit: int = Query(default=CHAT_NODE_PAGE, ge=1, le=CHAT_NODE_PAGE),
) -> JSONResponse:
    """The token's org's chat-record node ids in key order, a page after ``after`` (memory v2 CHAT-3)."""
    org_id = service_token_org(request.state.user)
    try:
        ids = await MemoryGraph(request.app.state.graph_provider).chat_node_ids(org_id, after, limit)
    except Exception as e:
        # A failed read is never an empty page: the caller removes what it does not see listed.
        log_failure(_log, "memory_graph.chat_nodes_failed", e, include_error_text=False, org_id=org_id)
        raise HTTPException(status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=_CHAT_NODES_UNAVAILABLE) from e
    return JSONResponse(status_code=200, content={"ids": ids})


@router.post(
    "/internal/memory/chat-nodes",
    dependencies=[Depends(require_service_token(TokenScopes.MEMORY_GRAPH))],
)
async def sync_memory_chat_nodes_route(request: Request, body: MemoryChatNodesSync) -> JSONResponse:
    """Writes and removes the token's org's chat-record nodes in memory's own graph collection (memory v2 CHAT-3).

    Node's reconciliation decides which exist, from the conversation store; the org is the token's, never the body's.
    """
    org_id = service_token_org(request.state.user)
    graph = MemoryGraph(request.app.state.graph_provider)
    try:
        put = await graph.put_chat_nodes(
            org_id, [ChatNode(n.recordId, n.createdAt, n.lastActivityAt) for n in body.put]
        )
        removed = await graph.remove_chat_nodes(org_id, body.remove)
    except Exception as e:
        log_failure(_log, "memory_graph.chat_nodes_failed", e, include_error_text=False, org_id=org_id)
        raise HTTPException(status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=_CHAT_NODES_UNAVAILABLE) from e
    return JSONResponse(status_code=200, content={"put": put, "removed": removed})
