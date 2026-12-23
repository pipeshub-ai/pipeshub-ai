"""The provenance of what a request's tools make (SS0, P3.5).

A viewer of a shared conversation sees an artifact only when they may read
every record it was derived from (`viewer_access`). An artifact a tool makes
from the model's own work (a `run_code` output, a saved or updated artifact,
a generated image, a legacy code toolset's file) can draw on whatever reached
the model before the call and, for `run_code`, on the files staged into its
sandbox, so its sources are:

- every record the request's tools showed the model, labelled from the
  request's citation state exactly as a durable run's journal is
  (`labels.citation_sources` over `CitationJournal`'s view);
- the sources of every registry artifact staged into a sandbox this request,
  recorded per version.

Anything nobody can name leaves them unknown, which hides the artifact from
everyone but its owner: a tool whose results carry content from no record
(`labels.tool_kind` "opaque": connector actions, MCP, web fetches, artifact
reads), a live (unindexed) file, the run's workspace files, or a staged
artifact whose own provenance is unknown. History from earlier turns is
not a source for them: every participant already sees those answers.

The records that are known are kept even then (`named_record_ids`), for the
artifact's owner: it stays theirs while they can open those. What earlier
answers of the chat and the artifacts read back were made from counts for the
owner too (`given_record_ids`, `input_artifacts`).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from app.harness.citations import CitationJournal
from app.harness.labels import (
    citation_sources,
    label_from_wire,
    own_record_ids,
    tool_kind,
)
from app.models.citation_source import LIVE_SOURCE_KIND
from app.services.artifact_registry.models import (
    ArtifactProvenance,
    ArtifactVersionPin,
    artifact_owner_id,
)
from app.utils.record_access import knowledge_user_id_of
from harness_core.artifacts.types import union_sources

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from app.agents.agent_loop.context import AgentContext

logger = logging.getLogger(__name__)

__all__ = [
    "SANDBOX_TOOL_NAMES",
    "bind_session_records",
    "note_staged_inputs",
    "note_unlabelled_workspace",
    "noted_inputs",
    "record_output_provenance",
    "request_provenance",
    "request_sources",
    "run_code_provenance",
]

# The sandbox's own tools: what they return comes from the code and the staged
# inputs, whose sources are accounted for here.
SANDBOX_TOOL_NAMES = frozenset({"run_code", "install_packages", "read_sandbox_file"})
# A composed delegate's own calls write the same citation state and tool list.
_DELEGATES = frozenset({"internal_exploration_agent"})
# Tools whose results bring the model nothing beyond what it already had: the legacy code
# toolsets run the model's own code offline (SQLite holds only the model's SQL; PostgreSQL,
# an operator's database, is not listed), and the artifact writers answer with an id and a status.
_NO_NEW_CONTENT = frozenset(
    f"{app}{sep}{tool}"
    for app, tool in (
        ("coding_sandbox", "execute_python"),
        ("coding_sandbox", "execute_typescript"),
        ("database_sandbox", "execute_sqlite"),
        ("artifacts", "save_artifact"),
        ("artifacts", "update_artifact"),
        ("artifacts", "promote_artifact"),
        ("artifacts", "list_artifacts"),
        ("artifacts", "get_artifact_download_url"),
        ("image_generator", "generate_image"),
    )
    for sep in ("__", "_")
)
_PINS_KEY = "artifact_provenance_staged_inputs"
_UNLABELLED_KEY = "artifact_provenance_unlabelled"
_SESSION_KEY = "artifact_provenance_session_records"


def bind_session_records(tool_state: dict[str, Any], records: Callable[[], frozenset[str]]) -> None:
    """How a durable run says what its person read in the session so far, asked when an artifact is made."""
    tool_state[_SESSION_KEY] = records


def note_staged_inputs(holder: AgentContext | Mapping[str, Any], resolved: Iterable[dict[str, Any]]) -> None:
    """Remember the registry artifact versions staged into a sandbox, or read back as text, on this request.

    In-memory refs (version 0) are this request's own tool results, already
    accounted for by the tool list."""
    pins: set[tuple[str, int]] = cast("dict[str, Any]", _state_of(holder)).setdefault(_PINS_KEY, set())
    for entry in resolved:
        version = entry.get("version")
        artifact_id = entry.get("artifact_id")
        if isinstance(version, int) and version > 0 and isinstance(artifact_id, str) and artifact_id:
            pins.add((artifact_id, version))


def note_unlabelled_workspace(context: AgentContext) -> None:
    """The run's workspace files were staged: their provenance is not recorded anywhere."""
    context.tool_state[_UNLABELLED_KEY] = True


def _state_of(holder: AgentContext | Mapping[str, Any]) -> Mapping[str, Any]:
    """The request's tool state: an `AgentContext`'s, or the chat state an action toolset holds (the same dict)."""
    return holder if isinstance(holder, Mapping) else holder.tool_state


class _StateView:
    """What `CitationJournal` reads: the tool state only."""

    def __init__(self, state: Mapping[str, Any]) -> None:
        self.tool_state = state


def request_sources(holder: AgentContext | Mapping[str, Any]) -> frozenset[str] | None:
    """The records this request showed the model; `None` when something it saw names no record."""
    state = _state_of(holder)
    if state.get(_UNLABELLED_KEY):
        return None
    calls = state.get("all_tool_results")
    if not isinstance(calls, list):
        return None
    for call in calls:
        name = str(call.get("tool_name") or "") if isinstance(call, dict) else ""
        if name in SANDBOX_TOOL_NAMES or name in _DELEGATES or name in _NO_NEW_CONTENT:
            continue
        if not name or tool_kind(name) == "opaque":
            return None
    label = citation_sources(CitationJournal(_StateView(state)).delta() or {})
    if not label.complete or any(source.kind == LIVE_SOURCE_KIND for source in label.sources):
        return None
    return frozenset(source.record_id for source in label.sources)


def _owner_view(state: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of an entry that say what the artifact's owner must still be able to open."""
    label = label_from_wire(state.get("history_label"))
    given = {s.record_id for s in label.sources if s.record_id and not s.publication_id} if label is not None else set()
    session = state.get(_SESSION_KEY)
    if callable(session):
        given |= session()
    return {
        "named_record_ids": sorted(own_record_ids(CitationJournal(_StateView(state)).delta() or {})),
        "given_record_ids": sorted(given),
        "read_as_agent": knowledge_user_id_of(state) != str(artifact_owner_id(state) or ""),
    }


def noted_inputs(state: Mapping[str, Any]) -> list[ArtifactVersionPin]:
    """The artifact versions `note_staged_inputs` was told of."""
    return [ArtifactVersionPin(artifact_id=aid, version=version) for aid, version in sorted(state.get(_PINS_KEY) or set())]


async def run_code_provenance(
    context: AgentContext, registry: Any, *, task_id: str, command: str | None = None,  # noqa: ANN401 - ArtifactRegistryService
) -> ArtifactProvenance:
    """One entry for every version this call registers (`version` is set by `record_derivation`)."""
    pins = noted_inputs(context.tool_state)
    sources = request_sources(context)
    if sources is not None and pins:
        try:
            found = await registry.lineage.sources_of(context.org_id, [pin.artifact_id for pin in pins])
        except Exception:
            logger.warning("artifacts.provenance_inputs_unreadable count=%d", len(pins), exc_info=True)
            sources = None
        else:
            sources = union_sources(sources, *(found.get(pin.artifact_id) for pin in pins))
    logger.info(
        "artifacts.run_code_provenance taskId=%s inputs=%d sources=%s",
        task_id, len(pins), "unknown" if sources is None else len(sources),
    )
    return ArtifactProvenance(
        version=0,
        run_id=context.durable_run_id or context.run_id or context.conversation_id or "",
        task_id=task_id,
        command=command,
        input_artifacts=pins,
        source_record_ids=sorted(sources) if sources is not None else None,
        **_owner_view(context.tool_state),
    )


def request_provenance(
    holder: AgentContext | Mapping[str, Any], *, task_id: str, command: str | None = None,
) -> ArtifactProvenance:
    """Provenance of an artifact a tool makes from what the model holds (no staged inputs).

    Taken when the tool is called, not when a background upload lands, so a later
    call of the same request neither widens nor narrows it."""
    state = _state_of(holder)
    sources = request_sources(state)
    logger.info(
        "artifacts.request_provenance taskId=%s sources=%s",
        task_id, "unknown" if sources is None else len(sources),
    )
    return ArtifactProvenance(
        version=0,
        run_id=str(state.get("harness_run_id") or state.get("conversation_id") or ""),
        task_id=task_id,
        command=command,
        input_artifacts=noted_inputs(state),
        source_record_ids=sorted(sources) if sources is not None else None,
        **_owner_view(state),
    )


async def record_output_provenance(
    registry: Any,  # noqa: ANN401 - ArtifactRegistryService
    artifact_id: str | None,
    version: int | None,
    provenance: ArtifactProvenance | None,
) -> None:
    """Store `provenance` for one version. A failure leaves that version without an
    entry, which reads as unknown (hidden from everyone but its owner), never as readable."""
    if provenance is None or not artifact_id or not version:
        return
    try:
        await registry.record_derivation(
            output_artifact_id=artifact_id, output_version=version, provenance=provenance,
        )
    except Exception:
        logger.warning(
            "artifacts.provenance_unrecorded artifactId=%s version=%s", artifact_id, version, exc_info=True,
        )
