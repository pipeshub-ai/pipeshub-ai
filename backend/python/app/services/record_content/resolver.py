"""`RecordContentResolver` — the single façade agent tools call.

Resolution pipeline:
1. `graph_provider.get_record_by_id(ref)` — direct record lookup. A graph that
   cannot be read raises `RecordContentUnavailableError`, never "not found".
2. If `None` and `conversation_id` is set, fall back to
   `ArtifactRegistryService.resolve()` with logical-name support.
3. `RecordNotFoundError` if still unresolved.
4. `authorizer.authorize(actor, record)` — raises `RecordAccessDeniedError` on
   denial. For a run of a connected app with a limit, a record outside it is not found.
5. Dispatch on `record.origin` to the appropriate strategy, enforcing
   `max_bytes`.

Callers inject both `ArtifactRegistryService` and the two strategies via the
constructor; no module-level globals, so unit tests replace any collaborator
without monkey-patching.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import aiohttp

from app.models.entities import Record, RecordType
from app.modules.authz.chat_content_access import is_chat_content
from app.modules.retrieval.selection_scope import outside_connection

from .authorizer import TieredRecordAuthorizer, _record_id
from .models import (
    GRAPH_CALLER_BUGS,
    RecordAccessDeniedError,
    RecordContentError,
    RecordNotFoundError,
    graph_did_not_answer,
)
from .strategies import (
    BlobBackedContentStrategy,
    ConnectorBackedContentStrategy,
    build_resolved_content,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.agents.context.told_files import ToldFiles
    from app.services.artifact_registry.models import Actor

__all__ = ["RecordContentResolver"]


def _is_artifact(record: object) -> bool:
    record_type = getattr(record, "record_type", None)
    if record_type is None and isinstance(record, dict):
        record_type = record.get("recordType")
    return str(getattr(record_type, "value", record_type) or "") == RecordType.ARTIFACT.value


class RecordContentResolver:
    """Façade for resolving a PipesHub `ref` to its authorized bytes.

    Constructed once per request-cycle and injected with its collaborators
    so each collaborator is independently replaceable in tests.
    """

    def __init__(
        self,
        *,
        graph_provider: Any,
        config_service: Any,
        artifact_registry: Any | None = None,
        connection_sources: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        """``connection_sources`` is what the user let the connected app behind this run see
        (``connection_sources_of`` the turn's filters); None when the run has no such limit."""
        self._graph = graph_provider
        self._config = config_service
        self._artifacts = artifact_registry
        self._authorizer = TieredRecordAuthorizer(graph_provider)
        self._blob_strategy = BlobBackedContentStrategy()
        self._connection_sources = connection_sources
        self._connector_strategy = ConnectorBackedContentStrategy(connection_sources)

    async def resolve(
        self,
        *,
        actor: Any,
        ref: str,
        version: int | None = None,
        conversation_id: str | None = None,
        max_bytes: int,
        session: aiohttp.ClientSession | None = None,
        artifact_actor: Actor | None = None,
        told: ToldFiles | None = None,
    ) -> Any:
        """Resolve `ref` to a `ResolvedRecordContent`.

        Artifacts are read as `artifact_actor` when it is given, every other
        record as `actor`: a service-account agent reads knowledge as its
        creator, while the artifacts of the chat belong to the person chatting.
        `told`: which files of the chat the run may be given (`told_files`); one it may not is not found.

        Raises:
            RecordNotFoundError — ref cannot be mapped to any record.
            RecordAccessDeniedError — actor is not authorized.
            RecordTooLargeError — content exceeds `max_bytes`.
            RecordContentUnavailableError — transport/connector failure, or a
                graph read that failed.
        """
        artifact_actor = artifact_actor or actor
        record = await self._lookup_record(ref, artifact_actor, conversation_id, told)
        reader = artifact_actor if _is_artifact(record) else actor

        # Of an artifact, the version read is one the reader may open.
        version = await self._authorizer.authorize(reader, record, conversation_id=conversation_id, version=version)
        await self._refuse_untold(told, record, version, ref)
        await self._refuse_outside_connection(reader, record)

        content, source = await self._fetch(record, actor=reader, version=version,
                                            max_bytes=max_bytes, session=session)
        resolved = replace(build_resolved_content(record, content, version, source), is_artifact=_is_artifact(record))
        if not resolved.is_artifact:
            return resolved
        from app.services.artifact_registry.source_access import shown_names

        try:
            named = await shown_names(self._graph, reader, {resolved.record_id: resolved.filename})
        except Exception as exc:
            raise graph_did_not_answer(f"Could not check access to record {resolved.record_id}") from exc
        return replace(resolved, filename=named[resolved.record_id])

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _refuse_untold(self, told: ToldFiles | None, record: object, version: int | None, ref: str) -> None:
        """Answer a file of the chat the run may not be given like one that does not exist."""
        if told is None or not _is_artifact(record):
            return
        try:
            untold = self._artifacts is None or await self._artifacts.is_untold(told, _record_id(record), version or 1)
        except GRAPH_CALLER_BUGS:
            raise
        except Exception as exc:
            raise graph_did_not_answer(f"Could not check access to record {ref}") from exc
        if untold:
            raise RecordNotFoundError(f"Record not found: {ref}")

    async def _refuse_outside_connection(self, reader: Actor, record: object) -> None:
        """Answer a record the run's connected app may not see like one that does not exist. The files of a chat lie in no source, so no limit names
        them: the check of who may read them is the whole answer there."""
        if self._connection_sources is None or is_chat_content(record):
            return
        record_id = _record_id(record)
        try:
            outside = await outside_connection(
                self._graph, reader.user_id, reader.org_id, [record_id], self._connection_sources,
            ) if record_id else True
        except GRAPH_CALLER_BUGS:
            raise
        except Exception as exc:
            raise graph_did_not_answer(f"Could not check access to record {record_id}") from exc
        if outside:
            raise RecordNotFoundError(f"Record not found: {record_id}")

    async def _lookup_record(
        self, ref: str, artifact_actor: Actor, conversation_id: str | None, told: ToldFiles | None = None,
    ) -> Any:
        """Try graph lookup first, then artifact registry fallback (as `artifact_actor`)."""
        record = await self._get_record(ref)
        if record is not None:
            return record

        # Artifact logical-name fallback (e.g. model passes "report.pdf"
        # instead of the UUID artifact_id).
        if self._artifacts is not None and conversation_id:
            return await self._resolve_via_artifact_registry(ref, artifact_actor, conversation_id, told)

        raise RecordNotFoundError(f"Record not found: {ref}")

    async def _resolve_via_artifact_registry(
        self, ref: str, actor: Any, conversation_id: str, told: ToldFiles | None = None,
    ) -> Any:
        """Delegate to `ArtifactRegistryService.resolve()`, then re-fetch
        the base `records` document so the resolver always works against a
        uniform object type rather than `ArtifactMetadata`."""
        from app.services.artifact_registry.access import ArtifactNotFoundError

        try:
            metadata = await self._artifacts.resolve(
                actor=actor, ref=ref, conversation_id=conversation_id, **({"told": told} if told is not None else {}),
            )
        except (ArtifactNotFoundError, RecordAccessDeniedError) as exc:
            raise RecordNotFoundError(f"Record not found: {ref}") from exc

        # Re-fetch the base `records` document so strategies see a full
        # Record with all fields (origin, externalRecordId, versions, etc.).
        record = await self._get_record(metadata.artifact_id)
        if record is None:
            raise RecordNotFoundError(
                f"Graph record missing for artifact: {metadata.artifact_id}"
            )
        return record

    async def _get_record(self, record_id: str) -> Record | None:
        """The record, or None when there is none. A graph that cannot be read is not a missing record."""
        try:
            return await self._graph.get_record_by_id(record_id, raise_on_error=True)
        except GRAPH_CALLER_BUGS:
            raise
        except Exception as exc:
            raise graph_did_not_answer(f"Could not look up record {record_id}") from exc

    async def _fetch(
        self,
        record: Any,
        *,
        actor: Any,
        version: int | None,
        max_bytes: int,
        session: aiohttp.ClientSession | None,
    ) -> tuple[bytes, str]:
        """Dispatch to the correct strategy based on `record.origin`."""
        shared_kwargs = dict(
            actor=actor,
            version=version,
            max_bytes=max_bytes,
            session=session,
            config_service=self._config,
        )

        if self._blob_strategy.supports(record):
            data = await self._blob_strategy.fetch(record, **shared_kwargs)
            return data, "blob"

        if self._connector_strategy.supports(record):
            data = await self._connector_strategy.fetch(record, **shared_kwargs)
            return data, "connector"

        origin = getattr(record, "origin", None) or (
            record.get("origin") if isinstance(record, dict) else None
        )
        raise RecordContentError(
            f"No strategy supports record with origin={origin!r}"
        )
