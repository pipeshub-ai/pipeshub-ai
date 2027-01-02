"""Which stored company a Salesforce account is, and which stored person a contact or a lead is.

The Salesforce id tells, never the name or the address: two accounts can have one name, two contacts one address.

- An account's company is the organisation that the connector's ``prospect`` link names the account on
  (``AccountCompanies``).
- A contact or a lead is a person of its own, stored under the source key of its id (``CrmPeople``). The store holds one
  person per address and organisation, so of several with one address only the first stored carries it. An address is
  never moved from one person to another: a grant to somebody outside the organisation goes by it.

Earlier versions matched by name and by address, and their links do not name the connector. What they stored is kept
where the links say whose it is, and taken apart where two accounts, contacts or leads shared it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.record_organizations import (
    move_group_records,
)
from app.connectors.core.base.data_processor.record_people import is_programming_error
from app.connectors.core.base.data_store.graph_data_store import retries_timeouts
from app.connectors.core.interfaces.connector.identity import person_source_key
from app.modules.entity_resolution.organizations import (
    accounts_last,
    extracted_organization_id,
)
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.conditions import EQ, IS_NULL, IS_TRUE, Cond, EdgeSpec
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.graph_db.errors import (
    UniqueConstraintViolation,
    violates_unique_constraint,
)
from app.utils.error_class import failure_reason, retry_later

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
    from logging import Logger

    from app.connectors.core.base.data_store.data_store import TransactionStore
    from app.models.entities import Org, Person, RecordGroup
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    # An account of a page: its company, its record group, its prospect link and, once it bought, its customer link.
    # The prospect link's ``to_id`` is the key a new company would get.
    AccountRow = tuple[Org, RecordGroup, dict[str, Any], dict[str, Any] | None]

_ORGS = CollectionNames.ORGS.value
_PEOPLE = CollectionNames.PEOPLE.value
_GROUPS = CollectionNames.RECORD_GROUPS.value
_PROSPECT = CollectionNames.PROSPECT.value
_CUSTOMER = CollectionNames.CUSTOMER.value
_DEAL_OF = CollectionNames.DEAL_OF.value
_CONTACT = CollectionNames.CONTACT.value
_LEAD = CollectionNames.LEAD.value
_MEMBER_OF = CollectionNames.MEMBER_OF.value

# Saved with the checkpoint of a step that has read every account, contact or lead since they are matched by id.
MATCHED_BY_ID = {"matchedById": True}

# So many rows refused with none of their page saved: the store is at fault, not the rows.
_REFUSED_IN_A_ROW = 10

# People read at a time to find those of earlier versions.
_PAGE = 500

# Rows one transaction holds: each costs several calls to the store, and Neo4j ends a transaction after two minutes.
_ROWS_PER_TRANSACTION = 100

_Row = TypeVar("_Row")
_T = TypeVar("_T")
_P = ParamSpec("_P")


def changed_since(point: Mapping[str, Any]) -> int | None:
    """From when on a step reads changed accounts, contacts or leads: its checkpoint, or None (all of them, once) while
    what is stored may still be matched by name or by address."""
    return point.get("lastSyncTimestamp") if point.get("matchedById") else None


def _in_parts(rows: list[_Row], size: int) -> list[list[_Row]]:
    """Parts of ``size`` rows, the first one last: they are taken from the end."""
    return [rows[i:i + size] for i in range(0, len(rows), size)][::-1]


async def save_rows(
    rows: list[_Row], save: Callable[[list[_Row]], Awaitable[None]], skip: Callable[[_Row, Exception], None],
    may_write_again: Callable[[Exception, int], Awaitable[bool]] | None = None,
) -> None:
    """``save`` the rows of a page in parts; when the store refuses one, save each half, down to the rows it refuses, which
    go to ``skip`` with an error that holds no text of the store's (it can quote a name or an address). ``save`` asks for a
    real transaction (``explicit=True``), so that nothing stays of a part that is saved again.

    ``may_write_again`` is asked about every error, with the number of rows: when it says yes, the transaction ran out of
    time, and that part and all after it are saved in parts half as large.

    Raises at once when the store cannot answer, the call is wrong or the look-up before the write failed
    (``_no_rows_fault``), and after ``_REFUSED_IN_A_ROW`` rows were refused for a reason that is not their own and none
    was saved."""
    refused: list[tuple[_Row, Exception]] = []
    faults = 0
    saved = False
    parts = _in_parts(rows, _ROWS_PER_TRANSACTION)
    while parts:
        part = parts.pop()
        try:
            with retries_timeouts(explicit=True):
                await save(part)
            saved = True
        except Exception as exc:
            if may_write_again is not None and await may_write_again(exc, len(part)):
                parts = _in_parts([*part, *(row for later in reversed(parts) for row in later)], (len(part) + 1) // 2)
                continue
            if retry_later(exc) or is_programming_error(exc) or getattr(exc, "no_rows_fault", False):
                raise
            if len(part) > 1:
                half = len(part) // 2
                parts += [part[half:], part[:half]]
                continue
            if not saved and not _refuses_the_row(exc):
                faults += 1
                if faults == _REFUSED_IN_A_ROW:
                    raise
            refused.append((part[0], exc))
    for row, error in refused:
        skip(row, error if isinstance(error, SchemaValidationError) else RuntimeError(failure_reason(error)))


def _no_rows_fault(ask: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
    """For finding out what is stored before the rows of a page are written: an error there is the store's, never a
    row's, and ``save_rows`` raises it. It stays as it is, for the transaction to tell whether to run again."""
    @wraps(ask)
    async def asked(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return await ask(*args, **kwargs)
        except Exception as exc:
            exc.no_rows_fault = True  # type: ignore[attr-defined]
            raise
    return asked


def _refuses_the_row(error: Exception) -> bool:
    return isinstance(error, (SchemaValidationError, UniqueConstraintViolation)) or violates_unique_constraint(str(error))


def _key_of(node: Mapping[str, Any]) -> str:
    return str(node.get("_key") or node.get("id"))


def _end_of(edge: Mapping[str, Any], end: str) -> str:
    """The key of the node at the ``from`` or ``to`` end of a stored edge, in either shape a store answers."""
    return str(edge.get(f"{end}_id") or str(edge.get(f"_{end}") or "").split("/", 1)[-1])


async def _still_there(tx: TransactionStore, connectors: list[str]) -> list[str]:
    """Those of ``connectors`` that still sync: neither gone nor being deleted."""
    if not connectors:
        return []
    apps = await tx.get_nodes_by_field_in(CollectionNames.APPS.value, "id", connectors, ["id", "status"], raise_on_error=True)
    return [_key_of(app) for app in apps if app.get("status") != APP_STATUS_DELETING]


@dataclass
class Placed:
    """What one transaction did with the accounts of a page."""

    new: set[str] = field(default_factory=set)              # accounts that had no company yet
    left: set[str] = field(default_factory=set)             # companies no account has any more
    moved: dict[str, list[str]] = field(default_factory=dict)   # record group -> the companies its records may still name


class AccountCompanies:
    """The company of each account of one connector, by account id."""

    def __init__(self, org_id: str, connector_id: str) -> None:
        self._org_id, self._connector_id = org_id, connector_id
        self._loaded = False
        self._own: dict[str, str] = {}
        # What a link names the account on that is not this connector's: (the connector or "", the company).
        self._others: dict[str, list[tuple[str, str]]] = {}
        self._held: set[str] = set()
        self._known: dict[str, str] | None = None      # every company of the organisation: key -> name

    def next_page(self) -> None:
        """Read the list of companies again: documents may have named new ones since."""
        self._known = None

    async def load(self, tx: TransactionStore) -> None:
        """Read the organisation's account links, once. Raises when they cannot be read: as "no links", every account
        would get a second company."""
        if self._loaded:
            return
        for edge in await tx.get_edges_from_node(f"{_ORGS}/{self._org_id}", _PROSPECT, raise_on_error=True):
            company, account_id, connector = _end_of(edge, "to"), edge.get("externalId"), edge.get("connectorId")
            self._held.add(company)
            if account_id and connector == self._connector_id:
                self._own[account_id] = company
            elif account_id:
                self._others.setdefault(account_id, []).append((connector or "", company))
        self._loaded = True

    def of(self, account_id: str | None) -> str | None:
        """The company of an account: never one that only another connector links."""
        if not account_id:
            return None
        connector, company = min(self._others.get(account_id, ()), default=(None, None))
        return self._own.get(account_id) or (company if connector == "" else None)

    @_no_rows_fault
    async def place(
        self, tx: TransactionStore, rows: Sequence[AccountRow],
        own_external_orgs: Callable[[TransactionStore, list[dict]], Awaitable[list[dict]]],
    ) -> Placed:
        """Set the key of each account's company (``org.id``).

        An account this connector has not linked by id keeps a company stored for it, unless another account has it
        too: then it gets one of its own, and the last of those that shared it keeps it. A new account takes over an
        organisation of its name that is no account's yet (documents named it first). Every key is set anew on each
        call: a transaction that lost to another writer runs again."""
        await self.load(tx)
        placed = Placed()
        known: dict[str, str] | None = None      # every company of the organisation: key -> name
        unclaimed: set[str] = set()      # those of them no account has
        unclaimed_by_name: dict[str, str] = {}
        taken: set[str] = set()
        for org, group, prospect, _ in rows:
            account_id = group.external_group_id
            company = self._own.get(account_id)
            if company is None:
                if known is None:
                    if self._known is None:
                        nodes = await own_external_orgs(tx, await tx.get_all_orgs(is_external=True, raise_on_error=True))
                        self._known = {_key_of(node): node.get("name") or "" for node in accounts_last(nodes)}
                    known = self._known
                    unclaimed = known.keys() - self._held
                    unclaimed_by_name = {name: key for key, name in known.items() if key in unclaimed}
                linked = sorted(known.keys() & {
                    _end_of(edge, "to")
                    for edge in await tx.get_edges_from_node(f"{_GROUPS}/{group.id}", _DEAL_OF, raise_on_error=True)
                })
                # Its own link goes first: whoever links a company after that is another account.
                await tx.delete_edges_from(group.id, _GROUPS, _DEAL_OF)
                named = sorted(key for _, key in self._others.get(account_id, ()) if key in known)
                stored = list(dict.fromkeys([*linked, *named]))
                free = [key for key in stored if key not in taken and not await self._has_an_account(tx, key)]
                if free:
                    company = next((key for key in free if known[key] == org.name), free[0])
                    placed.left.update(key for key in free if key != company)
                elif not stored:
                    for key in (unclaimed_by_name.get(org.name), extracted_organization_id(self._org_id, org.name)):
                        # Asked again: another connector can have made or taken it since this step began.
                        if key in unclaimed and key not in taken and not await tx.get_edges_to_node(f"{_ORGS}/{key}", _PROSPECT, raise_on_error=True):
                            company = key
                            break
                if not linked:
                    placed.new.add(account_id)
                elif others := [key for key in stored if key != company]:
                    placed.moved[group.id] = others
            org.id = company or prospect["to_id"]
            taken.add(org.id)
        for key in sorted(placed.left):
            for link in (_PROSPECT, _CUSTOMER):
                await tx.delete_edges_to(to_id=key, to_collection=_ORGS, collection=link)
        return placed

    async def _has_an_account(self, tx: TransactionStore, company: str) -> bool:
        """Whether the record group of an account links it: not one of a connector that is being deleted."""
        groups = [_end_of(edge, "from") for edge in await tx.get_edges_to_node(f"{_ORGS}/{company}", _DEAL_OF, raise_on_error=True)]
        if not groups:
            return False
        found = await tx.get_nodes_by_field_in(_GROUPS, "id", groups, ["id", "connectorId"], raise_on_error=True)
        connectors = {group.get("connectorId") for group in found}
        return self._connector_id in connectors or bool(await _still_there(tx, sorted(c for c in connectors if c)))

    async def move_records(self, tx: TransactionStore, rows: Sequence[AccountRow], placed: Placed, logger: Logger) -> None:
        """Link the deals, cases and tasks of the accounts whose company changed to the one they have now, once it is stored."""
        to = {group.id: org.id for org, group, _, _ in rows if group.id in placed.moved}
        if to:
            former = sorted({key for others in placed.moved.values() for key in others})
            await move_group_records(tx, to, self._connector_id, former, logger)

    def settle(self, rows: Sequence[AccountRow]) -> None:
        """Keep what a committed transaction stored, for the pages after it."""
        for org, group, _, _ in rows:
            self._own[group.external_group_id] = org.id
            self._held.add(org.id)


def removable_company(org_id: str) -> dict[str, Any]:
    """``delete_nodes_if``: an account's company goes unless something but its contacts still links it (a document that names it)."""
    return {
        "conditions": [Cond("parentOrgId", EQ, org_id), Cond("isExternal", IS_TRUE)],
        "unless_edges": [EdgeSpec()], "ignore_edges": [EdgeSpec(_MEMBER_OF, "in")],
    }


@dataclass(frozen=True)
class PersonRow:
    """A contact or a lead of a page; ``person`` is None for one deleted in Salesforce."""

    id: str
    email: str | None
    person: Person | None = None
    link: dict[str, Any] = field(default_factory=dict)
    account_id: str | None = None
    member_of: dict[str, Any] = field(default_factory=dict)


@dataclass
class PeoplePage:
    """What one transaction does with the people of a page."""

    people: list[Person] = field(default_factory=list)
    links: list[dict[str, Any]] = field(default_factory=list)
    memberships: list[dict[str, Any]] = field(default_factory=list)
    let_go: list[dict[str, Any]] = field(default_factory=list)
    left: dict[str, str | None] = field(default_factory=dict)     # persons no contact or lead has any more -> their address
    waiting: dict[str, str] = field(default_factory=dict)      # an address another contact or lead has -> the person stored without it
    unchanged: int = 0


class CrmPeople:
    """The people of one connector's contacts, or of its leads: ``link`` is the edge from the organisation to them.

    ``orgs`` are the values of ``orgId`` a person of the organisation can have. With ``companies`` (contacts) a person
    is linked to its account's company, and one that did not change in Salesforce is not written again."""

    def __init__(
        self, link: str, *, org_id: str, orgs: frozenset[str | None], connector_name: object, connector_id: str,
        companies: AccountCompanies | None = None,
    ) -> None:
        self._link, self._org_id, self._orgs = link, org_id, orgs
        self._connector_name, self._connector_id = connector_name, connector_id
        self._companies = companies

    async def write(self, tx: TransactionStore, rows: list[PersonRow]) -> PeoplePage:
        """Store the people of a page and their links. Changes none of ``rows``: a transaction that lost to another
        writer runs again."""
        page = await self._look_up(tx, rows)
        if page.let_go:      # first: a person that changed its address gives its source key to the new one
            await tx.batch_update_nodes(page.let_go, _PEOPLE)
        if page.people:
            await tx.batch_upsert_people(page.people)
            await tx.batch_create_edges(page.links, collection=self._link)
        if page.memberships:
            await tx.batch_create_edges(page.memberships, collection=_MEMBER_OF)
        return page

    @_no_rows_fault
    async def _look_up(self, tx: TransactionStore, rows: list[PersonRow]) -> PeoplePage:
        """Who each row is among the stored people, and what to write. The links of those to be written are gone after it."""
        page = PeoplePage()
        keys = {row.id: person_source_key(self._connector_name, self._connector_id, row.id) for row in rows}
        own = {node["sourceKey"]: node for node in await self._stored(tx, "sourceKey", list(keys.values()))}
        asked = sorted({row.email for row in rows if row.email and own.get(keys[row.id], {}).get("email") != row.email})
        holders = {node["email"]: node for node in await self._stored(tx, "email", asked)} if asked else {}
        if self._companies is not None and any(row.account_id for row in rows):
            await self._companies.load(tx)

        given: set[str] = set()
        for row in rows:
            node = stored = own.get(keys[row.id])
            if node is None and row.email in holders:
                node = await self._stored_for(tx, row, holders[row.email])
            if node is not None and (row.person is None or node.get("email") not in (None, row.email)):
                # Deleted, or at another address now: the address and what was granted to it stay where they are.
                await self._unlink(tx, _key_of(node))
                page.let_go.append({"_key": _key_of(node), "phone": None, **({"sourceKey": None} if row.person is not None else {})})
                page.left[_key_of(node)] = node.get("email")
                node = stored = None
            if row.person is None:
                continue
            has_address = node is not None and node.get("email") == row.email
            carries = has_address or (row.email not in holders and row.email not in given)
            if not carries and self._may_go(holders.get(row.email)):
                page.waiting.setdefault(row.email, _key_of(node) if node is not None else row.person.id)
            if (
                self._companies is not None and stored is not None and has_address == carries
                and stored.get("updatedAtTimestamp") == row.link["updatedAtTimestamp"]
            ):
                page.unchanged += 1
                continue
            if node is not None:
                await self._unlink(tx, _key_of(node))
            if carries:
                given.add(row.email)
            company = self._companies.of(row.account_id) if self._companies is not None else None
            person = row.person.model_copy(update={
                "id": _key_of(node) if node is not None else row.person.id,
                "source_key": keys[row.id],
                "email": row.email if carries else None,
                # Another source's name for them: a contact has none of its own to put in its place.
                "full_name": node.get("fullName") if node is not None else None,
                # Not unchanged while its account is not stored (refused, or hidden from us): a full sync then links it.
                **({"updated_at": 0} if row.account_id and company is None else {}),
            })
            page.people.append(person)
            page.links.append({
                "from_id": self._org_id, "from_collection": _ORGS, **row.link,
                "to_id": person.id, "to_collection": _PEOPLE,
            })
            if company is not None:
                page.memberships.append({
                    **row.member_of, "from_id": person.id, "from_collection": _PEOPLE,
                    "to_id": company, "to_collection": _ORGS,
                })
        return page

    def _may_go(self, holder: Mapping[str, Any] | None) -> bool:
        """Whether this step may still let go of the person: a contact or a lead of this connector, or of an earlier version."""
        own = f"{self._connector_id}:"
        return holder is not None and (holder.get("sourceKey") or own).startswith(own)

    async def give_addresses(self, tx: TransactionStore, people: dict[str, str]) -> None:
        """``people``: an address -> the person stored without it. Each that still has none gets it, if it is still free."""
        taken = {node["email"] for node in await self._stored(tx, "email", sorted(people))}
        without = {_key_of(node) for node in await self._stored(tx, "id", sorted(people.values())) if not node.get("email")}
        if given := [{"_key": key, "email": address} for address, key in people.items() if address not in taken and key in without]:
            await tx.batch_update_nodes(given, _PEOPLE)

    async def of_earlier_versions(self, graph: IGraphDBProvider) -> AsyncIterator[dict[str, str | None]]:
        """The people linked as a contact (or a lead) that are stored without a source key."""
        after: str | None = ""
        while after is not None:
            rows = await graph.get_documents_paginated(
                _PEOPLE, limit=_PAGE, sort_field="_key", after_key=after, filters={"orgId": self._org_id},
                conditions=[Cond("sourceKey", IS_NULL)], return_fields=["_key", "email"], raise_on_error=True,
            )
            keys = [str(row["_key"]) for row in rows]
            after = keys[-1] if len(keys) == _PAGE else None
            if linked := await graph.keys_with_edges(_PEOPLE, keys, match=[EdgeSpec(self._link, "in", _ORGS)]):
                yield {str(row["_key"]): row.get("email") for row in rows if str(row["_key"]) in linked}

    async def let_go_of_former(self, tx: TransactionStore, people: dict[str, str | None]) -> dict[str, str | None]:
        """Unlink those of ``people`` (``of_earlier_versions``) whose contact or lead has a person of its own by now: an
        earlier version gave it a second one when its address changed. Returns them."""
        own: dict[str, str] = {}
        for key in people:
            if link := await tx.get_edge(self._org_id, _ORGS, key, _PEOPLE, self._link, raise_on_error=True):
                own[key] = person_source_key(self._connector_name, self._connector_id, link.get("externalId"))
        stored = {node["sourceKey"] for node in await self._stored(tx, "sourceKey", sorted(set(own.values())))} if own else set()
        former = {key for key, source_key in own.items() if source_key in stored}
        for key in former:
            await self._unlink(tx, key)
        if former:
            await tx.batch_update_nodes([{"_key": key, "phone": None} for key in former], _PEOPLE)
        return {key: people[key] for key in former}

    async def _stored(self, tx: TransactionStore, by: str, values: list[str]) -> list[dict[str, Any]]:
        nodes = await tx.get_nodes_by_field_in(collection=_PEOPLE, field=by, values=values, raise_on_error=True)
        return [node for node in nodes or [] if node.get("orgId") in self._orgs]

    async def _stored_for(self, tx: TransactionStore, row: PersonRow, holder: dict[str, Any]) -> dict[str, Any] | None:
        """``holder``, the person who has the row's address, when it was stored for this very contact or lead: by an
        earlier version (no source key, and our link names the id) or by a connector that is gone. When it is another
        contact's or lead's, a link an earlier version left on it for this one goes."""
        link = await tx.get_edge(
            self._org_id, _ORGS, _key_of(holder), _PEOPLE, self._link, raise_on_error=True,
        )
        linked = bool(link) and link.get("externalId") == row.id
        if not holder.get("sourceKey"):
            if not linked:
                return None
            # One contact or one lead from now on: an earlier version could leave a link of the other kind here.
            await self._unlink(tx, _key_of(holder), _CONTACT, _LEAD)
            return holder
        connector, _, source_id = holder["sourceKey"].rpartition(":")
        if source_id == row.id:      # read by another connector from the same Salesforce: the link is that one's
            return None if await _still_there(tx, [connector]) else holder
        if linked:
            await self._unlink(tx, _key_of(holder))
        return None

    async def _unlink(self, tx: TransactionStore, person_id: str, *links: str) -> None:
        links = links or (self._link,)
        for link in links:
            await tx.delete_edges_to(to_id=person_id, to_collection=_PEOPLE, collection=link)
        if _CONTACT in links:
            await tx.delete_edges_from(from_id=person_id, from_collection=_PEOPLE, collection=_MEMBER_OF)
