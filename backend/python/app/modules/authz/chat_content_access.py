"""Read access to chat attachments and artifacts for non-uploaders.

`can_read_record` is the single gate for read paths: the existing ACL query OR
the installed `ChatContentAccess`. The default grants nothing beyond the ACL,
so only users with a permission edge on the record (the uploader's OWNER
edge, or a READER edge) can read a chat's files. Of an artifact, no one is given
a version made from a record they can't open now, the uploader included
(`artifact_registry.source_access`).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Protocol

from app.config.constants.arangodb import CollectionNames, Connectors, RecordTypes

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

RecordRef = str | dict[str, Any] | object

__all__ = [
    "SERVED_VERSION",
    "ChatContentAccess",
    "NoChatContentAccess",
    "acl_grant_counts",
    "can_read_record",
    "get_chat_content_access",
    "is_chat_content",
    "resolve_read_access",
    "served_version",
]

_RECORDS = CollectionNames.RECORDS.value
# Key of `resolve_read_access`'s details naming the artifact version the caller may be served.
SERVED_VERSION = "servedVersion"


class ChatContentAccess(Protocol):
    # False: on chat attachments and artifacts only the uploader's own edge grants
    # access. A read path that cannot tell which edge granted asks
    # `can_read_chat_content` instead, so it must allow the uploader too.
    graph_grants_chat_content: bool

    async def can_read_chat_content(
        self,
        graph: IGraphDBProvider,
        *,
        user_id: str | None,
        org_id: str | None,
        record: RecordRef,
        conversation_id: str | None = None,
        acl_version: int | None = None,
        version: int | None = None,
    ) -> bool:
        """True iff a caller without an ACL path may read this chat content: of an
        artifact, `version` (its current version when None). Never raises."""
        ...

    async def readable_chat_versions(
        self,
        graph: IGraphDBProvider,
        *,
        user_id: str | None,
        org_id: str | None,
        record: RecordRef,
        conversation_id: str | None = None,
        acl_version: int | None = None,
    ) -> list[int]:
        """The versions of an artifact a caller without an ACL path may open, oldest
        first; empty when none (or when the record is not an artifact). Never raises."""
        ...

    async def versions_every_member_may_open(
        self,
        graph: IGraphDBProvider,
        *,
        user_id: str | None,
        org_id: str | None,
        record: RecordRef,
        conversation_id: str | None = None,
        acl_version: int | None = None,
    ) -> list[int]:
        """The versions of an artifact every member of its chat may open, oldest first, asked by `user_id`, who
        must be one of them: what a run others read may be told about. Its owner's edge counts for nothing here.
        Empty when none, or when it cannot be said. Never raises."""
        ...


class NoChatContentAccess:
    """Chat content is readable only through the graph ACL."""

    graph_grants_chat_content = True

    async def can_read_chat_content(
        self,
        graph: IGraphDBProvider,
        *,
        user_id: str | None,
        org_id: str | None,
        record: RecordRef,
        conversation_id: str | None = None,
        acl_version: int | None = None,
        version: int | None = None,
    ) -> bool:
        return False

    async def readable_chat_versions(
        self,
        graph: IGraphDBProvider,
        *,
        user_id: str | None,
        org_id: str | None,
        record: RecordRef,
        conversation_id: str | None = None,
        acl_version: int | None = None,
    ) -> list[int]:
        return []

    async def versions_every_member_may_open(
        self,
        graph: IGraphDBProvider,
        *,
        user_id: str | None,
        org_id: str | None,
        record: RecordRef,
        conversation_id: str | None = None,
        acl_version: int | None = None,
    ) -> list[int]:
        # Graph edges grant each person on their own: nothing says what a chat's members all may open.
        return []


def get_chat_content_access() -> ChatContentAccess:
    from app.modules.agents.chat_extension import get_chat_extension

    return get_chat_extension().content_access()


def is_chat_content(record: object) -> bool:
    """A chat attachment or an artifact, as a stored document or a record model.
    A bare record id says neither."""
    if isinstance(record, dict):
        connector, record_type = record.get("connectorName"), record.get("recordType")
    else:
        connector = getattr(record, "connector_name", None)
        record_type = getattr(record, "record_type", None)
    return (
        getattr(connector, "value", connector) == Connectors.ATTACHMENTS.value
        or getattr(record_type, "value", record_type) == RecordTypes.ARTIFACT.value
    )


def acl_grant_counts(access: ChatContentAccess, details: object) -> bool:
    """Whether a `check_record_access_with_details` result lets the caller read the
    record. On a chat attachment or artifact it does not when `access` says graph
    edges do not grant chat content: the result does not say which edge granted."""
    if not details:
        return False
    record = details.get("record") if isinstance(details, dict) else None
    return access.graph_grants_chat_content or not is_chat_content(record)


async def resolve_read_access(
    graph: IGraphDBProvider,
    access: ChatContentAccess | None = None,
    *,
    user_id: str | None,
    org_id: str | None,
    record: RecordRef,
    conversation_id: str | None = None,
    acl_version: int | None = None,
    version: int | None = None,
    newest_readable: bool = False,
) -> dict | None:
    """The ACL-details dict when the caller may read the record, else None.

    An allow from `access` alone returns a minimal details dict flagged `viaChatContentPdp`.
    `version` is the version of an artifact being read; None means its current one,
    unless `newest_readable`: then a caller who may open only some versions is given
    the newest of those. With no version asked, the details of an artifact name the
    version the check covered as `SERVED_VERSION`, which is the one a caller that
    serves the content must serve. A graph read that fails raises: it is not an
    answer of no access.
    """
    if not user_id or not org_id:
        return None
    record_id = record if isinstance(record, str) else (
        record.get("id") or record.get("_key") if isinstance(record, dict) else getattr(record, "id", None)
    )
    if not record_id:
        return None

    access = access or get_chat_content_access()
    details = await graph.check_record_access_with_details(user_id, org_id, record_id)
    if acl_grant_counts(access, details):
        return await _open_version(
            graph, details, user_id=user_id, org_id=org_id, record_id=record_id, record=record,
            version=version, newest_readable=newest_readable, readable=None,
        )

    readable: list[int] = []
    served: int | None = None
    if not await access.can_read_chat_content(
        graph, user_id=user_id, org_id=org_id, record=record,
        conversation_id=conversation_id, acl_version=acl_version,
        version=_version_of(record) if version is None and _is_artifact(record) else version,
    ):
        if not (newest_readable and version is None):
            return None
        # The current version is not theirs: the newest one that is.
        readable = await access.readable_chat_versions(
            graph, user_id=user_id, org_id=org_id, record=record,
            conversation_id=conversation_id, acl_version=acl_version,
        )
        if not readable:
            return None
        served = readable[-1]
    if details:
        out = dict(details)
    else:
        doc = await graph.get_document(record_id, _RECORDS)
        out = {"record": doc or {"id": record_id}, "permissions": [], "viaChatContentPdp": True}
    if served is not None:
        out[SERVED_VERSION] = served

    async def readable_versions() -> list[int]:
        return readable or await access.readable_chat_versions(
            graph, user_id=user_id, org_id=org_id, record=record,
            conversation_id=conversation_id, acl_version=acl_version,
        )

    return await _open_version(
        graph, out, user_id=user_id, org_id=org_id, record_id=record_id, record=record,
        version=version, newest_readable=newest_readable, readable=readable_versions,
    )


async def _open_version(
    graph: IGraphDBProvider,
    details: dict,
    *,
    user_id: str,
    org_id: str,
    record_id: str,
    record: RecordRef,
    version: int | None,
    newest_readable: bool,
    readable: Callable[[], Awaitable[list[int]]] | None,
) -> dict | None:
    """`details` for a version whose sources the caller can open now, None when there is none; anything but an
    artifact as it is. `readable` answers the versions they may open otherwise (None: every one)."""
    stored = details.get("record")
    if not (_is_artifact(record) or _is_artifact(stored)):
        return details
    from app.services.artifact_registry.models import Actor
    from app.services.artifact_registry.source_access import (
        neutral_name,
        newest_open,
        withheld_versions,
    )

    closed = (await withheld_versions(graph, Actor(org_id=org_id, user_id=user_id), [record_id])).get(
        record_id, frozenset(),
    )
    current = _version_of(record) or _version_of(stored) or 1
    served: int | None = details.get(SERVED_VERSION) or version or current
    if served in closed:
        if version is not None or not newest_readable:
            return None
        served = newest_open(range(1, current + 1) if readable is None else await readable(), closed)
        if served is None:
            return None
    if isinstance(stored, dict) and 1 in closed:
        # Named with the first version; the type stored is the newest one's.
        mime = stored.get("mimeType") if served == _version_of(stored) else None
        details = {**details, "record": {**stored, "recordName": neutral_name(mime)}}
    return details if version is not None else {**details, SERVED_VERSION: served}


def _is_artifact(record: object) -> bool:
    record_type = record.get("recordType") if isinstance(record, dict) else getattr(record, "record_type", None)
    return getattr(record_type, "value", record_type) == RecordTypes.ARTIFACT.value


def _version_of(record: object) -> int | None:
    version = record.get("version") if isinstance(record, dict) else getattr(record, "version", None)
    return version if isinstance(version, int) and not isinstance(version, bool) and version >= 1 else None


async def can_read_record(
    graph: IGraphDBProvider,
    access: ChatContentAccess | None = None,
    *,
    user_id: str | None,
    org_id: str | None,
    record: RecordRef,
    conversation_id: str | None = None,
    acl_version: int | None = None,
    version: int | None = None,
) -> bool:
    """Whether the caller may read the record: of an artifact, `version` (its current one when None)."""
    return (
        await resolve_read_access(
            graph, access, user_id=user_id, org_id=org_id, record=record,
            conversation_id=conversation_id, acl_version=acl_version, version=version,
        )
        is not None
    )


def served_version(details: dict | None, asked: int | None) -> int | None:
    """The version a read that `resolve_read_access` allowed must serve: the one it named, else the one asked."""
    if isinstance(details, dict) and isinstance(details.get(SERVED_VERSION), int):
        return details[SERVED_VERSION]
    return asked
