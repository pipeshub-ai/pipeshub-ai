"""`AccessPolicy` — the ONE place every artifact-registry operation checks
authorization. `ArtifactRegistryService` never touches `graph_provider`
permission edges directly; every method routes through here first so a
future permission model change (e.g. team-shared artifacts) is a one-file
change.

Model-supplied artifact IDs are always untrusted input — see `Actor`'s
docstring — so every lookup here re-verifies both org match AND a
`PERMISSION` edge for the requesting user, never trusting that an ID
"looks right".
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import ArtifactType
from app.modules.authz.chat_content_access import (
    ChatContentAccess,
    get_chat_content_access,
)
from app.modules.authz.shared_chat_files import closed_chat_files
from app.services.graph_db.common.record_visibility import is_live_record
from app.utils.user_lookup import get_caller_user

from .models import Actor

if TYPE_CHECKING:
    from collections.abc import Container, Iterator, Mapping, Sequence

logger = logging.getLogger(__name__)

# Owner edges read at once by one `owned_by`: a page shows few artifacts, and only some of them are asked about.
_OWNER_CHECKS = 8

__all__ = [
    "ARTIFACT_SHARE_GRANT",
    "SHARED_VERSION",
    "AccessPolicy",
    "AccessDeniedError",
    "ArtifactLookupError",
    "ArtifactUnfinishedError",
    "ArtifactNotFoundError",
    "ArtifactNotVisibleError",
    "ArtifactStaysAsItIsError",
    "is_direct_share",
    "finishing",
    "looking_up",
    "of_actors_org",
    "reader_edge",
    "refuse_as_it_is",
]

# A user's READER edge on an artifact can come from a shared conversation, from
# the owner sharing the artifact itself, or both, and there is only one edge per
# (user, record). An untagged READER edge is a conversation grant alone, and grants
# only while the reader may open the chat (`shared_chat_files`). A direct
# share sets `grantedVia` to this value, and `chatGranted` when a conversation
# grant covers the same pair too, so taking either grant away keeps the other.
ARTIFACT_SHARE_GRANT = "ARTIFACT_SHARE"
# On a direct share: the artifact's version when the owner shared it.
SHARED_VERSION = "sharedVersion"


def is_direct_share(edge: dict | None) -> bool:
    return bool(edge) and edge.get("role") == "READER" and edge.get("grantedVia") == ARTIFACT_SHARE_GRANT


def reader_edge(
    user_key: str,
    record_id: str,
    *,
    direct: bool,
    chat: bool,
    now: int,
    created_at: int | None = None,
    shared_version: int | None = None,
) -> dict[str, Any]:
    """The READER edge for whichever grants remain. Unset flags are written as
    None, not left out: Arango merges an upserted edge's properties, so an omitted
    flag would keep its old value."""
    return {
        "from_id": user_key,
        "from_collection": CollectionNames.USERS.value,
        "to_id": record_id,
        "to_collection": CollectionNames.RECORDS.value,
        "type": "USER",
        "role": "READER",
        "grantedVia": ARTIFACT_SHARE_GRANT if direct else None,
        "chatGranted": True if direct and chat else None,
        SHARED_VERSION: shared_version if direct else None,
        "createdAtTimestamp": created_at or now,
        "updatedAtTimestamp": now,
    }


def _current_version(record: dict) -> int:
    version = record.get("version")
    return version if isinstance(version, int) and not isinstance(version, bool) and version >= 1 else 1


class AccessDeniedError(PermissionError):
    """Raised when `actor` is not authorized for the requested artifact."""


class ArtifactNotFoundError(LookupError):
    """Raised when the artifact/record does not exist (or its org does not
    match `actor.org_id` — deliberately indistinguishable from "not found"
    so a cross-org probe cannot use the error message to enumerate IDs)."""


class ArtifactNotVisibleError(ArtifactNotFoundError, AccessDeniedError):
    """A user of the artifact's org holds no permission edge on it (SEC-AZ-07).
    It is a not-found to every caller that maps errors to answers, so a guessed
    or leaked id tells a colleague no more than it tells another org; it stays
    an `AccessDeniedError` for the callers that refuse on either."""


class ArtifactLookupError(PermissionVerificationUnavailableError):
    """The chat's files could not be read, so which one a name stands for is not known."""

    @property
    def cause_type(self) -> str:
        """The class of the failed read's error: its text is the store's and is not for a log."""
        return type(self.__cause__ or self).__name__


@contextmanager
def looking_up() -> Iterator[None]:
    """A read of the store that fails in here says so (`ArtifactLookupError`), never that nothing is there. An answer
    given in here (not there, not theirs) stays that answer."""
    try:
        yield
    except (ArtifactLookupError, ArtifactNotFoundError, AccessDeniedError):
        raise
    except Exception as exc:
        raise ArtifactLookupError("the chat's files could not be read") from exc


class ArtifactUnfinishedError(Exception):
    """The write is stored, and a read that was to finish it failed: the same save again finishes it. No
    `ArtifactLookupError`: whoever handles that one may say that nothing was written."""


@contextmanager
def finishing() -> Iterator[None]:
    """What follows a write: a read that fails in here (`ArtifactLookupError`) does not say that nothing was written."""
    try:
        yield
    except ArtifactLookupError as exc:
        raise ArtifactUnfinishedError("written, but not finished: a read failed") from exc


def of_actors_org(actor: Actor, record: Mapping[str, Any]) -> bool:
    """Whether `record` is of `actor`'s organization; one that names no organization is of nobody's."""
    return bool(actor.org_id) and record.get("orgId") == actor.org_id


class ArtifactStaysAsItIsError(AccessDeniedError):
    """A dashboard's report is one version of what its maker saw: nobody, its maker included, copies it or writes over it."""


def refuse_as_it_is(artifact_doc: Mapping[str, Any] | None) -> None:
    """Raises for an artifact that takes no second version and no copy."""
    if (artifact_doc or {}).get("artifactType") == ArtifactType.DASHBOARD_SNAPSHOT.value:
        raise ArtifactStaysAsItIsError("A report of a dashboard can't be changed or copied")


class AccessPolicy:
    """Org + permission-edge checks, backend-agnostic via
    `IGraphDBProvider.get_edge`/`get_user_by_user_id` — works unchanged on
    ArangoDB and Neo4j (see `config/constants/neo4j.py`'s
    `COLLECTION_TO_LABEL`/`EDGE_COLLECTION_TO_RELATIONSHIP` mapping for
    `records`/`permission`)."""

    def __init__(self, graph_provider: Any, chat_access: ChatContentAccess | None = None) -> None:
        self._graph_provider = graph_provider
        self._chat_access = chat_access

    async def resolve_user_key(self, actor: Actor) -> str:
        """`actor.user_id` is the external/auth `userId`; permission edges
        key off the internal `_key`. Raises `ArtifactNotFoundError` if the
        user record itself cannot be resolved — this should never happen
        for an authenticated request, but failing closed is the only safe
        default."""
        with looking_up():
            user_doc = await get_caller_user(
                self._graph_provider, actor.user_id, raise_on_error=True, org_id=actor.org_id,
            )
        if not user_doc:
            raise ArtifactNotFoundError(f"User not found for userId: {actor.user_id}")
        user_key = user_doc.get("_key") or user_doc.get("id")
        if not user_key:
            raise ArtifactNotFoundError(f"User record missing key for userId: {actor.user_id}")
        return user_key

    async def authorize_read(self, actor: Actor, artifact_id: str, *, version: int | None = None) -> dict:
        """Verify `actor` may read `artifact_id`'s base record, at `version`
        (its current version when None). Returns the base `records` document on
        success. A `USER -> RECORD` PERMISSION edge suffices (OWNER for the
        creator, or a READER grant that still counts (`_still_open`) unless the
        installed `ChatContentAccess` says graph edges do not grant chat
        content); without one, that
        `ChatContentAccess` decides. A discarded (trashed) artifact reads as
        not found."""
        record, _ = await self._authorize(actor, artifact_id, require_owner=False, version=version)
        return record

    async def authorize_version(
        self, actor: Actor, artifact_id: str, version: int | None = None, *, withheld: Container[int] | None = None,
    ) -> tuple[dict, int]:
        """`authorize_read` that also says which version to give `actor`:
        `version` itself, or with none asked the newest one they may open,
        which can be older than the current one: `ChatContentAccess` decides a
        reader's, and no one, the owner included, is given a version made from a
        record they can't open now (`source_access`). Raises as `authorize_read`
        does when they may open none. `withheld` is that last answer when the
        caller already has it: a listing asks for all its artifacts at once, and
        a write, which gives nobody the content, passes an empty one."""
        record, served = await self._authorize(
            actor, artifact_id, require_owner=False, version=version, newest=True, withheld=withheld,
        )
        return record, served if served is not None else _current_version(record)

    async def authorize_version_for_every_member(
        self, actor: Actor, artifact_id: str, *, withheld: Container[int] | None = None,
    ) -> tuple[dict, int]:
        """`authorize_version` for every member of `actor`'s chat at once: the record, and the newest version all of
        them may open, which the installed `ChatContentAccess` decides (no one's edge, its owner's included, counts
        here). Raises as `authorize_read` does when they may open none."""
        record = await self._record(actor, artifact_id)
        current = _current_version(record)
        access = self._chat_access or get_chat_content_access()
        opened = [
            v for v in await access.versions_every_member_may_open(
                self._graph_provider, user_id=actor.user_id, org_id=actor.org_id, record=record,
                conversation_id=actor.conversation_id, acl_version=actor.acl_version,
            )
            if 1 <= v <= current
        ]
        if opened:
            if withheld is None:
                withheld = await self._withheld(actor, artifact_id)
            opened = [v for v in opened if v not in withheld]
        if not opened:
            raise AccessDeniedError(f"Not every member of the chat may open artifact: {artifact_id}")
        return record, opened[-1]

    async def readable_versions(self, actor: Actor, artifact_id: str) -> tuple[dict, list[int]]:
        """The record and every version of it `actor` may open, oldest first.
        Raises as `authorize_read` does when they may open none."""
        record = await self._record(actor, artifact_id)
        current = _current_version(record)
        if await self._grants_by_edge(actor, artifact_id):
            readable = list(range(1, current + 1))
        else:
            access = self._chat_access or get_chat_content_access()
            readable = [
                v for v in await access.readable_chat_versions(
                    self._graph_provider, user_id=actor.user_id, org_id=actor.org_id, record=record,
                    conversation_id=actor.conversation_id, acl_version=actor.acl_version,
                )
                if 1 <= v <= current
            ]
        if readable:
            withheld = await self._withheld(actor, artifact_id)
            readable = [v for v in readable if v not in withheld]
        if not readable:
            logger.warning("Access denied: user=%s may open no version of artifact=%s", actor.user_id, artifact_id)
            raise AccessDeniedError(f"Not authorized for artifact: {artifact_id}")
        return record, readable

    async def authorize_write(self, actor: Actor, artifact_id: str, *, include_deleted: bool = False) -> dict:
        """Verify `actor` may create a new version of, or promote, `artifact_id`.
        Requires an OWNER edge, so a READER from a shared conversation cannot
        overwrite the owner's artifact through `update_artifact` and friends.
        A discarded artifact reads as not found unless `include_deleted`, which
        only removing it again needs."""
        record, _ = await self._authorize(actor, artifact_id, require_owner=True, include_deleted=include_deleted)
        return record

    async def _record(self, actor: Actor, artifact_id: str, *, include_deleted: bool = False) -> dict:
        with looking_up():
            record = await self._graph_provider.get_document(
                artifact_id, CollectionNames.RECORDS.value, raise_on_error=True,
            )
        if not record:
            raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
        if not of_actors_org(actor, record):
            # Same message as "not found" — never leak cross-org existence.
            raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
        if not include_deleted and not is_live_record(record):
            raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
        return record

    async def _edge_of(self, user_key: str, artifact_id: str) -> dict[str, Any] | None:
        """The user's PERMISSION edge on the artifact. A failed read is not "no edge": the caller says it couldn't be
        checked, never that access is gone."""
        with looking_up():
            return await self._graph_provider.get_edge(
                from_id=user_key,
                from_collection=CollectionNames.USERS.value,
                to_id=artifact_id,
                to_collection=CollectionNames.RECORDS.value,
                collection=CollectionNames.PERMISSION.value,
                raise_on_error=True,
            )

    async def owned_by(self, actor: Actor, artifact_ids: Sequence[str]) -> set[str]:
        """Those of `artifact_ids` `actor` holds the OWNER edge on; none when the actor cannot be resolved."""
        if not artifact_ids:
            return set()
        try:
            user_key = await self.resolve_user_key(actor)
        except ArtifactNotFoundError:
            return set()
        gate = asyncio.Semaphore(_OWNER_CHECKS)

        async def edge_to(artifact_id: str) -> dict[str, Any] | None:
            async with gate:
                # An outage is not "someone else's": a copy made on that answer would keep its rules for good.
                return await self._edge_of(user_key, artifact_id)

        edges = await asyncio.gather(*(edge_to(aid) for aid in artifact_ids))
        return {aid for aid, edge in zip(artifact_ids, edges, strict=True) if edge and edge.get("role") == "OWNER"}

    async def _withheld(self, actor: Actor, artifact_id: str) -> Container[int]:
        """The versions of `artifact_id` `actor` may not be given for what they were made from."""
        from .source_access import withheld_versions

        with looking_up():
            withheld = await withheld_versions(self._graph_provider, actor, [artifact_id])
        return withheld.get(artifact_id, frozenset())

    async def _grants_by_edge(self, actor: Actor, artifact_id: str) -> bool:
        """Whether `actor`'s own PERMISSION edge lets them read every version: the
        OWNER edge, or any edge where graph edges grant chat content."""
        user_key = await self.resolve_user_key(actor)
        edge = await self._edge_of(user_key, artifact_id)
        access = self._chat_access or get_chat_content_access()
        if edge and edge.get("role") != "OWNER":
            return access.graph_grants_chat_content and await self._still_open(actor, user_key, artifact_id, edge)
        return bool(edge)

    async def _still_open(self, actor: Actor, user_key: str, artifact_id: str, edge: dict[str, Any]) -> bool:
        """Whether a reader's edge grants now: a direct share does, a chat's while the reader may open the chat."""
        if is_direct_share(edge):
            return True
        with looking_up():
            found = await closed_chat_files(self._graph_provider, user_key, actor.org_id, [artifact_id])
        if found.undecided:
            raise ArtifactLookupError("whether the chat is open could not be read")
        return not found.closed

    async def _authorize(
        self, actor: Actor, artifact_id: str, *, require_owner: bool,
        version: int | None = None, newest: bool = False, include_deleted: bool = False,
        withheld: Container[int] | None = None,
    ) -> tuple[dict, int | None]:
        """The record, and the version to serve: `version` as asked (None for the
        current one) unless `newest` lets a reader be given the newest version
        they may open. A read is given no version of `withheld` (looked up when None)."""
        record = await self._record(actor, artifact_id, include_deleted=include_deleted)

        user_key = await self.resolve_user_key(actor)
        edge = await self._edge_of(user_key, artifact_id)
        access = self._chat_access or get_chat_content_access()
        if not require_owner and edge and edge.get("role") != "OWNER" and not access.graph_grants_chat_content:
            edge = None  # only the creator's edge grants; `access` decides every other reader
        elif not require_owner and edge and edge.get("role") != "OWNER":
            edge = edge if await self._still_open(actor, user_key, artifact_id, edge) else None
        if not edge:
            if not require_owner:
                lookup = {
                    "user_id": actor.user_id,
                    "org_id": actor.org_id,
                    "record": record,
                    "conversation_id": actor.conversation_id,
                    "acl_version": actor.acl_version,
                }
                with looking_up():
                    allowed = await access.can_read_chat_content(
                        self._graph_provider, **lookup, version=version or _current_version(record),
                    )
                if withheld is None:
                    withheld = await self._withheld(actor, artifact_id)
                if allowed and (version or _current_version(record)) not in withheld:
                    return record, version
                if newest and version is None:
                    # The current version is not theirs: the newest one that is.
                    with looking_up():
                        readable = await access.readable_chat_versions(self._graph_provider, **lookup)
                    readable = [v for v in readable if v not in withheld]
                    if readable:
                        return record, readable[-1]
            logger.warning(
                "Access denied: user=%s has no permission edge for artifact=%s",
                actor.user_id, artifact_id,
            )
            raise ArtifactNotVisibleError(f"Artifact not found: {artifact_id}")
        if require_owner and edge.get("role") != "OWNER":
            logger.warning(
                "Write denied: user=%s holds role=%s (not OWNER) on artifact=%s",
                actor.user_id, edge.get("role"), artifact_id,
            )
            # Told so only where they may open it; otherwise it is not there, as for a read.
            _ = await self._authorize(
                actor, artifact_id, require_owner=False, newest=True, include_deleted=include_deleted,
            )
            raise AccessDeniedError(f"Not authorized to modify artifact: {artifact_id}")
        if require_owner:
            return record, version
        if withheld is None:
            withheld = await self._withheld(actor, artifact_id)
        current = _current_version(record)
        if (version or current) in withheld:
            older = [v for v in range(1, current) if v not in withheld] if newest and version is None else []
            if not older:
                logger.warning(
                    "Access denied: user=%s can't open what artifact=%s was made from", actor.user_id, artifact_id,
                )
                raise ArtifactNotVisibleError(f"Artifact not found: {artifact_id}")
            return record, older[-1]
        return record, version

    async def grant_owner_permission(self, actor: Actor, artifact_id: str, *, now: int) -> dict:
        """Build (not persist) the `USER -> RECORD` OWNER permission edge
        for a newly created artifact — `registry.py` writes it in the same
        `batch_create_edges` call as the record creation so a partial
        write never leaves an artifact with no owner."""
        user_key = await self.resolve_user_key(actor)
        return {
            "from_id": user_key,
            "from_collection": CollectionNames.USERS.value,
            "to_id": artifact_id,
            "to_collection": CollectionNames.RECORDS.value,
            "type": "USER",
            "role": "OWNER",
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
        }
