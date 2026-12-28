"""Which fields somebody who can read a kind of record may not see in Salesforce (field-level security).

PipesHub keeps one record for all its readers: one text, one context for the model, one set of search attributes. So a
field goes into it only when everyone who can read that kind of record may see the field in Salesforce.

Salesforce keeps the right to see a field per permission set, of which each profile owns one (FieldPermissions:
https://developer.salesforce.com/docs/platform/object-reference/references/standard-objects/object-fieldpermissions.html).
Sets only add rights, so all the sets of a person are taken together. Everyone who can sign in to Salesforce counts,
with or without a PipesHub account: their access is stored before they first open PipesHub.

Only a user with the View Setup and Configuration permission may read these lists. For any other, and when a list
cannot be complete, every field that can be hidden counts as hidden (``unread``).
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.sources.salesforce.api_errors import salesforce_error
from app.connectors.sources.salesforce.eligibility import READERS_SOQL
from app.connectors.sources.salesforce.sync_window import soql_datetime

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.connectors.sources.salesforce.eligibility import RowPages

# The kinds of record people open, and the kind whose readers they have: a line item is read with its deal.
READ_AS = {"Product2": "Product2", "Opportunity": "Opportunity", "OpportunityLineItem": "Opportunity",
           "Case": "Case", "Task": "Task"}

# Neither a set that has expired nor one that counts only while its holder activates it in a session.
_HELD_SOQL = (
    "SELECT AssigneeId, PermissionSetId, PermissionSet.PermissionsViewAllData, "
    "PermissionSet.PermissionsActivitiesAccess FROM PermissionSetAssignment "
    "WHERE Assignee.IsActive = true AND PermissionSet.HasActivationRequired = false "
    "AND (ExpirationDate = null OR ExpirationDate > {now})"
)
_READING_SOQL = (
    "SELECT ParentId, SobjectType FROM ObjectPermissions WHERE PermissionsRead = true "
    "AND SobjectType IN ('Product2', 'Opportunity', 'Case')"
)
_SHOWING_SOQL = (
    "SELECT ParentId, SobjectType, Field FROM FieldPermissions WHERE PermissionsRead = true "
    "AND SobjectType = '{sobject}' AND Field IN ({fields})"
)
_REFUSED = (HttpStatusCode.BAD_REQUEST.value, HttpStatusCode.FORBIDDEN.value, HttpStatusCode.NOT_FOUND.value)


class IncompleteListError(Exception):
    """A list that cannot be all there is: missing a person, it would show a field that person may not see."""


class FieldSecurity:
    """The field rights as Salesforce has them now: each list is read once."""

    def __init__(self, rows: RowPages, now_ms: int) -> None:
        """``rows``: the pages of a query; raises ``IncompleteListError`` when they are not all of it."""
        self._rows = rows
        self._now = soql_datetime(now_ms)
        # The sets each person holds, one entry per combination, and per kind the sets that let their holder read it.
        self._held: set[frozenset[str]] | None = None
        self._reading: dict[str, set[str]] = {}
        self._hidden: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        self.unread = False

    async def hidden(self, sobject: str, fields: Collection[str]) -> frozenset[str]:
        """Those of ``fields`` (``Object.Field``) somebody who can read ``sobject`` records may not see, in lower case.
        Raises an answer that may pass (an outage, the spent request allowance): nothing can stand in for the rights."""
        asked = frozenset(fields)
        known = self._hidden.get(sobject)
        if known is None or known[0] != asked:
            try:
                hidden = await self._read(sobject, asked)
            except Exception as e:
                answer = salesforce_error(e)
                refused = answer and answer.status in _REFUSED and answer.error_code != "REQUEST_LIMIT_EXCEEDED"
                if not refused and not isinstance(e, IncompleteListError):
                    raise
                self.unread = True
                hidden = frozenset(field.lower() for field in asked)
            known = self._hidden[sobject] = (asked, hidden)
        return known[1]

    async def _read(self, sobject: str, fields: frozenset[str]) -> frozenset[str]:
        if not fields:
            return frozenset()
        if self._held is None:
            await self._read_people()
        showing: dict[str, set[str]] = defaultdict(set)
        names = ", ".join(f"'{field}'" for field in sorted(fields))
        async for page in self._rows(_SHOWING_SOQL.format(sobject=sobject, fields=names)):
            for row in page:
                showing[str(row.get("Field")).lower()].add(row.get("ParentId"))
        readers = [held for held in self._held or () if held & self._reading[READ_AS[sobject]]]
        return frozenset(
            field for field in map(str.lower, fields) if any(not held & showing[field] for held in readers)
        )

    async def _read_people(self) -> None:
        held: dict[str, set[str]] = {}
        async for page in self._rows(READERS_SOQL):
            held.update((row["Id"], set()) for row in page if row.get("Id"))
        everything: set[str] = set()
        tasks: set[str] = set()
        async for page in self._rows(_HELD_SOQL.format(now=self._now)):
            for row in page:
                permission_set = row.get("PermissionSet") or {}
                if permission_set.get("PermissionsViewAllData"):
                    everything.add(row["PermissionSetId"])
                if permission_set.get("PermissionsActivitiesAccess"):
                    tasks.add(row["PermissionSetId"])
                if row.get("AssigneeId") in held:
                    held[row["AssigneeId"]].add(row["PermissionSetId"])
        reading: dict[str, set[str]] = defaultdict(set)
        async for page in self._rows(_READING_SOQL):
            for row in page:
                reading[row["SobjectType"]].add(row["ParentId"])
        # Everybody holds at least their profile's set, and the connector reads these records, so somebody may.
        if not held or not all(held.values()) or not reading:
            raise IncompleteListError
        reading["Task"] = tasks
        self._reading = {kind: reading[kind] | everything for kind in READ_AS.values()}
        self._held = {frozenset(sets) for sets in held.values()}
