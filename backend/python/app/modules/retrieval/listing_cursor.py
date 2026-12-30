"""The cursor of an entity listing (``entity_permissions.list_accessible_entity_records`` and
``list_accessible_person_records``), bound to its question and its person.

A caller is given an opaque cursor for the next page. It holds for the person, the organization and the whole question
(the entity, or the person's nodes and roles; record types; sources; the turn's limit and dates). Any other cursor is
refused with ``BAD_CURSOR_MSG``, which says how to go on.

The key is derived from the shared ``scopedJwtSecret`` under a label of its own, as the knowledge hub's cursor does
(``app.utils.kh_cursor``), so any process can continue a page another one printed.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import os
import re
import struct
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config.constants.service import config_node_constants
from app.modules.retrieval.entity_permissions import (
    PERSON_ENTITY_TYPE,
    EntityAccessContext,
    EntityAccessError,
)
from harness_core.contracts.canonical_json import CanonicalJsonError, canonical_sha256

if TYPE_CHECKING:
    from collections.abc import Iterable

BAD_CURSOR_MSG = (
    "Invalid cursor - pass the cursor exactly as the previous page printed it, with the same arguments, "
    "or omit it to start from the first page."
)

_LISTING_KEY_LABEL = b"entity-listing-cursor-v1"
_NONCE_BYTES = 12
_PLACE = struct.Struct(">Q")
# Nonce, place and tag: 36 bytes, so 48 characters with no padding and one spelling only.
_LISTING_CURSOR = re.compile(r"[A-Za-z0-9_-]{48}")


class CursorSealer:
    """Seals a listing's place for ``bound_to``: only the same key label and binding open it again.

    With no secret, or one that cannot be read, it raises ``EntityAccessError``: a caller fails the page."""

    def __init__(self, config_service: Any, label: bytes, bound_to: bytes) -> None:  # noqa: ANN401
        self._config_service, self._label, self._bound_to = config_service, label, bound_to
        self._key: bytes | None = None

    async def _aesgcm(self) -> AESGCM:
        if self._key is None:
            if self._config_service is None:
                raise EntityAccessError("no configuration to seal a cursor with")
            try:
                keys = await self._config_service.get_config(
                    config_node_constants.SECRET_KEYS.value, use_cache=True, raise_on_error=True,
                )
            except Exception as exc:
                raise EntityAccessError("secret keys read failed") from exc
            secret = keys.get("scopedJwtSecret") if isinstance(keys, dict) else None
            if not secret:
                raise EntityAccessError("no scopedJwtSecret to seal a cursor with")
            self._key = hmac.new(str(secret).encode(), self._label, sha256).digest()
        return AESGCM(self._key)

    async def seal(self, plain: bytes) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        blob = nonce + (await self._aesgcm()).encrypt(nonce, plain, self._bound_to)
        return base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=")

    async def unseal(self, text: str) -> bytes:
        """What ``seal`` was given; ``ValueError`` for anything it did not print under this binding."""
        aesgcm = await self._aesgcm()
        try:
            blob = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
            return aesgcm.decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], self._bound_to)
        except (binascii.Error, InvalidTag, ValueError) as exc:
            raise ValueError(BAD_CURSOR_MSG) from exc


def check_listing_cursor(cursor: str | None) -> None:
    """Refuse (``ValueError``) a cursor no listing prints, before anything is looked up. A plain number, which
    listings once printed, is one: the listing starts again from its first page."""
    if cursor and not _LISTING_CURSOR.fullmatch(cursor.strip()):
        raise ValueError(BAD_CURSOR_MSG)


class ListingCursor:
    """The cursors of one listing, for one person. Build it with ``of_entity`` or ``of_person``."""

    def __init__(
        self, config_service: Any, context: EntityAccessContext, subject: list[Any],  # noqa: ANN401
        connector_ids: list[str], record_types: Iterable[str] | None,
    ) -> None:
        # An offset means the same place only in the same question. The turn's limit is bound as it was declared, not as
        # the records it resolved to, so a record added to a selected folder does not end a walk.
        question = [
            context.org_id, context.user_key, context.asked_by, subject, connector_ids, sorted(set(record_types or ())),
            context.declared_limit, dict(context.time_range or {}),
        ]
        try:
            bound_to = canonical_sha256(question).encode()
        except CanonicalJsonError as exc:
            # Not the caller's cursor: a part of the question has no JSON form, so no cursor can be bound to it.
            raise EntityAccessError("the listing's question has no canonical form") from exc
        self._sealer = CursorSealer(config_service, _LISTING_KEY_LABEL, bound_to)

    @classmethod
    def of_entity(
        cls, config_service: Any, context: EntityAccessContext, *,  # noqa: ANN401
        entity_id: str, entity_type: str, record_types: Iterable[str] | None,
    ) -> ListingCursor:
        """For ``list_accessible_entity_records`` called with the same arguments."""
        return cls(
            config_service, context, ["entity", entity_type, entity_id],
            context.connector_scope(entity_type, entity_id), record_types,
        )

    @classmethod
    def of_person(
        cls, config_service: Any, context: EntityAccessContext, *,  # noqa: ANN401
        nodes: Iterable[tuple[str, str]], edge_types: Iterable[str], record_types: Iterable[str] | None,
    ) -> ListingCursor:
        """For ``list_accessible_person_records`` called with the same arguments."""
        found = sorted(set(nodes))
        return cls(
            config_service, context, ["person", found, sorted(set(edge_types))],
            context.connector_scope(PERSON_ENTITY_TYPE, found[0][1] if found else ""), record_types,
        )

    async def seal(self, offset: int | None) -> str | None:
        """The cursor to print for the page that continues at ``offset``; None when no page follows."""
        return None if offset is None else await self._sealer.seal(_PLACE.pack(offset))

    async def open(self, cursor: str | None) -> int:
        """The offset ``cursor`` holds, 0 without one; ``ValueError`` when this listing did not print it."""
        if not cursor:
            return 0
        check_listing_cursor(cursor)
        return int(_PLACE.unpack(await self._sealer.unseal(cursor.strip()))[0])


__all__ = ["BAD_CURSOR_MSG", "CursorSealer", "ListingCursor", "check_listing_cursor"]
