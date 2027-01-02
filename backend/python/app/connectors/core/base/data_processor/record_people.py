"""Links from a record to the people it names.

Two sources of people:

- Typed records carry them as fields of their type document: a mail's sender
  and recipients, a ticket's assignee, a pull request's reviewers. One
  extractor per type turns those into links (``_TYPED_LINKS``).
- Any record can carry ``SourcePerson`` values on the base ``Record``: who
  authored, created, last modified and owns it, as the source reports them
  for the current version. Connectors fill them; the generic extractor reads
  them.

Each link is resolved to an organisation member (``users``) by the
connector's user id, then by email. Someone who is not a member gets a
``people`` node when a connector names them in an authorship or ticket role;
mail recipients do not, or every outside address on every
mail would become a node. Bcc recipients are never linked.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from email.utils import getaddresses, parseaddr
from typing import TYPE_CHECKING, Protocol

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EntityOrigin,
    EntityRelations,
)
from app.connectors.core.base.data_processor.chat_authors import writes_chat_authors
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    MAX_COMMENTERS_PER_RECORD,
    comment_record_types,
    writes_commenters,
)
from app.connectors.core.base.data_processor.partial_marks import PARTIAL_MARK_OF
from app.connectors.core.interfaces.connector.identity import (
    legacy_source_key,
    person_source_key,
)
from app.models.entities import (
    CommentRecord,
    DealRecord,
    MailRecord,
    MessageRecord,
    Person,
    ProjectRecord,
    PullRequestRecord,
    RecordType,
    TicketRecord,
)
from app.schema.node_validator import SchemaValidationError
from app.utils.error_class import log_failure
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from logging import Logger

    from app.models.entities import Commenter, Record, SourcePerson, User

# Edges per record. A mail to an all-hands list would otherwise write one
# edge per member; past this the record links the first ones only.
MAX_LINKED_PEOPLE = 100
# Distinct people looked up per record. Each lookup is a query inside the
# record's sync transaction, and most recipients of a large mail are not
# members, so the edge cap alone does not bound the work.
MAX_PERSON_LOOKUPS = 200

# Roles a record names one person in. The first link in each is kept (a typed field's before the base record's
# SourcePerson), so a record never holds two people in one; the record query reads someone else in one of these
# roles as ruling a person out (``record_fields.SINGLE_PERSON_ROLES``).
SINGLE_PERSON_EDGES: frozenset[EntityRelations] = frozenset({
    EntityRelations.REPORTED_BY, EntityRelations.CREATED_BY, EntityRelations.AUTHORED_BY,
    EntityRelations.LAST_MODIFIED_BY, EntityRelations.LEAD_BY,
})
# (connector, record type) whose records hold several writers' content: a Slack chat record is a run of messages,
# each with its own writer, so every writer is an author of it. Keyed by connector, not by record type alone: another
# source's message (a custom source pushes one message per record) names one author, and no author edge there is none.
MULTI_AUTHOR_SOURCES: frozenset[tuple[str, str]] = frozenset(
    (connector.value, RecordType.MESSAGE.value) for connector in (Connectors.SLACK, Connectors.SLACK_WORKSPACE))


def _value(x: object) -> object:
    return getattr(x, "value", x)


def holds_one_person(edge_type: EntityRelations, record_type: object, connector: object) -> bool:
    """Whether a record of ``record_type`` from ``connector`` names at most one person in ``edge_type``."""
    if edge_type is EntityRelations.AUTHORED_BY and (_value(connector), _value(record_type)) in MULTI_AUTHOR_SOURCES:
        return False
    return edge_type in SINGLE_PERSON_EDGES


# (connector, record type, edge) a connector writes for some of its records only: the source tells the role on some
# records and not others, and a record it did not tell keeps no edge (``Record.people_unknown``). Once one record has
# the edge the role carriers say the record type carries it, so the record query reads a record of such a pair with no
# edge as not known, never as "nobody holds it". An edge still decides.
PARTIAL_ROLE_WRITERS: frozenset[tuple[str, str, EntityRelations]] = frozenset({
    # Dropbox names who last changed a file only inside a shared folder (``FileSharingInfo.modified_by``).
    (Connectors.DROPBOX.value, RecordType.FILE.value, EntityRelations.LAST_MODIFIED_BY),
    # Google Drive gives no address for some people, and such a person is not linked (``drive_people.set_drive_people``);
    # the direct shares are not told when a parent's sharing could not be read (``drive_people.drive_shared_with``).
    *((connector.value, RecordType.FILE.value, edge)
      for connector in (Connectors.GOOGLE_DRIVE, Connectors.GOOGLE_DRIVE_WORKSPACE) for edge in (
        EntityRelations.LAST_MODIFIED_BY, EntityRelations.OWNED_BY, EntityRelations.SHARED_WITH)),
    # Box lists an item's collaborations only on a whole read made with a licence key.
    (Connectors.BOX.value, RecordType.FILE.value, EntityRelations.SHARED_WITH),
})

# The record query's line for a total that names a person in one of a connector's ``PARTIAL_ROLE_WRITERS`` roles: such a
# record with no edge may be that person's, so the total is not exact. One fixed line per connector.
_DRIVE_PARTLY = ("not exact: Google Drive does not give every person's address, so a file's owner, last editor or the "
                 "people it was shared with are not always known")
PARTIAL_ROLE_NOTES: dict[str, str] = {
    Connectors.DROPBOX.value: "not exact: Dropbox does not say who last changed a file outside a shared folder",
    Connectors.GOOGLE_DRIVE.value: _DRIVE_PARTLY,
    Connectors.GOOGLE_DRIVE_WORKSPACE.value: _DRIVE_PARTLY,
    Connectors.BOX.value: "not exact: Box does not always say whom a file was shared with directly",
}

# (connector, record type, edge) a connector never tells, though an older build of it wrote the edge. Such an edge stays
# on a record not synced since (the next sync's replace removes it), so it is not read: the record query rows leave it
# out (``record_query_rows.drop_untold_people``) and the record query reads the role as not carried, never "nobody".
UNTOLD_ROLES: frozenset[tuple[str, str, EntityRelations]] = frozenset({
    # Drive's File has no creator field and ownership can be transferred, so the single owner is not the author.
    *((connector.value, RecordType.FILE.value, EntityRelations.AUTHORED_BY)
      for connector in (Connectors.GOOGLE_DRIVE, Connectors.GOOGLE_DRIVE_WORKSPACE)),
})


def role_told(connector: object, record_type: object, edge: object) -> bool:
    """Whether ``connector`` may name someone in ``edge`` on a record of ``record_type`` (not in ``UNTOLD_ROLES``)."""
    return (_value(connector), _value(record_type), _value(edge)) not in _UNTOLD


_UNTOLD = frozenset((connector, kind, edge.value) for connector, kind, edge in UNTOLD_ROLES)

# Edge types added with this module. During a rolling deploy an older pod can
# restore an ArangoDB schema whose edge-type enum lacks them; these edges are
# derived data that a later sync or the backfill repairs, so a rejected write
# of them is logged, not raised, and never fails the record's sync.
_NEW_EDGE_TYPES = frozenset({
    EntityRelations.AUTHORED_BY.value, EntityRelations.ADDRESSED_TO.value,
    EntityRelations.REVIEWED_BY.value, EntityRelations.OWNED_BY.value,
    EntityRelations.LAST_MODIFIED_BY.value, EntityRelations.SHARED_WITH.value,
    EntityRelations.COMMENTED_BY.value,
})

_ARANGO_SCHEMA_VIOLATION = 1620

# Roles in which someone who is not a member still gets a person node.
_PERSON_NODE_ROLES = frozenset(EntityRelations) - {EntityRelations.ADDRESSED_TO}

# _PersonResolver._member's answer for a user of another org: no member here,
# and no person node either.
_ANOTHER_ORG = object()

LINKED_RECORD_TYPES = (TicketRecord, ProjectRecord, MailRecord, CommentRecord, PullRequestRecord, DealRecord)


@dataclass(frozen=True)
class PersonLink:
    """One person a record names, by the connector's user id and/or email."""

    edge_type: EntityRelations
    email: str | None = None
    source_id: str | None = None
    source_timestamp: int | None = None
    display_name: str | None = None
    # False when ``source_id`` is not the source's account id (``SourcePerson.is_account_id``).
    is_account_id: bool = True


class PeopleStore(Protocol):
    async def get_users_by_emails(
        self, emails: list[str], *, raise_on_error: bool = False, org_id: str,
    ) -> dict[str, User]: ...
    async def get_user_by_source_id(
        self, source_user_id: str, connector_id: str, *, raise_on_error: bool = False,
    ) -> User | None: ...
    async def get_person_by_email(
        self, email: str, org_id: str, *, raise_on_error: bool = False,
    ) -> Person | None: ...
    async def get_person_by_source_key(self, source_key: str, org_id: str) -> Person | None: ...
    async def upsert_person_by_email(self, person: Person, *, raise_on_error: bool = False) -> str | None: ...
    async def upsert_person_by_source_key(self, person: Person, *, raise_on_error: bool = False) -> str | None: ...
    async def batch_update_nodes(self, nodes: list[dict], collection: str) -> bool | None: ...
    async def replace_record_entity_relations(
        self, record_id: str, to_collections: list[str], origin: str, edges: list[dict],
        *, keep_edge_types: Collection[str] = (),
    ) -> Collection[str] | None: ...
    def is_transient_error(self, error: BaseException) -> bool: ...


def _address(raw: str | None) -> str | None:
    """The bare address in ``raw`` ("Name <a@b.com>" or "a@b.com"), lowercased."""
    if not raw:
        return None
    address = parseaddr(raw)[1].strip().lower()
    return address if "@" in address else None


def _addresses(raw: list[str]) -> list[str]:
    """Bare addresses from a recipient list. Parsed as one header, since a
    connector that split the header on every comma leaves a display name
    with a comma ("Doe, John" <j@x.com>) in two pieces."""
    found = getaddresses([", ".join(r for r in raw if r)])
    return [a.strip().lower() for _, a in found if "@" in a]


def _first(*values: int | None) -> int | None:
    return next((v for v in values if v is not None), None)


_TYPED_LINKS: dict[type, Callable[[Record], list[PersonLink]]] = {}


def _links_for(record_type: type) -> Callable[[Callable[..., list[PersonLink]]], Callable[..., list[PersonLink]]]:
    def register(extract: Callable[..., list[PersonLink]]) -> Callable[..., list[PersonLink]]:
        _TYPED_LINKS[record_type] = extract
        return extract
    return register


@_links_for(TicketRecord)
def _ticket_links(ticket: TicketRecord) -> list[PersonLink]:
    if ticket.is_email_hidden:
        # The "email" fields then hold the connector's native ids.
        assignee_ids = [sid for sid in ticket.assignee_source_id or [] if sid]
        assignee_name = ticket.assignee if len(assignee_ids) == 1 else None
        links = [
            PersonLink(EntityRelations.ASSIGNED_TO, source_id=sid, display_name=assignee_name,
                       source_timestamp=_first(ticket.assignee_source_timestamp, ticket.source_updated_at),
                       is_account_id=sid not in ticket.local_source_ids)
            for sid in assignee_ids
        ]
        if ticket.reporter_source_id:
            links.append(PersonLink(
                EntityRelations.REPORTED_BY, source_id=ticket.reporter_source_id, display_name=ticket.reporter_name,
                source_timestamp=_first(ticket.reporter_source_timestamp, ticket.source_created_at),
                is_account_id=ticket.reporter_source_id not in ticket.local_source_ids,
            ))
        return links
    return [
        PersonLink(EntityRelations.ASSIGNED_TO, email=ticket.assignee_email,
                   source_timestamp=_first(ticket.assignee_source_timestamp, ticket.source_updated_at)),
        PersonLink(EntityRelations.CREATED_BY, email=ticket.creator_email,
                   source_timestamp=_first(ticket.creator_source_timestamp, ticket.source_created_at)),
        PersonLink(EntityRelations.REPORTED_BY, email=ticket.reporter_email,
                   source_timestamp=_first(ticket.reporter_source_timestamp, ticket.source_created_at)),
    ]


@_links_for(ProjectRecord)
def _project_links(project: ProjectRecord) -> list[PersonLink]:
    return [PersonLink(EntityRelations.LEAD_BY, email=project.lead_email,
                       source_timestamp=_first(project.source_updated_at, project.source_created_at))]


@_links_for(MailRecord)
def _mail_links(mail: MailRecord) -> list[PersonLink]:
    sent = mail.source_created_at
    return [
        PersonLink(EntityRelations.AUTHORED_BY, email=mail.from_email, source_timestamp=sent,
                   display_name=parseaddr(mail.from_email or "")[0] or None),
        *(PersonLink(EntityRelations.ADDRESSED_TO, email=a, source_timestamp=sent)
          for a in _addresses([*(mail.to_emails or []), *(mail.cc_emails or [])])),
    ]


@_links_for(MessageRecord)
def _message_links(message: MessageRecord) -> list[PersonLink]:
    return [
        PersonLink(EntityRelations.AUTHORED_BY, email=person.email, source_id=person.source_id,
                   source_timestamp=message.source_created_at, display_name=person.display_name,
                   is_account_id=person.is_account_id)
        for person in message.authors or []
        if person.identifiable
    ]


@_links_for(CommentRecord)
def _comment_links(comment: CommentRecord) -> list[PersonLink]:
    return [PersonLink(EntityRelations.AUTHORED_BY, source_id=comment.author_source_id,
                       source_timestamp=comment.source_created_at)]


@_links_for(PullRequestRecord)
def _pull_request_links(pr: PullRequestRecord) -> list[PersonLink]:
    if pr.author_person is not None or pr.assignee_people is not None or pr.reviewer_people is not None:
        return [
            *_people_links(EntityRelations.CREATED_BY, [pr.author_person] if pr.author_person else [],
                           pr.source_created_at),
            *_people_links(EntityRelations.ASSIGNED_TO, pr.assignee_people or [], pr.source_updated_at),
            *_people_links(EntityRelations.REVIEWED_BY, pr.reviewer_people or [], pr.source_updated_at),
        ]
    return [
        PersonLink(EntityRelations.CREATED_BY, email=pr.creator_email, source_timestamp=pr.source_created_at),
        *(PersonLink(EntityRelations.ASSIGNED_TO, email=a, source_timestamp=pr.source_updated_at)
          for a in pr.assignee_email or []),
        *(PersonLink(EntityRelations.REVIEWED_BY, email=r, source_timestamp=pr.source_updated_at)
          for r in pr.review_email or []),
    ]


def _people_links(role: EntityRelations, people: list[SourcePerson], timestamp: int | None) -> list[PersonLink]:
    return [
        PersonLink(role, email=person.email, source_id=person.source_id, source_timestamp=timestamp,
                   display_name=person.display_name, is_account_id=person.is_account_id)
        for person in people if person.identifiable
    ]


@_links_for(DealRecord)
def _deal_links(deal: DealRecord) -> list[PersonLink]:
    return [PersonLink(EntityRelations.OWNED_BY, source_id=deal.owner_id, source_timestamp=deal.source_updated_at)]


def commenters_read(record: Record) -> list[Commenter] | None:
    """The distinct identifiable commenters of ``record``, in the connector's order, each with their latest comment
    time; None when they are not written this time: the connector did not read them all, or it is not one of
    ``COMMENTER_WRITERS``."""
    if record.commenters is None or not writes_commenters(record.connector_name):
        return None
    seen: dict[tuple[str, str], Commenter] = {}
    for person in record.commenters:
        if not person.identifiable:
            continue
        first = seen.setdefault(_identity_of(person), person)
        latest = max((t for t in (first.last_commented_at, person.last_commented_at) if t is not None), default=None)
        if latest != first.last_commented_at:
            seen[_identity_of(person)] = first.model_copy(update={"last_commented_at": latest})
    return list(seen.values())


def _identity_of(person: Commenter | SourcePerson) -> tuple[str, str]:
    return _PersonResolver.identity(PersonLink(EntityRelations.COMMENTED_BY, person.email, person.source_id))


def _commenter_links(record: Record) -> list[PersonLink]:
    commenters = commenters_read(record) or []
    return [
        PersonLink(EntityRelations.COMMENTED_BY, email=person.email, source_id=person.source_id,
                   source_timestamp=person.last_commented_at, display_name=person.display_name,
                   is_account_id=person.is_account_id)
        for person in commenters[:MAX_COMMENTERS_PER_RECORD]
    ]


def _source_people_links(record: Record) -> list[PersonLink]:
    """Links from the base record's SourcePerson fields (any record type)."""
    created = record.source_created_at
    updated = _first(record.source_updated_at, record.source_created_at)
    named = [
        (EntityRelations.AUTHORED_BY, record.authored_by, created),
        (EntityRelations.CREATED_BY, record.created_by, created),
        (EntityRelations.LAST_MODIFIED_BY, record.last_modified_by, updated),
        *((EntityRelations.OWNED_BY, owner, updated) for owner in record.owners),
    ]
    links = [
        PersonLink(role, email=person.email, source_id=person.source_id,
                   source_timestamp=timestamp, display_name=person.display_name, is_account_id=person.is_account_id)
        for role, person, timestamp in named
        if person is not None and person.identifiable
    ]
    # After the named roles and before the sharees: the cap on a record's edges drops commenters before anyone it
    # names by role.
    links.extend(_commenter_links(record))
    # Last, so the cap on a record's edges drops them before anyone it names by role.
    owned = {_PersonResolver.identity(link) for link in links if link.edge_type is EntityRelations.OWNED_BY}
    links.extend(
        PersonLink(EntityRelations.SHARED_WITH, email=person.email, source_id=person.source_id,
                   source_timestamp=updated, display_name=person.display_name, is_account_id=person.is_account_id)
        for person in record.shared_with or []
        if person.identifiable
        and _PersonResolver.identity(PersonLink(EntityRelations.SHARED_WITH, person.email, person.source_id)) not in owned
    )
    return links


def person_links(record: Record) -> list[PersonLink]:
    """The people ``record`` names, by role, before resolution."""
    typed = next((_TYPED_LINKS[cls] for cls in type(record).__mro__ if cls in _TYPED_LINKS), None)
    return [*(typed(record) if typed else []), *_source_people_links(record)]


class _PersonResolver:
    """Resolves links to ``(collection, key)`` for one record: a member by the
    connector's user id, then by email; otherwise, in a role that warrants
    it, a person node. Each identity is resolved once per record."""

    def __init__(
        self, record: Record, store: PeopleStore, must_propagate: Callable[[Exception], bool] | None = None,
    ) -> None:
        self._record = record
        self._store = store
        self._must_propagate = must_propagate or (lambda _exc: False)
        self._resolved: dict[tuple[str, str], tuple[str, str] | None] = {}
        self._members: dict[str, User] = {}
        self.failed = 0
        # Identities that are another org's members: nobody here, so no person of this org is missing an edge for them.
        self.elsewhere: set[tuple[str, str]] = set()

    @staticmethod
    def identity(link: PersonLink) -> tuple[str, str]:
        return (link.source_id or "", _address(link.email) or "")

    async def prefetch(self, links: list[PersonLink]) -> None:
        """Look up the record's members by email in one call, not one per
        address. A failed read raises, like every other read here."""
        addresses = list(dict.fromkeys(a for link in links if (a := _address(link.email))))
        if addresses:
            self._members = await self._store.get_users_by_emails(
                addresses[:MAX_PERSON_LOOKUPS], raise_on_error=True, org_id=self._record.org_id,
            )

    @property
    def lookups(self) -> int:
        return len(self._resolved)

    def known(self, link: PersonLink) -> bool:
        return self.identity(link) in self._resolved

    async def resolve(self, link: PersonLink) -> tuple[str, str] | None:
        identity = self.identity(link)
        if identity not in self._resolved:
            # A failed read raises out of here, so the record's transaction
            # rolls back and is retried: read as "nobody", it would commit the
            # record without the edge, or with a stand-in person for a member.
            member = await self._member(*identity)
            if member is _ANOTHER_ORG:
                self.elsewhere.add(identity)
            self._resolved[identity] = (
                None if member is _ANOTHER_ORG else member or await self._person(link, *identity)
            )
        return self._resolved[identity]

    async def _member(self, source_id: str, email: str) -> tuple[str, str] | object | None:
        user = None
        if source_id:
            user = await self._store.get_user_by_source_id(
                source_id, self._record.connector_id, raise_on_error=True,
            )
        if user is None and email:
            user = self._members.get(email)
        if user is None or not user.id:
            return None
        user_org = getattr(user, "org_id", None)
        if user_org is not None and user_org != self._record.org_id:
            # Not this org's member; recording the address as an outsider here
            # could misfile this org's own member.
            return _ANOTHER_ORG
        return CollectionNames.USERS.value, user.id

    async def _person(self, link: PersonLink, source_id: str, email: str) -> tuple[str, str] | None:
        if link.edge_type not in _PERSON_NODE_ROLES or not (source_id or email):
            return None
        org_id, connector_id = self._record.org_id, self._record.connector_id
        source_key = person_source_key(
            self._record.connector_name, connector_id, source_id, account_id=link.is_account_id,
        ) if source_id else None
        # An id that is not an account id never had, and never takes, a key the merge job folds.
        legacy_key = legacy_source_key(connector_id, source_id) if source_id and link.is_account_id else None
        # Read first: an upsert of a node that exists still takes its write lock
        # inside the sync transaction, so popular outsiders would serialise syncs.
        # A failed read raises, as for members. By email first: the node an
        # upsert by email wrote may carry no source key, and one written under
        # the source key alone would otherwise shadow it. Then the connector's
        # own key from before it joined a namespace: that node is the same
        # person, and the people merge job re-keys it after the sync.
        existing = (
            (email and await self._store.get_person_by_email(email, org_id, raise_on_error=True))
            or (source_key and await self._store.get_person_by_source_key(source_key, org_id))
            or (legacy_key and legacy_key != source_key
                and await self._store.get_person_by_source_key(legacy_key, org_id))
        )
        if existing:
            if link.display_name and not existing.full_name:
                await self._name(existing.id, link.display_name)
            return CollectionNames.PEOPLE.value, existing.id
        person = Person(email=email or None, source_key=source_key, org_id=org_id, full_name=link.display_name)
        try:
            key = await (
                self._store.upsert_person_by_email(person, raise_on_error=True) if email
                else self._store.upsert_person_by_source_key(person, raise_on_error=True)
            )
        except Exception as exc:
            if self._ends_record(exc):
                raise
            # Otherwise one person that cannot be written must not drop the others.
            self.failed += 1
            return None
        return (CollectionNames.PEOPLE.value, key) if key else None

    async def _name(self, key: str, name: str) -> None:
        """Name a person first saved from a link that carried only an id (an attachment's or a comment's author). Written once: a
        stored name is never changed."""
        try:
            await self._store.batch_update_nodes(
                [{"id": key, "fullName": name, "updatedAtTimestamp": get_epoch_timestamp_in_ms()}], CollectionNames.PEOPLE.value,
            )
        except Exception as exc:
            if self._ends_record(exc):
                raise
            # The person is still linked; the next record that names them tries again.

    def _ends_record(self, exc: Exception) -> bool:
        """A lock held by a concurrent sync, or a failure that ended the record's transaction: the record fails, so it is retried."""
        return self._must_propagate(exc) or is_programming_error(exc) or self._store.is_transient_error(exc) is True


def _authors_unread(record: Record) -> bool:
    """A chat record saved without reading who wrote it (``MessageRecord.authors`` None): its author edges stay."""
    return isinstance(record, MessageRecord) and record.authors is None and record.authored_by is None


def _rejects_edge_type(exc: Exception) -> bool:
    """The store refused the edges by schema, as an older pod's edge-type enum does during a rolling deploy."""
    return isinstance(exc, SchemaValidationError) or getattr(exc, "error_num", None) == _ARANGO_SCHEMA_VIOLATION or "schema" in str(exc).lower()


def is_programming_error(exc: Exception) -> bool:
    """A store called with arguments it does not take, or missing a method:
    never an unanswered read, so it is raised rather than skipped."""
    return isinstance(exc, (TypeError, AttributeError))


async def link_record_people(
    record: Record,
    store: PeopleStore,
    logger: Logger,
    must_propagate: Callable[[Exception], bool] | None = None,
    *,
    may_have_edges: bool = True,
) -> int:
    """Replace ``record``'s person edges with the people it names now.

    Idempotent: the record's existing edges to members and to person nodes
    are removed and the current ones written, so a re-sync that drops an
    assignee drops the edge. Its other ``entityRelations`` edges
    (organisations) are left to their own writers. Returns the number of
    edges written. A failed read of a member or person is raised, so the
    record's transaction rolls back and is retried; a person node that cannot
    be written is skipped (logged by record id, never by address) and the
    others are still linked, unless it collided with a concurrent sync or
    ended the transaction (``must_propagate``), which fails the record too.

    ``may_have_edges`` is False for a record being created: one that names
    nobody then costs no query. An existing record is always cleared, so
    one that stops naming anyone loses its old edges.
    """
    # A stub saved over the record it stands for names no one; linking it
    # would delete that record's person edges.
    if record.is_placeholder:
        return 0
    # None means the connector did not read the shares this time: keep the stored ones, as for any role
    # the connector could not tell.
    # Commenters not written this time keep theirs the same way, and so does the record's commenterCount.
    commenters = None if EntityRelations.COMMENTED_BY.value in record.people_unknown else commenters_read(record)
    propagate = must_propagate or (lambda _exc: False)
    # Before the edges change, so a write that stops between the edges and the count leaves the record marked, never
    # read as whole. A record created without its commenters (read later, at indexing or by the backfill) has none of
    # their edges yet.
    if commenters is not None or (not may_have_edges and _bears_comments(record)):
        await _mark_partial(record, EntityRelations.COMMENTED_BY, store, logger, propagate)
    keep = list(dict.fromkeys([
        *record.people_unknown, *([EntityRelations.SHARED_WITH.value] if record.shared_with is None else []),
        *([EntityRelations.COMMENTED_BY.value] if commenters is None else []),
        *([EntityRelations.AUTHORED_BY.value] if _authors_unread(record) else []),
    ]))
    # A chat record's authors: whether this write reads them, so their edges and the record's authorsPartial are settled.
    chat_authors = _holds_writers(record) and EntityRelations.AUTHORED_BY.value not in keep
    if _holds_writers(record) and (chat_authors and may_have_edges or not chat_authors and not may_have_edges):
        # Before the edges change, as for the commenters. A record created without its authors has none of their edges;
        # one created with them reads its absent mark as true until the write below settles it.
        await _mark_partial(record, EntityRelations.AUTHORED_BY, store, logger, propagate)
    links = [link for link in person_links(record) if link.edge_type.value not in keep]
    if (not links and not may_have_edges and not isinstance(record, LINKED_RECORD_TYPES) and commenters is None
            and not chat_authors):
        return 0
    resolver = _PersonResolver(record, store, propagate)
    if links:
        await resolver.prefetch(links)
    seen: set[tuple[str, str, str]] = set()
    # Each commenter identity that reached a COMMENTED_BY edge, its own or (two accounts of one person) another's.
    commenter_targets: dict[tuple[str, str], tuple[str, str]] = {}
    # The same for each author identity, so a chat record's mark says whether every writer reached an edge.
    author_targets: dict[tuple[str, str], tuple[str, str]] = {}
    held: set[EntityRelations] = set()
    second_in_one_person_role = 0
    edges: list[dict] = []
    now = get_epoch_timestamp_in_ms()
    for link in links:
        if len(edges) >= MAX_LINKED_PEOPLE:
            logger.debug("Record %s names more than %d people; linking the first", record.id, MAX_LINKED_PEOPLE)
            break
        if not any(resolver.identity(link)):
            continue
        if not resolver.known(link) and resolver.lookups >= MAX_PERSON_LOOKUPS:
            logger.debug("Record %s names more than %d people; looked up the first", record.id, MAX_PERSON_LOOKUPS)
            break
        target = await resolver.resolve(link)
        if target is not None and link.edge_type is EntityRelations.COMMENTED_BY:
            commenter_targets[resolver.identity(link)] = target
        if target is not None and link.edge_type is EntityRelations.AUTHORED_BY:
            author_targets[resolver.identity(link)] = target
        if target is None or (*target, link.edge_type.value) in seen:
            continue
        if holds_one_person(link.edge_type, record.record_type, record.connector_name):
            if link.edge_type in held:
                second_in_one_person_role += 1
                continue
            held.add(link.edge_type)
        seen.add((*target, link.edge_type.value))
        edge = {
            "_from": f"{CollectionNames.RECORDS.value}/{record.id}",
            "_to": f"{target[0]}/{target[1]}",
            "edgeType": link.edge_type.value,
            "origin": EntityOrigin.INFERRED.value,
            "source": record.connector_id,
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
        }
        if link.source_timestamp is not None:
            edge["sourceTimestamp"] = link.source_timestamp
        edges.append(edge)

    if second_in_one_person_role:
        logger.debug("Record %s names %d more people in a one-person role; linked the first",
                    record.id, second_in_one_person_role)
    if resolver.failed:
        logger.warning("Record %s: %d people could not be written", record.id, resolver.failed)
    collections = [CollectionNames.USERS.value, CollectionNames.PEOPLE.value]
    origin = EntityOrigin.INFERRED.value
    # After the reads, and one replace: where a store commits each statement, a
    # failed read or write must leave the old edges.
    # What the written counts and marks below need: whether each edge was written, not only asked for.
    counted = commenters is not None or chat_authors
    try:
        gone = await _people_gone(store, record.id, await store.replace_record_entity_relations(
            record.id, collections, origin, edges, keep_edge_types=keep,
        ), wanted=counted)
    except Exception as exc:  # see _NEW_EDGE_TYPES
        established = [e for e in edges if e["edgeType"] not in _NEW_EDGE_TYPES]
        if (
            len(established) == len(edges)
            or propagate(exc) or is_programming_error(exc) or store.is_transient_error(exc) is True
            or not _rejects_edge_type(exc)  # the retry drops the new types' links, so only a rejection of them may
        ):
            raise
        logger.warning(
            "Record %s: %d person edges not written: %s", record.id, len(edges) - len(established), type(exc).__name__,
        )
        # An empty replace would clear the links this failure is meant to keep.
        gone = await _people_gone(store, record.id, await store.replace_record_entity_relations(
            record.id, collections, origin, established, keep_edge_types=keep,
        ), wanted=counted) if established else frozenset()
        edges = established
    if commenters is not None:
        await _write_commenter_count(record, store, logger, propagate, commenters, commenter_targets,
                                     written=_written(edges, gone, unknown=edges), elsewhere=resolver.elsewhere)
    if chat_authors:
        await _mark_partial(record, EntityRelations.AUTHORED_BY, store, logger, propagate,
                            value=authors_partial(record, _linked(author_targets, _written(edges, gone, unknown=[]),
                                                                  EntityRelations.AUTHORED_BY), elsewhere=resolver.elsewhere))
    return len(edges)


def commenters_only(record: Record, commenters: list[Commenter], *, unlinked: int = 0) -> Record:
    """``record`` as ``link_record_people`` writes only its commenters: every other person edge type is kept as
    stored, so a write made where only the comments were read (a record's indexing) leaves the people its sync
    wrote."""
    others = [e.value for e in EntityRelations if e is not EntityRelations.COMMENTED_BY]
    return record.model_copy(update={
        "commenters": commenters, "commenters_unlinked": unlinked, "people_unknown": others, "shared_with": None,
    })


def stored_people(record: Record) -> tuple[Record, list[str]]:
    """``record``, rebuilt from what is stored on its node, as ``link_record_people`` may write it, and the pull
    request roles it cannot rebuild.

    The person fields (``authored_by``, ``created_by``, ``owners``, a pull request's ``author_person``, ...) are not
    stored, so a rebuilt record names nobody in the roles they filled. A missing value is not an absence: a role the
    stored fields name nobody in keeps its edges, and so does a pull request role whose stored names outnumber its
    stored emails, since a source that shows no emails linked those people by account id."""
    named = {link.edge_type.value for link in person_links(record) if any(_PersonResolver.identity(link))}
    unrebuilt = _unrebuilt_pull_request_roles(record) if isinstance(record, PullRequestRecord) else []
    kept = [role.value for role in EntityRelations if role.value not in named or role.value in unrebuilt]
    return record.model_copy(update={"people_unknown": list(dict.fromkeys([*record.people_unknown, *kept]))}), unrebuilt


def _unrebuilt_pull_request_roles(pr: PullRequestRecord) -> list[str]:
    return [
        role.value for role, names, emails in (
            (EntityRelations.CREATED_BY, [pr.creator_name] if pr.creator_name else [],
             [pr.creator_email] if pr.creator_email else []),
            (EntityRelations.ASSIGNED_TO, pr.assignee or [], pr.assignee_email or []),
            (EntityRelations.REVIEWED_BY, pr.review_name or [], pr.review_email or []),
        )
        if len(names) > len(emails)
    ]


def commenter_count(
    commenters: list[Commenter], linked: dict[tuple[str, str], tuple[str, str]], *, unlinked: int = 0,
) -> int:
    """``commenterCount``: the distinct people the commenters resolved to and were linked as, plus one for each
    commenter who was not linked (past a cap, another org's member, a person that could not be written) and each the
    connector counted but does not link (``unlinked``: shown without their name, or with neither an id nor an email). Equal to the record's COMMENTED_BY edges exactly when every
    commenter read is linked."""
    people = {linked[identity] for identity in map(_identity_of, commenters) if identity in linked}
    missed = sum(1 for identity in map(_identity_of, commenters) if identity not in linked)
    return len(people) + missed + unlinked


def commenters_partial(
    commenters: list[Commenter], linked: dict[tuple[str, str], tuple[str, str]], *, unlinked: int = 0,
    elsewhere: Collection[tuple[str, str]] = (),
) -> bool:
    """``commentersPartial``: whether a commenter the source named is left without an edge (past the cap, shown without
    a name, a person that could not be written, an edge the store refused). Another org's member is nobody here and
    leaves nothing out, as in every other role: a person of this org asked about is not them."""
    if unlinked:
        return True
    return any(identity not in linked and identity not in elsewhere for identity in map(_identity_of, commenters))


def _bears_comments(record: Record) -> bool:
    """A record of a commenter writer whose type shows comments: its commenters may exist before they are read."""
    if not writes_commenters(record.connector_name):
        return False
    kind = getattr(record.record_type, "value", record.record_type)
    return kind in (comment_record_types(getattr(record.connector_name, "value", record.connector_name)) or ())


def _holds_writers(record: Record) -> bool:
    """A chat record of a connector that links its writers as authors (``chat_authors``): the one kind that carries
    ``authorsPartial``. Another connector's chat records never had author edges, and the record query never asks."""
    return ((_value(record.connector_name), _value(record.record_type)) in MULTI_AUTHOR_SOURCES
            and writes_chat_authors(record.connector_name))


async def _people_gone(store: PeopleStore, record_id: str, reported: Collection[str] | None, *, wanted: bool) -> Collection[str] | None:
    """The ``_to`` of the edges the replace saved the record without, their person removed since the look-up. A store that
    held the write back (``defers_writes``) sends it now when what it linked is counted, as the count's own write would;
    None where the store does not say."""
    if reported is not None or not wanted:
        return reported
    flush = getattr(type(store), "flush", None)
    return (await store.flush()).get(record_id, frozenset()) if flush is not None else None


def _written(edges: list[dict], gone: Collection[str] | None, *, unknown: list[dict]) -> list[dict]:
    """The edges of ``edges`` the store wrote, ``unknown`` where it did not say."""
    if gone is None:
        return unknown
    return [e for e in edges if str(e["_to"]) not in gone] if gone else edges


def _linked(
    targets: dict[tuple[str, str], tuple[str, str]], written: list[dict], role: EntityRelations,
) -> set[tuple[str, str]]:
    """The identities of ``targets`` whose person an edge of ``role`` among ``written`` reaches."""
    kept = {tuple(str(e["_to"]).split("/", 1)) for e in written if e["edgeType"] == role.value}
    return {identity for identity, target in targets.items() if target in kept}


def authors_partial(record: Record, linked: Collection[tuple[str, str]], *, elsewhere: Collection[tuple[str, str]] = ()) -> bool:
    """``authorsPartial``: whether a human writer the record names has no ``AUTHORED_BY`` edge (shown with neither an
    id nor an email, past the per-record limits, a person that could not be written, an edge the store refused). An
    app and another org's member are nobody here and leave nothing out, as for the commenters."""
    writers = record.authors if isinstance(record, MessageRecord) and record.authors is not None else [
        p for p in (record.authored_by,) if p is not None]
    for person in writers:
        if person.is_service_account:
            continue
        if not person.identifiable:
            return True
        identity = _identity_of(person)
        if identity not in linked and identity not in elsewhere:
            return True
    return False


async def _mark_partial(
    record: Record, role: EntityRelations, store: PeopleStore, logger: Logger, propagate: Callable[[Exception], bool],
    *, value: bool = True,
) -> None:
    """Write the record's mark of ``role`` (``PARTIAL_MARK_OF``): true until a write settles it, then whether that write
    left someone in the role without an edge. A store that refuses the field (an older pod's schema during a rolling
    deploy) leaves the record as it was, as for the count; a mark written true before the edges then stays."""
    try:
        await store.batch_update_nodes([{"id": record.id, PARTIAL_MARK_OF[role.value]: value}], CollectionNames.RECORDS.value)
    except Exception as exc:
        if propagate(exc) or is_programming_error(exc) or store.is_transient_error(exc) is True or not _rejects_edge_type(exc):
            raise
        log_failure(logger, "record_people.partial_mark_not_written", exc, level=logging.WARNING,
                    include_error_text=False, record_id=record.id, role=role.value)


async def _write_commenter_count(
    record: Record, store: PeopleStore, logger: Logger, propagate: Callable[[Exception], bool],
    commenters: list[Commenter], targets: dict[tuple[str, str], tuple[str, str]], *, written: list[dict],
    elsewhere: Collection[tuple[str, str]] = (),
) -> None:
    """Store ``commenterCount`` and ``commentersPartial`` beside the edges just written, in one write. A store that
    refuses the fields (an older pod's schema during a rolling deploy) leaves them as they were: the mark written
    before the edges stays, and the next write repairs both."""
    kept = {tuple(str(e["_to"]).split("/", 1)) for e in written if e["edgeType"] == EntityRelations.COMMENTED_BY.value}
    linked = {identity: target for identity, target in targets.items() if target in kept}
    # A person the source shows with neither an id nor an email never reaches ``commenters``; an app is nobody. Such a
    # person is counted as well as marked: the backfill settles the mark from the count and the edges alone, and a count
    # that left them out would equal the edges and read as complete.
    nameless = sum(1 for p in record.commenters or () if not p.is_service_account and not p.identifiable)
    unlinked = record.commenters_unlinked + nameless
    count = commenter_count(commenters, linked, unlinked=unlinked)
    partial = commenters_partial(commenters, linked, unlinked=unlinked, elsewhere=elsewhere)
    try:
        await store.batch_update_nodes(
            [{"id": record.id, COMMENTER_COUNT_FIELD: count, PARTIAL_MARK_OF[EntityRelations.COMMENTED_BY.value]: partial}],
            CollectionNames.RECORDS.value,
        )
    except Exception as exc:
        if propagate(exc) or is_programming_error(exc) or store.is_transient_error(exc) is True or not _rejects_edge_type(exc):
            raise
        log_failure(logger, "record_people.commenter_count_not_written", exc, level=logging.WARNING,
                    include_error_text=False, record_id=record.id)
