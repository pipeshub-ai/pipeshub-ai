"""`ArtifactRegistryService` — the single façade every caller (agent tools,
the sandbox bridge's PRE/POST hooks, history seeding, sub-agent
propagation) goes through. Owns composition of `AccessPolicy`/
`VersionManager`/`LineageTracker`/`SignedUrlBroker`; callers never touch
those collaborators directly (Single Responsibility + Dependency
Inversion — see plan's "Design Principles Applied").

Every method takes an `Actor` and authorizes before acting — model-supplied
artifact IDs/names are always untrusted input (see `models.Actor`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar

import aiohttp

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    RecordTypes,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import (
    ARTIFACT_VERSION_RUN_KEY,
    ArtifactType,
    ArtifactVersionWriter,
    ArtifactVisibility,
    LifecycleStatus,
    RecordType,
    artifact_version_writer,
    deserialize_artifact_versions,
)
from app.services.graph_db.common.record_visibility import is_live_record
from app.utils.time_conversion import get_epoch_timestamp_in_ms

from .access import (
    AccessDeniedError,
    AccessPolicy,
    ArtifactLookupError,
    ArtifactNotFoundError,
    finishing,
    looking_up,
    of_actors_org,
    refuse_as_it_is,
)
from .limits import input_max_bytes
from .lineage import (
    LineageTracker,
    copied,
    every_source,
    owner_sources,
    parse_provenance,
)
from .models import Actor, ArtifactCopy, ArtifactMetadata, ArtifactVersion, UploadGrant
from .signed_urls import GrantVerificationError, SignedUrlBroker
from .source_access import neutral_name, withheld_versions
from .versioning import (
    VersionConflictError,
    VersionManager,
    VersionMappingNotFoundError,
    compute_content_hash,
    recover_and_persist_version_mapping,
    resolve_storage_version,
    to_metadata_from_docs,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Container, Iterable, Mapping

    from app.modules.agents.context.told_files import ToldFiles
    from app.modules.authz.chat_content_access import ChatContentAccess
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    from .models import ArtifactProvenance

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

__all__ = [
    "DRAFT_DISCARDED_REASON",
    "MAX_ARTIFACT_BYTES",
    "ArtifactRegistryService",
    "ArtifactStorageError",
    "ConversationArtifactsDeletion",
]

# The records' `reason` for a discarded draft; T5 collects them after a grace (E7).
DRAFT_DISCARDED_REASON = "ARTIFACT_DRAFT_DISCARDED"
# Internal discards: no user deleted these, and the trash purge removes them (record, type node and blob).
CREATE_RACE_LOSER_REASON = "ARTIFACT_CREATE_RACE_LOSER"
COPY_FAILED_REASON = "ARTIFACT_COPY_FAILED"
SYSTEM_DISCARD_REASONS = (CREATE_RACE_LOSER_REASON, COPY_FAILED_REASON)


def _system_discard(reason: str) -> dict[str, Any]:
    # A deletedAtTimestamp is what makes the purge pick a trashed record up; no deleteBatchId keeps it out of
    # trash listings.
    now = get_epoch_timestamp_in_ms()
    return {
        "isDeleted": True,
        "deletedAtTimestamp": now,
        "deleteSource": DeleteSource.SYSTEM.value,
        "reason": reason,
        "updatedAtTimestamp": now,
    }


@dataclass
class ConversationArtifactsDeletion:
    deleted: int = 0
    # Artifacts of the conversation someone else owns, left in place.
    kept: int = 0


class ArtifactStorageError(RuntimeError):
    """Storage could not remove an artifact's file. Nothing in the graph was
    changed, so the delete can simply be retried."""


# What the legacy pipelines read into memory before they register a file (`run_code` outputs,
# Confluence attachments). The registry itself keeps files as large as the deployment takes as
# a run's input (`limits.input_max_bytes`, J-26), so any artifact it holds fits as an input.
MAX_ARTIFACT_BYTES = 25 * 1024 * 1024

# A file that isn't there for the caller. Any other failure means it couldn't be checked, which is raised, never answered
# as "no such file".
_NOT_THEIRS = (AccessDeniedError, ArtifactNotFoundError)

# `list_for_conversation` filters visibility in Python, so a page can be
# mostly non-matching rows (a code-heavy conversation registers one STAGING
# `code_*.py` per `run_code` turn). Read a few pages' worth so the caller
# still gets up to `limit` matches.
_VISIBILITY_FILTER_OVERFETCH = 3

# Extensions tried by `resolve()`'s fuzzy fallback when a model passes an
# `input_artifacts`/`run_code` ref without (or with the wrong) extension —
# covers the artifact types this pipeline actually produces (images from
# `generate_image`, documents from `run_code`, data/text from
# `save_artifact`). Deliberately NOT exhaustive: an unbounded guess list
# risks matching the WRONG artifact when several share a stem.
_FUZZY_RESOLVE_EXTENSIONS: tuple[str, ...] = (
    ".png", ".jpg", ".jpeg", ".svg", ".pdf", ".pptx", ".docx",
    ".xlsx", ".csv", ".md", ".txt", ".json",
)

# Bounded retry for the "bump-bump" version race in `_bump_with_retry`: a
# concurrent writer's version bump between our `resolve` and our
# `add_version` call fails once with `VersionConflictError`; we re-resolve
# and retry exactly once before surfacing the error to the caller. Content-
# hash dedup in `add_version` makes the retry cheap when the racer wrote
# byte-identical content.
_MAX_VERSION_CONFLICT_RETRIES = 1

# A chat can hold several files of one name: they are read a page at a time, all of them.
_NAME_PAGE = 100

# How many pages a listing reads for a run kept to its own files, which are picked out in Python, before it goes without.
_LIST_PAGES = 20

# A non-owner's read of a conversation artifact may need a remote decision per
# artifact; check them in small concurrent windows rather than one at a time.
_AUTHORIZE_WINDOW = 8


def _ms(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _version_written_at(doc: dict, record: dict | None, version: int) -> int | None:
    """When `version` of the artifact was written (epoch ms): its `versions` entry, or for version 1 with none, its
    record's creation. None when neither says."""
    for entry in deserialize_artifact_versions(doc.get("versions")):
        if entry.get("registryVersion") == version:
            return _ms(entry.get("createdAt"))
    return _ms((record or {}).get("createdAtTimestamp")) if version == 1 else None


def _note_read(artifact_id: str | None, doc: dict | None, version: int = 1, record: dict | None = None) -> None:
    """An artifact read or listed for a chat request is a parent of its answer:
    the row of the run that wrote the version read. The request's ledger skips its
    own run's. `doc` is the artifact's own document: the runs that wrote it are
    stored there, not on its record. A version whose writer was never kept names
    no run, so the answer is its asker's alone, unless the document was read: then
    its chat and when that version was written go with it, so a file an older
    release wrote can be judged as an answer from before labels. A document that
    could not be read gives nothing."""
    from app.modules.agents.privacy.ledger import note_artifact_read

    if not artifact_id:
        return
    writer = artifact_version_writer(doc, version)
    run_id = writer.run_id if writer is not None else None
    if doc is None or run_id:
        note_artifact_read(artifact_id, run_id)
        return
    note_artifact_read(
        artifact_id,
        None,
        conversation_id=str(doc.get("conversationId") or "") or None,
        written_at=_version_written_at(doc, record, version),
    )


async def _note_read_by_id(
    graph_provider: IGraphDBProvider, artifact_id: str, version: int, record: dict | None = None,
) -> None:
    """`_note_read` for a read that authorized against the record alone. The
    artifact's document is read only while a request is labelled. One that can't
    be read names no run, so the artifact counts as an earlier run's: the answer
    is hidden from more people, never shown to more."""
    from app.modules.agents.privacy.ledger import current_ledger

    if not current_ledger().labels:
        return
    try:
        doc = await graph_provider.get_document(artifact_id, CollectionNames.ARTIFACTS.value)
    except Exception:
        logger.warning("answer label: the run that wrote an artifact could not be read", exc_info=True)
        doc = None
    _note_read(artifact_id, doc if isinstance(doc, dict) else None, version, record)


def _metadata_at(record: dict, artifact_doc: dict, version: int) -> ArtifactMetadata:
    """The artifact's metadata as of `version`: what a reader who may open only
    that version (and none after it) is told about the file."""
    metadata = to_metadata_from_docs(record, artifact_doc)
    if version == metadata.version:
        return metadata
    entry = next(
        (e for e in deserialize_artifact_versions(artifact_doc.get("versions")) if e.get("registryVersion") == version),
        {},
    )
    created = entry.get("createdAt") or metadata.created_at
    return metadata.model_copy(update={
        "version": version,
        "size_bytes": int(entry.get("sizeBytes") or 0),
        "content_hash": entry.get("contentHash"),
        # An entry from before types were kept: by the name's ending, which no version changes, never the newest one's.
        "mime_type": entry.get("mimeType") or mimetypes.guess_type(metadata.name)[0] or "application/octet-stream",
        "updated_at": created,
    })


def _of_another_run(told: ToldFiles | None, artifact_doc: Mapping[str, Any], version: int) -> bool:
    """Whether `told` keeps the run to its own files and `version` of this one is not known to be its own, nor picked."""
    if told is None or not told.this_run_only or (artifact_doc.get("_key") or artifact_doc.get("id")) in told.picked:
        return False
    writer = artifact_version_writer(dict(artifact_doc), version)
    return writer is None or writer.run_id not in told.run_ids


def _may_be_own(told: ToldFiles, artifact_doc: Mapping[str, Any]) -> bool:
    """Whether a run `told` keeps to its own files picked this one or wrote any version of it: no other is worth a check
    of who may open it."""
    if (artifact_doc.get("_key") or artifact_doc.get("id")) in told.picked or artifact_doc.get("runId") in told.run_ids:
        return True
    written = deserialize_artifact_versions(artifact_doc.get("versions"))
    return any(entry.get(ARTIFACT_VERSION_RUN_KEY) in told.run_ids for entry in written)


def _without_first(metadata: ArtifactMetadata) -> ArtifactMetadata:
    """`metadata` for someone who may not be given the first version: without what was written with that one."""
    name = neutral_name(metadata.mime_type)
    return metadata.model_copy(update={"name": name, "logical_name": name, "description": "", "result_schema": None})


def _with_sources(metadata: ArtifactMetadata, artifact_doc: dict, *, first: bool = True) -> ArtifactMetadata:
    """`metadata` with what the version listed was made from, and the first one, whose name and description are shown
    (not `first`: they are not, `_without_first`). One whose source was removed says nothing of it, so what it was made
    from is not known."""
    if metadata.lifecycle_status == LifecycleStatus.SOURCE_REMOVED:
        return metadata
    listed = {metadata.version, 1} if first else {metadata.version}
    entries = [e for e in parse_provenance(metadata.artifact_id, artifact_doc.get("provenance")) if e.version in listed]
    known = {e.version for e in entries if e.source_record_ids is not None} == listed
    agent_made = artifact_doc.get("serviceAgentRun") is True
    return metadata.model_copy(update={
        "source_record_ids": frozenset().union(*map(every_source, entries)) if known else None,
        "owner_record_ids": frozenset().union(*(owner_sources(e, agent_made=agent_made) for e in entries)),
    })


class ArtifactRegistryService:
    def __init__(
        self, graph_provider: Any, blob_store: Any, *, max_bytes: int | None = None,
        chat_access: ChatContentAccess | None = None,
    ) -> None:
        if max_bytes is None:
            max_bytes = input_max_bytes()
        self._graph_provider = graph_provider
        self._blob_store = blob_store
        self._access = AccessPolicy(graph_provider, chat_access)
        self._versions = VersionManager(graph_provider, blob_store, self._access)
        self._lineage = LineageTracker(graph_provider)
        self._urls = SignedUrlBroker(blob_store, max_bytes)
        self._max_bytes = max_bytes

    @property
    def access(self) -> AccessPolicy:
        return self._access

    @property
    def lineage(self) -> LineageTracker:
        return self._lineage

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    # ------------------------------------------------------------------
    # Create / version
    # ------------------------------------------------------------------

    async def register(
        self, *, actor: Actor, name: str, artifact_type: ArtifactType, mime_type: str,
        content: bytes, conversation_id: str | None, description: str = "",
        source_tool: str | None = None, is_temporary: bool = False,
        visibility: ArtifactVisibility = ArtifactVisibility.VISIBLE,
        connector_name: Connectors = Connectors.CODING_SANDBOX,
        result_schema: dict | None = None, provenance: ArtifactProvenance | None = None,
    ) -> ArtifactMetadata:
        """Create a version-1 artifact. Use `register_output` instead when
        the caller wants "match an existing logical name in this
        conversation, else create" semantics (the `run_code` output path)."""
        self._check_size(content)
        return await self._versions.create(
            actor=actor, name=name, artifact_type=artifact_type, mime_type=mime_type,
            content=content, conversation_id=conversation_id, description=description,
            source_tool=source_tool, is_temporary=is_temporary, visibility=visibility,
            connector_name=connector_name, result_schema=result_schema, provenance=provenance,
        )

    async def register_output(
        self, *, actor: Actor, name: str, artifact_type: ArtifactType, mime_type: str,
        content: bytes, conversation_id: str, description: str = "",
        source_tool: str | None = None, visibility: ArtifactVisibility = ArtifactVisibility.VISIBLE,
        connector_name: Connectors = Connectors.CODING_SANDBOX,
        artifact_id: str | None = None, lifecycle_status: LifecycleStatus | None = None,
        told: ToldFiles | None = None,
    ) -> tuple[ArtifactMetadata, ArtifactVersion | None]:
        """The `run_code`/`image_generator`/etc. output path: resolve `name`
        against existing artifacts IN THIS CONVERSATION first — a re-run
        producing `sales_chart.png` again bumps the EXISTING artifact's
        version instead of creating a new, disconnected one (Design
        Decision #2 in the plan). Returns `(metadata, version)`; `version`
        is `None` when a brand-new artifact was created (there is no
        "version bump" event for version 1).

        `artifact_id` names a new artifact (the publisher derives it from its
        intent, so a retry finds what it made; one that names another file is
        not used); `lifecycle_status` is written
        on create and on a real (non-deduplicated) bump. `told` as in `resolve`:
        a file the run is not told of is never the one bumped. A run kept to its
        own files makes a separate one where it can't write to the one it has."""
        self._check_size(content)
        own_only = told is not None and told.this_run_only
        existing = await self.resolve_by_logical_name(
            actor, name, conversation_id=conversation_id, writing=True, told=told,
        )

        async def create() -> ArtifactMetadata:
            new_id = artifact_id
            if new_id and await self._is_another_file(new_id, actor, name, conversation_id, content):
                new_id = None
            return await self._versions.create(
                actor=actor, name=name, artifact_type=artifact_type, mime_type=mime_type,
                content=content, conversation_id=conversation_id, description=description,
                source_tool=source_tool, visibility=visibility, connector_name=connector_name,
                artifact_id=new_id, lifecycle_status=lifecycle_status or LifecycleStatus.PUBLISHED,
            )

        if existing is None:
            return await self._reconcile_create_race(
                actor=actor, name=name, conversation_id=conversation_id,
                created=await create(), content=content, mime_type=mime_type, told=told,
            )

        try:
            metadata, version = await self._bump_with_retry(
                actor=actor, artifact_id=existing.artifact_id, content=content, mime_type=mime_type,
                expected_version=existing.version, told=told,
            )
        except _NOT_THEIRS:
            # Another turn wrote to it since it was looked up, or the asker lost it.
            if not own_only:
                raise
            return await create(), None
        # One that held the content already is not written: a read that fails then is a failed read.
        with contextlib.nullcontext() if version is not None and version.deduplicated else finishing():
            metadata = await self._reconcile_visibility(actor=actor, metadata=metadata, requested=visibility)
            if lifecycle_status is not None and version is not None and not version.deduplicated:
                metadata = await self.set_lifecycle(
                    actor=actor, artifact_id=metadata.artifact_id, lifecycle_status=lifecycle_status,
                )
            shown = await self._as_shown(actor, metadata)
        if shown is not metadata:
            # The name is the caller's own; the rest of the first version is not.
            shown = shown.model_copy(update={"name": name, "logical_name": name})
        return shown, version

    async def _is_another_file(
        self, artifact_id: str, actor: Actor, name: str, conversation_id: str, content: bytes,
    ) -> bool:
        """Whether the new artifact's id is that of a file already there, which is never written over. What an earlier
        try of the same save left, whole or cut short, is that save's own: a retry finishes it, unless it was deleted
        since."""
        with looking_up():
            record, artifact_doc = await asyncio.gather(*(
                self._graph_provider.get_document(artifact_id, collection, raise_on_error=True)
                for collection in (CollectionNames.RECORDS.value, CollectionNames.ARTIFACTS.value)
            ))
        if not record and not artifact_doc:
            return False
        if (
            not record or not of_actors_org(actor, record) or record.get("recordType") != RecordType.ARTIFACT.value
            or record.get("recordName") != name or int(record.get("version") or 1) != 1 or not is_live_record(record)
        ):
            return True
        if not artifact_doc:
            return False
        return (
            not actor.run_id or artifact_doc.get("runId") != actor.run_id
            or artifact_doc.get("conversationId") != conversation_id
            or artifact_doc.get("contentHash") != compute_content_hash(content)
        )

    async def register_copy(
        self, *, actor: Actor, source: ArtifactMetadata, content: bytes, conversation_id: str, artifact_id: str,
    ) -> ArtifactMetadata:
        """A new version-1 artifact in `conversation_id` holding one version of
        `source` (SS3, "continue privately"): its own record, blob document and
        owner edge, so erasing either conversation leaves the other's whole."""
        self._check_size(content)
        return await self._versions.create(
            actor=actor, name=source.name, artifact_type=source.artifact_type, mime_type=source.mime_type,
            content=content, conversation_id=conversation_id, description=source.description,
            logical_name=source.logical_name, source_tool=source.source_tool, visibility=source.visibility,
            result_schema=source.result_schema, artifact_id=artifact_id,
        )

    async def _reconcile_visibility(
        self, *, actor: Actor, metadata: ArtifactMetadata, requested: ArtifactVisibility,
    ) -> ArtifactMetadata:
        """`add_version()` never touches `visibility` — it is create-time
        (or explicit-`promote_to_visible`) state, see `VersionManager.
        add_version`'s docstring. Without this, `register_output` bumping
        an EXISTING artifact would silently ignore the caller's
        `visibility=` argument: `save_artifact(name="x", visibility=
        "STAGING")` followed by `run_code` writing `output/x` (which always
        registers with the default `visibility=VISIBLE` — see
        `sandbox_bridge.py::_register_and_deliver`) would bump the SAME doc
        by logical name yet leave it permanently `STAGING` even though the
        bridge unconditionally delivers it as a download card — the doc and
        what the user sees disagree.

        Monotonic only: `STAGING` -> `VISIBLE` reuses the existing
        `promote_to_visible()` write path (also emits nothing itself — the
        caller still owns SSE/marker delivery, exactly as a direct
        `promote_artifact` call would). `VISIBLE` is never demoted back to
        `STAGING` here — a download card may have already rendered for an
        earlier version, and retroactively hiding it is worse than leaving
        it visible."""
        if requested == ArtifactVisibility.VISIBLE and metadata.visibility == ArtifactVisibility.STAGING:
            return await self.promote_to_visible(actor=actor, artifact_id=metadata.artifact_id)
        return metadata

    async def _bump_with_retry(
        self, *, actor: Actor, artifact_id: str, content: bytes, mime_type: str | None,
        expected_version: int, told: ToldFiles | None = None,
    ) -> tuple[ArtifactMetadata, ArtifactVersion | None]:
        """Bump `artifact_id`, pinning `expected_version` so a concurrent
        writer that already moved the version out from under us raises
        `VersionConflictError` instead of silently double-bumping (the
        "bump-bump" race — see plan's "Version races"). Re-resolves and
        retries once, bounded by `_MAX_VERSION_CONFLICT_RETRIES`, before
        surfacing the conflict to the caller."""
        for attempt in range(_MAX_VERSION_CONFLICT_RETRIES + 1):
            try:
                version, metadata = await self._versions.add_version(
                    actor=actor, artifact_id=artifact_id, content=content, mime_type=mime_type,
                    expected_version=expected_version,
                )
                return metadata, version
            except VersionConflictError:
                if attempt >= _MAX_VERSION_CONFLICT_RETRIES:
                    raise
                logger.warning(
                    "register_output: version conflict on artifact %s (expected=%d) — "
                    "re-resolving and retrying once.",
                    artifact_id, expected_version,
                )
                refreshed = await self.resolve(actor=actor, ref=artifact_id, writing=True, told=told)
                expected_version = refreshed.version
        raise AssertionError("unreachable: loop above always returns or raises")

    async def _reconcile_create_race(
        self, *, actor: Actor, name: str, conversation_id: str, created: ArtifactMetadata,
        content: bytes, mime_type: str, told: ToldFiles | None = None,
    ) -> tuple[ArtifactMetadata, ArtifactVersion | None]:
        """Guards the "create-create" race: two concurrent `register_output`
        calls for a NEW logical name can both see `existing is None` and
        both `create()`, leaving two artifacts with the same `logicalName`
        in one conversation. The first made wins, so both agree which one.

        Re-resolving right after our own `create()` detects this: if a
        DIFFERENT artifact_id now wins the name lookup, we lost the race —
        fold our content into the winner as a new version instead of
        leaving our own `create()` as a silently orphaned duplicate, and
        mark our record deleted so it stops showing up via direct
        artifact_id access too. No portable unique constraint exists across
        ArangoDB/Neo4j, so this is a best-effort post-hoc fix-up, not a
        prevention — the window between `create()` and this re-resolve is
        real, if narrow."""
        try:
            winner = await self.resolve_by_logical_name(
                actor, name, conversation_id=conversation_id, writing=True, told=told, first_made=True,
            )
        except ArtifactLookupError as exc:
            # The file is written: it stays, beside another of its name if there is one.
            logger.warning("register_output: no look for another file of the name (%s); both stay", exc.cause_type)
            return created, None
        if winner is None or winner.artifact_id == created.artifact_id:
            return created, None

        logger.warning(
            "register_output: create-create race on logicalName=%r conversation=%s — "
            "artifact %s lost to %s; folding content into the winner and marking "
            "the loser deleted.",
            name, conversation_id, created.artifact_id, winner.artifact_id,
        )
        try:
            metadata, version = await self._bump_with_retry(
                actor=actor, artifact_id=winner.artifact_id, content=content, mime_type=mime_type,
                expected_version=winner.version, told=told,
            )
            # `created.visibility` is the caller's ORIGINAL requested
            # visibility (set when we — the loser — created it); reconcile
            # against the winner's doc the same way the normal bump path
            # does, so losing a create-create race doesn't also silently
            # drop the caller's visibility intent.
            metadata = await self._reconcile_visibility(
                actor=actor, metadata=metadata, requested=created.visibility,
            )
        except Exception:
            logger.critical(
                "register_output: failed to fold artifact %s into race winner %s — "
                "both now exist under logicalName=%r; manual cleanup may be needed.",
                created.artifact_id, winner.artifact_id, name, exc_info=True,
            )
            return created, None

        try:
            await self._graph_provider.update_node(
                created.artifact_id, CollectionNames.RECORDS.value, _system_discard(CREATE_RACE_LOSER_REASON),
            )
        except Exception:
            logger.critical(
                "register_output: folded artifact %s into %s but failed to mark the "
                "loser record deleted — it remains visible via direct artifact_id lookup.",
                created.artifact_id, winner.artifact_id, exc_info=True,
            )
        return metadata, version

    async def register_existing(
        self, *, actor: Actor, document_id: str, name: str, artifact_type: ArtifactType, mime_type: str,
        size_bytes: int, conversation_id: str | None, description: str = "", source_tool: str | None = None,
        content_hash: str | None = None, visibility: ArtifactVisibility = ArtifactVisibility.VISIBLE,
        connector_name: Connectors = Connectors.CODING_SANDBOX,
    ) -> ArtifactMetadata:
        """See `VersionManager.create_from_existing_document` — for a blob
        already uploaded by the caller (e.g. `database_sandbox.py`'s CSV
        export)."""
        return await self._versions.create_from_existing_document(
            actor=actor, document_id=document_id, name=name, artifact_type=artifact_type,
            mime_type=mime_type, size_bytes=size_bytes, conversation_id=conversation_id,
            description=description, source_tool=source_tool, content_hash=content_hash,
            visibility=visibility, connector_name=connector_name,
        )

    async def add_version(
        self, *, actor: Actor, artifact_id: str, content: bytes, mime_type: str | None = None,
        expected_version: int | None = None,
        writer: ArtifactVersionWriter | None | Literal["actor"] = "actor",
    ) -> tuple[ArtifactVersion, ArtifactMetadata]:
        self._check_size(content)
        version, metadata = await self._versions.add_version(
            actor=actor, artifact_id=artifact_id, content=content, mime_type=mime_type,
            expected_version=expected_version, writer=writer,
        )
        if version.deduplicated:
            return version, await self._as_shown(actor, metadata)
        with finishing():
            return version, await self._as_shown(actor, metadata)

    async def _as_shown(self, actor: Actor, metadata: ArtifactMetadata) -> ArtifactMetadata:
        """`metadata` with only what `actor` may be told of the file now (`_without_first`)."""
        return metadata if await self._first_open(actor, metadata.artifact_id) else _without_first(metadata)

    async def _told(self, actor: Actor, metadata: ArtifactMetadata, artifact_doc: dict) -> ArtifactMetadata:
        """`_as_shown`, with what the part of the file told of was made from (`_with_sources`)."""
        first = metadata.version == 1 or await self._first_open(actor, metadata.artifact_id)
        return _with_sources(metadata if first else _without_first(metadata), artifact_doc, first=first)

    async def _first_open(self, actor: Actor, artifact_id: str) -> bool:
        try:
            _, readable = await self._access.readable_versions(actor, artifact_id)
        except _NOT_THEIRS:
            return False
        return 1 in readable

    async def metadata_at(self, actor: Actor, record: dict, artifact_doc: dict, version: int) -> ArtifactMetadata:
        """What `actor`, who was allowed `version`, may be told of the file as of that version."""
        metadata = _metadata_at(record, artifact_doc, version)
        return metadata if version == 1 else await self._as_shown(actor, metadata)

    async def copy_to_conversation(
        self, *, actor: Actor, artifact_id: str, up_to_version: int, conversation_id: str,
    ) -> ArtifactCopy:
        """Copy the versions of `artifact_id` up to `up_to_version` that `actor`
        may open into a NEW artifact owned by `conversation_id`.

        Used when a chat is forked: an artifact is reachable by anyone with
        a permission edge to its record, so a fork that kept pointing at the
        original's record would see the original's later versions and write
        its own edits into the original. The copy shares no record and no
        blob with the source. Versions after `up_to_version` are left behind
        on purpose — the fork must not see work that happened after it
        branched — and so is every version `actor` may not open. Each copied
        version keeps the run that wrote its source version: a fork keeps its
        rows' runs, so it judges the copy by the same answers.

        An older version whose bytes can no longer be read is skipped; the
        newest version to copy must be readable or the whole copy fails and
        the half-built record is discarded."""
        source = await self.resolve(actor=actor, ref=artifact_id)
        with looking_up():
            source_doc = await self._graph_provider.get_document(
                source.artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True,
            )
        if not source_doc:
            from .access import ArtifactNotFoundError
            raise ArtifactNotFoundError(f"Artifact metadata missing for: {source.artifact_id}")
        refuse_as_it_is(source_doc)
        # A copy of what a service-account agent made is still its output, so it is stamped too.
        writer = actor.model_copy(update={"service_agent": True}) if (source_doc or {}).get("serviceAgentRun") is True else actor
        record, readable = await self._access.readable_versions(actor, artifact_id)
        wanted = [version for version in readable if version <= up_to_version]
        if not wanted:
            from .access import AccessDeniedError
            raise AccessDeniedError(f"No version of artifact {artifact_id} up to {up_to_version} may be copied")
        last = wanted[-1]
        copy: ArtifactMetadata | None = None
        versions: dict[int, int] = {}
        try:
            for version in wanted:
                try:
                    content = await self._content_at(actor, artifact_id, record, version)
                except ArtifactNotFoundError:
                    if version == last:
                        raise
                    continue
                wrote = artifact_version_writer(source_doc, version)
                if copy is None:
                    copy = await self.register(
                        actor=writer.model_copy(update={"run_id": wrote.run_id if wrote else None}),
                        name=source.name, artifact_type=source.artifact_type,
                        mime_type=source.mime_type, content=content, conversation_id=conversation_id,
                        # Written with the first version, so it goes with it.
                        description=source.description if 1 in readable else "", source_tool=source.source_tool,
                        is_temporary=source.is_temporary, visibility=source.visibility,
                        result_schema=source.result_schema,
                    )
                    versions[version] = copy.version
                else:
                    added, copy = await self.add_version(
                        actor=writer, artifact_id=copy.artifact_id, content=content,
                        mime_type=source.mime_type, expected_version=copy.version, writer=wrote,
                    )
                    versions[version] = added.version
            if copy is not None:
                # Each copied version keeps what it was made from, so a deleted record's redaction reaches the copy.
                owned = bool(await self._access.owned_by(actor, [artifact_id]))
                for provenance in await self._lineage.provenance_of(artifact_id):
                    if provenance.version in versions:
                        await self._lineage.record_derivation(
                            output_artifact_id=copy.artifact_id, output_version=versions[provenance.version],
                            provenance=copied(
                                provenance, version=versions[provenance.version], owned=owned,
                                agent_made=(source_doc or {}).get("serviceAgentRun") is True,
                            ),
                        )
        except Exception:
            if copy is not None:
                await self._discard_copy(copy.artifact_id)
            raise

        if copy is None:
            raise ArtifactNotFoundError(f"Artifact {artifact_id} has no readable version to copy")
        return ArtifactCopy(
            source_artifact_id=artifact_id, source_document_id=source.document_id,
            artifact_id=copy.artifact_id, document_id=copy.document_id, versions=versions,
        )

    async def _content_at(self, actor: Actor, artifact_id: str, record: dict, version: int) -> bytes:
        """The bytes of `version` of a record the caller already authorized for it."""
        from app.agents.actions.util.blob_staging import fetch_blob_bytes

        from .access import ArtifactNotFoundError
        from .versioning import VersionNotStoredError, read_version

        async def read(index: int | None) -> bytes:
            return await fetch_blob_bytes(
                org_id=actor.org_id, config_service=self._blob_store.config_service,
                storage_document_id=record["externalRecordId"], version=index,
            )

        with looking_up():
            doc = await self._graph_provider.get_document(
                artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True,
            ) or {}
        storage_version = await self._resolve_storage_version(artifact_id, record, version, doc)
        try:
            return await read_version(
                version=version, current_version=int(record.get("version") or 1), index=storage_version,
                versions=doc.get("versions"),
                content_hash=doc.get("contentHash"), read=read,
                history=lambda: self._blob_store.get_document_version_history(actor.org_id, record["externalRecordId"]),
            )
        except VersionNotStoredError as exc:
            raise ArtifactNotFoundError(f"Artifact {artifact_id}: {exc}") from exc

    async def _discard_copy(self, artifact_id: str) -> None:
        try:
            await self._graph_provider.update_node(
                artifact_id, CollectionNames.RECORDS.value, _system_discard(COPY_FAILED_REASON),
            )
        except Exception:
            logger.warning(
                "copy_to_conversation: could not mark partial copy %s deleted", artifact_id, exc_info=True,
            )

    # ------------------------------------------------------------------
    # Two-phase upload (large content the caller can't pass inline)
    # ------------------------------------------------------------------

    async def get_upload_grant(
        self, *, actor: Actor, artifact_id: str, declared_size: int, declared_sha256: str,
        mime_type: str, ttl_s: int = 600,
    ) -> UploadGrant:
        record = await self._access.authorize_write(actor, artifact_id)
        refuse_as_it_is(await self._graph_provider.get_document(
            artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True,
        ))
        return await self._urls.get_upload_grant(
            org_id=actor.org_id, user_id=actor.user_id, artifact_id=artifact_id,
            document_id=record["externalRecordId"], declared_size=declared_size,
            declared_sha256=declared_sha256, mime_type=mime_type, ttl_s=ttl_s,
        )

    async def commit_version(self, *, actor: Actor, grant_id: str) -> tuple[ArtifactVersion, ArtifactMetadata]:
        """Verify the actually-uploaded object matches what the grant
        declared, THEN bump the version — never trust the client's PUT to
        have matched its own declaration (see `signed_urls.py` module
        docstring)."""
        grant = self._urls.pop_grant(grant_id, org_id=actor.org_id, user_id=actor.user_id)
        from app.agents.actions.util.blob_staging import fetch_blob_bytes

        content = await fetch_blob_bytes(
            org_id=actor.org_id, config_service=self._blob_store.config_service,
            storage_document_id=grant["document_id"],
        )
        from .versioning import compute_content_hash

        actual_hash = compute_content_hash(content)
        if len(content) != grant["declared_size"] or actual_hash != grant["declared_sha256"]:
            raise GrantVerificationError(
                f"Uploaded content for artifact {grant['artifact_id']} does not match the "
                f"declared grant (size/hash mismatch) — refusing to commit this version."
            )
        return await self._versions.add_version(
            actor=actor, artifact_id=grant["artifact_id"], content=content, mime_type=grant["mime_type"],
        )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def resolve(
        self, *, actor: Actor, ref: str, conversation_id: str | None = None, writing: bool = False,
        told: ToldFiles | None = None,
    ) -> ArtifactMetadata:
        """Resolve `ref` (an `artifact_id`, or a logical name scoped to
        `conversation_id`) to its current metadata, authorizing as it
        goes. Tries `ref` as an ID first (a UUID artifact_id will never
        collide with a human-chosen logical file name in practice), falls
        back to logical-name lookup, then to an extension-fuzzy variant of
        the logical-name lookup (see `_resolve_by_logical_name_fuzzy`) —
        models routinely drop or guess wrong on the file extension when
        recalling a name from an earlier tool response's prose.

        `writing`: the caller is about to write to it, so it is found at its
        current version even when that one is closed to `actor` for what it was
        made from: a new version is judged by its own sources.

        `told`: which files the run's model may be told about (`told_files`), for a caller that gives the model what is
        in the file: one it is not told of is answered as one that is not there."""
        withheld = frozenset() if writing else None
        try:
            record, served = await self._access.authorize_version(actor, ref, withheld=withheld)
        except _NOT_THEIRS:
            if conversation_id is None:
                raise
            found = await self.resolve_by_logical_name(
                actor, ref, conversation_id=conversation_id, writing=writing, told=told,
            )
            if found is None:
                found = await self._resolve_by_logical_name_fuzzy(actor, ref, conversation_id=conversation_id, told=told)
            if found is None:
                from .access import ArtifactNotFoundError
                raise ArtifactNotFoundError(f"No artifact named {ref!r} in this conversation") from None
            return found
        with looking_up():
            artifact_doc = await self._graph_provider.get_document(
                ref, CollectionNames.ARTIFACTS.value, raise_on_error=True,
            )
        if not artifact_doc:
            from .access import ArtifactNotFoundError
            raise ArtifactNotFoundError(f"Artifact metadata missing for: {ref}")
        if await self.is_untold(told, artifact_doc, served):
            from .access import ArtifactNotFoundError
            raise ArtifactNotFoundError(f"Artifact not found: {ref}")
        _note_read(ref, artifact_doc, served, record)
        metadata = await self._with_lineage(_metadata_at(record, artifact_doc, served))
        return _with_sources(metadata, artifact_doc) if writing else await self._told(actor, metadata, artifact_doc)

    async def resolve_by_logical_name(
        self, actor: Actor, name: str, *, conversation_id: str, writing: bool = False, told: ToldFiles | None = None,
        first_made: bool = False,
    ) -> ArtifactMetadata | None:
        """The chat's file of this name: of several, the one written to last that is live and `actor` may open
        (`first_made`: the one made first), the same on every graph store.

        A candidate whose `records` doc is `isDeleted` is skipped: the `ARTIFACTS` collection itself carries no such
        flag (see `ArtifactRecord.to_arango_artifact_record`), and the loser of a "create-create" race (see
        `_reconcile_create_race`) keeps its name. `writing` and `told` as in `resolve`; a run kept to its own files
        takes one of its own before one the request picked, and when `writing` only one `actor` may write to."""
        own_only = told is not None and told.this_run_only
        for artifact_doc in await self._files_named(actor, name, conversation_id, told, first_made=first_made):
            artifact_id = artifact_doc.get("_key") or artifact_doc.get("id")
            # A tombstone (its source record was deleted) has no content: a run that writes the name again makes a
            # new artifact.
            if artifact_doc.get("lifecycleStatus") == LifecycleStatus.SOURCE_REMOVED.value:
                continue
            try:
                record, served = await self._access.authorize_version(
                    actor, artifact_id, withheld=frozenset() if writing else None,
                )
            except _NOT_THEIRS:
                continue
            if record.get("isDeleted") or await self.is_untold(told, artifact_doc, served):
                continue
            if writing and own_only:
                try:
                    await self._access.authorize_write(actor, artifact_id)
                except _NOT_THEIRS:
                    continue
            # Not found under a name its reader may not be told: it was written with the first version.
            if not writing and served != 1 and not await self._first_open(actor, artifact_id):
                continue
            return _with_sources(await self._with_lineage(_metadata_at(record, artifact_doc, served)), artifact_doc)
        return None

    async def _files_named(
        self, actor: Actor, name: str, conversation_id: str, told: ToldFiles | None, *, first_made: bool,
    ) -> list[dict]:
        """Every file of the chat with this name that `told` leaves the run, in the order they are to be tried. A read
        that fails raises `ArtifactLookupError`: files left out would be taken for not there."""
        own_only = told is not None and told.this_run_only
        docs: list[dict] = []
        after: str | None = None
        while True:
            with looking_up():
                page = await self._graph_provider.get_documents_paginated(
                    CollectionNames.ARTIFACTS.value, limit=_NAME_PAGE, sort_field="_key", after_key=after,
                    filters={"orgId": actor.org_id, "conversationId": conversation_id, "logicalName": name},
                    raise_on_error=True,
                )
            docs += page
            if len(page) < _NAME_PAGE:
                break
            after = page[-1].get("_key") or page[-1].get("id")
        if own_only:
            docs = [doc for doc in docs if _may_be_own(told, doc)]
        if len(docs) < 2:
            return docs
        ids = [doc.get("_key") or doc.get("id") for doc in docs]
        # The files themselves keep no time of their first version where storage gave it no index; their records do.
        with looking_up():
            records = {
                record.get("_key") or record.get("id"): record
                for record in await self._graph_provider.get_nodes_by_field_in(
                    CollectionNames.RECORDS.value, "_key", ids, raise_on_error=True,
                )
            }

        def order(doc: dict) -> tuple[bool, int, str]:
            key = doc.get("_key") or doc.get("id")
            record = records.get(key) or {}
            made = _ms(record.get("createdAtTimestamp")) or 0
            written = _version_written_at(doc, record, int(record.get("version") or 1)) or made
            return own_only and key not in told.picked, -made if first_made else written, key

        return sorted(docs, key=order, reverse=True)

    async def _resolve_by_logical_name_fuzzy(
        self, actor: Actor, ref: str, *, conversation_id: str, told: ToldFiles | None = None,
    ) -> ArtifactMetadata | None:
        """Extension-tolerant fallback for `resolve()`, tried only after an
        EXACT logical-name match already failed. Two cases, in order:

        1. `ref` has no extension (e.g. `taj_mahal_world_wonder`) — try it
           with each of `_FUZZY_RESOLVE_EXTENSIONS` appended, since the
           artifact is almost always registered WITH one (image/document
           output pipelines always name their output with an extension).
        2. `ref` has an extension but the wrong one (e.g. a model guesses
           `.jpg` for an artifact actually saved as `.png`) — try the bare
           stem in case some OTHER caller registered it without an
           extension at all.

        First match wins — this is a convenience fallback for a model's
        imprecise recall, not a search feature, so it deliberately does
        not rank or return multiple candidates. Returns `None` (never
        raises) so `resolve()`'s existing `ArtifactNotFoundError` message
        stays the one the caller sees when nothing matches."""
        stem, ext = os.path.splitext(ref)
        if not ext:
            candidates = [ref + candidate_ext for candidate_ext in _FUZZY_RESOLVE_EXTENSIONS]
        elif stem:
            candidates = [stem]
        else:
            candidates = []
        for candidate in candidates:
            found = await self.resolve_by_logical_name(actor, candidate, conversation_id=conversation_id, told=told)
            if found is not None:
                logger.info(
                    "resolve(): fuzzy-matched ref=%r -> logicalName=%r (artifact_id=%s)",
                    ref, candidate, found.artifact_id,
                )
                return found
        return None

    async def get_content(self, *, actor: Actor, artifact_id: str, version: int | None = None) -> bytes:
        """The bytes of `version`, or with none asked of the newest version `actor` may open."""
        record, served = await self._access.authorize_version(actor, artifact_id, version)
        await _note_read_by_id(self._graph_provider, artifact_id, served, record)
        return await self._content_at(actor, artifact_id, record, served)

    async def get_download_url(
        self, *, actor: Actor, artifact_id: str, version: int | None = None, page: bool = False,
    ) -> str:
        """The signed-in link to `version`, or with none asked to the newest version `actor` may open; with `page`, to
        the file's page in the app, which a person can click: the link itself needs the bearer header.

        Never a signed storage link: that serves its object as it is when opened, unchecked, for whoever holds it.
        This one checks each viewer, and compares the bytes with the version, when it is opened."""
        record, served = await self._access.authorize_version(actor, artifact_id, version)
        await _note_read_by_id(self._graph_provider, artifact_id, served, record)
        if page:
            return await self._blob_store.get_record_page_url(artifact_id)
        # Pinned unless it is the current version, which is what an unpinned link serves.
        pinned = None if served == record.get("version", 1) else served
        return await self._blob_store.get_record_stream_url(artifact_id, version=pinned)

    async def note_shown_version(self, artifact_id: str, version: int) -> None:
        """Note `version` of the artifact as read by the request, for an answer that shows it although no link to it
        could be made (`get_download_url` notes the read only once it authorizes). A run that only shows a file another
        run wrote must name that run as a parent of its answer either way: its answer is judged as the writer's."""
        await _note_read_by_id(self._graph_provider, artifact_id, version)

    async def _resolve_storage_version(
        self, artifact_id: str, record: dict, version: int, artifact_doc: dict,
    ) -> int | None:
        """Delegate the mapping decision to `versioning.resolve_storage_version` —
        the one place that logic lives (also used directly by the
        connectors' stream route) — over the `versions` bookkeeping of
        `artifact_doc`.

        An unmappable version falls through to
        `recover_and_persist_version_mapping` before 404ing, so an artifact
        whose bookkeeping was lost to a failed graph write still serves its
        older versions."""
        current_version = record.get("version", 1)
        try:
            return resolve_storage_version(current_version, artifact_doc.get("versions"), version)
        except VersionMappingNotFoundError as e:
            recovered = await recover_and_persist_version_mapping(
                graph_provider=self._graph_provider, blob_store=self._blob_store,
                artifact_id=artifact_id, org_id=record.get("orgId", ""),
                document_id=record.get("externalRecordId", ""),
                current_version=current_version, version=version,
            )
            if recovered is not None:
                return recovered
            from .access import ArtifactNotFoundError
            raise ArtifactNotFoundError(str(e)) from e

    async def _files_to_list(
        self, actor: Actor, conversation_id: str, told: ToldFiles | None, limit: int,
    ) -> AsyncIterator[list[dict]]:
        """The first `limit` files of the chat; for a run `told` keeps to its own files, those that may be its own, a
        page at a time. A read that fails raises `ArtifactLookupError`, as in `_files_named`."""
        filters: dict[str, Any] = {"orgId": actor.org_id, "conversationId": conversation_id}
        if told is None or not told.this_run_only:
            with looking_up():
                page = await self._graph_provider.get_documents_paginated(
                    CollectionNames.ARTIFACTS.value, skip=0, limit=limit, filters=filters, raise_on_error=True,
                )
            yield page
            return
        size = max(limit, _NAME_PAGE)
        after: str | None = None
        for _ in range(_LIST_PAGES):
            with looking_up():
                page = await self._graph_provider.get_documents_paginated(
                    CollectionNames.ARTIFACTS.value, limit=size, sort_field="_key", after_key=after, filters=filters,
                    raise_on_error=True,
                )
            yield [doc for doc in page if _may_be_own(told, doc)]
            if len(page) < size:
                return
            after = page[-1].get("_key") or page[-1].get("id")

    async def list_for_conversation(
        self, *, actor: Actor, conversation_id: str, include_lineage: bool = True, limit: int = 100,
        visibility_filter: ArtifactVisibility | None = None, told: ToldFiles | None = None,
    ) -> list[ArtifactMetadata]:
        """List artifacts for a conversation, optionally filtered by visibility.

        When ``visibility_filter`` is ``None`` (default), all artifacts are
        returned — the context-reminder hook needs to see STAGING artifacts
        too so the model can reference them for reuse.  Pass a specific
        ``ArtifactVisibility`` member to narrow results (e.g. ``STAGING``
        to list only staging artifacts).

        The filter is applied to `to_metadata_from_docs`' parsed value, NOT
        as an AQL equality: an artifact written before `visibility` existed
        has no such field, and `doc.visibility == "VISIBLE"` drops every one
        of them, so a conversation's older deliverables would silently stop
        appearing in the reminder. Absent/unrecognised reads as VISIBLE,
        matching `promote_to_visible` and `to_metadata_from_docs`.

        ``told`` is which files the run's model may be told about (`told_files`): in a run others read, each
        artifact the request did not pick is listed only at the newest version every member of the chat may open."""
        results: list[ArtifactMetadata] = []
        async for docs in self._files_to_list(
            actor, conversation_id, told, limit * _VISIBILITY_FILTER_OVERFETCH if visibility_filter is not None else limit,
        ):
            # One check for every version of every file of a page, over the documents just read.
            withheld = await withheld_versions(self._graph_provider, actor, docs)
            untold = await self.untold_versions(told, docs)
            for start in range(0, len(docs), _AUTHORIZE_WINDOW):
                window = docs[start:start + _AUTHORIZE_WINDOW]
                records = await asyncio.gather(
                    *(self._authorized_record(actor, d, told, withheld, untold) for d in window)
                )
                for artifact_doc, authorized in zip(window, records):
                    if authorized is None:
                        continue
                    record, served = authorized
                    metadata = _metadata_at(record, artifact_doc, served)
                    first = 1 not in withheld.get(metadata.artifact_id, ())
                    if not first:
                        metadata = _without_first(metadata)
                    if visibility_filter is not None and metadata.visibility != visibility_filter:
                        continue
                    if include_lineage:
                        metadata = await self._with_lineage(metadata)
                    results.append(_with_sources(metadata, artifact_doc, first=first))
                    if len(results) >= limit:
                        return results
        return results

    async def untold_versions(
        self, told: ToldFiles | None, artifacts: Iterable[str | Mapping[str, Any]],
    ) -> Mapping[str, Container[int]]:
        """Per artifact, the versions the service agent a run reads as can't open the sources of, or whose sources are
        not known: the run is not told of them, whoever owns them. Nothing for a run that reads as its asker."""
        if told is None or told.read_as is None:
            return {}
        with looking_up():
            return await withheld_versions(self._graph_provider, told.read_as, artifacts, owned=())

    async def is_untold(self, told: ToldFiles | None, artifact: str | Mapping[str, Any], version: int) -> bool:
        """Whether the run may not be given what is in `version` of the file (`untold_versions`), its name being the first
        version's. What this run made itself of sources it can't all name holds nothing it was not given."""
        if told is None or (told.read_as is None and not told.this_run_only):
            return False
        with looking_up():
            artifact_doc: Mapping[str, Any] = (
                await self._graph_provider.get_document(artifact, CollectionNames.ARTIFACTS.value, raise_on_error=True) or {}
                if isinstance(artifact, str) else artifact
            )
        artifact_id = str(artifact_doc.get("_key") or artifact_doc.get("id") or "")
        if _of_another_run(told, artifact_doc, version):
            return True
        hidden = (await self.untold_versions(told, [artifact_doc])).get(artifact_id, ())
        made = {entry.version: entry for entry in parse_provenance(artifact_id, artifact_doc.get("provenance"))}

        def is_own_unnamed(number: int) -> bool:
            entry = made.get(number)
            return entry is not None and entry.source_record_ids is None and entry.run_id in told.run_ids

        return any(number in hidden and not is_own_unnamed(number) for number in {1, version})

    async def _authorized_record(
        self, actor: Actor, artifact_doc: dict, told: ToldFiles | None = None,
        withheld: Mapping[str, Container[int]] | None = None, untold: Mapping[str, Container[int]] | None = None,
    ) -> tuple[dict, int] | None:
        """The record and the version of it `actor` is shown: the newest they may open, or, where `told` names only
        what every member of the chat may open, the newest every member may (a file the request picked, as for
        `actor`)."""
        artifact_id = artifact_doc.get("_key") or artifact_doc.get("id")
        every_member = told is not None and told.every_member_only and artifact_id not in told.picked
        closed = None if withheld is None else withheld.get(artifact_id, frozenset())
        try:
            if every_member:
                record, served = await self._access.authorize_version_for_every_member(actor, artifact_id, withheld=closed)
            else:
                record, served = await self._access.authorize_version(actor, artifact_id, withheld=closed)
        except _NOT_THEIRS:
            return None
        # The name shown is the first version's.
        hidden = (untold or {}).get(artifact_id, ())
        if served in hidden or 1 in hidden or _of_another_run(told, artifact_doc, served):
            return None
        # A listing names it; the reminder puts that name in front of a model.
        _note_read(artifact_id, artifact_doc, served, record)
        return record, served

    # ------------------------------------------------------------------
    # Visibility mutation
    # ------------------------------------------------------------------

    async def promote_to_visible(self, *, actor: Actor, artifact_id: str) -> ArtifactMetadata:
        """Flip a STAGING artifact to VISIBLE.

        Idempotent: calling on an already-VISIBLE artifact returns its
        current metadata without a graph write.  The caller is responsible
        for scheduling the SSE event and ``::artifact`` marker delivery
        after this returns — the registry only manages the stored state."""
        _ = await self._access.authorize_write(actor, artifact_id)
        # The answer names it, so it is given as `resolve` gives it: the newest version not closed to its owner.
        record, served = await self._access.authorize_version(actor, artifact_id)
        with looking_up():
            artifact_doc = await self._graph_provider.get_document(
                artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True,
            )
        if not artifact_doc:
            from .access import ArtifactNotFoundError
            raise ArtifactNotFoundError(f"Artifact metadata missing for: {artifact_id}")

        current_vis_raw = artifact_doc.get("visibility", ArtifactVisibility.VISIBLE.value)
        try:
            current_vis = ArtifactVisibility(current_vis_raw)
        except ValueError:
            current_vis = ArtifactVisibility.VISIBLE

        if current_vis != ArtifactVisibility.STAGING:
            return await self._told(actor, _metadata_at(record, artifact_doc, served), artifact_doc)

        await self._graph_provider.update_node(
            artifact_id, CollectionNames.ARTIFACTS.value,
            {"visibility": ArtifactVisibility.VISIBLE.value},
        )
        artifact_doc = {**artifact_doc, "visibility": ArtifactVisibility.VISIBLE.value}
        logger.info("Artifact %s promoted from STAGING to VISIBLE by user=%s", artifact_id, actor.user_id)
        metadata = await self._with_lineage(_metadata_at(record, artifact_doc, served))
        return await self._told(actor, metadata, artifact_doc)

    async def set_lifecycle(
        self, *, actor: Actor, artifact_id: str, lifecycle_status: LifecycleStatus,
    ) -> ArtifactMetadata:
        """Draft → published (a task completed) or any other lifecycle move; owner only."""
        record = await self._access.authorize_write(actor, artifact_id)
        with looking_up():
            artifact_doc = await self._graph_provider.get_document(
                artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True,
            )
        if not artifact_doc:
            from .access import ArtifactNotFoundError
            raise ArtifactNotFoundError(f"Artifact metadata missing for: {artifact_id}")
        if artifact_doc.get("lifecycleStatus") != lifecycle_status.value:
            await self._graph_provider.update_node(
                artifact_id, CollectionNames.ARTIFACTS.value, {"lifecycleStatus": lifecycle_status.value},
            )
            artifact_doc = {**artifact_doc, "lifecycleStatus": lifecycle_status.value}
        with finishing():
            return await self._with_lineage(await self._as_shown(actor, to_metadata_from_docs(record, artifact_doc)))

    async def discard(self, *, actor: Actor, artifact_id: str) -> None:
        """Remove a draft a cancelled task created: the record is marked
        deleted (as a create-race loser is) and the lifecycle rejected, so
        neither name lookup nor `stream_record` serves it again. Discarding it
        again succeeds rather than reading as not found."""
        await self._access.authorize_write(actor, artifact_id, include_deleted=True)
        await self._graph_provider.update_node(
            artifact_id, CollectionNames.ARTIFACTS.value, {"lifecycleStatus": LifecycleStatus.REJECTED.value},
        )
        await self._graph_provider.update_node(
            artifact_id, CollectionNames.RECORDS.value,
            {"isDeleted": True, "reason": DRAFT_DISCARDED_REASON, "updatedAtTimestamp": get_epoch_timestamp_in_ms()},
        )
        logger.info("Artifact %s discarded (draft of a cancelled task) by user=%s", artifact_id, actor.user_id)

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------

    async def delete(self, *, actor: Actor, artifact_id: str) -> None:
        """Permanently delete an artifact, every version of it, and every edge
        touching it. Owner only.

        The stored file goes first: if storage refuses, the graph is untouched
        and the artifact still lists, so the user can retry. The record and its
        edges go next, while the metadata node still lets the gallery find the
        artifact for a retry; a metadata node left by a failure after that has
        no record or edges, exposes nothing, and goes with its conversation.
        A discarded artifact is deleted too: a conversation delete removes it."""
        record = await self._access.authorize_write(actor, artifact_id, include_deleted=True)
        # The owner check accepts any record the user owns; only artifacts are deleted here.
        if record.get("recordType") != RecordTypes.ARTIFACT.value:
            raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
        document_id = record.get("externalRecordId")
        if document_id:
            try:
                await self._blob_store.purge_document(actor.org_id, document_id)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                raise ArtifactStorageError(f"Could not delete the stored file of artifact {artifact_id}") from e
        await self._graph_provider.delete_nodes_and_edges([artifact_id], CollectionNames.RECORDS.value)
        await self._graph_provider.delete_nodes([artifact_id], CollectionNames.ARTIFACTS.value)
        logger.info("Artifact %s deleted by user=%s", artifact_id, actor.user_id)

    async def delete_for_conversation(self, *, actor: Actor, conversation_id: str) -> ConversationArtifactsDeletion:
        """Delete every artifact `actor` owns in a conversation, hidden ones
        included, when the conversation itself is deleted. Artifacts owned by
        someone else are left alone and counted as kept."""
        # Fail before touching anything: without a user record every owner check
        # below would answer "not found", which reads as "nothing left to keep".
        await self._access.resolve_user_key(actor)
        result = ConversationArtifactsDeletion()
        handled: set[str] = set()
        # Scan again after each round: the agent may still be saving into the
        # conversation, and once it is gone nothing would delete what it wrote.
        while new_ids := [i for i in await self._conversation_artifact_ids(actor, conversation_id) if i not in handled]:
            owned = await self._read_or_stop(self._access.owned_by(actor, new_ids))
            for artifact_id in new_ids:
                handled.add(artifact_id)
                # Not asked of someone else's file: whether the caller may read it. It is kept either way.
                if artifact_id in owned:
                    try:
                        await self.delete(actor=actor, artifact_id=artifact_id)
                        result.deleted += 1
                        continue
                    except AccessDeniedError:
                        result.kept += 1
                        continue
                    except ArtifactNotFoundError:
                        pass
                if await self._read_or_stop(
                    self._graph_provider.get_document(artifact_id, CollectionNames.RECORDS.value, raise_on_error=True),
                ):
                    result.kept += 1
                else:
                    # Metadata a failed delete left behind: no record, no edges.
                    await self._graph_provider.delete_nodes([artifact_id], CollectionNames.ARTIFACTS.value)
        return result

    @staticmethod
    async def _read_or_stop(read: Awaitable[_T]) -> _T:
        """What `read` answers. A failed one is neither "someone else's" nor "gone": it stops the deletion."""
        try:
            return await read
        except Exception as e:
            raise PermissionVerificationUnavailableError() from e

    async def _conversation_artifact_ids(self, actor: Actor, conversation_id: str) -> list[str]:
        page_size = 100
        artifact_ids: list[str] = []
        while True:
            # Keyset paging stays stable while the set changes; a failed read must
            # raise, not come back empty and look like a conversation with nothing left.
            docs = await self._graph_provider.get_documents_paginated(
                CollectionNames.ARTIFACTS.value, limit=page_size, sort_field="_key",
                after_key=artifact_ids[-1] if artifact_ids else None,
                filters={"orgId": actor.org_id, "conversationId": conversation_id}, raise_on_error=True,
            )
            artifact_ids.extend(key for key in (doc.get("_key") or doc.get("id") for doc in docs) if key)
            if len(docs) < page_size:
                return artifact_ids

    # ------------------------------------------------------------------
    # Lineage
    # ------------------------------------------------------------------

    async def record_derivation(
        self, *, output_artifact_id: str, output_version: int,
        code_artifact_id: str | None = None, code_version: int | None = None,
        provenance: ArtifactProvenance | None = None,
    ) -> None:
        """Harness-only entry point (never exposed as an LLM tool) — see
        `LineageTracker.record_derivation`."""
        await self._lineage.record_derivation(
            output_artifact_id=output_artifact_id, output_version=output_version,
            code_artifact_id=code_artifact_id, code_version=code_version, provenance=provenance,
        )

    async def _with_lineage(self, metadata: ArtifactMetadata) -> ArtifactMetadata:
        """With the program that made it, where that can be read: only shown, and nothing is decided by it, so a failed
        read leaves it out and never fails a file that was read or saved."""
        try:
            lineage = await self._lineage.get_lineage_for_output(metadata.artifact_id)
        except Exception as exc:
            logger.warning("artifacts.lineage_unread errorType=%s", type(exc).__name__)
            return metadata
        if lineage is not None:
            metadata.derived_from_code_artifact_id = lineage.code_artifact_id
            metadata.derived_from_code_version = lineage.code_version
        return metadata

    def _check_size(self, content: bytes) -> None:
        if len(content) > self._max_bytes:
            raise ValueError(
                f"Artifact content ({len(content)} bytes) exceeds the {self._max_bytes}-byte cap"
            )
