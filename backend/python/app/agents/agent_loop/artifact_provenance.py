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
- the sources of every registry artifact staged into a sandbox or read back as
  text this request, recorded per version (`note_artifact_inputs`): changing an
  earlier file starts by reading the program that made it, which has its own
  record (`_capture_code_artifact`).

Anything nobody can name leaves them unknown, which hides the artifact from
everyone but its owner: a tool whose results carry content from no record
(`labels.tool_kind` "opaque": connector actions, MCP, web fetches), a live
(unindexed) file, the run's workspace files, a staged or read artifact whose
own provenance is unknown, or an earlier turn of the chat that read any of
these.

The records that are known are kept even then (`named_record_ids`), for the
artifact's owner: it stays theirs while they can open those. What earlier
answers of the chat used counts for the owner the same way: they could open it
when the turn started, so one lost while the turn works is still named, unless
the record is deleted by then (`opened_record_ids`). What they may never have
been able to open (`mayLack`, artifacts read back) counts as far as they can
open it (`given_record_ids`, `input_artifacts`). A service agent's run reads as
itself: what it read is not asked of the owner, what they brought to the chat is.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from app.harness.citations import CitationJournal
from app.harness.labels import (
    SUB_AGENTS,
    brought_unnamed_reads,
    citation_sources,
    derived_output,
    label_from_wire,
    label_wire,
    named_in,
    own_record_ids,
    tool_kind,
    unknown_label,
)
from app.models.citation_source import LIVE_SOURCE_KIND
from app.modules.agents.privacy.ledger import (
    NAMED_STATE_KEY,
    note_named,
    note_unnamed,
)
from app.modules.agents.privacy.sources_read import (
    MAX_SOURCES_READ,
    only_tallied,
    sources_read_of_state,
)
from app.services.artifact_registry.models import (
    ArtifactProvenance,
    ArtifactVersionPin,
    artifact_owner_id,
)
from app.utils.record_access import knowledge_user_id_of, read_as_agent
from harness_core.artifacts.types import union_sources

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from app.agents.agent_loop.context import AgentContext
    from app.services.artifact_registry.models import Actor, ArtifactMetadata

logger = logging.getLogger(__name__)

__all__ = [
    "READ_ARTIFACT",
    "SANDBOX_TOOL_NAMES",
    "adds_no_content",
    "answer_names_all",
    "answer_sources_read",
    "bind_session_records",
    "named_sources",
    "names_own_reads",
    "note_artifact_inputs",
    "note_given_inputs",
    "note_listed_files",
    "note_staged_inputs",
    "note_unlabelled_workspace",
    "noted_inputs",
    "reads_chat_file",
    "record_output_provenance",
    "request_provenance",
    "request_sources",
    "run_code_provenance",
]

# The sandbox's own tools: what they return comes from the code and the staged
# inputs, whose sources are accounted for here.
SANDBOX_TOOL_NAMES = frozenset({"run_code", "install_packages", "read_sandbox_file"})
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
# Of the accounted tools, those that answer with nothing but what became of the call.
_ONLY_WRITES = frozenset(
    f"artifacts{sep}{tool}" for tool in ("save_artifact", "update_artifact", "promote_artifact") for sep in ("__", "_")
)
READ_ARTIFACT = frozenset(f"artifacts{sep}get_artifact_content" for sep in ("__", "_"))
_PINS_KEY = "artifact_provenance_staged_inputs"
# Those of them whose sources were looked up, whatever the look-up said.
_LOOKED_KEY = "artifact_provenance_looked_up"
# The recorded sources of each artifact this request took in, one entry per read; `None`: unknown.
_READS_KEY = "artifact_provenance_reads"
# How many calls of `get_artifact_content` were noted: `_READS_KEY` holds other tools' notes too.
_READ_BACK_KEY = "artifact_provenance_read_back"
_UNLABELLED_KEY = "artifact_provenance_unlabelled"
# What the journal is told when a file read has sources it does not name, and that this process said so.
_UNKNOWN_ARTIFACT = {"skill": "artifact", "label": label_wire(unknown_label())}
_MARKED_KEY = "artifact_provenance_marked"
_SESSION_KEY = "artifact_provenance_session_records"
_SESSION_ALL_KEY = "artifact_provenance_session_all"


def adds_no_content(tool_id: str) -> bool:
    """Whether a journaled call (`source@toolset/tool`) is one of the platform's tools whose results `request_sources`
    does not ask about."""
    source, _, rest = tool_id.partition("@")
    toolset, _, name = rest.partition("/")
    return source == "pipeshub" and (
        name in SANDBOX_TOOL_NAMES or name in _NO_NEW_CONTENT or f"{toolset}__{name}" in _NO_NEW_CONTENT
    )


def reads_chat_file(tool_id: str) -> bool:
    """Whether a journaled call reads a file of the chat back (`get_artifact_content`): it says itself that what the file
    was made from was looked up (`note_artifact_inputs`)."""
    source, _, rest = tool_id.partition("@")
    toolset, _, name = rest.partition("/")
    return source == "pipeshub" and toolset == "artifacts" and name.removeprefix("artifacts__") == "get_artifact_content"


def bind_session_records(
    tool_state: dict[str, Any], records: Callable[[], frozenset[str]], every_source: Callable[[], frozenset[str] | None],
) -> None:
    """How a durable run says what of the session its person could open when it was admitted and has read since
    (`NamesRecords`), and all that reached the session, whoever read it and in whichever attempt (`None`: not known);
    asked when an artifact is made."""
    tool_state[_SESSION_KEY] = records
    tool_state[_SESSION_ALL_KEY] = every_source


def note_staged_inputs(holder: AgentContext | Mapping[str, Any], resolved: Iterable[dict[str, Any]]) -> None:
    """Remember the registry artifact versions staged into a sandbox, or read back as text, on this request.

    Version 0 is an in-memory ref: this request's own tool result, accounted for by the tool list, or
    one the store read back from the registry and noted itself (`RegistryBackedStore.get`)."""
    cast("dict[str, Any]", state_of(holder)).setdefault(_PINS_KEY, set()).update(_pinned(resolved))


def _pinned(resolved: Iterable[dict[str, Any]]) -> set[tuple[str, int]]:
    """The artifact versions `resolved` names."""
    pins: set[tuple[str, int]] = set()
    for entry in resolved:
        version = entry.get("version")
        artifact_id = entry.get("artifact_id")
        if isinstance(version, int) and version > 0 and isinstance(artifact_id, str) and artifact_id:
            pins.add((artifact_id, version))
    return pins


async def note_artifact_inputs(
    holder: AgentContext | Mapping[str, Any], registry: Any, actor: Actor, resolved: Iterable[dict[str, Any]],  # noqa: ANN401 - ArtifactRegistryService
    *, read_back: bool = False,
) -> None:
    """`note_staged_inputs`, with what those versions were made from, so that it counts for whatever the model makes or
    says next. The records of it `actor` can open join those the request's tools surfaced: the answer names them, and a
    run that goes on in another process, or a later one of the chat, still knows them. So do the uploads among
    `resolved` (`record_id`). `read_back`: a call of `get_artifact_content` gave them (`READ_ARTIFACT`).

    Only what was looked up to the end counts as looked up: a call that is cut off, or still waits for the answer, says
    nothing for the next one, which looks itself."""
    resolved = list(resolved)
    note_staged_inputs(holder, resolved)
    state = cast("dict[str, Any]", state_of(holder))
    named = {str(entry["record_id"]) for entry in resolved if entry.get("record_id")}
    # At use: a worker that waits for a run doesn't load the skills stack.
    from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE

    labels = state.get(SKILL_LABELS_STATE)
    asked = _pinned(resolved)
    looked: set[tuple[str, int]] = state.setdefault(_LOOKED_KEY, set())
    pins = sorted(asked - looked)
    if pins:
        ids = list(dict.fromkeys(aid for aid, _ in pins))
        found: Mapping[str, frozenset[str] | None] = {}
        try:
            found = await registry.lineage.sources_of(actor.org_id, ids)
            named |= await registry.lineage.opened_sources(actor, pins)
        except Exception:
            logger.warning("artifacts.provenance_inputs_unreadable count=%d", len(ids), exc_info=True)
        reads = [found.get(aid) for aid in ids]
        state.setdefault(_READS_KEY, []).extend(reads)
        looked.update(pins)
        unknown = any(read is None or not read <= named for read in reads)
        if unknown and isinstance(labels, list) and _UNKNOWN_ARTIFACT not in labels:
            # Where a run journals the labels of earlier-written content: what this process knows and the journal does
            # not name (nobody knows it, or its reader can't open it) is not known to the session's later runs.
            labels.append(_UNKNOWN_ARTIFACT)
            state[_MARKED_KEY] = True
    if read_back and len(asked) == len(resolved):
        state[_READ_BACK_KEY] = state.get(_READ_BACK_KEY, 0) + 1
    if named:
        known = state.get("known_record_ids")
        state["known_record_ids"] = (known if isinstance(known, set) else set()) | named


async def note_given_inputs(
    state: dict[str, Any], registry: Any, actor: Actor, resolved: Iterable[dict[str, Any]],  # noqa: ANN401 - ArtifactRegistryService
) -> None:
    """`note_artifact_inputs` for files a run starts with. No tool call stands for them, so sources of theirs that
    can't be named are noted as well (`note_unnamed`)."""
    before = len(state.get(_READS_KEY) or ())
    await note_artifact_inputs(state, registry, actor, resolved)
    known = state.get("known_record_ids") or frozenset()
    if any(read is None or not read <= known for read in (state.get(_READS_KEY) or [])[before:]):
        note_unnamed(state)


def note_listed_files(state: dict[str, Any], files: Iterable[ArtifactMetadata]) -> None:
    """The model was told of these files of the chat, by name: the answer can repeat what a name or a description says,
    so what they were made from counts as read. What the turn was given of the answers before it counts already. A file
    can be one no such answer made: that of the answer being written again."""
    used = _answers_used(state)
    given = state.get("sources_given")
    named: set[str] = set()
    whole = True
    for file in files:
        every = file.source_record_ids
        # A record the file's owner need not open is not named as one they read: the answer is then not known to be whole.
        ids = (every or frozenset()) if read_as_agent(state) else file.owner_record_ids
        named |= ids - used
        whole = whole and every is not None and every <= ids | used
    before = state.get(NAMED_STATE_KEY) or ()
    # An answer lists no more than this, and the event that journals them has a bound.
    fresh, room = sorted(named.difference(before)), max(0, MAX_SOURCES_READ - len(before))
    if fresh:
        note_named(state, records=fresh[:room])
        whole = whole and len(fresh) <= room
    if not whole and not (isinstance(given, dict) and given.get("complete") is not True):
        note_unnamed(state)


def note_unlabelled_workspace(context: AgentContext) -> None:
    """The run's workspace files were staged: their provenance is not recorded anywhere."""
    context.tool_state[_UNLABELLED_KEY] = True


def state_of(holder: AgentContext | Mapping[str, Any]) -> Mapping[str, Any]:
    """The request's tool state: an `AgentContext`'s, or the chat state an action toolset holds (the same dict)."""
    return holder if isinstance(holder, Mapping) else holder.tool_state


class _StateView:
    """What `CitationJournal` reads: the tool state only."""

    def __init__(self, state: Mapping[str, Any]) -> None:
        self.tool_state = state


def _cited(state: Mapping[str, Any]) -> dict[str, Any]:
    """The sources the request's citation state names, without what they say."""
    return CitationJournal(_StateView(state), sources_only=True).delta() or {}


def request_sources(holder: AgentContext | Mapping[str, Any]) -> frozenset[str] | None:
    """The records this request showed the model; `None` when something it saw names no record."""
    state = state_of(holder)
    earlier = None if state.get(_UNLABELLED_KEY) else _earlier_turns(state)
    # The answers before this turn may have been written with an agent's own access: what they used counts for everyone
    # the file is shared with, and for its owner as far as they could open it (`_owner_view`).
    return union_sources(earlier, _own_sources(state)) if earlier is not None else None


def named_sources(holder: AgentContext | Mapping[str, Any]) -> frozenset[str]:
    """Those of `request_sources` that are named, whatever else the request showed the model."""
    state = state_of(holder)
    given = frozenset(s.record_id for s in named_in(state.get("history_label")) if s.record_id)
    reads: list[frozenset[str] | None] = state.get(_READS_KEY) or []
    cited = own_record_ids(_cited(state))
    return given.union(_answers_used(state), cited, *(read for read in reads if read))


def names_own_reads(state: Mapping[str, Any]) -> bool:
    """Whether all that this request's calls read is named so far, its sub-agents' among them: they write the same
    citation state and tool list."""
    try:
        return not state.get(_UNLABELLED_KEY) and _own_sources(state) is not None
    except Exception:
        logger.warning("artifacts.own_sources_unreadable", exc_info=True)
        return False


def _own_sources(state: Mapping[str, Any]) -> frozenset[str] | None:
    """The records this request's own calls showed the model; `None` when something it saw names no record."""
    calls = state.get("all_tool_results")
    if not isinstance(calls, list):
        return None
    reads: list[frozenset[str] | None] = state.get(_READS_KEY) or []
    read_calls = 0
    for call in calls:
        name = str(call.get("tool_name") or "") if isinstance(call, dict) else ""
        if name in SUB_AGENTS and call.get("status") == "error":
            # What it says of a work it did not finish is not known.
            return None
        if _accounted_here(name) or _echoes_a_skill_write(call):
            continue
        if name in READ_ARTIFACT:
            # A read that failed showed the model nothing.
            read_calls += call.get("status") != "error"
            continue
        if not name or tool_kind(name) == "opaque":
            return None
    if read_calls > state.get(_READ_BACK_KEY, 0):
        # A read nobody noted (a run resumed in another process).
        return None
    cited = _cited(state)
    if state.get(_MARKED_KEY) and "skillLabels" in cited:
        # Said here for the later runs: `reads` holds what it stands for. One read back from the journal stays.
        cited["skillLabels"] = [entry for entry in cited["skillLabels"] if entry != _UNKNOWN_ARTIFACT]
    label = citation_sources(cited)
    if brought_unnamed_reads(cited) or not label.complete or any(source.kind == LIVE_SOURCE_KIND for source in label.sources):
        return None
    return union_sources(frozenset(source.record_id for source in label.sources), *reads)


def answer_names_all(state: Mapping[str, Any], read: Mapping[str, Any]) -> bool:
    """Whether `read` (the answer's `sourcesRead`), with what the turn was given, names all that a file made of the
    answer can repeat. Node can't tell from the answer's steps what code was given. Said only of a turn that used such a
    tool, outside a durable run, whose session answers for itself."""
    calls = state.get("all_tool_results")
    if callable(state.get(_SESSION_ALL_KEY)) or not isinstance(calls, list) or read.get("complete") is not True:
        return False
    names = [str(call.get("tool_name") or "") for call in calls if isinstance(call, dict)]
    if not any(_accounted_here(name) or name in READ_ARTIFACT for name in names):
        return False
    try:
        sources = request_sources(state)
    except Exception:
        # The answer goes out without it: not known.
        logger.warning("artifacts.answer_sources_unreadable", exc_info=True)
        return False
    # An artifact read back can have been made from a record its reader can't open: it is known here and not named there.
    return sources is not None and sources <= {*read.get("recordIds", ()), *_answers_used(state)}


def answer_sources_read(state: Mapping[str, Any]) -> dict[str, Any]:
    """The `sourcesRead` an answer of this request carries: the records its calls read. The list is not complete once a
    call brought something no id names, and `callsCounted` says that this was looked at."""
    read = sources_read_of_state(state) or {"recordIds": [], "complete": True}
    if answer_names_all(state, read):
        read = {**read, "allNamed": True}
    elif _reads_unnamed(state):
        read = {**read, "complete": False}
    return {**read, "callsCounted": True}


def _reads_unnamed(state: Mapping[str, Any]) -> bool:
    """Whether a call of this request brought the model something no id names, which its answer may state: a connector's
    or an MCP server's tool, answered or failed, and code (`answer_names_all` says when code brought nothing else). A
    call that was refused, or still waits to be allowed, is not in the list: it ran nothing. A sub-agent's own calls are."""
    calls = state.get("all_tool_results")
    names = (str(call.get("tool_name") or "") for call in calls if isinstance(call, dict)) if isinstance(calls, list) else ()
    return any(
        name in READ_ARTIFACT or name in SANDBOX_TOOL_NAMES
        or (not (name in SUB_AGENTS or name in _ONLY_WRITES or _from_arguments(name)) and tool_kind(name) == "opaque")
        for name in names
    )


def _from_arguments(name: str) -> bool:
    """Whether the tool's result comes from the call's own arguments alone (a calculator)."""
    toolset, sep, tool = name.partition("__")
    return bool(sep) and derived_output(f"pipeshub@{toolset}/{tool}")


def _echoes_a_skill_write(call: Any) -> bool:  # noqa: ANN401 - an entry of the tool list
    """Whether a skill write answered with the call's own words alone. A refused one, a patch and every other action
    tell something of the skill that is there."""
    if not isinstance(call, dict) or call.get("tool_name") != "skill_manage" or call.get("status") != "success":
        return False
    args = call.get("args")
    return isinstance(args, dict) and args.get("action") in ("create", "edit", "write_file", "remove_file")


def _accounted_here(name: str) -> bool:
    """Whether what the tool brings the model is accounted for by `request_sources`, not by its kind."""
    return name in SANDBOX_TOOL_NAMES or name in SUB_AGENTS or name in _NO_NEW_CONTENT


def _answers_used(state: Mapping[str, Any], field: str = "recordIds") -> frozenset[str]:
    """The records the earlier answers sent with the turn used, as far as they are named; `mayLack`: those of them
    the asker may never have been able to open; `tallied`: those only the figures they were told rest on."""
    return frozenset(_ids_given(state, field))


def _ids_given(state: Mapping[str, Any], field: str) -> list[str]:
    """The ids of one field of what the turn was given, as sent: those the answers used go first."""
    given = state.get("sources_given")
    ids = given.get(field) if isinstance(given, dict) else None
    return [rid for rid in ids if isinstance(rid, str) and rid] if isinstance(ids, list) else []


def _earlier_turns(state: Mapping[str, Any]) -> frozenset[str] | None:
    """The records everything the chat's earlier turns read came from: by the session of a durable run, else by what the
    history was sent with (what its answers used, or without that its label). A turn can repeat what an earlier one
    read, so what is not known there is not known here (`None`); nor does it matter that no turn was sent, since the
    question can carry what they said."""
    used = _answers_used(state)
    session = state.get(_SESSION_ALL_KEY)
    if callable(session):
        return union_sources(used, session())
    given = state.get("sources_given")
    if isinstance(given, dict):
        return used if given.get("complete") is True and isinstance(given.get("recordIds"), list) else None
    wire = state.get("history_label")
    if wire is None and not state.get("previous_conversations"):
        return used
    label = label_from_wire(wire)
    if label is None or not label.complete or any(s.kind == LIVE_SOURCE_KIND for s in label.sources):
        return None
    return used | {s.record_id for s in label.sources}


def _owner_view(state: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of an entry that say what the artifact's owner must still be able to open."""
    label = label_from_wire(state.get("history_label"))
    given = {s.record_id for s in label.sources if s.record_id} if label is not None else set()
    used, may_lack = _answers_used(state), _answers_used(state, "mayLack")
    # What only a query's figures rest on is no source its owner, who asked for them, has to keep access to.
    tallied = _answers_used(state, "tallied")
    given = (given - tallied) | (used & may_lack)
    session = state.get(_SESSION_KEY)
    as_agent = knowledge_user_id_of(state) != str(artifact_owner_id(state) or "")
    not_theirs = may_lack | tallied
    opened = [rid for rid in _ids_given(state, "recordIds") if rid not in not_theirs]
    if as_agent:
        # What came with this turn's question: any other run reads that as the person, and so names it itself.
        opened += [rid for rid in state.get("asker_sources") or [] if isinstance(rid, str) and rid]
        opened += [str(a["recordId"]) for a in state.get("attachments") or [] if isinstance(a, dict) and a.get("recordId")]
    if callable(session):
        opened += sorted(session())
    return {
        "named_record_ids": sorted(own_record_ids(_cited(state)) - only_tallied(state)),
        "opened_record_ids": list(dict.fromkeys(opened)),
        "given_record_ids": sorted(given),
        "read_as_agent": as_agent,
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
    """Provenance of an artifact a tool makes from what the model holds.

    Taken when the tool is called, not when a background upload lands, so a later
    call of the same request neither widens nor narrows it."""
    state = state_of(holder)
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
