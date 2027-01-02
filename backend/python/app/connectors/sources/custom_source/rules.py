"""Every decision of the custom source write path. Pure: no I/O, no clock, no
database, no logging. The stores lock, read and save; they never compare
versions or choose a result."""

import hashlib
import json
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace

from app.connectors.sources.custom_source.model import (
    UNSET,
    Access,
    AccessChange,
    AccessDiff,
    AccessWrite,
    Body,
    Change,
    Combine,
    Content,
    Decision,
    DeleteTarget,
    Digests,
    Entity,
    Facts,
    Grant,
    Hold,
    InheritFrom,
    LedgerRow,
    Problem,
    Result,
    Warn,
    Writes,
    lower_address,
    version_allowed,
)
from harness_core.contracts.canonical_json import canonical_json, canonical_sha256

MAX_ITEM_GRANTS = 1_000
MAX_INLINE_GRANTS = 1_000
MAX_MOVE_IN_ONE_TRANSACTION = 10_000
# Parents above the deepest thing: 20 for items, 20 levels for containers.
MAX_PARENTS = {"item": 20, "container": 19}
MAX_ID_CHARS = 1_200
MAX_ID_BYTES = 2_400
MAX_KIND_CHARS = 64
_DAY_MS = 86_400_000
TOMBSTONE_MS = 90 * _DAY_MS
UNDEFINED_MS = 30 * _DAY_MS

_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "urn:pipeshub:custom-source")
_KIND_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_")
# The order of the sub-digests inside a content digest, so that a part a change
# leaves out keeps the stored one.
_META = ("title", "url", "created_at", "updated_at", "attributes", "type", "people", "links", "fields")
_PARTS = (*_META, "body", "container", "parent")
_CONTAINER_AT, _PARENT_AT = _PARTS.index("container"), _PARTS.index("parent")
_GONE = ("deleting", "deleted", "swept")
_RUNNING = ("removing", "adding")
# Why an entry is unresolved when it is its place, not its grants.
_PLACE_REASONS = ("parent_missing", "parent_in_other_container", "container_missing")
#: A group or container that a full sync did not find: nobody reads through it until it is sent again.
NOT_IN_SYNC = "not_in_sync"
#: How long an open full sync waits for its next push.
SESSION_IDLE_MS = 24 * 60 * 60 * 1000
#: An entry a full sync did not find and could not remove.
NOT_REMOVED = "not_removed"


# ---------------------------------------------------------------- ids, values


def internal_id(org_id: str, connector_id: str, entity: Entity, external_id: str) -> str:
    if not (org_id and connector_id and entity and external_id):
        raise ValueError("internal_id needs an org, a source, an entity and an id")
    name = json.dumps([org_id, connector_id, entity, external_id])
    return str(uuid.uuid5(_NAMESPACE, name))


def valid_external_id(external_id: str) -> bool:
    if not 1 <= len(external_id) <= MAX_ID_CHARS or external_id != external_id.strip():
        return False
    # Cc control characters, Cs lone surrogates.
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in external_id):
        return False
    return len(external_id.encode()) <= MAX_ID_BYTES


def valid_kind(kind: str) -> bool:
    return 1 <= len(kind) <= MAX_KIND_CHARS and set(kind) <= _KIND_CHARS


def _grant(grant: Grant) -> Grant:
    if grant.type == "user":
        return Grant("user", email=lower_address(grant.email or ""))
    if grant.type == "group":
        return Grant("group", id=grant.id)
    return Grant("org")


def _grants(grants: Iterable[Grant]) -> frozenset[Grant]:
    return frozenset(_grant(g) for g in grants)


def _sorted(grants: Iterable[Grant]) -> tuple[Grant, ...]:
    return tuple(sorted(grants, key=_line))


# ---------------------------------------------------------------- digests


def _hash(value: object) -> str:
    return canonical_sha256(value)[:32]


def _line(grant: Grant) -> bytes:
    grant = _grant(grant)
    value = {"type": grant.type}
    if grant.type == "user":
        value["email"] = grant.email
    elif grant.type == "group":
        value["id"] = grant.id
    return canonical_json(value)


def list_digest(grants: Iterable[Grant]) -> str:
    """The same for a list sent inline and as a file: order, case of A to Z and
    repeats do not count."""
    digest = hashlib.sha256()
    for line in sorted({_line(g) for g in grants}):
        digest.update(line + b"\n")
    return digest.hexdigest()


def change_digest(change: AccessChange) -> str:
    return _hash([
        change.base_version,
        sorted(_line(g).decode("utf-8") for g in _grants(change.add)),
        sorted(_line(g).decode("utf-8") for g in _grants(change.remove)),
    ])


def _body_value(body: Body | None) -> object:
    if body is None:
        return None
    # A file is known by its hash: the ref is new with every upload.
    value = body.sha256 or (body.data if body.kind in ("text", "blocks") else body.ref)
    return [body.kind, body.mime_type, body.reason, value]


def _named_parts(change: Change) -> dict[str, object]:
    parts: dict[str, object] = {}
    content = change.content
    if content is None:
        content = Content(body=None)
    if content is not UNSET:
        for name in _META:
            if (value := getattr(content, name)) is not UNSET:
                parts[name] = value
        if content.body is not UNSET:
            parts["body"] = _body_value(content.body)
    for name in ("container", "parent"):
        if (value := getattr(change, name)) is not UNSET:
            parts[name] = value
    return parts


def digests(change: Change) -> Digests:
    parts = _named_parts(change)
    content = ".".join(_hash(parts[n]) if n in parts else "" for n in _PARTS) if parts else ""
    access = change.access
    listed = permissions = ""
    if access is not UNSET and access is not None:
        listed = access.list_ref.digest if access.list_ref else list_digest(access.grants)
        permissions = _hash([access.inherit_from, access.combine or "any", listed])
    return Digests(content, _hash(parts["body"]) if "body" in parts else "", permissions, listed)


def _split(digest: str) -> list[str]:
    return digest.split(".") if digest else [""] * len(_PARTS)


def _merged(stored: str, incoming: str) -> str:
    return ".".join(new or old for old, new in zip(_split(stored), _split(incoming)))


# ---------------------------------------------------------------- shared steps


def _refuse(code: str, *, retryable: bool = False, **details: object) -> Problem:
    return Problem(code, retryable, details)


def _at_round(row: LedgerRow, facts: Facts) -> LedgerRow:
    """The row as sent now: a full sync that is open, or opens from here on, keeps it."""
    return row if facts.round is None else replace(row, round=facts.round)


def _stamped(row: LedgerRow, change: Change, facts: Facts) -> LedgerRow:
    return replace(
        _at_round(row, facts),
        session=change.session or row.session,
        # Sent again: no longer among what a full sync could not remove.
        problem=None if row.problem == NOT_REMOVED else row.problem,
    )


def _finish(before: LedgerRow, after: LedgerRow, now_ms: int, **actions: object) -> Writes | None:
    acts = any(v not in (False, None) for v in actions.values())
    if not acts and after == before:
        return None
    if after.state == "undefined" and after.expires_at is None:
        after = replace(after, expires_at=now_ms + UNDEFINED_MS)
    return Writes(replace(after, updated_at=now_ms), **actions)


def _refused(
    row: LedgerRow, change: Change, facts: Facts, now_ms: int, error: Problem,
    content: Result | None = None, access: Result | None = None,
) -> Decision:
    """Nothing of the entry is written; only the seen marker."""
    return Decision(content, access, _finish(row, _stamped(row, change, facts), now_ms), error)


def _check_request(change: Change, facts: Facts, now_ms: int) -> Problem | None:
    access = change.access
    if access is None:
        return _refuse("invalid_entry", field="access")
    versions = [("version", change.version)]
    if access is not UNSET:
        if access.version is None:
            return _refuse("invalid_entry", field="access.version")
        versions.append(("access.version", access.version))
    for named, v in versions:
        if v is not None and not version_allowed(v, now_ms):
            return _refuse("version_out_of_range", field=named)
    # A pass that only takes away is never stopped by what it would not add.
    if change.mode == "remove_only":
        return None
    if change.entity == "group" and not facts.groups_supported:
        return _refuse("groups_not_supported")
    if access is UNSET:
        return None
    listed = access.list_ref
    has_groups = any(g.type == "group" for g in access.grants) or bool(listed and listed.has_groups)
    has_org = any(g.type == "org" for g in access.grants) or bool(listed and listed.has_org)
    if has_groups and not facts.groups_supported:
        inline = any(g.type == "group" for g in access.grants)
        return _refuse("groups_not_supported", field="access.grants" if inline else "access.grantsRef")
    if has_org and not facts.org_grants_supported:
        inline = any(g.type == "org" for g in access.grants)
        return _refuse("org_grants_not_supported", field="access.grants" if inline else "access.grantsRef")
    allowed = {"item": ("parent", "container", "none"), "container": ("parent", "none"), "group": ("none",)}
    if access.inherit_from not in allowed[change.entity]:
        return _refuse("invalid_entry", field="access.inheritFrom")
    # No default: a forgotten "all" would open a restricted entry to all above it.
    if (access.combine is None and access.inherit_from != "none") or (
        access.combine == "all" and access.inherit_from == "none"
    ):
        return _refuse("invalid_entry", field="access.combine")
    if change.entity == "group" and (
        has_org or has_groups or any(g.type != "user" for g in access.grants)
    ):
        return _refuse("invalid_entry", field="members")
    if change.entity == "item" and listed is not None:
        return _refuse("invalid_entry", field="access.grantsRef")
    limit = MAX_ITEM_GRANTS if change.entity == "item" else MAX_INLINE_GRANTS
    if len(_grants(access.grants)) > limit:
        return _refuse("too_many_grants", field="members" if change.entity == "group" else "access.grants")
    return None


#: Said with ``not_supported_yet`` where the length of a list is why.
LONG_LIST = (
    "This is not supported yet. A list of more than 1,000 cannot be replaced or deleted: take people off it with "
    "/access/changes until it is under 1,000, then send this again."
)

#: The answer names what works, so that a removal which is refused with its entry is not lost.
ALL_ONLY_LOSES = ('An entry that combines with "all" can only lose readers here. Send the whole list without anybody new, '
                  'or name who to take away under "remove" in /access/changes.')


def _all_refused(change: Change, facts: Facts) -> Problem | None:
    """"all" where it is not supported. A live entry is still taken when it only takes access away
    (``_decide_update``): refusing that would leave a removed reader in."""
    access = change.access
    if access is not UNSET and access.combine == "all" and not facts.combine_all_supported:
        return _refuse("not_supported_yet", field="access.combine")
    return None


def _org_field(access: Access) -> str:
    """Where the organisation grant was named: inline, or in the list file."""
    return "access.grants" if Grant("org") in access.grants else "access.grantsRef"


def _own_grants(access: Access, facts: Facts) -> tuple[frozenset[Grant], bool]:
    """The inline grants to store, and whether an org grant, inline or in the
    list file, has to be left out."""
    wanted = _grants(access.grants)
    has_org = Grant("org") in wanted or bool(access.list_ref and access.list_ref.has_org)
    if has_org and not facts.org_grants_allowed:
        return wanted - {Grant("org")}, True
    return wanted, False


def _check_place(
    change: Change, facts: Facts, inherit: InheritFrom | None,
    container: str | None, parent: str | None, *, new: bool, moved: bool,
) -> Problem | None:
    if inherit == "parent" and parent is None:
        return _refuse("invalid_entry", field="access.inheritFrom")
    if change.entity == "item":
        names_container = new or change.container is not UNSET
        if container is not None and names_container and facts.container_state != "live":
            return _refuse("container_not_found", field="container")
        names_place = names_container or change.parent is not UNSET
        if parent is not None and names_place and facts.parent_state == "live" \
                and facts.parent_container != container:
            return _refuse("parent_in_other_container", field="parent")
    elif change.entity == "container" and parent is not None \
            and (new or change.parent is not UNSET) and facts.parent_state != "live":
        return _refuse("container_not_found", field="parent")
    if (new or moved) and change.entity != "group":
        if facts.parent_cycle:
            return _refuse("parent_cycle", field="parent")
        if facts.depth > MAX_PARENTS[change.entity]:
            return _refuse("too_deep", field="parent")
    return None


def _link(
    entity: Entity, inherit: InheritFrom, container: str | None, parent: str | None, facts: Facts
) -> tuple[InheritFrom, str | None]:
    """What can be linked now, and why not all that was asked for. Inheritance
    never falls back to something wider."""
    if inherit == "parent":
        if parent is None:
            return "none", "parent_missing"
        if entity == "container":
            return ("parent", None) if facts.parent_state == "live" else ("none", "parent_missing")
        if facts.parent_state in _GONE:
            return "none", "parent_missing"
        # A parent not sent yet is a restricted stand-in, safe to inherit from.
        if facts.parent_state == "live" and facts.parent_container != container:
            return "none", "parent_in_other_container"
    elif inherit == "container" and container is not None and facts.container_state != "live":
        return "none", "container_missing"
    return inherit, None


def _place(row: LedgerRow) -> tuple[str | None, str | None]:
    """The place the entry has: that of a move under way, else the current one."""
    if row.pending_container is not None or row.pending_parent is not None:
        return row.pending_container, row.pending_parent
    return row.container, row.parent


def _is_large(facts: Facts, container: str | None, parent: str | None) -> bool:
    """A move too big to check here. To nowhere there is nothing to check."""
    return facts.below > MAX_MOVE_IN_ONE_TRANSACTION and (container is not None or parent is not None)


def _link_now(
    row: LedgerRow, facts: Facts, inherit: InheritFrom, container: str | None, parent: str | None,
    *, moved: bool, by_job: bool, takes_only: bool = False,
) -> tuple[InheritFrom, str | None, InheritFrom | None]:
    """Which inherit link may be written now, why not the one asked for
    (unresolved), and what waits in ``pending_inherit_from``. Every write of a
    link goes through here."""
    wanted, reason = _link(row.entity, inherit, container, parent, facts)
    pending_move = row.pending_container is not None or row.pending_parent is not None
    # A large move links nothing until its job has checked the new place.
    if _is_large(facts, container, parent) if moved else pending_move:
        return "none", reason, None
    changes = moved or wanted != facts.stored_inherit_from
    if takes_only and changes:
        return "none", reason, None
    # A list job removes first; a link that would be new waits for that.
    if by_job and changes:
        return "none", reason, None if inherit == "none" else inherit
    return wanted, reason, None


def _warnings(change: Change, facts: Facts, parent: str | None, *, new: bool) -> tuple[Warn, ...]:
    warnings = []
    if change.entity == "item" and parent is not None and (new or change.parent is not UNSET) \
            and facts.parent_state != "live":
        warnings.append(Warn("parent_not_defined", parent))
    if change.access is not UNSET:
        groups = {g.id for g in change.access.grants if g.type == "group"}
        warnings += [Warn("group_not_defined", g) for g in sorted(groups & facts.undefined_groups)]
    return tuple(warnings)


def _held(facts: Facts) -> Problem:
    return _refuse("access_applying", retryable=True, removalsLeft=facts.removals_left)


def _under_a_delete(facts: Facts, inherit: InheritFrom, combine: Combine, *, added: object, wider: bool) -> Problem | None:
    """Something above is being deleted, and its readers would get in here through it. Readers named here alone may
    be added; under "all" a name counts only together with who reads above."""
    if facts.deleting_above and inherit != "none" and (wider or (added and combine == "all")):
        return _refuse("entity_deleting", retryable=True)
    return None


def additions_must_wait(
    entity: Entity, combine: Combine, added: Iterable[Grant], facts: Facts,
    *, wider: bool = False,
) -> bool:
    """Whether adding these readers or members, or widening what is inherited
    (``wider``), has to wait for the removals of this source. A push, a change
    call and the list job all ask here.

    What a cascade delete is about to take must not get a new reader meanwhile.

    A new group member gets whatever a list being cut still grants to the group,
    and a new group or org grant may take in people being removed. Under "all",
    on the entry or somewhere below it, even a named person can get in somebody
    who is still on a list above."""
    added = tuple(added)
    if facts.deleting_below and (wider or added):
        return True
    if not facts.removing_lists:
        return False
    names_wait = (
        entity == "group" or combine == "all" or (facts.source_uses_all and facts.below > 0)
    )
    return wider or any(names_wait or g.type != "user" for g in added)


# ---------------------------------------------------------------- what only takes access away


def _access_gives_nothing(row: LedgerRow, after: LedgerRow, write: AccessWrite | None, facts: Facts) -> bool:
    """Nobody can read more after this access write, now or once a waiting link is made."""
    if write is None:
        return True
    if write.add or not _grants(write.grants or ()) <= _grants(facts.stored_grants):
        return False
    # From "any" to "all" whoever is on the new list was on the old one, whatever it is linked to.
    if row.combine == "any" and write.combine == "all":
        return True
    links = write.inherit_from in (None, facts.stored_inherit_from) or (
        row.combine == "any" and write.inherit_from == "none")  # under "all" a cut link opens
    return write.combine == row.combine and links and after.inherit_from in ("none", row.inherit_from)


def _takes_only(row: LedgerRow, decision: Decision, facts: Facts) -> bool:
    writes = decision.writes
    # An organization grant that this write newly notes as owed is an addition too.
    if writes is not None and writes.row.last_error == "org_grant_not_allowed" != row.last_error \
            and Grant("org") not in _grants(facts.stored_grants):
        return False
    return writes is None or (
        not (writes.content or writes.body or writes.cut_children or writes.needs_job)
        and _access_gives_nothing(row, writes.row, writes.access, facts))


def _paused(current: int | None) -> Problem:
    return _refuse("source_paused", **({} if current is None else {"currentAccessVersion": current}))


# ---------------------------------------------------------------- push and pull


def decide(row: LedgerRow, change: Change, facts: Facts, now_ms: int) -> Decision:
    """``row`` is the row the writer claimed for this id."""
    decision = _decide(row, change, facts, now_ms)
    # A folder or parent that is missing may be one refused just before: say what the sender can act on.
    missing = decision.error is not None and decision.error.code == "container_not_found"
    if facts.paused and (missing or not _takes_only(row, decision, facts)):
        # Nothing of it is saved, not even the seen marker.
        sent = change.access not in (UNSET, None)
        return Decision(error=_paused(row.access_version if sent else None))
    return decision


def _decide(row: LedgerRow, change: Change, facts: Facts, now_ms: int) -> Decision:
    if problem := _check_request(change, facts, now_ms):
        return _refused(row, change, facts, now_ms, problem)
    access = change.access
    if access is not UNSET and access.combine is None:
        change = replace(change, access=replace(access, combine="any"))
    state = row.state
    if change.mode == "remove_only":
        return _decide_removals(row, change, facts, now_ms)
    if state == "deleting":
        return _refused(row, change, facts, now_ms, _refuse("entity_deleting", retryable=True))
    # The grants made to a deleted group are still there: its members, if it came back, would get them.
    if change.entity == "group" and state in ("deleted", "swept"):
        return _refused(row, change, facts, now_ms, _refuse("group_id_retired"))
    if state in ("deleted", "swept") and (problem := _check_restore(row, change, facts)):
        return _refused(row, change, facts, now_ms, problem)
    if row.kind and change.kind and change.kind != row.kind:
        return _refused(row, change, facts, now_ms, _refuse("kind_conflict", field="kind", kind=row.kind))
    if state == "live":
        return _decide_update(row, change, facts, now_ms)
    if problem := _all_refused(change, facts):
        return _refused(row, change, facts, now_ms, problem)
    return _decide_create(row, change, facts, now_ms)


def _is_complete(change: Change) -> bool:
    """Carries what creating or restoring needs: content (a name) and access."""
    content = change.content
    if content is UNSET or content is None or change.version is None or change.access is UNSET:
        return False
    needed = content.body if change.entity == "item" else content.title
    return needed is not UNSET and needed is not None


def _check_restore(row: LedgerRow, change: Change, facts: Facts) -> Problem | None:
    named = change.restore_of is not None and change.restore_of == row.delete_version
    access = None if change.access is UNSET else change.access
    if not named and row.state == "swept":
        newer_session = (
            change.session is not None and facts.session_round is not None
            and row.swept_round is not None and facts.session_round > row.swept_round
        )
        if change.version is not None:
            named = change.version > (row.version or 0) or (
                newer_session and change.version >= (row.version or 0)
                and access is not None and access.version >= (row.access_version or 0)
            )
    if not named:
        return _refuse("item_deleted", deleteVersion=row.delete_version)
    if not _is_complete(change):
        return _refuse("restore_incomplete")
    # Without a stored digest an equal version has nothing to differ from.
    if row.access_version is not None and digests(change).access != row.access_digest and (
        access.version < row.access_version
        or (access.version == row.access_version and row.access_digest)
    ):
        code = "version_conflict" if access.version == row.access_version else "stale_access_version"
        return _refuse(code, currentAccessVersion=row.access_version)
    return None


def _decide_create(row: LedgerRow, change: Change, facts: Facts, now_ms: int) -> Decision:
    entity, access = change.entity, change.access
    if access is UNSET and change.content is not UNSET:
        return _refused(row, change, facts, now_ms, _refuse("access_required", field="access"))
    if entity == "item" and (
        change.content is UNSET or change.content is None or change.content.body in (UNSET, None)
    ):
        return _refused(row, change, facts, now_ms, _refuse("content_missing", field="content"))
    if access is UNSET or change.content in (UNSET, None) or change.version is None:
        return _refused(row, change, facts, now_ms, _refuse("invalid_entry", field="content"))
    container = None if change.container is UNSET else change.container
    parent = None if change.parent is UNSET else change.parent
    inherit = access.inherit_from
    if problem := _check_place(change, facts, inherit, container, parent, new=True, moved=True):
        return _refused(row, change, facts, now_ms, problem)
    if facts.item_limit_reached and entity == "item":
        return _refused(row, change, facts, now_ms, _refuse("too_many_items"))
    # A new group may be named in grants already, so its members gain access too.
    members = entity == "group" and (access.grants or access.list_ref)
    if facts.removing_lists and (entity != "group" or members):
        return _refused(row, change, facts, now_ms, _held(facts))
    # A stand-in turning up may already have a delete running below it.
    if facts.deleting_below and (access.grants or access.list_ref or inherit != "none"):
        return _refused(row, change, facts, now_ms, _held(facts))

    incoming = digests(change)
    cleared = replace(change, container=container, parent=parent, content=_filled(change.content))
    own, dropped = _own_grants(access, facts)
    linked, reason, _ = _link_now(
        row, facts, access.inherit_from, container, parent, moved=False, by_job=False
    )
    if problem := _under_a_delete(facts, linked, access.combine, added=own, wider=True):
        return _refused(row, change, facts, now_ms, problem)
    if dropped:
        reason = "org_grant_not_allowed"
    by_job = access.list_ref is not None
    after = _stamped(
        replace(
            row,
            state="live",
            kind=change.kind or row.kind or (None if entity == "group" else entity),
            version=max(change.version, row.version or 0),
            access_version=max(access.version, row.access_version or 0),
            content_digest=digests(cleared).content,
            body_digest=incoming.body,
            access_digest=incoming.access,
            list_digest=incoming.list,
            last_change_digest="",
            grant_count=0 if by_job else len(own),
            inherit_from=access.inherit_from,
            combine=access.combine,
            pending_inherit_from=None, pending_combine=None,
            pending_container=None, pending_parent=None,
            container=container, parent=parent,
            list_job="adding" if by_job else None,
            job_target="list" if by_job else None,
            access_state="unresolved" if reason else "ok",
            last_error=reason,
            schema_version=_schema_version(change, None),
            swept_round=None,
            expires_at=None,
            adds_due=False,
        ),
        change, facts,
    )
    error = _refuse("org_grant_not_allowed", field=_org_field(change.access)) if dropped else None
    if not error and not by_job:
        after = _confirmed(after, change, facts)
    writes = _finish(
        row, after, now_ms,
        content=True,
        body=entity == "item" and bool(incoming.body),
        access=AccessWrite(linked, access.combine, None if by_job else _sorted(own)),
        needs_job=by_job,
        # A stand-in turning up in a container: children sent from elsewhere.
        cut_children=entity == "item" and facts.has_children,
    )
    return Decision(
        "applied", "applying" if by_job else "applied", writes, error,
        _warnings(change, facts, parent, new=True),
    )


def _filled(content: Content) -> Content:
    """A new entry: what it does not name is empty, not "keep"."""
    return replace(content, **{
        name: None for name in (*_META, "body") if getattr(content, name) is UNSET
    })


def _schema_version(change: Change, stored: int | None) -> int | None:
    content = change.content
    if content is UNSET or content is None or content.attributes is UNSET:
        return stored
    attributes: Mapping | None = content.attributes
    return attributes.get("schema_version") if attributes else None


def _confirmed(row: LedgerRow, change: Change, facts: Facts) -> LedgerRow:
    """After a restore from backup, only a complete entry confirms a row."""
    if facts.restore_id is None or not _is_complete(change):
        return row
    # A stored place must be named again: the one from the backup may be old, and keeping it could give inherited readers the source has taken away.
    container, parent = _place(row)
    named_parent = change.parent is not UNSET or change.entity == "group" or parent is None
    named_container = change.container is not UNSET or change.entity != "item" or container is None
    if not (named_parent and named_container):
        return row
    return replace(row, restore_id=facts.restore_id)


def _compare(
    incoming: int, stored: int | None, *, same: bool, settles: bool = False
) -> Result:
    if same:
        return "unchanged"
    if stored is None or incoming > stored or (incoming == stored and settles):
        return "applied"
    return "conflict" if incoming == stored else "stale"


def _repeats_place(change: Change, row: LedgerRow, incoming: str) -> bool:
    """All that differs is a place with no digest, and it names where the entry is."""
    differing = [
        i for i, (old, new) in enumerate(zip(_split(row.content_digest), _split(incoming)))
        if new and old != new
    ]
    container, parent = _place(row)
    stored = {_CONTAINER_AT: (change.container, container), _PARENT_AT: (change.parent, parent)}
    old = _split(row.content_digest)
    return all(i in stored and not old[i] and stored[i][0] == stored[i][1] for i in differing)


def _leaves_place(change: Change, row: LedgerRow, incoming: str, part: int) -> bool:
    """Whether the change names another container or parent (``part``) than the entry has. A place without a digest, as an
    earlier removal pass leaves it, is compared by its id."""
    new, old = _split(incoming)[part], _split(row.content_digest)[part]
    if not new or old:
        return bool(new) and new != old
    container, parent = _place(row)
    return change.container != container if part == _CONTAINER_AT else change.parent != parent


def _half_named(change: Change, row: LedgerRow, incoming: str) -> bool:
    """Whether the change names a place, but not the half that an earlier removal pass left unknown."""
    named, stored = _split(incoming), _split(row.content_digest)
    here = {_CONTAINER_AT: row.container or row.pending_container, _PARENT_AT: row.parent or row.pending_parent}
    unknown = any(here[i] is not None and not stored[i] and not named[i] for i in here)
    return change.entity != "group" and unknown and any(named[i] for i in here)


def _names_stored_place(change: Change, row: LedgerRow, incoming: str) -> bool:
    if change.entity == "group":
        return True
    named, stored = _split(incoming), _split(row.content_digest)
    places = (_CONTAINER_AT, _PARENT_AT) if change.entity == "item" else (_PARENT_AT,)
    return all(named[i] and named[i] == stored[i] for i in places)


def is_closed(row: LedgerRow) -> bool:
    """A full sync took away who may read through it. Only its whole access list gives that back."""
    return row.state == "live" and row.last_error == NOT_IN_SYNC


def stays_closed(row: LedgerRow, *, gives_access: bool) -> bool:
    """Closed, and nothing stored gives anybody access: a full sync has nothing to do and does not count it. The mark
    alone does not say it, so what is stored (a grant, a waiting address, an inherit link) is looked at."""
    return is_closed(row) and not gives_access


def _decide_update(row: LedgerRow, change: Change, facts: Facts, now_ms: int) -> Decision:
    entity = change.entity
    access = None if change.access is UNSET else change.access
    incoming = digests(change)
    content = None
    merged = row.content_digest
    if incoming.content:
        if change.version is None:
            return _refused(row, change, facts, now_ms, _refuse("invalid_entry", field="version"))
        merged = _merged(row.content_digest, incoming.content)
        content = _compare(
            change.version, row.version, same=merged == row.content_digest,
            # No digest: something took the stored content away, so this settles it.
            settles=not row.content_digest or _repeats_place(change, row, incoming.content),
        )
    permissions = None
    own: frozenset[Grant] = frozenset()
    dropped = False
    if access:
        own, dropped = _own_grants(access, facts)
        if is_closed(row):
            # Nothing is stored, so the digest of what was says nothing: the same version is written again.
            if access.version < (row.access_version or 0):
                permissions = "stale"
            else:
                permissions = "unchanged" if incoming.access == row.access_digest else "applied"
        elif row.access_digest or access.version != row.access_version:
            same = incoming.access == row.access_digest
            permissions = _compare(access.version, row.access_version, same=same)
        elif access.list_ref:
            # No digest: after a change call the file has to be compared, by a
            # job that writes nothing. After a removal pass it is applied.
            same_links = (access.inherit_from, access.combine) == (row.inherit_from, row.combine)
            permissions = "applied" if row.adds_due else "applying" if same_links else "conflict"
        else:
            # ... and so has an inline list, with the grants themselves.
            # An org grant that was left out is not among the stored ones yet.
            owed = {Grant("org")} if row.last_error == "org_grant_not_allowed" else set()
            same = (own - owed == _grants(facts.stored_grants) - owed
                    and access.inherit_from == row.inherit_from and access.combine == row.combine)
            permissions = "unchanged" if same else "applied" if row.adds_due else "conflict"

    if "conflict" in (content, permissions):
        return _refused(
            row, change, facts, now_ms,
            _refuse("version_conflict", currentVersion=row.version, currentAccessVersion=row.access_version),
            content and "conflict", permissions and "conflict",
        )

    error = None
    misplaced = content == "stale" and permissions is not None \
        and not _names_stored_place(change, row, incoming.content)
    if misplaced and (permissions in ("applied", "applying")
                      or (permissions == "unchanged" and row.access_state == "unresolved")):
        permissions = "conflict"
        error = _refuse("access_conflict", currentVersion=row.version,
                        container=_place(row)[0], parent=_place(row)[1])
    elif content == "stale":
        error = _refuse("stale_version", currentVersion=row.version)
    elif permissions == "stale":
        error = _refuse("stale_access_version", currentAccessVersion=row.access_version)

    # Unresolved for another reason than the place: stored grants are missing (an
    # org grant left out, a delete above).
    lost = row.access_state == "unresolved" and row.last_error not in _PLACE_REASONS
    # From a list file they come back only through its job, a newer version of the
    # same file included. Not for an org grant that is still the only one missing.
    owed = (
        lost and permissions in ("unchanged", "applying", "applied")
        and access.list_ref is not None
        and not (dropped and row.last_error == "org_grant_not_allowed")
    )
    if owed:
        same_list, permissions = permissions == "unchanged", "applied"
        # The job would wait anyway; say so now, as for grants written here.
        listed = access.list_ref
        kind = "group" if listed.has_groups or listed.has_org else "user"
        if same_list and additions_must_wait(entity, access.combine, (Grant(kind),), facts):
            return _refused(row, change, facts, now_ms, _held(facts))
    writes_content = content == "applied"
    writes_access = permissions in ("applied", "applying")
    place_named = writes_content and (change.container is not UNSET or change.parent is not UNSET)
    stored_place = _split(row.content_digest)
    new_place = _split(merged)
    moved_container = place_named and new_place[_CONTAINER_AT] != stored_place[_CONTAINER_AT]
    moved = place_named and (moved_container or new_place[_PARENT_AT] != stored_place[_PARENT_AT])
    # Inherited access follows the place, so a move says who may read there.
    if moved and access is None:
        return _refused(row, change, facts, now_ms, _refuse("access_required", field="access"))
    container, parent = _place(row)
    if writes_content:
        container = container if change.container is UNSET else change.container
        parent = parent if change.parent is UNSET else change.parent
    # What the entry asks to inherit; a cleared parent is checked against the stored wish, also one still waiting.
    stored_wish = row.pending_inherit_from or row.inherit_from
    asked = access.inherit_from if writes_access else stored_wish if change.parent is None else None
    # Old content is dropped, and the place it names with it: what is left is a change of access.
    placed = replace(change, container=UNSET, parent=UNSET) if content == "stale" else change
    if (writes_content or writes_access) and (problem := _check_place(
        placed, facts, asked, container, parent, new=False, moved=moved
    )):
        return _refused(row, change, facts, now_ms, problem)

    # "applying" so far means a list file that only has to be compared.
    check_only = permissions == "applying"
    keeps_list = not owed and access is not None and incoming.list == row.list_digest
    by_job = False
    if permissions == "applied" and not keeps_list and entity != "item":
        long_list = max(row.grant_count, len(facts.stored_grants)) > MAX_INLINE_GRANTS
        by_job = access.list_ref is not None or long_list
    # A job is on this list already: writing it here would skip "removals first".
    on_job = by_job or (keeps_list and row.list_job in _RUNNING)
    if on_job and permissions == "applied":
        permissions = "applying"

    # Unresolved links are repaired. So is a list whose digest was emptied with
    # ``adds_due``: it is written again although nothing differs.
    rewrite = row.adds_due and not row.access_digest
    repair = (row.access_state == "unresolved" and permissions in ("unchanged", "applying")) \
        or (rewrite and permissions == "unchanged")
    # A repair gives back what this push asks for: the row may still say what was
    # linked before a job that never got to open the rest.
    sets_access = (writes_access and not check_only) or (repair and permissions == "unchanged")
    wish = access.inherit_from if sets_access else row.inherit_from
    combine = access.combine if sets_access else row.combine
    linked, reason, pending = _link_now(
        row, facts, wish, container, parent, moved=moved, by_job=on_job
    )

    after = row
    if sets_access:
        pending_combine = None
        # What lets more people in waits for the removals.
        if on_job and row.combine == "all" and combine == "any":
            pending_combine, combine = "any", "all"
        after = replace(
            after,
            access_version=max(access.version, row.access_version or 0),
            access_digest=incoming.access,
            list_digest=incoming.list,
            # The same access again keeps the answer to the last change of it.
            last_change_digest=row.last_change_digest if permissions == "unchanged" else "",
            grant_count=row.grant_count if on_job or (keeps_list and access.list_ref) else len(own),
            inherit_from="none" if pending else wish,
            combine=combine,
            pending_inherit_from=pending,
            pending_combine=pending_combine,
            list_job="removing" if by_job else row.list_job if keeps_list else None,
            job_target="list" if by_job else row.job_target if keeps_list else None,
        )
    elif check_only:
        after = replace(after, list_job="checking", job_target="check")
    elif permissions == "unchanged":
        after = replace(
            after,
            access_version=max(access.version, row.access_version or 0),
            access_digest=incoming.access,
            list_digest=incoming.list,
        )

    large_move = moved and _is_large(facts, container, parent)
    if moved:
        after = replace(
            after,
            pending_container=container if large_move else None,
            pending_parent=parent if large_move else None,
            # A large move takes the old placement away now; its job sets the new one.
            container=None if large_move else container,
            parent=None if large_move else parent,
        )
    if writes_content:
        after = replace(
            after,
            version=change.version,
            content_digest=merged,
            body_digest=incoming.body or row.body_digest,
            kind=change.kind or row.kind,
            schema_version=_schema_version(change, row.schema_version),
        )
    elif content == "unchanged":
        after = replace(after, version=max(change.version, row.version or 0))

    # What a removal left out is settled when the whole entry has been taken: a
    # place that was cut (no content digest) only once the content names it.
    whole = content in ("applied", "unchanged") or (content is None and row.content_digest)
    if by_job or (whole and permissions in ("applied", "unchanged")):
        after = replace(after, adds_due=False)

    # Links: set them when a new list is applied, the entry moves, what it
    # inherits from comes or goes, or an unresolved entry can be repaired.
    current = content in (None, "applied", "unchanged")
    # An org grant that was left out stays owed until a list is looked at again.
    waits_for_org = row.last_error == "org_grant_not_allowed" \
        and permissions not in ("applied", "applying", "unchanged")
    # A move is relinked even when the access sent with it is old.
    relink = current and not is_closed(row) and (moved or (
        permissions != "stale" and not waits_for_org
        and (reason is not None) != (row.access_state == "unresolved")
    ))
    write = None
    if sets_access or repair:
        grants = None if on_job or access.list_ref else _sorted(own)
        write = AccessWrite(linked, combine, grants)
    elif relink:
        write = AccessWrite(linked, combine)
    if write:
        if dropped or waits_for_org:
            reason = "org_grant_not_allowed"
        # "ok" means the stored access is what was last asked for: links written
        # for a move alone leave what is missing missing.
        missing = lost and not sets_access
        after = replace(
            after, access_state="unresolved" if reason or missing else "ok",
            last_error=row.last_error if missing and not waits_for_org else reason,
        )
    # Also with nothing to write: the grant is still owed once it is allowed.
    if dropped and permissions in ("applied", "applying", "unchanged"):
        after = replace(after, access_state="unresolved", last_error="org_grant_not_allowed")

    if problem := _all_refused(change, facts):
        problem = replace(problem, details={**problem.details, "message": ALL_ONLY_LOSES})
        # From "any" whoever is on the new list was on the old one. Under "all" the link counts too, also the one
        # asked for: it may be made later.
        only_takes = not (moved or on_job or check_only) and (
            write is None or (write.combine == "all" and _access_gives_nothing(row, after, write, facts)))
        if not only_takes:
            return _refused(row, change, facts, now_ms, problem)

    if facts.removing_lists or facts.deleting_below or facts.deleting_above:
        added, wider = frozenset(), False
        gives = bool(facts.removing_lists) and writes_content and entity != "group"
        if write and not on_job:
            added = _grants(write.grants or ()) - _grants(facts.stored_grants)
            wider = entity != "group" and (
                write.inherit_from not in ("none", facts.stored_inherit_from)
                # A repair that leaves no parent and nobody listed gives nobody
                # anything, whatever a job that ended early left in the row.
                or (row.combine == "all" and write.combine == "any" and not (
                    repair and write.inherit_from == "none"
                    and not (facts.stored_grants if write.grants is None else write.grants)))
                # A new place brings its own readers with it.
                or (moved and write.inherit_from != "none")
            )
            gives = gives or additions_must_wait(entity, write.combine, added, facts, wider=wider)
        if gives:
            return _refused(row, change, facts, now_ms, _held(facts))
        if write and (problem := _under_a_delete(facts, write.inherit_from, write.combine, added=added, wider=wider)):
            return _refused(row, change, facts, now_ms, problem)

    if dropped and error is None:
        error = _refuse("org_grant_not_allowed", field=_org_field(access))
    after = _stamped(after, change, facts)
    if not error and not on_job and not check_only and content in ("applied", "unchanged") \
            and permissions in ("applied", "unchanged"):
        after = _confirmed(after, change, facts)
    if large_move:
        content = "applying"
    writes = _finish(
        row, after, now_ms,
        content=writes_content,
        body=writes_content and entity == "item" and incoming.body not in ("", row.body_digest),
        access=write,
        needs_job=by_job or check_only or large_move,
        cut_children=entity == "item" and moved_container,
    )
    warnings = _warnings(change, facts, parent, new=False)
    if is_closed(row) and access is None:
        warnings = (*warnings, Warn(NOT_IN_SYNC, change.external_id))
    return Decision(content, permissions, writes, error, warnings)


def _decide_removals(
    row: LedgerRow, change: Change, facts: Facts, now_ms: int
) -> Decision:
    """A pass that only takes away: fewer grants, a cut inheritance, any to all.
    Whatever it leaves out loses its digest, so that a full apply adds it."""
    access = None if change.access is UNSET else change.access
    result = "unchanged" if access else None
    if row.state != "live":
        return Decision(access=result)
    incoming = digests(change)
    moved_container = _leaves_place(change, row, incoming.content, _CONTAINER_AT)
    # A half that is neither known nor named may be another one, so it counts as a move.
    moved = moved_container or _leaves_place(change, row, incoming.content, _PARENT_AT) \
        or _half_named(change, row, incoming.content)
    if access and access.version < (row.access_version or 0):
        return _refused(row, change, facts, now_ms,
                        _refuse("stale_access_version", currentAccessVersion=row.access_version),
                        access="stale")
    if not moved and (not access or incoming.access == row.access_digest):
        # The version is remembered: what is older than it must not add anybody.
        seen = replace(row, access_version=max(access.version, row.access_version or 0)) if access else row
        return Decision(access=result, writes=_finish(row, _stamped(seen, change, facts), now_ms))

    stored = _grants(facts.stored_grants)
    inherit, combine, kept = row.inherit_from, row.combine, stored
    wanted: frozenset[Grant] | None = stored
    dropped = False
    if access:
        if access.list_ref:
            wanted = None
        else:
            wanted, dropped = _own_grants(access, facts)
            kept = stored & wanted
        if access.inherit_from != row.inherit_from:
            inherit = "none"
        if access.combine == "all":
            combine = "all"
    if moved:
        inherit = "none"
    settled = not moved and not dropped and wanted == kept and access is not None \
        and (inherit, combine) == (access.inherit_from, access.combine)
    narrowed = kept != stored or (inherit, combine) != (row.inherit_from, row.combine)
    after = replace(row, content_digest="" if moved else row.content_digest, inherit_from=inherit,
                    pending_inherit_from=None, adds_due=not settled)
    if moved:
        # A move that was under way is off: the entry is not where it was going.
        after = replace(after, pending_container=None, pending_parent=None)
    if access:
        # The new list replaces a running job: that one would still be adding.
        after = replace(
            after,
            access_version=max(access.version, row.access_version or 0),
            access_digest=incoming.access if settled else "",
            list_digest=incoming.list if settled else "",
            last_change_digest="",
            grant_count=len(kept),
            combine=combine,
            pending_combine=None,
            list_job=None,
            job_target=None,
        )
    elif not settled:
        after = replace(after, access_digest="")
    # A list file, or a long list, is too much for one transaction. The row has
    # no access digest, so that job only takes away. No list digest either: the
    # same file sent by a full apply starts a job that adds.
    long_list = change.entity != "item" and max(row.grant_count, len(stored)) > MAX_INLINE_GRANTS
    by_job = bool(access and (access.list_ref or (narrowed and long_list)))
    if by_job:
        after = replace(after, list_job="removing", job_target="list", list_digest="",
                        access_digest="", grant_count=row.grant_count, adds_due=True)
    if dropped:
        after = replace(after, access_state="unresolved", last_error="org_grant_not_allowed")
    linked = _link_now(
        row, facts, inherit, *_place(row),
        moved=moved, by_job=by_job, takes_only=True,
    )[0]
    write = None
    if narrowed:
        # None keeps the stored grants: they need not have been loaded.
        write = AccessWrite(linked, combine, None if by_job or kept == stored else _sorted(kept))
    writes = _finish(
        row, _stamped(after, change, facts), now_ms, access=write, needs_job=by_job,
        cut_children=change.entity == "item" and moved_container,
    )
    return Decision(access="applying" if by_job else "applied" if narrowed else "unchanged", writes=writes)


# ---------------------------------------------------------------- change calls


def decide_access_change(
    row: LedgerRow,
    change: AccessChange,
    stored: frozenset[Grant],
    now_ms: int,
    facts: Facts,
) -> Decision:
    """``stored`` must hold every grant of the change that is stored now; other
    stored grants may be left out."""
    add, remove, stored = _grants(change.add), _grants(change.remove), _grants(stored)

    def refuse(problem: Problem, result: Result | None = None) -> Decision:
        return Decision(access=result, error=problem)

    for named, v in (("version", change.version), ("baseVersion", change.base_version)):
        if not version_allowed(v, now_ms):
            return refuse(_refuse("version_out_of_range", field=named))
    if not (add or remove) or add & remove:
        return refuse(_refuse("invalid_entry", field="add"))
    if not facts.groups_supported and (change.entity == "group" or any(g.type == "group" for g in add)):
        return refuse(_refuse("groups_not_supported", field="add"))
    if not facts.org_grants_supported and Grant("org") in add:
        return refuse(_refuse("org_grants_not_supported", field="add"))
    if change.entity == "group" and any(g.type != "user" for g in add | remove):
        return refuse(_refuse("invalid_entry", field="add"))
    state = row.state
    if state == "deleting":
        return refuse(_refuse("entity_deleting", retryable=True))
    if state in ("deleted", "swept"):
        if change.entity == "group":
            return refuse(_refuse("group_id_retired"))
        return refuse(_refuse("item_deleted", deleteVersion=row.delete_version))
    if state != "live":
        return refuse(_refuse("base_version_mismatch", currentAccessVersion=None), "conflict")
    # Said as for a whole list: a grant to a group that is not there gives nobody access.
    warnings = tuple(
        Warn("group_not_defined", g)
        for g in sorted({g.id for g in add if g.type == "group"} & facts.undefined_groups)
    )
    digest = change_digest(change)
    if digest == row.last_change_digest and change.version == row.access_version:
        return Decision(access="unchanged", writes=_finish(row, _at_round(row, facts), now_ms), warnings=warnings)
    if facts.paused and add:
        return refuse(_paused(row.access_version))
    if row.list_job in ("removing", "adding"):
        return refuse(_refuse("access_applying", retryable=True, removalsLeft=facts.removals_left))
    current = {"currentAccessVersion": row.access_version}
    if change.base_version != row.access_version:
        return refuse(_refuse("base_version_mismatch", **current), "conflict")
    if change.version <= row.access_version:
        if change.version == row.access_version:
            return refuse(_refuse("version_conflict", **current), "conflict")
        return refuse(_refuse("stale_access_version", **current), "stale")
    if add and is_closed(row):
        # Its action is "send the whole list instead of a change".
        return refuse(_refuse("base_version_mismatch", **current), "conflict")
    if remove - stored:
        return refuse(_refuse("nothing_to_remove", field="remove"))
    dropped = Grant("org") in add and not facts.org_grants_allowed
    if dropped:
        add -= {Grant("org")}
    count = max(row.grant_count + len(add - stored) - len(remove), 0)
    # Past this a delete or a shorter whole list of a group needs a job. A change that only takes away is never
    # refused. A container has no limit here: where there are no groups, it is how a long list is made.
    if change.entity != "container" and add - stored and count > MAX_ITEM_GRANTS:
        return refuse(_refuse("too_many_grants", field="add"))
    if additions_must_wait(change.entity, row.combine, add - stored, facts):
        return refuse(_held(facts))
    if problem := _under_a_delete(facts, facts.stored_inherit_from, row.combine, added=add - stored, wider=False):
        return refuse(problem)
    after = replace(
        _at_round(row, facts),
        access_version=change.version,
        access_digest="",
        list_digest="",
        last_change_digest=digest,
        grant_count=count,
    )
    if dropped:
        after = replace(after, access_state="unresolved", last_error="org_grant_not_allowed")
    write = AccessWrite(None, row.combine, add=_sorted(add), remove=_sorted(remove))
    error = _refuse("org_grant_not_allowed", field="add") if dropped else None
    return Decision(access="applied", writes=_finish(row, after, now_ms, access=write), error=error, warnings=warnings)


# ---------------------------------------------------------------- deletes


def _remembered(row: LedgerRow, facts: Facts) -> LedgerRow:
    """A change call leaves no digest. The grants go with the delete, so note
    them now: a restore has to tell the same readers from others. After a
    removal pass (``adds_due``) the grants are not what was sent: note nothing."""
    if row.access_digest or row.adds_due or row.access_version is None:
        return row
    owed = {Grant("org")} if row.last_error == "org_grant_not_allowed" else set()
    listed = list_digest(_grants(facts.stored_grants) | owed)
    return replace(row, list_digest=listed, access_digest=_hash([row.inherit_from, row.combine, listed]))


def decide_delete(row: LedgerRow, target: DeleteTarget, now_ms: int, facts: Facts) -> Decision:
    """The writer passes what is stored: ``has_children``, ``has_items`` and
    ``stored_grants``.

    An id deleted before its first push holds no content version, so a restore
    of it may carry any version, and a late first push with a higher one wins
    over that restore."""
    closed = {
        "pending_inherit_from": None, "pending_combine": None, "pending_container": None,
        "pending_parent": None, "list_job": None, "job_target": None, "adds_due": False,
        # A group's id is never free again.
        "expires_at": None if target.entity == "group" else now_ms + TOMBSTONE_MS,
    }
    # A job still has links to take apart, and keeps the place until it is done.
    gone = {"container": None, "parent": None}
    # Too many links to drop in one transaction: the list job empties them first.
    long_list = target.entity != "item" \
        and max(row.grant_count, len(facts.stored_grants)) > MAX_INLINE_GRANTS
    emptying = {"state": "deleting", "expires_at": None}
    if long_list:
        emptying |= {"list_job": "removing", "job_target": "empty"}

    if target.sweep_round is not None:
        if row.state != "live" or row.round >= target.sweep_round:
            return Decision("unchanged")
        # A group, and a container that still holds something, stay: only who may read through them goes.
        if target.entity == "group" or (target.entity == "container" and facts.has_children):
            if stays_closed(row, gives_access=bool(facts.stored_grants) or facts.stored_inherit_from != "none"):
                return Decision("unchanged")
            # Unresolved with its digests kept: the same list sent again is written again, an older one stays refused.
            after = replace(
                _remembered(row, facts), access_state="unresolved", last_error=NOT_IN_SYNC,
                pending_inherit_from=None, pending_combine=None,
            )
            writes = _finish(row, after, now_ms, remove="close", needs_job=long_list)
            return Decision("applying" if long_list else "applied", writes=writes)
        after = replace(
            _remembered(row, facts), state="swept", swept_round=target.sweep_round,
            delete_version=max(row.version or 0, row.delete_version or 0), **closed,
        )
        after = replace(after, **(emptying if long_list else gone))
        writes = _finish(row, after, now_ms, remove="sweep", needs_job=long_list)
        return Decision("applying" if long_list else "applied", writes=writes)

    version = target.version
    if version is None:
        return Decision(error=_refuse("invalid_entry", field="version"))
    if not version_allowed(version, now_ms):
        return Decision(error=_refuse("version_out_of_range", field="version"))
    highest = max(version, row.delete_version or 0)

    if row.state == "deleting":
        return Decision("applying", writes=_finish(row, replace(row, delete_version=highest), now_ms))
    if row.state in ("deleted", "swept"):
        after = replace(row, state="deleted", delete_version=highest)
        return Decision("unchanged", writes=_finish(row, after, now_ms))
    if row.state == "live":
        if row.delete_version is not None and version <= row.delete_version:
            error = _refuse("version_conflict", deleteVersion=row.delete_version)
            return Decision("conflict", error=error)
        if row.version is not None and version < row.version:
            return Decision("stale", error=_refuse("stale_version", currentVersion=row.version))
        if facts.has_children and not target.cascade:
            return Decision(error=_refuse("has_children"))
    # A parent not sent yet can have children too, and cascade takes them.
    cascade = target.cascade and facts.has_children
    if cascade or (row.state == "live" and long_list):
        after = replace(row, **closed)
        after = replace(after, delete_version=highest, **emptying)
        writes = _finish(row, after, now_ms, remove="cascade" if cascade else "delete", needs_job=True)
        return Decision("applying", writes=writes)
    # Also for an id never seen: its first push may still be on the way.
    after = replace(_remembered(row, facts), state="deleted", delete_version=highest, **closed, **gone)
    return Decision("applied", writes=_finish(row, after, now_ms, remove="delete"))


# ---------------------------------------------------------------- lists, sweeps


def diff_access(stored: Access, wanted: Access) -> AccessDiff:
    """Inline lists only: a list file has to be read by its job."""
    if stored.list_ref or wanted.list_ref:
        raise ValueError("diff_access cannot compare a list file")
    old, new = _grants(stored.grants), _grants(wanted.grants)
    removals, additions = old - new, new - old
    inherit_changed = stored.inherit_from != wanted.inherit_from
    return AccessDiff(
        removals=removals,
        additions=additions,
        widens=bool(additions)
        or (inherit_changed and wanted.inherit_from != "none")
        or (stored.combine == "all" and wanted.combine == "any"),
        narrows=bool(removals)
        or (inherit_changed and stored.inherit_from != "none")
        or (stored.combine == "any" and wanted.combine == "all"),
    )


def needs_hold(
    seen: Mapping[str, int],
    live: Mapping[str, int],
    unseen: Mapping[str, int],
    declared: Mapping[str, int] | None = None,
    *,
    rejected_overflow: bool = False,
) -> Hold | None:
    """Counts per entity. ``unseen`` is what the sweep would delete, descendants
    included; ``declared`` what the client says it meant to send (None: the
    source has no such count)."""
    entities: tuple[Entity, ...] = ("item", "container", "group")

    def which(test: Callable[[Entity], object]) -> tuple[Entity, ...]:
        return tuple(e for e in entities if test(e))

    if found := which(lambda e: not seen.get(e, 0) and live.get(e, 0)):
        return Hold("source_empty", found)
    if declared is not None and (found := which(lambda e: seen.get(e, 0) != declared.get(e, 0))):
        return Hold("counts_mismatch", found)
    if rejected_overflow:
        return Hold("rejected_ids_overflow")
    # More than 20%; for items also more than 10.
    if found := which(
        lambda e: unseen.get(e, 0) * 5 > live.get(e, 0) and (e != "item" or unseen.get(e, 0) > 10)
    ):
        return Hold("too_many_deletes", found)
    return None
