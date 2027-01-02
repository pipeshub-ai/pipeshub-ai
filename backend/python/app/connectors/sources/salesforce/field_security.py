"""Which fields somebody who can read a kind of record may not see in Salesforce (field-level security).

PipesHub keeps one record for all its readers: one text, one context for the model, one set of search attributes. So a
field goes into it only when everyone who can read that kind of record may see the field in Salesforce. That holds for
a value of another object too, such as the email of a case's contact: its own field decides, not the lookup alone.

Salesforce keeps the right to see a field per permission set, of which each profile owns one (FieldPermissions:
https://developer.salesforce.com/docs/platform/object-reference/references/standard-objects/object-fieldpermissions.html).
Sets only add rights, so all the sets of a person are taken together. Everyone who can sign in to Salesforce counts,
with or without a PipesHub account: their access is stored before they first open PipesHub.

Only a user with the View Setup and Configuration permission may read these lists. For any other, and when a list
cannot be complete, every field that can be hidden counts as hidden (``unread``).

A product's list price stands in a price book, an object of its own: who may not read price books, or finds them closed by
their sharing default, sees no price.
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
    "AND SobjectType IN ('Product2', 'Opportunity', 'Case', 'Contact', 'Pricebook2')"
)
SHARING_DEFAULTS_SOQL = (
    "SELECT QualifiedApiName, InternalSharingModel FROM EntityDefinition "
    "WHERE QualifiedApiName IN ('Product2', 'Pricebook2')"
)
# With any other default, such as Private, a person reads only the records that are shared with them in some other way.
_OPEN_TO_ALL = frozenset({"Read", "ReadSelect", "ReadWrite", "ReadWriteTransfer", "FullAccess"})
# Everybody who signs in reads users: Salesforce has no object permission for them.
_READ_BY_ALL = frozenset({"User"})
_SHOWING_SOQL = (
    "SELECT ParentId, SobjectType, Field FROM FieldPermissions WHERE PermissionsRead = true "
    "AND SobjectType = '{sobject}' AND Field IN ({fields})"
)
_REFUSED = (HttpStatusCode.BAD_REQUEST.value, HttpStatusCode.FORBIDDEN.value, HttpStatusCode.NOT_FOUND.value)
# Answered with one of these, and all the same no refusal: too much was asked today, or at once, or the place in a long list
# is lost.
_PASSES = frozenset({"REQUEST_LIMIT_EXCEEDED", "QUERY_TIMEOUT", "INVALID_QUERY_LOCATOR"})
# So many people without a permission set are asked about once more (_read_people). With more, sets are missing.
_ASKED_AGAIN_AT_MOST = 100


def refused_for_good(error: BaseException) -> bool:
    """Whether Salesforce refused what was asked, rather than failing on it, giving up on it after two minutes or counting
    it against the allowance."""
    answer = salesforce_error(error)
    return answer is not None and answer.status in _REFUSED and answer.error_code not in _PASSES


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
        # By the kind of record that shows the fields, and the object they are of: what was asked, and the answer.
        self._hidden: dict[tuple[str, str], tuple[tuple[frozenset[str], frozenset[str]], frozenset[str]]] = {}
        # Per object, the fields asked about and the sets that show each: the same for every kind of record.
        self._showing: dict[str, tuple[frozenset[str], dict[str, set[str]]]] = {}
        # Of products and price books, those the sharing default opens to everybody in the company.
        self._open: frozenset[str] | None = None
        # Whether a restriction rule hides tasks from somebody, or may. The connector asks and notes it here.
        self.tasks_ruled: bool | None = None
        self.unread = False

    @property
    def people_read(self) -> bool:
        """Whether Salesforce gave the sets each person holds: then the connected user may read such lists."""
        return self._held is not None

    async def open_to_all(self, sobject: str) -> bool:
        """Whether the sharing default of ``sobject`` (``Product2``, ``Pricebook2``) opens its records to everybody in the
        company who may read that object. Not when Salesforce does not say so. Raises an answer that may pass."""
        if self._open is None:
            found: set[str] = set()
            try:
                async for page in self._rows(SHARING_DEFAULTS_SOQL):
                    found.update(
                        str(row.get("QualifiedApiName")) for row in page if row.get("InternalSharingModel") in _OPEN_TO_ALL
                    )
            except Exception as e:
                if not refused_for_good(e) and not isinstance(e, IncompleteListError):
                    raise
                found.clear()
            self._open = frozenset(found)
        return sobject in self._open

    async def hidden(
        self, sobject: str, fields: Collection[str], *, on: str | None = None, plain: Collection[str] = (),
    ) -> frozenset[str]:
        """Those of ``fields`` (``Object.Field``) somebody who can read ``sobject`` records may not see, in lower case.

        ``on``: the kind of record that shows them, where that is another (the email of a contact on a case). Then its
        readers count, and somebody who may not read ``sobject`` at all sees none of its fields, nor of ``plain``: the
        ones field-level security does not apply to, such as a name.

        Raises an answer that may pass (an outage, the spent request allowance): nothing can stand in for the rights."""
        asked = (frozenset(fields), frozenset(plain))
        key = (on or sobject, sobject)
        known = self._hidden.get(key)
        if known is None or known[0] != asked:
            try:
                hidden = await self._read(sobject, *asked, on=key[0])
            except Exception as e:
                if not refused_for_good(e) and not isinstance(e, IncompleteListError):
                    raise
                self.unread = True
                hidden = frozenset(field.lower() for field in asked[0] | asked[1])
            known = self._hidden[key] = (asked, hidden)
        return known[1]

    async def _read(self, sobject: str, fields: frozenset[str], plain: frozenset[str], *, on: str) -> frozenset[str]:
        if not fields and not plain:
            return frozenset()
        if self._held is None:
            await self._read_people()
        readers = [held for held in self._held or () if held & self._reading[READ_AS[on]]]
        if on != sobject and sobject not in _READ_BY_ALL and any(not held & self._reading[sobject] for held in readers):
            return frozenset(field.lower() for field in fields | plain)
        if not fields:
            return frozenset()
        showing = await self._sets_showing(sobject, fields)
        return frozenset(
            field for field in map(str.lower, fields) if any(not held & showing[field] for held in readers)
        )

    async def _sets_showing(self, sobject: str, fields: frozenset[str]) -> dict[str, set[str]]:
        """The permission sets that show each of ``fields``, by its name in lower case."""
        known = self._showing.get(sobject)
        if known is None or known[0] != fields:
            showing: dict[str, set[str]] = defaultdict(set)
            names = ", ".join(f"'{field}'" for field in sorted(fields))
            async for page in self._rows(_SHOWING_SOQL.format(sobject=sobject, fields=names)):
                for row in page:
                    showing[str(row.get("Field")).lower()].add(row.get("ParentId"))
            known = self._showing[sobject] = (fields, showing)
        return known[1]

    async def _read_people(self) -> None:
        held: dict[str, set[str]] = {}
        everything: set[str] = set()
        tasks: set[str] = set()

        async def read(who: str = "", whose: str = "") -> None:
            async for page in self._rows(READERS_SOQL + who):
                held.update((row["Id"], set()) for row in page if row.get("Id"))
            async for page in self._rows(_HELD_SOQL.format(now=self._now) + whose):
                for row in page:
                    permission_set = row.get("PermissionSet") or {}
                    if permission_set.get("PermissionsViewAllData"):
                        everything.add(row["PermissionSetId"])
                    if permission_set.get("PermissionsActivitiesAccess"):
                        tasks.add(row["PermissionSetId"])
                    if row.get("AssigneeId") in held:
                        held[row["AssigneeId"]].add(row["PermissionSetId"])

        await read()
        # Somebody switched off, or added, between the two lists stands in the first alone. So who has no set is asked
        # about once more, before that counts as a list that is not whole.
        without = sorted(person for person, sets in held.items() if not sets)
        if 0 < len(without) <= _ASKED_AGAIN_AT_MOST:
            for person in without:
                del held[person]
            ids = "','".join(without)
            await read(f" AND Id IN ('{ids}')", f" AND AssigneeId IN ('{ids}')")
        reading: dict[str, set[str]] = defaultdict(set)
        async for page in self._rows(_READING_SOQL):
            for row in page:
                reading[row["SobjectType"]].add(row["ParentId"])
        # Everybody holds at least their profile's set, and the connector reads these records, so somebody may.
        if not held or not all(held.values()) or not reading:
            raise IncompleteListError
        reading["Task"] = tasks
        self._reading = {kind: reading[kind] | everything for kind in (*READ_AS.values(), "Contact", "Pricebook2")}
        self._held = {frozenset(sets) for sets in held.values()}
