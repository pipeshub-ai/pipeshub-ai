"""Which Salesforce users may read what PipesHub holds for them, beyond record sharing.

- Frozen users (``UserLogin.IsFrozen``) keep ``IsActive = true`` but cannot sign in.
- Only the users of ``READER_USER_TYPES`` are anyone's account (Object Reference, User,
  UserType: https://resources.docs.salesforce.com/latest/latest/en-us/sfdc/pdf/object_reference.pdf).
  A Guest is "an unauthenticated user without login credentials", and "All guest visitors to a
  public site share the same guest user record" (Share Securely with Guest Users:
  https://resources.docs.salesforce.com/latest/latest/en-us/sfdc/pdf/communities_secure_guest_users.pdf),
  so what it reads is open to anyone and is no PipesHub user's access. A CsnOnly user's "access
  to the application is limited to Chatter", and the connector holds no Chatter-only content.
  External users (the portal and Experience Cloud types) are their holders' accounts, and
  their record access is UserRecordAccess's ("a user's access to a set of records", for any
  user). Any other value, or none, links nobody.
- Product2: a user needs a permission set (a profile's included) that grants Read on it, or
  View All Data. Neither an expired set nor one that counts only while its holder activates it
  in a session is one. While the sharing default of products is open, as Salesforce sets it,
  such a user reads them all. Once it is closed, UserRecordAccess says which.

A query that fails returns None: the caller keeps what it stored, it does not guess.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Collection
from typing import TYPE_CHECKING, Any, Optional

from app.connectors.sources.salesforce.rows import _sanitize_soql_ids_batch
from app.connectors.sources.salesforce.soql_fields import id_batches, query_bytes
from app.connectors.sources.salesforce.sync_window import soql_datetime
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from logging import Logger

Row = dict[str, Any]
RowPages = Callable[[str], AsyncIterator[list[Row]]]

INTERNAL_USER_TYPE = "Standard"
READER_USER_TYPES = (INTERNAL_USER_TYPE, "PowerPartner", "PowerCustomerSuccess", "CustomerSuccess", "CspLitePortal")
# Products: no record sharing, except for guests ("org-wide defaults set to Private for all objects,
# including objects not listed on the Sharing Settings page", Share Securely with Guest Users). The
# docs do not say how external users read them, so only internal users are product readers.
PRODUCT_READER_USER_TYPES = (INTERNAL_USER_TYPE,)
_READER_TYPES_SOQL = "(" + ", ".join(f"'{t}'" for t in READER_USER_TYPES) + ")"
READERS_SOQL = f"SELECT Id, Email, UserType FROM User WHERE IsActive = true AND UserType IN {_READER_TYPES_SOQL}"

FROZEN_USERS_SOQL = "SELECT UserId FROM UserLogin WHERE IsFrozen = true"
INACTIVE_USERS_SOQL = (
    f"SELECT Id FROM User WHERE IsActive = false OR UserType = null OR UserType NOT IN {_READER_TYPES_SOQL}"
)
_IN_FORCE = " AND PermissionSet.HasActivationRequired = false AND (ExpirationDate = null OR ExpirationDate > {now})"
PRODUCT_READERS_SOQL = (
    "SELECT AssigneeId FROM PermissionSetAssignment WHERE PermissionSetId IN "
    "(SELECT ParentId FROM ObjectPermissions WHERE SobjectType = 'Product2' AND PermissionsRead = true)"
) + _IN_FORCE
VIEW_ALL_DATA_SOQL = (
    "SELECT AssigneeId FROM PermissionSetAssignment WHERE PermissionSet.PermissionsViewAllData = true"
) + _IN_FORCE


def external_addresses(users: Collection[Row]) -> set[str]:
    """The addresses, in lower case, that only external users of these have. Salesforce lets several users have one, and
    here they are one person: an employee, if one of them is internal."""
    internal = {user["Email"].lower() for user in users if user.get("UserType") == INTERNAL_USER_TYPE}
    return {user["Email"].lower() for user in users} - internal


class SalesforceEligibility:
    def __init__(self, rows: RowPages, logger: Logger,
                 on_unreadable: Optional[Callable[[str], None]] = None) -> None:
        self._rows = rows
        self._logger = logger
        self._on_unreadable = on_unreadable  # told what could not be read

    async def inactive_user_ids(self) -> Optional[set[str]]:
        """Users who cannot sign in, or whose type is not ``READER_USER_TYPES``."""
        return await self._ids(INACTIVE_USERS_SOQL, "Id", "inactive users")

    async def frozen_user_ids(self) -> Optional[set[str]]:
        return await self._ids(FROZEN_USERS_SOQL, "UserId", "frozen users")

    async def product_reader_ids(self) -> Optional[set[str]]:
        now = soql_datetime(get_epoch_timestamp_in_ms())
        readers = await self._ids(PRODUCT_READERS_SOQL.format(now=now), "AssigneeId", "product readers")
        everything = await self._ids(VIEW_ALL_DATA_SOQL.format(now=now), "AssigneeId", "View All Data users")
        if readers is None or everything is None:
            return None
        return readers | everything

    async def users(self, user_ids: Collection[str]) -> dict[str, Row]:
        """These users as Salesforce has them now, by the first 15 characters of their ids, without those it does not show.
        Unlike the lists above, a failed read raises."""
        query = "SELECT Id, Email, UserType, IsActive FROM User WHERE Id IN "
        found: dict[str, Row] = {}
        ids = _sanitize_soql_ids_batch(sorted(user_ids), self._logger, "users")
        for batch in id_batches(query_bytes(f"{query}()"), ids, 500):
            async for page in self._rows(query + "('" + "','".join(batch) + "')"):
                found.update({row["Id"][:15]: row for row in page})
        return found

    async def external_user_ids(
        self, people: Collection[tuple[str, str]], can_sign_in: Callable[[Row], bool], employees: set[str],
    ) -> set[str]:
        """Those of these people, each a linked Salesforce user id and an address, who are external users here
        (``external_addresses``), by that id. Ids that are not Salesforce's are left out. ``can_sign_in``: whether an active
        user may. ``employees``: the ids that Salesforce showed as internal users before; those it shows now are added. A
        failed read raises.

        Mostly the user they are linked to is internal and answers it. Only for the others the users with their address are
        asked for. Where there is none, they can read nothing: they are employees if they are linked to an internal user,
        who was switched off, has another address now or is not shown any more, and external if not. Salesforce never
        changes the type of a user."""
        ids = set(_sanitize_soql_ids_batch(sorted({user_id for user_id, _ in people}), self._logger, "external users"))
        internal = {
            user_id: user for user_id, user in (await self.users(ids)).items() if user.get("UserType") == INTERNAL_USER_TYPE
        }
        employees.update(user_id for user_id in ids if user_id[:15] in internal)
        others: defaultdict[str, set[str]] = defaultdict(set)
        for user_id, address in people:
            user = internal.get(user_id[:15], {})
            is_theirs = (user.get("Email") or "").lower() == address.lower()
            if user_id in ids and not (is_theirs and user.get("IsActive") is not False and can_sign_in(user)):
                others[address.lower()].add(user_id)
        query = f"{READERS_SOQL} AND Email IN "
        quoted = [address.replace("\\", "\\\\").replace("'", "\\'") for address in sorted(others)]
        users: list[Row] = []
        for batch in id_batches(query_bytes(f"{query}()"), quoted, 500):
            async for page in self._rows(query + "('" + "','".join(batch) + "')"):
                users += [user for user in page if user.get("Email") and can_sign_in(user)]
        external = external_addresses(users)
        found = {user["Email"].lower() for user in users}
        return {
            user_id for address, user_ids in others.items() for user_id in user_ids
            if address in external or (address not in found and user_id not in employees)
        }

    async def _ids(self, soql: str, field: str, what: str) -> Optional[set[str]]:
        out: set[str] = set()
        try:
            async for page in self._rows(soql):
                out.update(str(r[field]) for r in page if r.get(field))
        except Exception as e:
            self._logger.warning("Could not read the Salesforce %s: %s", what, e)
            if self._on_unreadable is not None:
                self._on_unreadable(what)
            return None
        return out
