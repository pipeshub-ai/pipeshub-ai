"""What a connector declares about the records it writes (``docs/record-query.md``, "Connector declarations").

A query over records has to tell "the source has no assignee here" from "this source never stores an assignee", and
"no sub-items" from "this source keeps its members somewhere a walk does not look". The graph cannot answer either:
an absent edge looks the same in both cases. So each connector instance declares, per record type, which person
roles it writes, how the members of a root record are stored, which source fields fill a normalised field, and which
source values mean "no value". It writes the declaration to its own connector node; the query service, a separate
process, reads it from there for the connectors in scope.

The declaration is keyed by connector id, not by connector type: two sites of one source differ (a Jira site's
story point field ids are its own). It carries two numbers:

* ``schema``, the shape of the stored document. A reader that does not know the schema treats the connector as
  undeclared, so an older build never misreads a newer shape.
* ``version``, the connector's mapping. Each role, field and membership records the version that last changed it
  (``since``), so a mapping change can mark only what it changed as awaiting a re-sync.

A connector that declares nothing is safe: what it writes is then read from what the graph shows.

A declaration is schema only: record types, person roles, membership mechanisms, registered field names, source field
ids and their names, no-value tokens and versions. It never holds a record, a record id, a value a record holds, a
count, a person or a container name: the stored form admits no other key, and source field ids and names are bounded
text. It is readable by every user of the connector, so nothing in it may need an access check.
"""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

# The shape of the stored document. Raised only with a change a reader of the old shape would misread.
DECLARATION_SCHEMA = 1
# Bound on one stored declaration (its canonical JSON): it is read for every connector in a query's scope.
MAX_DECLARATION_BYTES = 64 * 1024
# Bound on a source field id, its name and a no-value token: names of a field or a value class, never a record's text.
MAX_NAME_CHARS = 200


class DeclarationError(ValueError):
    """A declaration that cannot be stored: the message names the part that is wrong, never record content."""


class MembershipKind(str, Enum):
    """How the members of a root record are stored."""

    PARENT_CHILD = "parent_child"  # PARENT_CHILD edges below the root
    LINK = "link"  # one record link of ``target`` from (or to) the root, one hop
    PROPERTY = "property"  # the members' stored property ``target`` holds the root's ``key``


class LinkDirection(str, Enum):
    OUT = "out"  # root -> member
    IN = "in"  # member -> root


class PropertyKey(str, Enum):
    """What of the root a member's property holds."""

    EXTERNAL_ID = "external_id"  # the root's externalRecordId
    NAME = "name"  # the root's recordName


@dataclass(frozen=True)
class Membership:
    kind: MembershipKind
    target: str | None = None  # the link relation, or the members' property; None for parent_child
    direction: LinkDirection | None = None  # links only
    key: PropertyKey | None = None  # properties only
    since: int = 1

    @property
    def token(self) -> str:
        """``parent_child``, ``link:<relation>`` or ``property:<property>``."""
        return self.kind.value if self.target is None else f"{self.kind.value}:{self.target}"

    @classmethod
    def parent_child(cls, *, since: int = 1) -> Membership:
        return cls(MembershipKind.PARENT_CHILD, since=since)

    @classmethod
    def link(cls, relation: str, direction: LinkDirection = LinkDirection.OUT, *, since: int = 1) -> Membership:
        return cls(MembershipKind.LINK, relation, direction=direction, since=since)

    @classmethod
    def in_property(cls, stored_property: str, key: PropertyKey = PropertyKey.EXTERNAL_ID, *, since: int = 1) -> Membership:
        return cls(MembershipKind.PROPERTY, stored_property, key=key, since=since)


@dataclass(frozen=True)
class SourceField:
    """A field of the source, by its id there and the name answers show for it."""

    id: str
    label: str | None = None


@dataclass(frozen=True)
class RoleDeclaration:
    """A person role (an ``entityRelations`` edge type) and whether this record type can carry it here.

    ``applicable=False`` says the source has no such role for the type; ``closest`` then names the role that comes
    nearest (a source with no reporter names its creator)."""

    role: str
    applicable: bool = True
    closest: str | None = None
    since: int = 1


@dataclass(frozen=True)
class FieldDeclaration:
    """A normalised field filled from named source fields.

    ``derived_from`` is in the order the connector reads them: the first is the primary one, a later one fills the
    field only where the earlier ones are empty. ``no_value`` lists source values stored as no value."""

    field: str
    derived_from: tuple[SourceField, ...] = ()
    no_value: tuple[str, ...] = ()
    since: int = 1


@dataclass(frozen=True)
class RecordTypeDeclaration:
    record_type: str
    roles: tuple[RoleDeclaration, ...] = ()
    fields: tuple[FieldDeclaration, ...] = ()
    membership: Membership | None = None  # how the members of a record of this type are stored, when it is a root

    def role(self, role: str) -> RoleDeclaration | None:
        return next((r for r in self.roles if r.role == role), None)

    def field(self, name: str) -> FieldDeclaration | None:
        return next((f for f in self.fields if f.field == name), None)


@dataclass(frozen=True)
class ConnectorDeclaration:
    version: int
    record_types: tuple[RecordTypeDeclaration, ...] = ()
    schema: int = DECLARATION_SCHEMA

    def record_type(self, record_type: str) -> RecordTypeDeclaration | None:
        return next((t for t in self.record_types if t.record_type == record_type), None)

    def to_json(self) -> str:
        """The stored form: canonical, so an unchanged declaration is byte-equal to the stored one."""
        return json.dumps(_encode(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def validate(self, vocabulary: Vocabulary | None = None) -> str:
        """The stored form, once every part is known to the registries; raises :class:`DeclarationError` otherwise."""
        _validate(self, vocabulary or default_vocabulary())
        text = self.to_json()
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError:
            raise DeclarationError("the declaration holds text that is not valid Unicode") from None
        if size > MAX_DECLARATION_BYTES:
            raise DeclarationError(f"the declaration is larger than {MAX_DECLARATION_BYTES} bytes")
        return text


@dataclass(frozen=True)
class Vocabulary:
    """What a declaration may name. The default is the platform's registries; a test or another host passes its own."""

    record_types: frozenset[str]
    roles: frozenset[str]
    fields: Mapping[str, frozenset[str] | None]  # field name -> the record types it applies to (None: every type)
    link_relations: frozenset[str]
    member_properties: frozenset[str]  # stored properties a membership may name


@functools.lru_cache(maxsize=1)
def default_vocabulary() -> Vocabulary:
    # Imported here: the field registry imports connector modules, and this module is imported by the connector base.
    from app.config.constants.arangodb import RecordRelations
    from app.models.entities import RecordType
    from app.modules.retrieval.record_fields import (
        FIELDS,
        INTERNAL_FIELDS,
        PERSON_EDGES,
    )

    return Vocabulary(
        record_types=frozenset(t.value for t in RecordType),
        roles=frozenset(PERSON_EDGES),
        fields={name: f.record_types for name, f in FIELDS.items()},
        link_relations=frozenset(r.value for r in RecordRelations) - {RecordRelations.PARENT_CHILD.value},
        member_properties=frozenset(f.property for f in (*FIELDS.values(), *INTERNAL_FIELDS.values()) if f.property),
    )


def _validate(declaration: ConnectorDeclaration, vocab: Vocabulary) -> None:
    # bool is an int, and True == 1: a stored ``"schema": true`` must not pass as schema 1.
    if not isinstance(declaration.schema, int) or isinstance(declaration.schema, bool) or declaration.schema != DECLARATION_SCHEMA:
        raise DeclarationError(f"schema {declaration.schema!r} is not {DECLARATION_SCHEMA}")
    version = declaration.version
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise DeclarationError("version must be an integer of at least 1")
    seen_types: set[str] = set()
    for t in declaration.record_types:
        where = f"record type {t.record_type!r}"
        if t.record_type not in vocab.record_types:
            raise DeclarationError(f"{where} is not a record type")
        if t.record_type in seen_types:
            raise DeclarationError(f"{where} is declared twice")
        seen_types.add(t.record_type)
        _validate_roles(t, vocab, version, where)
        _validate_fields(t, vocab, version, where)
        if t.membership is not None:
            _validate_membership(t.membership, vocab, version, where)


def _short_text(value: object) -> bool:
    return isinstance(value, str) and len(value) <= MAX_NAME_CHARS


def _check_since(since: int, version: int, where: str) -> None:
    if not isinstance(since, int) or isinstance(since, bool) or not 1 <= since <= version:
        raise DeclarationError(f"{where}: since must be between 1 and the declaration's version")


def _validate_roles(t: RecordTypeDeclaration, vocab: Vocabulary, version: int, where: str) -> None:
    seen: set[str] = set()
    for r in t.roles:
        if r.role not in vocab.roles:
            raise DeclarationError(f"{where}: role {r.role!r} is not a person role")
        if r.role in seen:
            raise DeclarationError(f"{where}: role {r.role!r} is declared twice")
        seen.add(r.role)
        if not isinstance(r.applicable, bool):
            raise DeclarationError(f"{where}: role {r.role!r} has an applicable that is not true or false")
        if r.closest is not None:
            if r.applicable:
                raise DeclarationError(f"{where}: role {r.role!r} is applicable and names a closest role")
            if r.closest not in vocab.roles or r.closest == r.role:
                raise DeclarationError(f"{where}: role {r.role!r} names a closest role that is not another person role")
        _check_since(r.since, version, f"{where}, role {r.role!r}")


def _validate_fields(t: RecordTypeDeclaration, vocab: Vocabulary, version: int, where: str) -> None:
    seen: set[str] = set()
    for f in t.fields:
        if f.field not in vocab.fields:
            raise DeclarationError(f"{where}: field {f.field!r} is not a registered field")
        applies = vocab.fields[f.field]
        if applies is not None and t.record_type not in applies:
            raise DeclarationError(f"{where}: field {f.field!r} does not apply to this record type")
        if f.field in seen:
            raise DeclarationError(f"{where}: field {f.field!r} is declared twice")
        seen.add(f.field)
        ids = [s.id for s in f.derived_from]
        if any(not _short_text(i) or not i.strip() for i in ids) or len(set(ids)) != len(ids):
            raise DeclarationError(f"{where}: field {f.field!r} has an empty, long or repeated source field")
        if any(s.label is not None and not _short_text(s.label) for s in f.derived_from):
            raise DeclarationError(f"{where}: field {f.field!r} has a source field name that is not short text")
        if any(not _short_text(v) for v in f.no_value) or len(set(f.no_value)) != len(f.no_value):
            raise DeclarationError(f"{where}: field {f.field!r} has a repeated, long or non-text no-value token")
        _check_since(f.since, version, f"{where}, field {f.field!r}")


def _validate_membership(m: Membership, vocab: Vocabulary, version: int, where: str) -> None:
    if m.kind is MembershipKind.PARENT_CHILD:
        if m.target is not None or m.direction is not None or m.key is not None:
            raise DeclarationError(f"{where}: a parent_child membership names nothing else")
    elif m.kind is MembershipKind.LINK:
        if m.target not in vocab.link_relations or m.direction is None or m.key is not None:
            raise DeclarationError(f"{where}: a link membership names a record link relation and a direction")
    elif m.kind is MembershipKind.PROPERTY:
        if m.target not in vocab.member_properties or m.key is None or m.direction is not None:
            raise DeclarationError(f"{where}: a property membership names a registered field's property and a key")
    else:  # pragma: no cover - the enum has no other member
        raise DeclarationError(f"{where}: unknown membership")
    _check_since(m.since, version, f"{where}, membership")


# ---------------------------------------------------------------- the stored form

def _drop_defaults(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v not in (None, (), [])}


def _encode(d: ConnectorDeclaration) -> dict[str, Any]:
    return {
        "schema": d.schema,
        "version": d.version,
        "recordTypes": [
            _drop_defaults({
                "recordType": t.record_type,
                "roles": [_drop_defaults({
                    "role": r.role, "applicable": r.applicable, "closest": r.closest, "since": r.since,
                }) for r in t.roles],
                "fields": [_drop_defaults({
                    "field": f.field,
                    "derivedFrom": [_drop_defaults({"id": s.id, "label": s.label}) for s in f.derived_from],
                    "noValue": list(f.no_value),
                    "since": f.since,
                }) for f in t.fields],
                "membership": None if t.membership is None else _drop_defaults({
                    "kind": t.membership.kind.value,
                    "target": t.membership.target,
                    "direction": t.membership.direction.value if t.membership.direction else None,
                    "key": t.membership.key.value if t.membership.key else None,
                    "since": t.membership.since,
                }),
            })
            for t in d.record_types
        ],
    }


# The keys the stored form may hold at each level; any other key makes the document unreadable (schema only).
_KEYS: dict[str, frozenset[str]] = {
    "declaration": frozenset({"schema", "version", "recordTypes"}),
    "recordType": frozenset({"recordType", "roles", "fields", "membership"}),
    "role": frozenset({"role", "applicable", "closest", "since"}),
    "field": frozenset({"field", "derivedFrom", "noValue", "since"}),
    "sourceField": frozenset({"id", "label"}),
    "membership": frozenset({"kind", "target", "direction", "key", "since"}),
}


def _only(raw: object, level: str) -> Mapping[str, Any]:
    if not isinstance(raw, dict) or not raw.keys() <= _KEYS[level]:
        raise DeclarationError(f"the stored declaration has a {level} with keys outside the schema")
    return raw


def _array(raw: Mapping[str, Any], key: str) -> list[Any]:
    # A string or an object iterates too: "none" would read as the tokens n, o, n, e, and {} as no record types.
    value = raw.get(key, [])
    if not isinstance(value, list):
        raise DeclarationError(f"the stored declaration has a {key} that is not an array")
    return value


def _decode(raw: Mapping[str, Any]) -> ConnectorDeclaration:
    _only(raw, "declaration")
    for t in _array(raw, "recordTypes"):
        _only(t, "recordType")
        for r in _array(t, "roles"):
            _only(r, "role")
        for f in _array(t, "fields"):
            _only(f, "field")
            _array(f, "noValue")
            for src in _array(f, "derivedFrom"):
                _only(src, "sourceField")
        if t.get("membership") is not None:
            _only(t["membership"], "membership")

    def membership(m: Mapping[str, Any] | None) -> Membership | None:
        if m is None:
            return None
        return Membership(
            MembershipKind(m["kind"]), m.get("target"),
            # By presence: a stored false or 0 must reach the enum and fail, not read as absent.
            direction=LinkDirection(m["direction"]) if "direction" in m else None,
            key=PropertyKey(m["key"]) if "key" in m else None,
            since=m.get("since", 1),
        )

    return ConnectorDeclaration(
        schema=raw["schema"],
        version=raw["version"],
        record_types=tuple(
            RecordTypeDeclaration(
                record_type=t["recordType"],
                roles=tuple(
                    RoleDeclaration(r["role"], r.get("applicable", True), r.get("closest"), r.get("since", 1))
                    for r in t.get("roles", ())
                ),
                fields=tuple(
                    FieldDeclaration(
                        f["field"],
                        tuple(SourceField(s["id"], s.get("label")) for s in f.get("derivedFrom", ())),
                        tuple(f.get("noValue", ())),
                        f.get("since", 1),
                    )
                    for f in t.get("fields", ())
                ),
                membership=membership(t.get("membership")),
            )
            for t in raw.get("recordTypes", ())
        ),
    )


def parse_declaration(text: str | None, vocabulary: Vocabulary | None = None) -> ConnectorDeclaration | None:
    """The stored declaration, or None when there is none or this build cannot read it: another schema, a malformed
    document, or a part the registries do not know. Each of those reads as undeclared, which is always safe."""
    if not text:
        return None
    try:
        raw = json.loads(text)
        if not isinstance(raw, dict) or raw.get("schema") != DECLARATION_SCHEMA:
            return None
        declaration = _decode(raw)
        # The writer's checks too (valid Unicode, the size bound): a reader accepts only what a writer could store.
        declaration.validate(vocabulary)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return declaration


__all__ = [
    "DECLARATION_SCHEMA",
    "MAX_DECLARATION_BYTES",
    "MAX_NAME_CHARS",
    "ConnectorDeclaration",
    "DeclarationError",
    "FieldDeclaration",
    "LinkDirection",
    "Membership",
    "MembershipKind",
    "PropertyKey",
    "RecordTypeDeclaration",
    "RoleDeclaration",
    "SourceField",
    "Vocabulary",
    "default_vocabulary",
    "parse_declaration",
]
