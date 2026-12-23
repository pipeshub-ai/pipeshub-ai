"""Pydantic wire/domain models for the artifact registry.

Kept dependency-free of ArangoDB/Neo4j/Mongo shapes on purpose — `registry.py`
and its collaborators translate to/from those at the edges (`IGraphDBProvider`
dicts, `BlobStorage` response dicts), so this module can be unit tested with
zero I/O and stays the stable contract callers (agent tools, hooks) code
against.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.models.entities import ArtifactType, ArtifactVisibility, LifecycleStatus

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.agents.agent_loop.context import AgentContext

__all__ = [
    "Actor",
    "artifact_owner",
    "artifact_owner_id",
    "ArtifactMetadata",
    "ArtifactVersion",
    "ArtifactLineage",
    "ArtifactProvenance",
    "ArtifactVersionPin",
    "UploadGrant",
    "mark_service_agent_run",
    "written_by_service_agent",
]

_service_agent_run: ContextVar[bool] = ContextVar("artifact_service_agent_run", default=False)


def mark_service_agent_run(*, active: bool) -> None:
    """Marks the current task, and the tasks it starts from now on, as a service-account agent's
    run, so every artifact written in it is stamped as that agent's, whichever tool writes it.
    Called once at the start of a run's own task, which ends with the run."""
    _service_agent_run.set(bool(active))


class Actor(BaseModel):
    """Who is asking. Bundled once so every registry method takes exactly
    one identity parameter instead of a growing `(org_id, user_id, ...)`
    tuple, and so `AccessPolicy` has one stable type to authorize against.

    Model-supplied artifact IDs are the untrusted input here — `Actor` is
    always constructed by the harness/tool layer from the authenticated
    request context, never from LLM output.
    """

    org_id: str
    user_id: str
    # The Node-minted `runId` of the turn creating artifacts; stamped on the
    # artifact doc so a later read can be checked against the turn that made it.
    run_id: str | None = None
    # The chat's `aclVersion` from the AI payload; the only key under which a
    # chat-content access check may cache an allow.
    acl_version: int | None = None
    # The chat the run belongs to. A non-owner read of another chat's artifact is
    # denied on the run path, as for attachments, and `acl_version` only keys the
    # access cache for this chat.
    conversation_id: str | None = None
    # The run is a service-account agent's: what it writes is stamped as that
    # agent's (`written_by_service_agent`).
    service_agent: bool = False

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "Actor":
        """Build from an agent `tool_state`/`chat_state` mapping."""
        return cls(
            org_id=state.get("org_id", ""),
            user_id=state.get("user_id", ""),
            run_id=state.get("run_id"),
            acl_version=state.get("acl_version"),
            conversation_id=state.get("conversation_id"),
            service_agent=bool(state.get("is_service_account")),
        )

    @classmethod
    def from_context(cls, context: "AgentContext") -> "Actor":
        """Build from an `AgentContext`."""
        return cls(
            org_id=context.org_id,
            user_id=context.user_id,
            run_id=getattr(context, "run_id", None),
            acl_version=getattr(context, "acl_version", None),
            conversation_id=getattr(context, "conversation_id", None),
            service_agent=bool(getattr(context, "is_service_account", False)),
        )


def written_by_service_agent(actor: Actor) -> bool:
    """Whether what `actor` writes now is a service-account agent's output: its run's state says
    so, or it is written inside such a run (`mark_service_agent_run`), as by a tool that names
    only the owner and the run id."""
    return actor.service_agent or _service_agent_run.get()


def artifact_owner_id(state: Mapping[str, Any]) -> str | None:
    """The user an agent run creates and reads its artifacts as.

    A service-account agent runs as its creator, but what it makes in a chat
    belongs to the person chatting, as the conversation does: the agent route
    sets ``artifact_owner_user_id`` for that case. Otherwise it is the run's
    ``user_id``, read exactly as before (None when the state has none).
    """
    return state.get("artifact_owner_user_id") or state.get("user_id")


def artifact_owner(state: Mapping[str, Any]) -> Actor:
    """`artifact_owner_id` as the `Actor` the artifact registry authorizes,
    with the run's fields as `Actor.from_state` reads them."""
    return Actor.from_state(state).model_copy(update={"user_id": artifact_owner_id(state) or ""})


class ArtifactVersion(BaseModel):
    """One immutable version of an artifact's content."""

    version: int
    size_bytes: int
    content_hash: str
    mime_type: str
    created_at: int
    created_by_user_id: str | None = None
    # True when `VersionManager.add_version` detected identical content to
    # the previous version (content-hash dedup) and returned the EXISTING
    # version instead of creating a new one.
    deduplicated: bool = False


class ArtifactCopy(BaseModel):
    """The independent copy `ArtifactRegistryService.copy_to_conversation`
    made, plus how the source's version numbers line up with it.

    `versions` maps a source version to its version in the copy. The two can
    drift when the source has identical content in two versions (the copy
    dedups it) or when an old version's bytes are gone."""

    source_artifact_id: str
    source_document_id: str | None = None
    artifact_id: str
    document_id: str | None = None
    versions: dict[int, int] = Field(default_factory=dict)


class ArtifactLineage(BaseModel):
    """One `DERIVED_FROM` edge, auto-captured by the harness — never
    model-asserted. See `lineage.py`."""

    output_artifact_id: str
    code_artifact_id: str
    code_version: int
    output_version: int


class ArtifactVersionPin(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)

    artifact_id: str
    version: int


class ArtifactProvenance(BaseModel):
    """How one artifact version was made (P3.5): stored per version on the
    artifact document (`artifacts.provenance`), never model-asserted.

    `source_record_ids` are the records the content was derived from;
    `None` means unknown, never "no sources": it hides the artifact from every
    reader who does not own it (`source_access`).

    `named_record_ids` are the records the version's owner must still be able to
    open to be given it (`source_access`). They are kept when they are not simply
    `source_record_ids`: the sources that are known although others are not, or
    fewer where the owner never needed to open one (a service agent read it as
    itself). `None`: `source_record_ids` says it all."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)

    version: int
    run_id: str
    task_id: str
    workspace_id: str | None = None
    workspace_revision: int | None = None
    command: str | None = None
    input_paths: list[str] = Field(default_factory=list)
    input_artifacts: list[ArtifactVersionPin] = Field(default_factory=list)
    source_record_ids: list[str] | None = None
    named_record_ids: list[str] | None = None
    # A copy of a file made for someone else, whose rights its run read with: its owner must open every source.
    made_for_another: bool = False
    recorded_at: int | None = None
    # For the write alone, never stored. `opened_record_ids`: what the artifact's owner could open when the run started
    # or while it worked (its chat's earlier answers, its session), what was used first. One they can't open now was
    # lost since and is named all the same, unless the record is deleted: that is no access lost, and it would close
    # every later file of the chat to its maker for good. `given_record_ids`: what the run was handed that they may
    # never have been able to open; of these, as of the input artifacts' sources, only what they can open now is named.
    # `read_as_agent`: the run read as a service agent's own identity, so its owner need not be able to open what it
    # read, as for the answer it came with.
    opened_record_ids: list[str] = Field(default_factory=list, exclude=True)
    given_record_ids: list[str] = Field(default_factory=list, exclude=True)
    read_as_agent: bool = Field(default=False, exclude=True)


class ArtifactMetadata(BaseModel):
    """The registry's canonical view of one artifact, current version plus
    identity — what `save_artifact`/`list_artifacts`/the sandbox bridge all
    exchange."""

    artifact_id: str
    org_id: str
    conversation_id: str | None
    name: str
    logical_name: str
    artifact_type: ArtifactType
    mime_type: str
    description: str = ""
    lifecycle_status: LifecycleStatus = LifecycleStatus.PUBLISHED
    version: int
    size_bytes: int
    content_hash: str | None = None
    source_tool: str | None = None
    document_id: str | None = None
    result_schema: dict[str, Any] | None = None
    is_temporary: bool = False
    visibility: ArtifactVisibility = ArtifactVisibility.VISIBLE
    created_at: int | None = None
    updated_at: int | None = None
    # Populated by `list_for_conversation(include_lineage=True)` /
    # `resolve()` — the code artifact this output was derived from, if any.
    derived_from_code_artifact_id: str | None = None
    derived_from_code_version: int | None = None
    run_id: str | None = None
    # Of a file listed for a run's model, never sent: every record what is said of it can repeat (None: not all known),
    # and those of them its owner must be able to open (`source_access`).
    source_record_ids: frozenset[str] | None = Field(default=None, exclude=True)
    owner_record_ids: frozenset[str] = Field(default=frozenset(), exclude=True)

    def to_tool_response(self) -> dict:
        """Compact block appended to a tool's response so the model sees
        IDs/names/versions immediately (see `sandbox_bridge.py`'s
        synchronous-registration change) — never the full metadata object,
        to keep the on-the-wire shape small and stable."""
        block = {
            "artifact_id": self.artifact_id,
            "name": self.name,
            "version": self.version,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "artifact_type": self.artifact_type.value,
            "visibility": self.visibility.value,
        }
        if self.derived_from_code_artifact_id:
            block["derived_from_code_artifact_id"] = self.derived_from_code_artifact_id
        return block


class UploadGrant(BaseModel):
    """A short-lived, server-verified permission to PUT the next version of
    a specific artifact directly to blob storage — the two-phase flow that
    closes the "presigned PUT can't cap size" hole (see
    `signed_urls.py::SignedUrlBroker`).

    Never trust the client's declared size/hash for anything except
    generating the grant — `commit_version` re-verifies both against the
    actually-stored object before bumping the version.
    """

    grant_id: str
    artifact_id: str
    upload_url: str
    document_id: str
    declared_size: int
    declared_sha256: str
    expires_at: int
