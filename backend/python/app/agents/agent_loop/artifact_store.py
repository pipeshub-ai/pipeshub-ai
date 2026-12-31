"""Artifact store adapter for tool-result persistence.

Bridges the generic ``ArtifactStore``/``ArtifactReader`` protocols (used by
``shape_artifact_registration``, ``shape_artifact_compaction``, and
``RetrieveArtifactContentTool``) to PipesHub's existing
``ArtifactRegistryService`` — which internally delegates to
``VersionManager.create()`` for blob upload, graph-node creation, and
permission-edge wiring.  No new storage path is introduced; this adapter
simply translates between the simple ``store(content) -> id`` protocol and
the registry's richer interface.

``InMemoryArtifactStore`` serves as an L1 cache for same-request reads so
the blob is only hit on follow-up conversation turns (where the process-
local cache is cold).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.hooks.middleware.builtin.artifact_registration import (
    InMemoryArtifactStore,
)
from app.agents.agent_loop.artifact_provenance import (
    note_artifact_inputs,
    record_output_provenance,
    request_provenance,
    state_of,
)
from app.models.entities import ArtifactType, ArtifactVisibility
from app.modules.agents.context.told_files import told_files_in
from app.services.artifact_registry.access import (
    AccessDeniedError,
    ArtifactNotFoundError,
    looking_up,
)
from app.utils.citations import rewrite_request_refs

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from app.agents.agent_loop.context import AgentContext
    from app.services.artifact_registry.models import Actor

logger = logging.getLogger(__name__)


class RegistryBackedStore:
    """L1 ``InMemoryArtifactStore`` + L2 ``ArtifactRegistryService``.

    ``store()`` persists to both — the registry (blob) is the durable source
    of truth, the in-memory layer is a same-request read-through cache.
    ``get()`` checks L1 first and falls back to blob on miss. It answers None
    only for a result that is missing or refused; a read that fails raises.

    Call path on write::

        store()
          -> ArtifactRegistryService.register()
            -> VersionManager.create()
              -> blob_store.save_versioned_artifact_to_storage()
              -> graph_provider.batch_upsert_nodes()  (records + artifacts)
              -> graph_provider.batch_create_edges()  (permission + is_of_type)

    Call path on read (follow-up turn)::

        get()
          -> InMemoryArtifactStore.get()   [L1 — hit on same request]
          -> ArtifactRegistryService.resolve() / get_content()  [L2 — blob fallback]

    The registry copy outlives this request and is read by later ones, which
    number citation refs afresh, so it is stored with each of this request's
    refs (read through `ref_to_url`) as the URL it stands for. The L1 copy is
    kept as the tool wrote it: this request's refs stay valid for this request.
    """

    def __init__(
        self,
        registry: Any,
        actor: Actor,
        conversation_id: str,
        *,
        ref_to_url: Callable[[], Mapping[str, str] | None] | None = None,
        holder: AgentContext | Mapping[str, Any] | None = None,
    ) -> None:
        """`holder`: the request whose results these are. What it read is recorded with each one stored, and what
        one read back was made from is noted on it."""
        self._registry = registry
        self._actor = actor
        self._conversation_id = conversation_id
        self._ref_to_url = ref_to_url
        self._holder = holder
        self._l1 = InMemoryArtifactStore()

    async def store(
        self,
        content: str,
        *,
        tool_name: str = "",
        result_schema: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> str:
        durable, expanded, unresolved = rewrite_request_refs(
            content, self._ref_to_url() if self._ref_to_url is not None else None,
        )
        if expanded or unresolved:
            logger.info(
                "RegistryBackedStore.store: tool %r artifact stores %d citation ref(s) "
                "as URLs, %d made uncitable", tool_name, expanded, unresolved,
            )
        # Before the write: the call these are the results of is in the request's state already (the hook that lists it
        # runs first), and a call that ends while this one is stored is no source of it.
        provenance = (
            request_provenance(self._holder, task_id=tool_name or "tool_result") if self._holder is not None else None
        )
        # A failure propagates: the caller keeps the full result rather than a reference
        # that would point at nothing on the next turn.
        metadata = await self._registry.register(
            actor=self._actor,
            name=f"tool_result_{tool_name}.json" if tool_name else "tool_result.json",
            artifact_type=ArtifactType.TOOL_RESULT,
            mime_type="application/json",
            content=durable.encode("utf-8"),
            conversation_id=self._conversation_id,
            source_tool=tool_name or None,
            is_temporary=True,
            visibility=ArtifactVisibility.STAGING,
            result_schema=result_schema,
        )

        aid = metadata.artifact_id
        await record_output_provenance(self._registry, aid, metadata.version, provenance)
        self._l1._data[aid] = (self._l1._now(), content)
        if result_schema is not None:
            self._l1._schemas[aid] = result_schema
        if tool_name:
            self._l1._tool_names[aid] = tool_name
        return aid

    async def get(self, artifact_id: str) -> str | None:
        result = await self._l1.get(artifact_id)
        if result is not None:
            return result
        try:
            # A failed read raises `ArtifactLookupError`, whose text the model may read: storage's own stays in its cause.
            with looking_up():
                # An id only: a name is not looked up here.
                told = told_files_in(state_of(self._holder)) if self._holder is not None else None
                metadata = await self._registry.resolve(actor=self._actor, ref=artifact_id, told=told)
                raw = await self._registry.get_content(
                    actor=self._actor, artifact_id=artifact_id, version=metadata.version,
                )
        except (ArtifactNotFoundError, AccessDeniedError):
            return None
        if raw is None:
            return None
        content = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        # Saved before refs were stored as URLs: its refs belong to an
        # earlier request, and this request may number the same ids.
        content, _, unresolved = rewrite_request_refs(content, None)
        if unresolved:
            logger.warning(
                "RegistryBackedStore.get: artifact %s held %d citation ref(s) from an "
                "earlier request; made uncitable", artifact_id, unresolved,
            )
        if self._holder is not None:
            await note_artifact_inputs(
                self._holder, self._registry, self._actor, [{"artifact_id": artifact_id, "version": metadata.version}],
            )
        self._l1._data[artifact_id] = (self._l1._now(), content)
        return content

    def get_schema(self, artifact_id: str) -> dict[str, Any] | None:
        return self._l1.get_schema(artifact_id)

    def get_tool_name(self, artifact_id: str) -> str | None:
        return self._l1.get_tool_name(artifact_id)


def build_artifact_store(context: "AgentContext") -> Any:
    """Factory: ``ArtifactRegistryService``-backed store in production,
    plain ``InMemoryArtifactStore`` in tests / standalone runs."""
    if context.artifact_registry and context.conversation_id:
        return RegistryBackedStore(
            registry=context.artifact_registry,
            actor=context.artifact_actor,
            conversation_id=context.conversation_id,
            ref_to_url=context.citation_ref_to_url,
            holder=context,
        )
    return InMemoryArtifactStore()
