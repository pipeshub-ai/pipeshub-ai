import asyncio
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from logging import Logger
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import parse_qs, quote, urlencode, urlparse

import httpx
from aiolimiter import AsyncLimiter
from kiota_abstractions.base_request_configuration import RequestConfiguration
from kiota_abstractions.method import Method
from kiota_abstractions.request_information import RequestInformation
from kiota_abstractions.serialization import Parsable, ParseNode, SerializationWriter
from kiota_abstractions.serialization.parsable_factory import ParsableFactory
from kiota_http.middleware.options import RedirectHandlerOption
from msgraph import GraphServiceClient
from msgraph.generated.directory.deleted_items.graph_user.graph_user_request_builder import (
    GraphUserRequestBuilder,
)
from msgraph.generated.models.base_delta_function_response import (
    BaseDeltaFunctionResponse,
)
from msgraph.generated.models.drive import Drive
from msgraph.generated.models.drive_item import DriveItem
from msgraph.generated.models.group import Group
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.search_response import SearchResponse
from msgraph.generated.users.users_request_builder import UsersRequestBuilder

from app.models.entities import AppUser, FileRecord
from app.models.permission import Permission, PermissionType
from app.utils.error_class import log_skipped_part
from app.utils.logging_fields import log_event

GUEST_USER_TYPE = "Guest"
# Not hierarchicalsharing: that reports only the root of a sharing change, and every item stores its own
# grants, so its descendants would keep a revoked grant.
SHAREPOINT_DELTA_PREFER = "deltashowsharingchanges"


# The roles Graph documents for a driveItem permission, v1.0 and beta
# (https://learn.microsoft.com/graph/api/resources/permission, "Roles property values"). Any other value grants nothing.
_GRAPH_ROLES = {"read": PermissionType.READ, "write": PermissionType.WRITE, "owner": PermissionType.OWNER}
# A sharing link's type and the role it carries (https://learn.microsoft.com/graph/api/resources/sharinglink, "Type
# options"); read only for a link that lists no roles.
_LINK_TYPE_ROLES = {"view": PermissionType.READ, "embed": PermissionType.READ, "edit": PermissionType.WRITE}
# "Only people who have already been granted access to the item through other means": the link grants nothing itself.
_EXISTING_ACCESS_SCOPE = "existingaccess"
_ROLE_RANK = {PermissionType.READ: 0, PermissionType.WRITE: 1, PermissionType.OWNER: 2}


def map_msgraph_role_to_permission_type(role: str) -> PermissionType | None:
    """A documented Graph permission role, or None for any other value."""
    return _GRAPH_ROLES.get(role.lower()) if isinstance(role, str) else None


def map_msgraph_roles_to_permission_type(roles: list[str] | None) -> PermissionType | None:
    """The strongest documented role of a grant (Graph can list several, in no set order); None when it has none."""
    known = [r for r in (map_msgraph_role_to_permission_type(role) for role in roles or []) if r is not None]
    return max(known, key=_ROLE_RANK.__getitem__) if known else None


class UnmappedGraphRoles:
    """The undocumented role values one run met, counted, each logged once. An empty value stands for a permission that
    listed no role and is not a link."""

    def __init__(self, logger: Logger) -> None:
        self.logger = logger
        self.counts: Counter[str] = Counter()

    def note(self, roles: list[str] | None) -> None:
        for role in [r for r in roles or [] if map_msgraph_role_to_permission_type(r) is None] or [""]:
            value = role.lower() if isinstance(role, str) else ""
            if value not in self.counts:
                log_event(self.logger, "msgraph.permission_role_unmapped", level=logging.WARNING, role=value)
            self.counts[value] += 1

    def report(self, event: str) -> None:
        """One run-end line: how many permissions granted nobody for want of a documented role, and which values."""
        if self.counts:
            log_event(self.logger, event, level=logging.WARNING, permissions=sum(self.counts.values()),
                      roles=",".join(sorted(self.counts)))


def _text(value: object) -> str | None:
    return value.lower() if isinstance(value, str) else None


def _expired(expires: object, now: datetime) -> bool:
    """Whether a permission's expirationDateTime has passed; DateTime.MinValue (year 1) means it has none."""
    if not isinstance(expires, datetime) or expires.year <= 1:
        return False
    return (expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)) <= now


def graph_permission_role(
    permission: object, *, unmapped: UnmappedGraphRoles | None = None, now: datetime | None = None,
) -> PermissionType | None:
    """What one Graph driveItem permission grants the identities it names, or None when it grants nobody: an
    existingAccess link, an expired permission, or one with no documented role. A link that lists no roles takes its
    type's role; one whose roles are all undocumented does not."""
    link = getattr(permission, "link", None)
    if link is not None and _text(getattr(link, "scope", None)) == _EXISTING_ACCESS_SCOPE:
        return None
    if _expired(getattr(permission, "expiration_date_time", None), now or datetime.now(timezone.utc)):
        return None
    roles = getattr(permission, "roles", None)
    if roles:
        role = map_msgraph_roles_to_permission_type(roles)
    else:
        role = _LINK_TYPE_ROLES.get(_text(getattr(link, "type", None)) or "") if link is not None else None
    if role is None and unmapped is not None:
        unmapped.note(roles)
    return role


@dataclass
class PermissionChange:
    """Track permission changes for a record"""
    record_id: str
    external_record_id: str
    added_permissions: List[Permission]
    removed_permissions: List[Permission]
    modified_permissions: List[Permission]

@dataclass
class RecordUpdate:
    """Track updates to a record"""
    record: Optional[FileRecord]
    is_new: bool
    is_updated: bool
    is_deleted: bool
    metadata_changed: bool
    content_changed: bool
    permissions_changed: bool
    old_permissions: Optional[List[Permission]] = None
    new_permissions: Optional[List[Permission]] = None
    external_record_id: Optional[str] = None
    # False when the record's permissions could not be read this run: its stored access is kept, and the
    # caller must read the item again later.
    permissions_known: bool = True
    # The indexing status stored for the record before this run (None for a new one), so a caller that skips the
    # save of an unchanged record can tell when the save would now index it.
    stored_indexing_status: Optional[str] = None

@dataclass
class DeltaGetResponse(BaseDeltaFunctionResponse, Parsable):
    # The value property
    value: Optional[List[DriveItem]] = None

    @staticmethod
    def create_from_discriminator_value(parse_node: ParseNode) -> "DeltaGetResponse":
        """
        Creates a new instance of the appropriate class based on discriminator value
        param parse_node: The parse node to use to read the discriminator value and create the object
        Returns: DeltaGetResponse
        """
        if parse_node is None:
            raise TypeError("parse_node cannot be null.")
        return DeltaGetResponse()

    def get_field_deserializers(self) -> Dict[str, Callable[[ParseNode], None]]:
        """
        The deserialization information for the current model
        Returns: Dict[str, Callable[[ParseNode], None]]
        """
        fields: Dict[str, Callable[[Any], None]] = {
            "value": lambda n: setattr(self, 'value', n.get_collection_of_object_values(DriveItem)),
        }
        super_fields = super().get_field_deserializers()
        fields.update(super_fields)
        return fields

    def serialize(self, writer: SerializationWriter) -> None:
        """
        Serializes information the current object
        param writer: Serialization writer to use to serialize this model
        Returns: None
        """
        if writer is None:
            raise TypeError("writer cannot be null.")
        super().serialize(writer)
        writer.write_collection_of_object_values("value", self.value)

@dataclass
class GroupDeltaGetResponse(BaseDeltaFunctionResponse, Parsable):
    # The value property specialized for Groups
    value: Optional[List[Group]] = None

    @staticmethod
    def create_from_discriminator_value(parse_node: ParseNode) -> "GroupDeltaGetResponse":
        if parse_node is None:
            raise TypeError("parse_node cannot be null.")
        return GroupDeltaGetResponse()

    def get_field_deserializers(self) -> Dict[str, Callable[[ParseNode], None]]:
        fields: Dict[str, Callable[[Any], None]] = {
            # Use Group here instead of DriveItem
            "value": lambda n: setattr(self, 'value', n.get_collection_of_object_values(Group)),
        }
        super_fields = super().get_field_deserializers()
        fields.update(super_fields)
        return fields

    def serialize(self, writer: SerializationWriter) -> None:
        if writer is None:
            raise TypeError("writer cannot be null.")
        super().serialize(writer)
        writer.write_collection_of_object_values("value", self.value)

async def list_deleted_users(graph: GraphServiceClient) -> dict[str, str]:
    """Address (mail and user principal name, lower-cased) -> object id of every user in the directory's deleted
    items (https://learn.microsoft.com/en-us/graph/api/directory-deleteditems-list). A failed read raises.

    A deleted user's userPrincipalName comes back with its object id in front of the address
    (https://learn.microsoft.com/en-us/powershell/module/microsoft.entra.users/get-entradeleteduser shows
    ``dddddddd-3333-4444-5555-eeeeeeeeeeeeAveryS@contoso.com``; Graph has also been seen to drop the hyphens), so that
    prefix is taken off; mail is kept as it was."""
    query = GraphUserRequestBuilder.GraphUserRequestBuilderGetQueryParameters(
        select=["id", "mail", "userPrincipalName"], top=999,
    )
    page = await graph.directory.deleted_items.graph_user.get(RequestConfiguration(query_parameters=query))
    out: dict[str, str] = {}
    while page is not None:
        for user in page.value or []:
            if not user.id:
                continue
            upn = (user.user_principal_name or "").lower()
            for prefix in (user.id.lower(), user.id.lower().replace("-", "")):
                if upn.startswith(prefix) and "@" in upn[len(prefix):]:
                    upn = upn[len(prefix):]
                    break
            for address in (user.mail, upn):
                if address:
                    out[address.lower()] = user.id
        if not page.odata_next_link:
            break
        page = await graph.directory.deleted_items.graph_user.with_url(page.odata_next_link).get()
    return out


class UserListing(list):
    """The users of one listing, with whether it is known to be complete, and each user's sign-in name
    (userPrincipalName) by object ID: a user's ``email`` is the mail when there is one."""

    complete: bool = True
    principal_names: Mapping[str, str] = MappingProxyType({})


class EmptyGraphAnswer(Exception):
    """Microsoft answered a read with no body. Counted like a refusal, never taken as an answer."""


async def read_user_status(graph: GraphServiceClient, user_id: str) -> str:
    """Read one user by id: ``gone`` only when it answers 404 three times, 2 s and then 4 s
    apart, ``disabled`` when the account is found with ``accountEnabled`` false, ``present``
    otherwise. Any other failure (throttling, a server error, an answer with no body), on any attempt,
    raises. The account check counts that as a refused read: the user keeps access until
    ``UNCONFIRMED_SYNCS_BEFORE_CLOSE`` refusals are counted (``withdraw_unconfirmed_accounts``).

    Get user: "If a user with the ID doesn't exist, this method returns a ``404 Not Found``"; ``accountEnabled``
    "Requires ``$select`` to retrieve" (learn.microsoft.com/en-us/graph/api/user-get, .../resources/user). A deleted
    user "moves to the deleted items container" (.../resources/directory); the docs do not say that Get user then
    answers 404, so a user returned with ``deletedDateTime`` set counts as gone too."""
    query = UsersRequestBuilder.UsersRequestBuilderGetQueryParameters(select=["id", "accountEnabled", "deletedDateTime"])
    waits = iter((2, 4))
    while True:
        try:
            user = await graph.users.by_user_id(user_id).get(RequestConfiguration(query_parameters=query))
        except ODataError as e:
            if e.response_status_code != 404:
                raise
            wait = next(waits, None)
            if wait is None:
                return "gone"
            # A just-created user can answer 404 from a lagging replica: wait, read again, double the wait.
            # shortcut: this covers seconds of replication, not several minutes; an account withdrawn wrongly
            # comes back on the next listing that shows it; upgrade to a two-sync confirmation if real
            # deployments show this happening.
            await asyncio.sleep(wait)
        else:
            if user is None:
                raise EmptyGraphAnswer(f"Get user {user_id} answered with no body")
            if isinstance(user.deleted_date_time, datetime):
                return "gone"
            return "disabled" if user.account_enabled is False else "present"


class MSGraphClient:
    def __init__(self, app_name: str, connector_id: str, client: GraphServiceClient, logger: Logger, max_requests_per_second: int = 10) -> None:
        """
        Initializes the OneDriveSync instance with a rate limiter.

        Args:
            client (GraphServiceClient): The Microsoft Graph API client.
            logger: Logger instance for logging.
            max_requests_per_second (int): Maximum allowed API requests per second.
        """
        self.client = client
        self.app_name = app_name
        self.logger = logger
        self.rate_limiter = AsyncLimiter(max_requests_per_second, 1)
        self.connector_id = connector_id
        # The region Microsoft Search named in place of one it refused, so later searches do not fail first.
        self._search_regions: dict[str, str] = {}

    async def get_all_user_groups(self) -> List[dict]:
        """
        Retrieves a list of all groups in the organization.

        Returns:
            List[dict]: A list of groups with their details.
        """
        try:
            groups = []

            async with self.rate_limiter:
                result = await self.client.groups.get()

            while result:
                if result.value:
                    groups.extend(result.value)

                if hasattr(result, 'odata_next_link') and result.odata_next_link:
                    async with self.rate_limiter:
                        result = await self.client.groups.with_url(result.odata_next_link).get()
                else:
                    break

            self.logger.info(f"Retrieved {len(groups)} groups.")
            return groups
        except ODataError as e:
            self.logger.error(f"Error fetching groups: {e}")
            raise e
        except Exception as ex:
            self.logger.error(f"Unexpected error fetching groups: {ex}")
            raise ex

    async def get_group_members(self, group_id: str, *, raise_on_error: bool = False) -> List[dict]:
        """
        Get all members of a specific group.

        Args:
            group_id: The ID of the group
            raise_on_error: Raise instead of returning [] when the members can't be read.
                Saving [] replaces the group's stored members, so a caller that can keep
                what is stored should ask for the error.

        Returns:
            List of user IDs who are members of the group
        """
        try:
            members = []
            async with self.rate_limiter:
                result = await self.client.groups.by_group_id(group_id).members.get()

            while result:
                if result.value:
                    members.extend(result.value)

                if hasattr(result, 'odata_next_link') and result.odata_next_link:
                    async with self.rate_limiter:
                        result = await self.client.groups.by_group_id(group_id).members.with_url(result.odata_next_link).get()
                else:
                    break

            return members

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching group members for {group_id}: {e}")
            if raise_on_error:
                raise
            return []

    async def get_user_status(self, user_id: str) -> str:
        """See ``read_user_status``."""
        async with self.rate_limiter:
            return await read_user_status(self.client, user_id)

    async def search_users(
        self, search: str, top: int, skip_token: str | None = None,
    ) -> tuple[list[dict[str, str]], str | None]:
        """One page of the directory's users whose name, mail or sign-in name starts with ``search`` (everyone when
        it is empty), read from Graph now, and the skip token of the next page (None on the last). Only the token
        travels to the caller and back, never a URL, so a page is always asked of Graph itself."""
        words = search.replace('"', " ").strip()
        params = {"$select": "id,displayName,mail,userPrincipalName", "$top": str(top), "$count": "true"}
        if words:
            params["$search"] = f'"displayName:{words}" OR "mail:{words}" OR "userPrincipalName:{words}"'
        else:
            params["$orderby"] = "displayName"
        if skip_token:
            params["$skiptoken"] = skip_token
        url = f"https://graph.microsoft.com/v1.0/users?{urlencode(params, quote_via=quote)}"
        config = RequestConfiguration()
        # $search and $count on users are advanced queries, which Graph answers only with this header.
        config.headers.add("ConsistencyLevel", "eventual")
        async with self.rate_limiter:
            result = await self.client.users.with_url(url).get(request_configuration=config)
        users = [
            {"id": u.id, "name": u.display_name or "", "login": u.mail or u.user_principal_name or ""}
            for u in ((result.value or []) if result else []) if u.id
        ]
        next_link = getattr(result, "odata_next_link", None) if result else None
        next_token = (parse_qs(urlparse(next_link).query).get("$skiptoken") or [None])[0] if next_link else None
        return users, next_token

    async def read_user(self, key: str) -> dict[str, str] | None:
        """The user with this Entra object ID or sign-in name, read from Graph now; None when there is none."""
        config = RequestConfiguration()
        config.query_parameters = UsersRequestBuilder.UsersRequestBuilderGetQueryParameters(
            select=["id", "displayName", "mail", "userPrincipalName"],
        )
        try:
            async with self.rate_limiter:
                user = await self.client.users.by_user_id(key).get(request_configuration=config)
        except ODataError as e:
            if getattr(e, "response_status_code", None) in (400, 404):
                return None
            raise
        if user is None or not user.id:
            return None
        return {"id": user.id, "name": user.display_name or "", "login": user.mail or user.user_principal_name or ""}

    async def get_all_users(self) -> "UserListing":
        """
        Retrieves a list of all users in the organization.

        Returns:
            The users with their details. ``complete`` is False when the list may be cut
            (a next page with no data, fewer users than the
            directory counts, or no count at all); such a list vouches only for the users it
            holds, and every other stored account is read by id (``withdraw_unconfirmed_accounts``).
        """
        try:
            users = []

            async with self.rate_limiter:
                query_params = UsersRequestBuilder.UsersRequestBuilderGetQueryParameters(
                    select=['id', 'displayName', 'userPrincipalName', 'accountEnabled',
                            'mail', 'jobTitle', 'department', 'surname', 'userType'],
                    count=True,
                )

                request_configuration = RequestConfiguration(
                    query_parameters=query_params
                )
                request_configuration.headers.add("ConsistencyLevel", "eventual")

                result = await self.client.users.get(request_configuration)

            # The directory's own total: a list that ends short of it was cut, not complete.
            expected = result.odata_count if result else None
            complete = True

            while result:
                if result.value:
                    users.extend(result.value)

                if hasattr(result, 'odata_next_link') and result.odata_next_link:
                    async with self.rate_limiter:
                        # Paging carries no request headers on, so every page is asked for with them.
                        result = await self.client.users.with_url(result.odata_next_link).get(request_configuration)
                    complete = complete and bool(result)    # a next page with no data
                else:
                    break

            # A missing count cannot confirm the list, so it is not complete either.
            if not isinstance(expected, int) or len(users) < expected:
                complete = False

            self.logger.info(f"Retrieved {len(users)} users (complete: {complete}).")

            user_list: List[AppUser] = []
            for user in users:
                user_list.append(AppUser(
                    app_name=self.app_name,
                    connector_id=self.connector_id,
                    source_user_id=user.id,
                    full_name=user.display_name,
                    email=user.mail or user.user_principal_name,
                    is_active=user.account_enabled,
                    title=user.job_title,
                    source_created_at=user.created_date_time.timestamp() if user.created_date_time else None,
                    is_guest=user.user_type == GUEST_USER_TYPE,
                ))

            listing = UserListing(user_list)
            listing.complete = complete
            listing.principal_names = {
                user.id: user.user_principal_name for user in users if user.id and user.user_principal_name
            }
            return listing

        except ODataError as e:
            self.logger.error(f"Error fetching users: {e}")
            raise e
        except Exception as ex:
            self.logger.error(f"Unexpected error fetching users: {ex}")
            raise ex

    async def get_user_email(self, user_id: str) -> Optional[str]:
        """
        Fetches the email of a specific user by ID.
        Tries 'mail' first, falls back to 'userPrincipalName'.
        """
        try:
            async with self.rate_limiter:
                # Only select the fields we strictly need to keep it fast
                query_params = UsersRequestBuilder.UsersRequestBuilderGetQueryParameters(
                    select=['id', 'mail', 'userPrincipalName']
                )
                request_configuration = RequestConfiguration(
                    query_parameters=query_params
                )

                user = await self.client.users.by_user_id(user_id).get(request_configuration)

                if user:
                    return user.mail or user.user_principal_name
            return None
        except Exception as ex:
            # Log debug instead of error because sometimes users might be deleted before we fetch them
            self.logger.warning(f"Could not fetch details for user {user_id}: {ex}")
            return None

    async def get_user_info(self, user_id: str) -> Optional[Dict[str, Any]]:
        """
        Fetches user information (email and display name) by user ID.

        Args:
            user_id: The user identifier

        Returns:
            Dict with 'email' and 'display_name' keys, or None if user not found
        """
        try:
            async with self.rate_limiter:
                query_params = UsersRequestBuilder.UsersRequestBuilderGetQueryParameters(
                    select=['id', 'mail', 'userPrincipalName', 'displayName']
                )
                request_configuration = RequestConfiguration(
                    query_parameters=query_params
                )

                user = await self.client.users.by_user_id(user_id).get(request_configuration)

                if user:
                    return {
                        'email': user.mail or user.user_principal_name,
                        'display_name': user.display_name
                    }
            return None
        except Exception as ex:
            self.logger.warning(f"Could not fetch user info for {user_id}: {ex}")
            return None

    async def get_user_drive(self, user_id: str) -> Optional[Drive]:
        """
        Check if a user has a OneDrive drive provisioned.

        Args:
            user_id: The user identifier

        Returns:
            Drive object if user has OneDrive, None otherwise

        Raises:
            ODataError: If user doesn't have OneDrive or other API errors
        """
        try:
            async with self.rate_limiter:
                drive = await self.client.users.by_user_id(user_id).drive.get()
                return drive
        except ODataError as e:
            # Re-raise to let caller handle it
            raise e
        except Exception as ex:
            self.logger.error(f"Error fetching drive for user {user_id}: {ex}")
            raise ex

    async def get_delta_response_sharepoint(self, url: str) -> dict:
        response = {'delta_link': None, 'next_link': None, 'drive_items': []}

        try:
            async with self.rate_limiter:
                ri = RequestInformation()
                ri.http_method = Method.GET
                ri.url = url  # absolute URL
                ri.headers.add("Accept", "application/json")
                # Without it an item whose sharing alone changed is left out of the delta.
                ri.headers.add("Prefer", SHAREPOINT_DELTA_PREFER)

                error_mapping: Dict[str, type[ParsableFactory]] = {
                    "4XX": ODataError,
                    "5XX": ODataError,
                }

                result = await self.client.request_adapter.send_async(
                    request_info=ri,
                    parsable_factory=DeltaGetResponse,  # or DriveItemCollectionResponse
                    error_map=error_mapping
                )

            if hasattr(result, 'value') and result.value:
                response['drive_items'] = result.value
            if hasattr(result, 'odata_next_link') and result.odata_next_link:
                response['next_link'] = result.odata_next_link
            if hasattr(result, 'odata_delta_link') and result.odata_delta_link:
                response['delta_link'] = result.odata_delta_link
            if not (response['next_link'] or response['delta_link']):
                # The last page always names a delta link: without either the listing was cut short and must not pass for
                # complete. A broken connection is what the caller reads again after.
                raise httpx.RemoteProtocolError("Microsoft Graph cut the drive listing short: the page has no next link and no delta link")

            self.logger.debug(f"Retrieved delta response with {len(response['drive_items'])} items")
            return response

        except Exception as ex:
            # The caller logs what it does with the failure (a 410 means list again in full).
            self.logger.debug(f"Error fetching delta response for URL {url}: {ex}")
            raise


    async def get_delta_response(self, url: str, *, show_sharing_changes: bool = False) -> dict:
        """
        Retrieves the drive items, delta token and next link for a given Microsoft Graph API URL.

        Args:
            url (str): The full Microsoft Graph API URL to query.
            show_sharing_changes: Also report items whose sharing alone changed.

        Returns:
            dict: Dictionary containing 'deltaLink', 'nextLink', and 'driveItems'.
        """
        try:
            response = {
                'delta_link': None,
                'next_link': None,
                'drive_items': []
            }

            async with self.rate_limiter:
                request_info = RequestInformation(Method.GET, url)
                if show_sharing_changes:
                    request_info.headers.add("Prefer", SHAREPOINT_DELTA_PREFER)
                error_mapping: Dict[str, type[ParsableFactory]] = {
                    "4XX": ODataError,
                    "5XX": ODataError,
                }
                # Send request using request_adapter with all required arguments
                result = await self.client.request_adapter.send_async(
                    request_info=request_info,
                    parsable_factory=DeltaGetResponse,
                    error_map=error_mapping
                )

                # Extract the drive items
                if hasattr(result, 'value') and result.value:
                    response['drive_items'] = result.value

                # Extract the next link if available
                if hasattr(result, 'odata_next_link') and result.odata_next_link:
                    response['next_link'] = result.odata_next_link

                # Extract the delta link if available
                if hasattr(result, 'odata_delta_link') and result.odata_delta_link:
                    response['delta_link'] = result.odata_delta_link

                self.logger.debug(f"Retrieved delta response with {len(response['drive_items'])} items")
                return response

        except Exception as ex:
            # The caller logs what it does with the failure (a 410 means list again in full).
            self.logger.debug(f"Error fetching delta response for URL {url}: {ex}")
            raise ex

    async def get_groups_delta_response(self, url: str) -> dict:
        """
        Retrieves groups using delta query to track changes.
        Note: This doesn't include members - they need to be fetched separately.

        Args:
            url (str): The full Microsoft Graph API URL to query.

        Returns:
            dict: Dictionary containing 'delta_link', 'next_link', and 'groups'.
        """
        try:
            response = {
                'delta_link': None,
                'next_link': None,
                'groups': []
            }

            async with self.rate_limiter:
                request_info = RequestInformation(Method.GET, url)
                error_mapping: Dict[str, type[ParsableFactory]] = {
                    "4XX": ODataError,
                    "5XX": ODataError,
                }

                # Send request using request_adapter
                result = await self.client.request_adapter.send_async(
                    request_info=request_info,
                    parsable_factory=GroupDeltaGetResponse,
                    error_map=error_mapping
                )

                # Extract the groups
                if hasattr(result, 'value') and result.value:
                    response['groups'] = result.value

                # Extract the next link if available
                if hasattr(result, 'odata_next_link') and result.odata_next_link:
                    response['next_link'] = result.odata_next_link

                # Extract the delta link if available
                if hasattr(result, 'odata_delta_link') and result.odata_delta_link:
                    response['delta_link'] = result.odata_delta_link

            self.logger.debug(f"Retrieved groups delta response with {len(response['groups'])} groups")
            return response

        except Exception as ex:
            self.logger.error(f"Error fetching groups delta response for URL {url}: {ex}")
            raise ex


    async def get_file_permission(
        self, drive_id: str, item_id: str, *, raise_on_error: bool = False
    ) -> List['Permission']:
        """
        Retrieves permissions for a specified file by Drive ID and File ID.

        Args:
            drive_id (str): The ID of the drive containing the file
            item_id (str): The ID of the file
            raise_on_error (bool): Raise instead of returning [] when the permissions can't
                be read, so a caller replacing stored access can keep it instead.

        Returns:
            List[Permission]: A list of Permission objects associated with the file
        """
        try:
            permissions = []
            async with self.rate_limiter:
                result = await self.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item_id).permissions.get()

            while result:
                if result.value:
                    permissions.extend(result.value)

                if hasattr(result, 'odata_next_link') and result.odata_next_link:
                    async with self.rate_limiter:
                        # Use with_url to handle pagination correctly
                        result = await self.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item_id).permissions.with_url(result.odata_next_link).get()
                else:
                    break

            self.logger.debug(f"Retrieved {len(permissions)} permissions for file ID {item_id}.")
            return permissions
        except ODataError as e:
            log_skipped_part(self.logger, e, f"Error fetching file permissions for File ID {item_id}: {e}")
            if raise_on_error:
                raise
            return []
        except Exception as ex:
            log_skipped_part(self.logger, ex, f"Unexpected error fetching file permissions for File ID {item_id}: {ex}")
            if raise_on_error:
                raise
            return []

    async def list_folder_children(
        self, drive_id: str, folder_id: str, *, raise_on_error: bool = False
    ) -> List[DriveItem]:
        """
        List all children of a folder.

        Args:
            drive_id: The drive ID
            folder_id: The folder ID
            raise_on_error: Raise instead of returning [] when the listing, or any of
                its later pages, can't be read, so a caller can tell it from an empty folder.

        Returns:
            List of DriveItem objects
        """
        try:
            children = []
            async with self.rate_limiter:
                result = await self.client.drives.by_drive_id(drive_id).items.by_drive_item_id(folder_id).children.get()

            while result:
                if result.value:
                    children.extend(result.value)

                if hasattr(result, 'odata_next_link') and result.odata_next_link:
                    async with self.rate_limiter:
                        result = await self.client.drives.by_drive_id(drive_id).items.by_drive_item_id(folder_id).children.with_url(result.odata_next_link).get()
                else:
                    break

            self.logger.debug(f"Retrieved {len(children)} children for folder {folder_id}")
            return children

        except ODataError as e:
            log_skipped_part(self.logger, e, f"Error listing folder children for {folder_id}: {e}")
            if raise_on_error:
                raise
            return []
        except Exception as ex:
            log_skipped_part(self.logger, ex, f"Unexpected error listing folder children for {folder_id}: {ex}")
            if raise_on_error:
                raise
            return []

    async def get_signed_url(
        self, drive_id: str, item_id: str, raise_on_error: bool = False
    ) -> Optional[str]:
        """
        Creates a signed URL (sharing link) for a file or folder, valid for the specified duration.

        Args:
            drive_id (str): The ID of the drive.
            item_id (str): The ID of the file or folder.
            raise_on_error (bool): Propagate the Graph error instead of returning None.
                Sync treats the URL as optional and must not fail a whole crawl over one
                item; the streaming path needs the ODataError so an expired token isn't
                reported to the user as a deleted file.

        Returns:
            str: The signed URL or None if not available.
        """
        try:
            async with self.rate_limiter:
                item = await self.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item_id).get()
                if item and hasattr(item, 'additional_data'):
                    signed_url = item.additional_data.get("@microsoft.graph.downloadUrl")
                    return signed_url
                return None

        except Exception as ex:
            self.logger.error(f"Error creating signed URL for item {item_id} in drive {drive_id}: {ex}")
            if raise_on_error:
                raise
            return None

    async def get_version_download_url(self, drive_id: str, item_id: str, version_id: str) -> Optional[str]:
        """A short-lived download URL for an earlier version of a file (not its current one), from the redirect
        Graph answers its ``content`` with. Raises when Graph refuses."""
        content = (
            self.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item_id)
            .versions.by_drive_item_version_id(version_id).content
        )
        request = content.to_get_request_information(
            RequestConfiguration(options=[RedirectHandlerOption(should_redirect=False)])
        )
        adapter = self.client.request_adapter
        span = adapter.start_tracing_span(request, "get_version_download_url")  # as the adapter's own calls do
        try:
            async with self.rate_limiter:
                response = await adapter.get_http_response_message(request, span)
        finally:
            span.end()
        if not response.is_redirect:
            response.raise_for_status()
            return None
        return response.headers.get("Location")

    async def search_query(
        self,
        entity_types: List[str],
        query: str = "*",
        page: int = 1,
        limit: int = 20,
        region: str = "NAM",
        from_offset: Optional[int] = None,
        *,
        sort_properties: list[dict[str, Any]] | None = None,
        fields: list[str] | None = None,
        request_options: list[Any] | None = None,
    ) -> dict:
        """
        Raw Search via MS Graph. Returns the raw response object/dict.
        Automatically detects region from error and retries if region is invalid; the region it detects is used
        for later searches that name the refused one.

        Pagination uses Microsoft Search ``from`` / ``size``. Pass ``from_offset`` for an
        explicit starting index (0-based); when set, ``page`` is ignored for the request.
        ``sort_properties`` and ``fields`` go into the request as Microsoft Search takes them; ``request_options``
        are kiota request options (such as a ``RetryHandlerOption``) for the call. A failure is raised, not logged:
        the caller handles and logs it.
        """

        if region is None:
            region = "NAM"
        # A correction is kept under the region the caller asked for, so a later correction replaces it.
        requested = region
        region = self._search_regions.get(requested, requested)

        async def _execute_search(search_region: str) -> dict:
            if from_offset is not None:
                offset = from_offset
            else:
                offset = (page - 1) * limit
            search_query_str = query.strip() if query and query.strip() else "*"

            search_request = {
                "requests": [
                    {
                        "entityTypes": entity_types,
                        "query": {"queryString": search_query_str},
                        "from": offset,
                        "size": limit,
                    }
                ]
            }

            if search_region:
                search_request["requests"][0]["region"] = search_region
            if sort_properties:
                search_request["requests"][0]["sortProperties"] = sort_properties
            if fields:
                search_request["requests"][0]["fields"] = fields

            async with self.rate_limiter:
                request_info = RequestInformation(Method.POST, "https://graph.microsoft.com/v1.0/search/query")
                request_info.headers.add("Content-Type", "application/json")
                request_info.content = json.dumps(search_request).encode('utf-8')
                if request_options:
                    request_info.add_request_options(request_options)

                error_mapping = {
                    "4XX": ODataError,
                    "5XX": ODataError,
                }

                result = await self.client.request_adapter.send_async(
                    request_info=request_info,
                    parsable_factory=SearchResponse,
                    error_map=error_mapping
                )

                return result

        def _extract_region_from_error(error: ODataError) -> Optional[str]:
            """
            Extract valid region from error message.
            Example: 'Requested region  not found. Only valid regions are NAM.'
            Example: 'Requested region  not found. Only valid regions are NAM, EUR, APC.'
            """
            try:
                if error.error and error.error.message:
                    message = error.error.message

                    pattern = r"Only valid regions are ([A-Z,\s]+)\."
                    match = re.search(pattern, message)

                    if match:
                        regions_str = match.group(1)
                        regions = [r.strip() for r in regions_str.split(',') if r.strip()]
                        if regions:
                            return regions[0]
            except Exception:
                pass
            return None

        try:
            return await _execute_search(region or "")

        except ODataError as ex:
            # Check if this is a region-related error
            if ex.error and ex.error.code == 'BadRequest' and ex.error.message:
                if 'valid regions are' in ex.error.message.lower():
                    extracted_region = _extract_region_from_error(ex)

                    # Only retry if extracted region is different from what was passed
                    if extracted_region and extracted_region != region:
                        self.logger.info(
                            f"Invalid region '{region or ''}'. "
                            f"Detected valid region: {extracted_region}. Retrying."
                        )
                        answer = await _execute_search(extracted_region)
                        self._search_regions[requested] = extracted_region
                        return answer
            raise
