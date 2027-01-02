"""The stored forms of PERSON and REFERENCE values, and the one place they are built and read.

A PERSON value names an account of the source:

- ``u:<source id>``: the source id exactly as the connector gives it to ``SourcePerson.source_id`` and to its user
  sync for that account, so resolving it is one equality with what the graph already holds for the account;
- ``e:<address>``: only for a source with no account id, the address in the mail normal form
  (``utils.mail_address.normalise_mail_address``). Never matched by name.

A REFERENCE value names another record of the same connector: ``x:<external record id>``, exactly the target's
``externalRecordId``. It resolves only inside the key's own connector.

These are not the permission scope tokens of ``services/permissions/scopes.py``, which name internal keys; the two are
never compared. Every writer and reader goes through these functions (``tests/unit/modules/attributes/
test_source_refs.py`` forbids building or splitting the forms anywhere else), so a form is spelled one way.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from enum import Enum

from app.modules.attributes.definition import AttributeType
from app.utils.mail_address import normalise_mail_address

_SEPARATOR = ":"


class RefKind(str, Enum):
    ACCOUNT = "u"
    ADDRESS = "e"
    RECORD = "x"


#: The forms a value of each type may take.
KINDS: dict[AttributeType, frozenset[RefKind]] = {
    AttributeType.PERSON: frozenset({RefKind.ACCOUNT, RefKind.ADDRESS}),
    AttributeType.REFERENCE: frozenset({RefKind.RECORD}),
}
REF_TYPES = frozenset(KINDS)


class InvalidRef(ValueError):
    """An id that no stored form can hold (blank, or with outer blanks a stored value would lose)."""


@dataclass(frozen=True)
class SourceRef:
    kind: RefKind
    #: The source id, the normal address or the external record id.
    value: str

    @property
    def stored(self) -> str:
        return f"{self.kind.value}{_SEPARATOR}{self.value}"


def _id_part(value: object) -> str:
    text = unicodedata.normalize("NFC", str(value)) if value is not None else ""
    # A stored value is compared after ``canonical_keyword`` trims it, so an id with outer blanks would never equal the
    # graph's copy of it.
    if not text or text != text.strip():
        raise InvalidRef("a source id is blank or has outer blanks")
    return text


def account(source_id: object) -> str:
    """The stored form of the account ``source_id`` names."""
    return SourceRef(RefKind.ACCOUNT, _id_part(source_id)).stored


def address(raw: str | None) -> str | None:
    """The stored form of an address; None when ``raw`` holds none."""
    normal = normalise_mail_address(raw)
    return SourceRef(RefKind.ADDRESS, normal).stored if normal else None


def record(external_record_id: object) -> str:
    """The stored form of the record whose ``externalRecordId`` is ``external_record_id``."""
    return SourceRef(RefKind.RECORD, _id_part(external_record_id)).stored


def parse(value: object) -> SourceRef | None:
    """The form ``value`` holds; None when it is not one (the unreadable marker, a bare id, an address not in its normal
    form, a blank id)."""
    if not isinstance(value, str):
        return None
    prefix, sep, rest = value.partition(_SEPARATOR)
    if not sep:
        return None
    try:
        kind = RefKind(prefix)
    except ValueError:
        return None
    if kind is RefKind.ADDRESS:
        return SourceRef(kind, rest) if rest and normalise_mail_address(rest) == rest else None
    try:
        return SourceRef(kind, _id_part(rest)) if rest == _id_part(rest) else None
    except InvalidRef:
        return None


def of_type(attribute_type: AttributeType, value: object) -> SourceRef | None:
    """The form ``value`` holds, when it is one a value of ``attribute_type`` may take."""
    ref = parse(value)
    return ref if ref is not None and ref.kind in KINDS.get(attribute_type, frozenset()) else None


__all__ = ["KINDS", "REF_TYPES", "InvalidRef", "RefKind", "SourceRef", "account", "address", "of_type", "parse",
           "record"]
