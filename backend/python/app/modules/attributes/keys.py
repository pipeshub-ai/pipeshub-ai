"""The attribute key grammar: how a definition's key is written and read.

UNFROZEN until the connector adapters have exercised it: every rule here may change, so every other module
builds and reads keys only through this one.

A key is ``<scope>/<field_id>[@v<n>]``:

- ``scope`` is a connector instance id, ``*`` (registry-owned keys every source can carry) or ``@org`` (an org's own
  definitions);
- ``field_id`` is one or more parts joined by a raw ``:`` (project, data source, object, field). Each part is
  NFC-normalised, then percent-encoded over everything but ``[A-Za-z0-9._-]``, so ``:``, ``/``, ``=``, ``@``, ``%`` and
  whitespace never appear raw inside a part and ``("a:b", "c")`` and ``("a", "b:c")`` stay two keys;
- under ``*``, a core key is one bare part (``*/severity``) and a pack's key is prefixed by the pack's name
  (``*/support_desk.escalation_level``), so neither can shadow the other and two packs cannot collide;
- ``@v<n>`` is reserved: the grammar reads and writes it, and nothing allocates one. A field whose type or
  cardinality changes keeps its key and is retyped in place; the catalog's ``type_gen`` makes the values records
  read under the old type unknown until they are read again (``values_pass.connector_stale``). The same holds for
  ``AttributeDefinition.supersedes``: reserved, set by nothing.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote_from_bytes, unquote_to_bytes

ANY_SOURCE = "*"
ORG_SCOPE = "@org"
KEY_SEPARATOR = "/"
PART_SEPARATOR = ":"
VERSION_MARK = "@v"
PACK_SEPARATOR = "."
#: Longest stored key. A key is repeated in every index term, catalog row and config path that names the attribute, so
#: an unbounded source field id would grow all of them; real source ids are far shorter.
MAX_KEY_CHARS = 512

_ENCODED_PART = re.compile(r"^(?:[A-Za-z0-9._-]|%[0-9A-F]{2})+$")
_SCOPE = re.compile(r"^[A-Za-z0-9._-]+$")
_VERSION = re.compile(r"^[1-9][0-9]{0,5}$")
#: The highest version ``_VERSION`` reads back; ``make_key`` writes none above it.
MAX_VERSION = 999_999
_PACK_NAME = re.compile(r"^[a-z][a-z0-9_]{1,62}$")


class InvalidKey(ValueError):
    pass


class KeyTooLong(InvalidKey):
    """The encoded key is longer than ``MAX_KEY_CHARS``."""


def _check_length(key: str) -> str:
    if len(key) > MAX_KEY_CHARS:
        raise KeyTooLong(f"a key is {len(key)} characters; the most is {MAX_KEY_CHARS}")
    return key


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _percent_decode(text: str) -> str:
    raw = unquote_to_bytes(text)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidKey(f"{text!r} does not decode to UTF-8") from None


def encode_part(raw: str, *, pre_encoded: bool = False) -> str:
    """One field-id part as a key holds it. ``pre_encoded``: the source already percent-encodes its ids (Notion
    property ids such as ``%3AUPp``), so they are decoded once first and never encoded twice."""
    if not isinstance(raw, str):
        raise InvalidKey(f"a key part is text, not {type(raw).__name__}")
    text = _nfc(_percent_decode(raw) if pre_encoded else raw)
    if not text:
        raise InvalidKey("a key part is empty")
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidKey("a key part holds a lone surrogate") from None
    # ``quote`` leaves ``~`` as it is; a key's part does not.
    return quote_from_bytes(data, safe="").replace("~", "%7E")


def decode_part(encoded: str) -> str:
    if not _ENCODED_PART.match(encoded):
        raise InvalidKey(f"{encoded!r} is not an encoded key part")
    return _percent_decode(encoded)


def _check_scope(scope: str) -> None:
    if scope not in (ANY_SOURCE, ORG_SCOPE) and not _SCOPE.match(scope):
        raise InvalidKey(f"{scope!r} is not a key scope")


@dataclass(frozen=True)
class AttributeKey:
    """A key read back: its scope, its decoded parts and its version (1 when unmarked)."""

    scope: str
    parts: tuple[str, ...]
    version: int = 1

    @property
    def field_id(self) -> str:
        return PART_SEPARATOR.join(encode_part(p) for p in self.parts)

    @property
    def pack(self) -> str | None:
        """The pack a ``*`` key belongs to; None for a core key or any other scope."""
        if self.scope != ANY_SOURCE or len(self.parts) != 1 or PACK_SEPARATOR not in self.parts[0]:
            return None
        return self.parts[0].partition(PACK_SEPARATOR)[0]

    def __str__(self) -> str:
        suffix = f"{VERSION_MARK}{self.version}" if self.version > 1 else ""
        return f"{self.scope}{KEY_SEPARATOR}{self.field_id}{suffix}"


def make_key(scope: str, *parts: str, version: int = 1, pre_encoded: bool = False) -> str:
    _check_scope(scope)
    if not parts:
        raise InvalidKey("a key needs a field id")
    if not 1 <= version <= MAX_VERSION:
        raise InvalidKey(f"a key version is from 1 to {MAX_VERSION}")
    field_id = PART_SEPARATOR.join(encode_part(p, pre_encoded=pre_encoded) for p in parts)
    return _check_length(f"{scope}{KEY_SEPARATOR}{field_id}" + (f"{VERSION_MARK}{version}" if version > 1 else ""))


def parse_key(key: str) -> AttributeKey:
    """Raises ``InvalidKey`` for any text ``make_key`` could not have written."""
    _check_length(key)
    scope, sep, rest = key.partition(KEY_SEPARATOR)
    if not sep:
        raise InvalidKey(f"{key!r} has no scope")
    _check_scope(scope)
    field_id, mark, version = rest.partition(VERSION_MARK)
    if mark and not _VERSION.match(version):
        raise InvalidKey(f"{key!r} has a malformed version")
    parts = tuple(decode_part(p) for p in field_id.split(PART_SEPARATOR))
    parsed = AttributeKey(scope, parts, int(version) if mark else 1)
    if str(parsed) != key:
        # Same parts, other spelling (lower-case hex, an encoded unreserved byte, "@v1"): one fact, one key.
        raise InvalidKey(f"{key!r} is not in canonical form")
    return parsed


def is_well_formed(key: str) -> bool:
    try:
        parse_key(key)
    except InvalidKey:
        return False
    return True


def core_key(field_id: str) -> str:
    """A registry-owned key every source can carry: ``*/<field_id>``, one bare part with no pack prefix."""
    if PACK_SEPARATOR in field_id:
        raise InvalidKey(f"{field_id!r}: a core key has no pack prefix")
    return make_key(ANY_SOURCE, field_id)


def pack_key(pack: str, field_id: str) -> str:
    """A pack's key in its own namespace: ``*/<pack>.<field_id>``."""
    if not _PACK_NAME.match(pack):
        raise InvalidKey(f"{pack!r} is not a pack name")
    if not field_id:
        raise InvalidKey("a pack key needs a field id after the pack name")
    return make_key(ANY_SOURCE, f"{pack}{PACK_SEPARATOR}{field_id}")


def org_key(*parts: str) -> str:
    return make_key(ORG_SCOPE, *parts)
