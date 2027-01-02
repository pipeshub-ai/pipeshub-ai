"""What the connected Salesforce account sees of what PipesHub holds.

Salesforce does not say "you may not see this". A record, a person or a share the connected account has no right to is just
missing from the answer, as if it had been deleted or taken away. So an account that lost a right, or a smaller one
somebody signed in with, would empty PipesHub: first the access of everybody, then the records.

Each sync looks before it takes anything as gone (``look``). Of what the account sees in full by its own rights, whatever is
missing is gone. Of the rest Salesforce is asked which of the stored records it shows. People, accounts, deals, cases and
tasks are looked at one by one, and products where they are shared one by one. Else products, and always files, only as a
whole, as everybody reads all of them or they are not listed. What is not shown is out of sight, unless Salesforce's delete
log names it (``Sight.gone``), which has only what the account could see: it stays stored, and the admins hear which right is
missing. All the rest is followed as ever. A sync can take hours, so before something is taken away it looks again
(``look_again``). In a full run it also compares when the account was given what it holds (``given``): what a step did not
find while a right was gone for a while is not missing any more when it looks again.

The access people had to what is out of sight goes by the account, and not by how much is missing. Where the account holds
all it did at the last sync, somebody closed the records to it in Salesforce, as with a sharing default, and its answer
counts at once: nobody reads them (``Sight.steady``). Where the account is another one or holds less
(``LastSync.holds_less``), nobody can check that access, so it stays, for ``KEPT_UNCHECKED_DAYS`` from the first sync that
told the admins (``Sight.keeps``). Then the answer counts as well. The first sync that sees a record again opens it again.

What the account holds is what Salesforce tells it of that (``_held``). Without View Setup it hears neither its profile nor
its "View All" on single objects, and without View Roles not its role. When it loses one of these, which nobody can know,
what it does not see any more closes at once.

Where Salesforce gives no answer, nothing closes and no day is set, as the next sync may hear that the account lost nothing
(``Sight.unanswered``). After as many days without an answer its silence counts as one.

``ConnectedAccount`` keeps what one sync has to tell the next: whose account it was, of which org, what it held and what it
did not see. A sync notes it as soon as it knows, as it may stop long before its end.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.salesforce.api_errors import (
    ANOTHER_ORG,
    RequestUnanswered,
    not_told,
    refuses,
)
from app.connectors.sources.salesforce.sync_notices import stops_the_run
from app.connectors.sources.salesforce.sync_window import soql_datetime
from app.models.entities import RecordGroupType, RecordType

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.connectors.core.base.sync_point.sync_point import SyncPoint
    from app.connectors.sources.salesforce.deletions import IdPages
    from app.connectors.sources.salesforce.session import SignIn

# The kinds looked at: people, accounts, and the steps (steps.py) whose records people read, with their type in PipesHub.
USERS = "User"
ACCOUNTS = "Account"
FILES = "ContentVersion"
RECORD_KINDS: dict[str, RecordType] = {
    "Opportunity": RecordType.DEAL,
    "Case": RecordType.CASE,
    "Task": RecordType.TASK,
    "Product2": RecordType.PRODUCT,
    FILES: RecordType.FILE,
}
_KIND_OF = {record_type.value: kind for kind, record_type in RECORD_KINDS.items()}
# What the ids of the records that files are on start with.
_KIND_BY_ID = {"001": ACCOUNTS, "006": "Opportunity", "500": "Case", "00T": "Task"}
PRODUCTS = "Product2"
# Who holds which permission, and with it who may read products.
SETUP = "PermissionSetAssignment"
ROLES = "UserRole"
_WITH_ACCESS = frozenset({USERS, ACCOUNTS, SETUP, *RECORD_KINDS})
_ONE_BY_ONE = frozenset({USERS, ACCOUNTS, "Opportunity", "Case", "Task"})
# How long the access to what no account can check stays as it was.
KEPT_UNCHECKED_DAYS = 14
_KEPT_MS = KEPT_UNCHECKED_DAYS * 24 * 60 * 60 * 1000

_ACCOUNT_SYNC_POINT_KEY = "connected_account"
# One question's worth of ids (the URI limit, see file_links.py).
_SAMPLE = 300
# As the clean-up after a full sync has it (core/sync/full_sync_delete.py).
_FEW = 10
# The rights to see all there is of some kinds. An object can have a "View All" of its own; tasks and files have none.
_SEEN_BY = {
    "PermissionsViewAllData": {ACCOUNTS, *RECORD_KINDS}, "PermissionsViewAllUsers": {USERS}, "PermissionsViewSetup": {SETUP},
}
# One row, about the account that asks, whatever it may read.
_RIGHTS_SOQL = f"SELECT {', '.join(_SEEN_BY)} FROM UserPermissionAccess"
_SETS_SOQL = (
    "SELECT PermissionSetId FROM PermissionSetAssignment WHERE AssigneeId = '{user_id}' "
    "AND PermissionSet.HasActivationRequired = false AND (ExpirationDate = null OR ExpirationDate > {now})"
)
_VIEW_ALL_SOQL = (
    "SELECT SobjectType FROM ObjectPermissions WHERE PermissionsViewAllRecords = true "
    "AND SobjectType IN ('Account', 'Opportunity', 'Case') AND ParentId IN ('{sets}')"
)


@dataclass
class Sight:
    """What one sync found out, by kind."""

    # When it looked (ms); 0: it did not yet.
    now_ms: int = 0
    # The ends the last sync noted (``kept_until``), and since when a kind has had no answer (``unanswered``).
    told: Mapping[str, int] = field(default_factory=dict)
    silent_since: Mapping[str, int] = field(default_factory=dict)
    # The kinds looked at one by one.
    one_by_one: frozenset[str] = _ONE_BY_ONE
    # The account sees all of them by its own rights.
    sees_all: frozenset[str] = frozenset()
    # What else decides what it sees (``_held``), as it was at the first look: what the account loses after that may show
    # only in the next sync, which has to notice the loss. None: not asked, or not answered.
    held: Optional[frozenset[str]] = None
    # Whether anybody's access is written. It is not without a licence key.
    writes_access: bool = True
    # In a full run, what the account was given and when, at the first look (``given``).
    given: Optional[frozenset[str]] = None
    # Salesforce has no such kind for the account.
    refused: set[str] = field(default_factory=set)
    # It shows none of the stored ones, or less than half.
    hidden: set[str] = field(default_factory=set)
    # Of a kind looked at one by one: the stored ones it does not show, 15 characters of each id.
    missing: dict[str, set[str]] = field(default_factory=dict)
    # Those that Salesforce has deleted.
    deleted: set[str] = field(default_factory=set)
    # The kinds of which the answer to the account counts at once, as it holds all it did before.
    steady: frozenset[str] = frozenset()
    # Salesforce did not say what it holds, so nobody knows that.
    undecided: bool = False
    # It holds less than before, or nobody noted before what it held.
    dated: bool = True
    # Not read, as its records hang under a refused kind.
    waiting: set[str] = field(default_factory=set)
    # The question failed for another reason: nothing is taken as gone in this sync, and it is no fault of a right.
    unknown: set[str] = field(default_factory=set)
    # The ids stored of each kind. None: not needed so far.
    stored: Optional[Mapping[str, list[str]]] = None
    # The steps that read all the account is shown.
    read: set[str] = field(default_factory=set)

    @property
    def can_be_closed(self) -> frozenset[str]:
        """Of the kinds looked at one by one. A person is never closed or deleted, only not listed."""
        return self.one_by_one - {USERS}

    @property
    def unseen(self) -> set[str]:
        """The kinds of which the account does not see all that is stored."""
        return self.refused | self.hidden | {kind for kind, ids in self.missing.items() if ids}

    @property
    def unsure(self) -> set[str]:
        """The kinds of which a few are missing for the first time, for no reason to be seen: they may just have been
        deleted, and the delete log not say so yet. The next sync tells."""
        kinds = self.can_be_closed if self.undecided else self.steady
        return {kind for kind in kinds - self.told.keys() if 0 < len(self.missing.get(kind, ())) < _FEW}

    @property
    def to_tell(self) -> set[str]:
        """Of these the admins hear which right is missing."""
        return self.refused | (self.unseen - self.unsure - self.unanswered.keys())

    @property
    def unanswered(self) -> dict[str, int]:
        """The kinds of which Salesforce did not say what the account sees, or whether somebody closed what it does not see,
        and since when that is so (ms)."""
        return {kind: min(self.silent_since.get(kind, self.now_ms), self.now_ms)
                for kind in (self.unseen | self.unknown) & _WITH_ACCESS if self._has_no_answer(kind)}

    def _has_no_answer(self, kind: Optional[str]) -> bool:
        return kind in self.unknown or (
            self.undecided and kind in self.can_be_closed and kind not in self.refused and bool(self.missing.get(kind))
        )

    @property
    def closed(self) -> dict[str, int]:
        """How many records nobody reads as the account does not see them, for the kinds looked at one by one."""
        return {kind: len(self.missing[kind]) for kind in self.ended & self.missing.keys() - {USERS} - self.refused}

    @property
    def kept_until(self) -> dict[str, int]:
        """Until when the access to what is out of sight is kept (ms), 0 where it was closed at once. A kind that was seen
        since has no old end, one without an answer has none but what it had, and one nothing is stored of needs none."""
        return {
            kind: self.told.get(kind, 0 if self._is_over(kind) else self.now_ms + _KEPT_MS)
            for kind in (self.unseen | self.unknown) & _WITH_ACCESS
            if kind in self.told or (self._has_some(kind) and (self.dated or not self._has_no_answer(kind)))
        }

    def _has_some(self, kind: str) -> bool:
        return self.stored is None or bool(self.stored.get("Product2" if kind == SETUP else kind))

    @property
    def silent_until(self) -> dict[str, int]:
        """Until when access is kept for want of an answer (ms), by kind."""
        ends = self.kept_until
        return {kind: min(ends.get(kind) or since + _KEPT_MS, since + _KEPT_MS) for kind, since in self.unanswered.items()}

    @property
    def ended(self) -> frozenset[str]:
        """The kinds for which that is over, or never was."""
        return frozenset(filter(self._is_over, self.unseen | self.unknown))

    def _is_over(self, kind: Optional[str]) -> bool:
        end = self.told.get(kind)
        if self._has_no_answer(kind):
            return 0 < (end or 0) <= self.now_ms or self.silent_since.get(kind, self.now_ms) + _KEPT_MS <= self.now_ms
        return kind in self.steady and kind not in self.refused if end is None else end <= self.now_ms

    @property
    def over_by_day(self) -> set[str]:
        """The kinds of which the day has come on which access to what is out of sight ends. That is known as soon as it
        looked, unlike what somebody closed: for that the account must not have lost anything, and a later step may say so."""
        return {kind for kind in self.unseen - self.unknown if 0 < self.told.get(kind, 0) <= self.now_ms}

    def whole(self, *kinds: str) -> bool:
        """Whether what is missing of ``kinds`` (none: of all that people have access to) is gone, rather than out of
        sight."""
        return not (self.unseen | self.unknown | self.waiting) & (set(kinds) or _WITH_ACCESS - {SETUP})

    def hides(self, kind: Optional[str], external_id: Optional[str] = None) -> bool:
        """Whether a stored record or person is out of sight, or could not be asked about."""
        return (
            kind in self.refused or kind in self.hidden or kind in self.unknown
            or str(external_id or "")[:15] in self.missing.get(kind, ())
        )

    def hides_parent(self, record_id: str) -> bool:
        """``hides`` for the record a file is on."""
        return self.hides(_KIND_BY_ID.get(record_id[:3]), record_id)

    def keeps(self, kind: Optional[str], external_id: Optional[str] = None) -> bool:
        """Whether the access stored of a record or a person stays as it is."""
        return self.hides(kind, external_id) and not self._is_over(kind)

    def keeps_record(self, record: Mapping[str, Any]) -> bool:
        return self.keeps(kind_of(record), record.get("externalRecordId"))

    def stays(self, kind: Optional[str], external_id: Optional[str] = None) -> bool:
        """Whether a full sync leaves in its place what it did not find. Where access is not written, and so never closed,
        that ends on the same day."""
        return self.hides(kind, external_id) and (self.writes_access or not self._is_over(kind))

    def stays_on(self, record_id: str) -> bool:
        """``stays`` for the record a file is on."""
        return self.stays(_KIND_BY_ID.get(record_id[:3]), record_id)

    def keeps_file_on(self, record_id: str) -> bool:
        """Whether the access to a file that is not shown on this record stays as it is."""
        return self.keeps(FILES) or self.keeps(_KIND_BY_ID.get(record_id[:3]), record_id)

    def closes_file_on(self, record_id: str) -> bool:
        """Whether the access to a file that is not shown on this record is over."""
        return self.hides(FILES) and self._is_over(FILES) or (
            self.hides_parent(record_id) and self._is_over(_KIND_BY_ID.get(record_id[:3]))
        )

    def gone(self, kind: str, external_ids: Iterable[str]) -> None:
        """Salesforce has deleted these: they are not out of sight."""
        self.deleted.update(ext_id[:15] for ext_id in external_ids)
        if kind in self.missing:
            self.missing[kind] -= self.deleted

    def compare(self, last: LastSync, held: Optional[frozenset[str]]) -> None:
        """Settle what becomes of the access to what is out of sight, by what the account holds now (``held``)."""
        less = last.holds_less(self, held)
        # A clock that was ahead for one sync is not to keep it open for longer. And products that are open to all again have
        # none that somebody closed.
        self.told = {kind: min(end, self.now_ms + _KEPT_MS) for kind, end in last.kept_until.items()
                     if end or kind in self.one_by_one}
        if less:
            # What this put out of sight is kept for as long as anything, also where an earlier time was over.
            self.told = {
                kind: end for kind, end in self.told.items()
                if end > self.now_ms or kind not in self.one_by_one or (kind in self.refused and last.refused(kind))
            }
        self.steady = self.can_be_closed - self.sees_all if less is False else frozenset()
        self.undecided = less is None and last.held is not None
        self.dated = bool(less) or last.held is None

    def only_by_shares(self, kind: str) -> bool:
        """Whether the account sees single ones of ``kind``, and no right shows it all of them. What it does not see need
        not be gone then, also when nothing was out of sight so far."""
        return bool(self.now_ms) and kind in self.one_by_one - self.sees_all


def kind_of(record: Mapping[str, Any]) -> Optional[str]:
    """The Salesforce object of a stored record."""
    return _KIND_OF.get(str(record.get("recordType")))


async def look(
    rows: IdPages, sign_in: SignIn, last: LastSync, stored: Callable[[], Awaitable[Mapping[str, list[str]]]], now_ms: int,
    *, products_apart: bool = False,
) -> Sight:
    """What the account of ``sign_in`` sees of what PipesHub holds (``stored``: the ids, by kind). ``products_apart``: products
    are shared one by one. Raises an answer that ends the sync (``stops_the_run``)."""
    try:
        by_right = await _seen_by_right(rows, sign_in.user_id, now_ms)
    except Exception as e:
        if stops_the_run(e):
            raise
        by_right = None
    sight = Sight(
        now_ms=now_ms, silent_since=last.unanswered, sees_all=by_right or frozenset(),
        one_by_one=_ONE_BY_ONE | {PRODUCTS} if products_apart else _ONE_BY_ONE,
    )
    if by_right is not None and SETUP not in by_right:
        sight.hidden.add(SETUP)
    to_ask = [kind for kind in (USERS, ACCOUNTS, *RECORD_KINDS) if kind not in sight.sees_all or last.refused(kind)]
    if to_ask:
        sight.stored = await stored()
    for kind in to_ask:
        # View All Data shows nothing of a kind that the licence of the account does not have. Else it shows all of them.
        ids = set() if kind in sight.sees_all else {ext_id[:15] for ext_id in sight.stored.get(kind, ())}
        try:
            if kind in sight.one_by_one:
                sight.missing[kind] = await _missing(rows, kind, ids, named=False)
            elif await _mostly_missing(rows, kind, ids):
                sight.hidden.add(kind)
        except Exception as e:
            if stops_the_run(e):
                raise
            (sight.refused if refuses(e, "ContentDocumentLink" if kind == FILES else kind) else sight.unknown).add(kind)
    if by_right is not None:
        # After the kinds: what it lost before they were asked about must show here.
        sight.held = await _held(rows, sign_in.user_id, sees_all=sight.can_be_closed <= by_right)
    sight.compare(last, sight.held)
    return sight


async def look_again(
    rows: IdPages, sign_in: SignIn, sight: Sight, last: LastSync, kinds: Collection[str], now_ms: int,
) -> frozenset[str]:
    """Before something of ``kinds`` is taken away: the kinds of which the account sees less than when it looked, or may do.
    What is missing now of those looked at one by one is added to ``sight``, as is a kind that is refused or could not be
    asked about, and it is settled anew whether that closes at once. With no ``kinds``, only the last. Raises an answer that
    ends the sync, and where Salesforce does not tell the rights."""
    less = set()
    if not sight.sees_all.isdisjoint(kinds):
        less |= sight.sees_all - (await _seen_by_right(rows, sign_in.user_id, now_ms) or frozenset())
    for kind in sorted((sight.one_by_one & sight.sees_all).intersection(kinds) - sight.read - sight.refused - sight.unknown):
        # Its step did not tell whether the account may read it at all (``look``).
        try:
            await _missing(rows, kind, set(), named=False)
        except Exception as e:
            if stops_the_run(e):
                raise
            (sight.refused if refuses(e, kind) else sight.unknown).add(kind)
    for kind in sorted(filter(sight.only_by_shares, kinds)):
        if kind in sight.refused or kind in sight.unknown:
            continue
        before = sight.missing.get(kind, set())
        ids = {ext_id[:15] for ext_id in (sight.stored or {}).get(kind, ())} - before - sight.deleted
        try:
            missing = await _missing(rows, kind, ids, named=False) if ids else set()
        except Exception as e:
            if stops_the_run(e):
                raise
            (sight.refused if refuses(e, kind) else sight.unknown).add(kind)
            less.add(kind)
            continue
        if missing:
            sight.missing[kind] = before | missing
            less.add(kind)
    if any(sight.missing.get(kind) for kind in sight.steady.intersection(kinds or sight.steady)):
        sight.compare(last, await _held(rows, sign_in.user_id))
    return frozenset(less)


async def _told(rows: IdPages, soql: str) -> Optional[list[dict[str, Any]]]:
    """The answer to what the account asks about itself, None where it may not ask that."""
    try:
        return [row async for page in rows(soql, query_all=False) for row in page]
    except Exception as e:
        if not_told(e):
            return None
        raise


async def _seen_by_right(rows: IdPages, user_id: Optional[str], now_ms: int) -> Optional[frozenset[str]]:
    """The kinds the account sees all of by its own rights, None when Salesforce does not tell."""
    own = await _told(rows, _RIGHTS_SOQL)
    if not own:
        return None
    seen = {kind for right, kinds in _SEEN_BY.items() if own[0].get(right) is True for kind in kinds}
    if ACCOUNTS not in seen and SETUP in seen and user_id is not None:
        # No answer raises. Without these kinds the account would seem to have lost them.
        held = await _told(rows, _SETS_SOQL.format(user_id=user_id, now=soql_datetime(now_ms))) or ()
        sets = "','".join(sorted({str(row.get("PermissionSetId")) for row in held})[:_SAMPLE])
        seen.update(str(row.get("SobjectType")) for row in await _told(rows, _VIEW_ALL_SOQL.format(sets=sets)) or ())
    return frozenset(seen)


async def _held(rows: IdPages, user_id: Optional[str], *, sees_all: bool = False) -> Optional[frozenset[str]]:
    """Which user the account is, and what decides besides its rights which records it sees: its profile, its role with the
    one above that, and its groups. What it may not ask of these is left out: without View Setup its profile, without View
    Roles its role. Nothing of them matters while it ``sees_all``. None when Salesforce does not answer."""
    if user_id is None:
        return None
    held = {("user", user_id)}
    try:
        # Each apart: one field it may not ask for refuses the whole question.
        for soql in () if sees_all else (
            f"SELECT ProfileId FROM User WHERE Id = '{user_id}'",
            f"SELECT UserRoleId, UserRole.ParentRoleId FROM User WHERE Id = '{user_id}'",
            f"SELECT GroupId FROM GroupMember WHERE UserOrGroupId = '{user_id}'",
        ):
            for row in await _told(rows, soql) or ():
                held |= {(name, row.get(name)) for name in ("ProfileId", "UserRoleId", "GroupId")}
                held.add(("above", (row.get("UserRole") or {}).get("ParentRoleId")))
    except Exception as e:
        if stops_the_run(e):
            raise
        return None
    return frozenset(f"{what} {held_id}" for what, held_id in held if held_id)


async def given(rows: IdPages, user_id: Optional[str]) -> Optional[frozenset[str]]:
    """What the account was given that lets it see records, each with its date: a right or a group that was taken away and
    given back is another one. Not its role, which has no date of its own, and without View Setup its groups alone. None when
    Salesforce does not answer."""
    if user_id is None:
        return frozenset()
    try:
        sets = await _told(rows, "SELECT Id, PermissionSetId, PermissionSet.SystemModstamp FROM PermissionSetAssignment "
                                 f"WHERE AssigneeId = '{user_id}'") or []
        in_list = "','".join(sorted({str(row.get("PermissionSetId")) for row in sets})[:_SAMPLE])
        on_objects = await _told(
            rows, f"SELECT Id, SystemModstamp FROM ObjectPermissions WHERE ParentId IN ('{in_list}')",
        ) if sets else []
        groups = await _told(rows, f"SELECT Id, SystemModstamp FROM GroupMember WHERE UserOrGroupId = '{user_id}'")
    except Exception as e:
        if stops_the_run(e):
            raise
        return None
    dated = [(row, row) for row in (*(on_objects or ()), *(groups or ()))] + [(row, row.get("PermissionSet") or {}) for row in sets]
    return frozenset(f"{row.get('Id')} {on.get('SystemModstamp')}" for row, on in dated)


async def _mostly_missing(rows: IdPages, kind: str, ids: set[str]) -> bool:
    """Whether none of ``ids`` is shown, or less than half."""
    # Spread over all of them: an account may see what its own team made lately, and nothing else.
    asked = set(sorted(ids)[::-(-len(ids) // _SAMPLE) or 1])
    missing = len(await _missing(rows, kind, asked, named=True))
    return bool(missing) and (missing == len(asked) or (missing >= _FEW and missing * 2 > len(asked)))


async def _missing(rows: IdPages, kind: str, ids: set[str], *, named: bool) -> set[str]:
    """Which of ``ids``, 15 characters each, Salesforce does not show. Deleted ones that it shows count as seen: the account
    would see the record too. ``named``: ask for these, and not for all there are. With none, one record is asked for, so
    that a kind the account may not read is refused."""
    in_list = "','".join(sorted(ids)) if named else ""
    column = "Id"
    if kind == FILES:
        # The list of files leaves out other people's for an account without Query All Files, which finds their links all
        # the same. So files are looked for by their links, which Salesforce gives only for named files.
        if not ids:
            return set()
        column = "ContentDocumentId"
        soql = f"SELECT ContentDocumentId FROM ContentDocumentLink WHERE ContentDocumentId IN ('{in_list}')"
    else:
        soql = f"SELECT Id FROM {kind}" + (f" WHERE Id IN ('{in_list}')" if in_list else "" if ids else " LIMIT 1")
    missing = set(ids)
    async for page in rows(soql, query_all=kind != FILES):
        missing.difference_update(str(row.get(column))[:15] for row in page)
    return missing


async def stored_ids(
    store: DataStoreProvider, processor: DataSourceEntitiesProcessor, connector_id: str,
) -> dict[str, list[str]]:
    """The Salesforce ids of the people, accounts and records stored, by kind. A file stands for its document."""
    people = await processor.get_all_app_users(connector_id, raise_on_error=True)
    records, groups = await stored_nodes(store, connector_id)
    found: dict[str, set[str]] = defaultdict(set)
    found[USERS].update(str(user.source_user_id) for user in people if user.source_user_id)
    found[ACCOUNTS].update(
        str(group["externalGroupId"]) for group in groups
        if group.get("groupType") == RecordGroupType.SALESFORCE_ORG.value and group.get("externalGroupId")
    )
    for record in records:
        kind = kind_of(record)
        if kind is not None and record.get("externalRecordId") and not record.get("isDeleted"):
            # "<document id>-<record id>" for a file on a record.
            found[kind].add(str(record["externalRecordId"]).partition("-")[0])
    return {kind: list(ids) for kind, ids in found.items()}


async def stored_nodes(store: DataStoreProvider, connector_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The records and the record groups of the connector."""
    async with store.transaction() as tx_store:
        records = await tx_store.get_nodes_by_field_in(
            collection=CollectionNames.RECORDS.value, field="connectorId", values=[connector_id],
            return_fields=[
                "_key", "externalRecordId", "recordType", "isDeleted", "sourceCreatedAtTimestamp", "sourceLastModifiedTimestamp",
            ], raise_on_error=True,
        )
        groups = await tx_store.get_nodes_by_field_in(
            collection=CollectionNames.RECORD_GROUPS.value, field="connectorId", values=[connector_id],
            return_fields=["_key", "externalGroupId", "groupType"], raise_on_error=True,
        )
    return records or [], groups or []


async def note_kept(
    store: DataStoreProvider, processor: DataSourceEntitiesProcessor, connector_id: str, sight: Sight,
    asks_for_file: Callable[[str, Mapping[str, Any]], bool],
) -> None:
    """At the end of a full sync: what is stored of what it could not come to was kept, so that the clean-up after it takes
    out the rest alone (``Sight.stays``). It reads files by their list, which is a whole one only for an account that sees all
    of them by right (``_missing``). For any other each copy is kept that the filters ask for (``asks_for_file``: by the
    record it is on, and the copy), and those whose link is gone go with the next sync."""
    if not sight.now_ms or not processor.full_sync_running(connector_id):
        return
    if ROLES in sight.refused:
        async with store.transaction() as tx_store:
            roles = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.ROLES.value, field="connectorId", values=[connector_id],
                return_fields=["externalRoleId"], raise_on_error=True,
            )
        for role in roles or []:
            await processor.has_stored_permissions("role", connector_id, str(role.get("externalRoleId")), keep=True)
    lists_files = FILES in sight.sees_all and not sight.hides(FILES)
    if lists_files and sight.whole():
        return
    records, groups = await stored_nodes(store, connector_id)
    kept = []
    for record in records:
        kind, (own_id, _, parent_id) = kind_of(record), str(record.get("externalRecordId") or "").partition("-")
        if kind == FILES:
            keeps = (not lists_files or sight.stays_on(parent_id)) and asks_for_file(parent_id, record)
        else:
            keeps = kind in sight.waiting or sight.stays(kind, own_id)
        if keeps:
            kept.append(str(record.get("_key")))
    processor.note_kept_records(connector_id, kept)
    for group in groups:
        # The other groups are written by the step of their records, which may not have run.
        if group.get("groupType") != RecordGroupType.SALESFORCE_ORG.value or sight.stays(ACCOUNTS, group.get("externalGroupId")):
            await processor.note_kept_record_group(connector_id, str(group.get("externalGroupId")))


@dataclass(frozen=True)
class LastSync:
    """What the syncs before this one left noted; nothing, where they were of a version that did not."""

    org_id: Optional[str] = None
    user_id: Optional[str] = None
    # The kinds read to their end, and those out of sight.
    seen: frozenset[str] = frozenset()
    unseen: frozenset[str] = frozenset()
    # As ``Sight`` has them.
    kept_until: Mapping[str, int] = field(default_factory=dict)
    unanswered: Mapping[str, int] = field(default_factory=dict)
    saw_all: frozenset[str] = frozenset()
    held: Optional[frozenset[str]] = None
    # As ``record_waits.freed_before`` has it.
    freed_before: Mapping[str, int] = field(default_factory=dict)
    ended_early: bool = False
    # When the last one that went through all its steps began, and the first one.
    began_ms: int = 0
    first_ms: int = 0

    def refused(self, kind: str) -> bool:
        return kind in self.unseen and kind not in self.seen

    def by_another_than(self, sign_in: SignIn) -> bool:
        return self.user_id is not None and sign_in.user_id is not None and self.user_id != sign_in.user_id

    def holds_less(self, sight: Sight, held: Optional[frozenset[str]]) -> Optional[bool]:
        """Whether the account has no longer all it had (a right, its role, a group), or is another one. None: not known."""
        if self.held is None:
            return None
        if not all(map(self.refused, sight.refused)):
            return True
        return None if held is None else not (self.saw_all <= sight.sees_all and self.held <= held)


class ConnectedAccount:
    def __init__(self, sync_point: Callable[[], SyncPoint]) -> None:
        self._sync_point = sync_point
        # The org last compared with the one the records are from: a sign-in of it needs no second look.
        self._org_id: Optional[str] = None

    async def last_sync(self) -> LastSync:
        stored = await self._sync_point().read_sync_point(_ACCOUNT_SYNC_POINT_KEY) or {}
        return LastSync(
            stored.get("salesforceOrgId"), stored.get("salesforceUserId"),
            frozenset(stored.get("seenKinds") or ()), frozenset(stored.get("unseenKinds") or ()),
            kept_until=json.loads(stored.get("keptUntil") or "{}"), unanswered=json.loads(stored.get("unansweredSince") or "{}"),
            saw_all=frozenset(stored.get("sawAll") or ()),
            held=None if stored.get("held") is None else frozenset(stored["held"]),
            freed_before=json.loads(stored.get("freedBefore") or "{}"), ended_early=stored.get("endedEarly") is True,
            began_ms=stored.get("beganAt") or 0, first_ms=stored.get("firstAt") or 0,
        )

    async def refuse_another_org(self, sign_in: SignIn) -> None:
        """Raises ``RequestUnanswered`` for a sign-in of another org than the one the stored records are from: none of
        them exists there, so all of them would read as deleted."""
        if sign_in.org_id is None or sign_in.org_id == self._org_id:
            return
        known = (await self.last_sync()).org_id
        if known and known != sign_in.org_id:
            raise RequestUnanswered(
                ANOTHER_ORG, "PipesHub is signed in to another Salesforce org than the one these records come from. Sign "
                "in to the first one again from the connector's settings, and connect the other one as a new connector.",
            )
        if known:
            self._org_id = known

    async def note_org(self, sign_in: SignIn, last: LastSync) -> None:
        """Before the first record of an org is stored."""
        if sign_in.org_id and last.org_id is None:
            await self._note(salesforceOrgId=sign_in.org_id)

    async def note_look(self, last: LastSync, sight: Sight, **more: object) -> None:
        """What this sync found out so far, as it may stop before its end. That somebody closed something is not among it: it
        was not followed yet, and may show as a loss of the account in a later step. What the account holds stays as it was
        noted before where Salesforce did not tell."""
        saw_all, held = (last.saw_all, last.held) if sight.held is None else (sight.sees_all, sight.held)
        ends = {kind: end for kind, end in sight.kept_until.items() if end or kind in last.kept_until}
        await self._note(**{
            "seenKinds": sorted(last.seen - sight.refused), "unseenKinds": sorted(last.unseen | self._out(sight)),
            "keptUntil": json.dumps(ends, sort_keys=True), "unansweredSince": json.dumps(sight.unanswered, sort_keys=True),
            "sawAll": sorted(saw_all), "held": None if held is None else sorted(held), **more,
        })

    async def note_end(self, sign_in: SignIn, last: LastSync, sight: Sight, freed_before: Mapping[str, int]) -> None:
        """A sync went through all its steps. A kind it could not read, or ask about, stays as it was noted before."""
        seen = sight.read if last.by_another_than(sign_in) else sight.read | last.seen
        await self.note_look(
            last, sight, salesforceUserId=sign_in.user_id or last.user_id, seenKinds=sorted(seen - sight.refused),
            unseenKinds=sorted((last.unseen - (sight.read - sight.unknown)) | self._out(sight)),
            keptUntil=json.dumps(sight.kept_until, sort_keys=True), freedBefore=json.dumps(freed_before, sort_keys=True),
            endedEarly=False, beganAt=sight.now_ms, firstAt=last.first_ms or sight.now_ms,
        )

    async def note_ended_early(self, last: LastSync, sight: Sight) -> None:
        if sight.now_ms:
            await self.note_look(last, sight, endedEarly=True)
        elif not (await self.last_sync()).ended_early:
            await self._note(endedEarly=True)

    @staticmethod
    def _out(sight: Sight) -> set[str]:
        return (sight.refused | (sight.unseen - sight.unsure)) - {SETUP}

    async def _note(self, **values: object) -> None:
        # A full sync clears every checkpoint but those marked so.
        await self._sync_point().update_sync_point(_ACCOUNT_SYNC_POINT_KEY, {**values, "keepOnFullSync": True})
