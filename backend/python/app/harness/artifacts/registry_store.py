"""``RegistryArtifactStore``: the publisher's ``ArtifactStore`` over ``ArtifactRegistryService``.

One per run, as the run's actor: a binding's tenant is the org and its scope
the conversation. Every write goes through the registry (blob first, then
graph, owner checks, version CAS), so engine artifacts are the same records,
cards and downloads as every other producer's.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, cast

from app.config.constants.arangodb import Connectors
from app.exceptions.storage_exceptions import StorageRequestRejectedError
from app.models.entities import LifecycleStatus
from app.modules.transformers.blob_storage import StorageDocumentNotFoundError
from app.sandbox.artifact_upload import infer_artifact_type
from app.services.artifact_registry.access import (
    AccessDeniedError,
    ArtifactLookupError,
    ArtifactNotFoundError,
    ArtifactUnfinishedError,
    finishing,
)
from app.services.artifact_registry.models import ArtifactProvenance, ArtifactVersionPin
from app.services.artifact_registry.versioning import VersionConflictError
from harness_core.artifacts.errors import (
    ArtifactNotFinished,
    ArtifactNotReadable,
    ArtifactNotStorable,
    ArtifactNotWritable,
    ArtifactOfAnotherTurn,
    ArtifactTooLarge,
    ArtifactVersionConflict,
)
from harness_core.artifacts.types import StoredArtifact

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from app.modules.agents.context.told_files import ToldFiles
    from app.services.artifact_registry.models import (
        Actor,
        ArtifactMetadata,
        ArtifactVersion,
    )
    from app.services.artifact_registry.registry import ArtifactRegistryService
    from harness_core.artifacts.types import (
        ArtifactLifecycle,
        Provenance,
        PublishOutcome,
    )
    from harness_core.interactions.ports import RunBinding

logger = logging.getLogger(__name__)

SOURCE_TOOL = "harness.artifact_publisher"

_TO_STATUS: dict[ArtifactLifecycle, LifecycleStatus] = {
    "draft": LifecycleStatus.DRAFT,
    "final": LifecycleStatus.PUBLISHED,
    "discarded": LifecycleStatus.REJECTED,
}
_FROM_STATUS: dict[LifecycleStatus, ArtifactLifecycle] = {
    LifecycleStatus.DRAFT: "draft",
    LifecycleStatus.REJECTED: "discarded",
}


def _stored(metadata: ArtifactMetadata) -> StoredArtifact:
    return StoredArtifact(
        artifact_id=metadata.artifact_id,
        name=metadata.logical_name,
        version=metadata.version,
        sha256=f"sha256:{metadata.content_hash}" if metadata.content_hash else "",
        mime_type=metadata.mime_type,
        size_bytes=metadata.size_bytes,
        kind=metadata.artifact_type.value,
        lifecycle=_FROM_STATUS.get(metadata.lifecycle_status, "final"),
        storage_ref=metadata.document_id,
    )


def _outcome(version: ArtifactVersion | None) -> PublishOutcome:
    if version is None:
        return "created"
    return "unchanged" if version.deduplicated else "versioned"


def _refused(exc: Exception, message: str) -> ArtifactNotStorable | ArtifactTooLarge:
    """A storage refusal of this file: too large when storage said so, else not storable."""
    if isinstance(exc, StorageRequestRejectedError) and exc.too_large:
        return ArtifactTooLarge(f"{message}: too large for the blob store")
    return ArtifactNotStorable(f"{message} ({type(exc).__name__})")


@contextmanager
def _read_or_refused(artifact_id: str) -> Iterator[None]:
    """A read that fails refuses this one artifact: the publisher goes on with the others."""
    try:
        yield
    except ArtifactUnfinishedError as exc:
        raise ArtifactNotFinished(f"artifact {artifact_id} was written, but not finished") from exc
    except ArtifactLookupError as exc:
        raise ArtifactNotReadable(f"artifact {artifact_id} could not be read") from exc


class RegistryArtifactStore:
    def __init__(
        self, registry: ArtifactRegistryService, actor: Actor, *, read_as_agent: bool = False,
        read_back: Callable[[], Sequence[ArtifactVersionPin]] = tuple, told: ToldFiles | None = None,
    ) -> None:
        """`read_as_agent`: the run's knowledge reads are a service agent's own, not `actor`'s. `read_back`: the
        artifact versions the run's tools gave it so far. `told`: which files it may write to, when not every one
        (`own_files_only`)."""
        self._told = told
        self._registry = registry
        self._actor = actor
        self._read_as_agent = read_as_agent
        self._read_back = read_back

    async def find_by_name(self, binding: RunBinding, name: str) -> StoredArtifact | None:
        self._check(binding)
        try:
            found = await self._registry.resolve_by_logical_name(
                self._actor, name, conversation_id=binding.scope, writing=True, told=self._told,
            )
        except ArtifactLookupError as exc:
            # The intent then names a new file, and `register_output` looks again before it writes.
            logger.warning("artifacts.lookup_failed op=find_by_name errorType=%s", exc.cause_type)
            return None
        return _stored(found) if found is not None else None

    async def current(self, binding: RunBinding, artifact_id: str) -> StoredArtifact:
        return _stored(await self._writable(binding, artifact_id))

    async def register_output(
        self,
        binding: RunBinding,
        *,
        artifact_id: str,
        name: str,
        mime_type: str,
        content: bytes,
        lifecycle: ArtifactLifecycle,
    ) -> tuple[StoredArtifact, PublishOutcome]:
        self._check(binding)
        self._check_size(content)
        try:
            metadata, version = await self._registry.register_output(
                actor=self._actor, name=name, artifact_type=infer_artifact_type(mime_type),
                mime_type=mime_type, content=content, conversation_id=binding.scope,
                source_tool=SOURCE_TOOL, connector_name=Connectors.CODING_SANDBOX,
                artifact_id=artifact_id, lifecycle_status=_TO_STATUS[lifecycle], told=self._told,
            )
        except VersionConflictError as exc:
            # Only after the registry's own bounded retry: another writer keeps moving it.
            raise ArtifactVersionConflict(artifact_id, expected=None, current=None) from exc
        except (ArtifactNotFoundError, AccessDeniedError) as exc:
            raise ArtifactNotWritable(f"artifact named in scope {binding.scope} is not writable") from exc
        except ArtifactUnfinishedError as exc:
            raise ArtifactNotFinished(f"{name!r} was written, but not finished") from exc
        except ArtifactLookupError as exc:
            # Which file the name stands for is not known: this one is told as not saved, and nothing is written over.
            logger.warning("artifacts.lookup_failed op=register_output errorType=%s", exc.cause_type)
            raise ArtifactNotReadable(f"the files named {name!r} could not be read") from exc
        except (StorageRequestRejectedError, StorageDocumentNotFoundError) as exc:
            # A 404 here is a storage document gone under a live record: this file only, never the run.
            raise _refused(exc, f"the blob store refused {name!r}") from exc
        return _stored(metadata), _outcome(version)

    async def add_version(
        self,
        binding: RunBinding,
        artifact_id: str,
        *,
        content: bytes,
        mime_type: str,
        expected_version: int,
        lifecycle: ArtifactLifecycle,
    ) -> tuple[StoredArtifact, PublishOutcome]:
        await self._writable(binding, artifact_id)
        self._check_size(content)
        try:
            with _read_or_refused(artifact_id):
                version, metadata = await self._registry.add_version(
                    actor=self._actor, artifact_id=artifact_id, content=content, mime_type=mime_type,
                    expected_version=expected_version,
                )
        except VersionConflictError as exc:
            current = await self._writable(binding, artifact_id)
            raise ArtifactVersionConflict(artifact_id, expected=expected_version, current=current.version) from exc
        except (StorageRequestRejectedError, StorageDocumentNotFoundError) as exc:
            raise _refused(exc, f"the blob store refused a version of {artifact_id}") from exc
        outcome = _outcome(version)
        if outcome == "versioned":
            with _read_or_refused(artifact_id), finishing():
                metadata = await self._registry.set_lifecycle(
                    actor=self._actor, artifact_id=artifact_id, lifecycle_status=_TO_STATUS[lifecycle],
                )
        return _stored(metadata), outcome

    async def content(self, binding: RunBinding, artifact_id: str, version: int) -> bytes:
        await self._writable(binding, artifact_id)
        try:
            with _read_or_refused(artifact_id):
                return await self._registry.get_content(actor=self._actor, artifact_id=artifact_id, version=version)
        except (ArtifactNotFoundError, AccessDeniedError) as exc:
            # Theirs to write to, but this version was made from a record they can't open now.
            raise ArtifactNotWritable(f"artifact {artifact_id} version {version} is not readable") from exc

    async def set_lifecycle(self, binding: RunBinding, artifact_id: str, lifecycle: ArtifactLifecycle) -> None:
        await self._writable(binding, artifact_id)
        with _read_or_refused(artifact_id):
            _ = await self._registry.set_lifecycle(
                actor=self._actor, artifact_id=artifact_id, lifecycle_status=_TO_STATUS[lifecycle],
            )

    async def discard(self, binding: RunBinding, artifact_id: str) -> None:
        await self._writable(binding, artifact_id)
        with _read_or_refused(artifact_id):
            await self._registry.discard(actor=self._actor, artifact_id=artifact_id)

    async def record_provenance(
        self, binding: RunBinding, artifact_id: str, version: int, provenance: Provenance
    ) -> None:
        self._check(binding)
        with _read_or_refused(artifact_id), finishing():
            await self._registry.record_derivation(
                output_artifact_id=artifact_id,
                output_version=version,
                provenance=ArtifactProvenance(
                    version=version,
                    run_id=provenance.run_id,
                    task_id=provenance.task_id,
                    workspace_id=provenance.workspace_id,
                    workspace_revision=provenance.workspace_revision,
                    command=provenance.command,
                    input_paths=list(provenance.input_paths),
                    input_artifacts=[
                        ArtifactVersionPin(artifact_id=ref.artifact_id, version=ref.version)
                        for ref in provenance.input_artifacts
                    ] + list(self._read_back()),
                    source_record_ids=(
                        sorted(provenance.source_records) if provenance.source_records is not None else None
                    ),
                    # What the session read, not the engine's own work alone: one deleted since is not named.
                    named_record_ids=None if provenance.named_records is None else [],
                    opened_record_ids=sorted(provenance.named_records or ()),
                    read_as_agent=self._read_as_agent,
                ),
            )

    async def sources_of(
        self, binding: RunBinding, artifact_ids: Sequence[str]
    ) -> Mapping[str, frozenset[str] | None]:
        self._check(binding)
        with _read_or_refused(", ".join(artifact_ids)):
            return await self._registry.lineage.sources_of(self._actor.org_id, artifact_ids)

    async def _writable(self, binding: RunBinding, artifact_id: str) -> ArtifactMetadata:
        """Owned by the actor, live, and of this conversation: an engine never edits another's artifact."""
        self._check(binding)
        try:
            with _read_or_refused(artifact_id):
                record = cast(
                    "dict[str, object]",
                    await self._registry.access.authorize_write(self._actor, artifact_id),  # pyright: ignore[reportUnknownMemberType]
                )
                metadata = await self._registry.resolve(actor=self._actor, ref=artifact_id, writing=True)
        except (ArtifactNotFoundError, AccessDeniedError) as exc:
            raise ArtifactNotWritable(f"artifact {artifact_id} is not writable") from exc
        if (
            record.get("isDeleted")
            or metadata.conversation_id != binding.scope
            or metadata.lifecycle_status == LifecycleStatus.SOURCE_REMOVED
        ):
            raise ArtifactNotWritable(f"artifact {artifact_id} is not writable")
        with _read_or_refused(artifact_id):
            untold = await self._registry.is_untold(self._told, artifact_id, metadata.version)
        if untold:
            raise ArtifactOfAnotherTurn(f"artifact {artifact_id} is another turn's")
        return metadata

    def _check(self, binding: RunBinding) -> None:
        if binding.tenant != self._actor.org_id:
            raise ArtifactNotWritable("the run's tenant is not the store's org")

    def _check_size(self, content: bytes) -> None:
        if len(content) > self._registry.max_bytes:
            raise ArtifactTooLarge(f"{len(content)} bytes exceeds the {self._registry.max_bytes}-byte cap")


__all__ = ["SOURCE_TOOL", "RegistryArtifactStore"]
