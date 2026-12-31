"""The confidentiality label a skill's content carries (FOLLOWUPS1-1), on the label's wire form (``PipeshubTurnLabel``).

A skill a person put in the catalog is the agent's own configuration: loading it shows the model no record content.
Content a run's model wrote (``skill_manage``, post-run skill learning, an approved learning candidate) can summarise
what that run read, so it carries that run's label, as a memory does (P7.3), and loading it brings the label back
into the loading run. Labels only rise: a write joins the label the skill had with the writer's.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Final

from app.agent_loop_lib.modules.providers.skills.base import (
    SkillProvenance,
    SkillSource,
)
from app.agent_loop_lib.modules.providers.skills.loader import parse_skill_md
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.agent_loop_lib.modules.providers.skills.base import SkillMetadata
    from app.agent_loop_lib.modules.providers.skills.validator import SkillValidator
    from harness_core.security.labels import LabelsContext

__all__ = [
    "NOT_READ",
    "SHOWN_SKILLS_STATE",
    "UNKNOWN_LABEL",
    "RequestSkillProvenance",
    "RunSkillProvenance",
    "content_label",
    "is_source_free",
    "join_wire",
    "stored_label",
]

logger = logging.getLogger(__name__)

# The request's ``tool_state``: the name and stored text of every skill the model was shown something of, its line in the
# prompt's catalog included (``LedgerSkillManager``), with the text's label once a save has read it. A text is parsed
# only then: most requests save no skill. None for a text nobody has: not known.
SHOWN_SKILLS_STATE = "shown_skills"

# In place of the label of a text no save has read yet.
NOT_READ: Final = object()

UNKNOWN_LABEL: dict[str, Any] = {"complete": False, "sources": []}


def content_label(metadata: SkillMetadata) -> dict[str, Any] | None:
    """The label ``metadata``'s content carries; None for a person's skill. Agent-written content that recorded
    none (written before labels, or where no label could be read) is unknown."""
    if metadata.label is not None:
        return join_wire([metadata.label])
    return dict(UNKNOWN_LABEL) if metadata.source == SkillSource.AGENT_CREATED else None


def join_wire(labels: Iterable[dict[str, Any] | None]) -> dict[str, Any] | None:
    """The join of the present labels, in wire form (an unreadable one is unknown); None when none is present. One that
    is not complete still names what is known, so a deletion of it finds what was made with it."""
    from app.harness.labels import (
        MAX_LABEL_SOURCES,
        label_from_wire,
        label_wire,
        named_in,
        unknown_label,
    )
    from harness_core.security.labels import join_labels

    present = [label for label in labels if label is not None]
    if not present:
        return None
    joined = join_labels(label_from_wire(label) or unknown_label() for label in present)
    wire = {**label_wire(joined), **_statement(present)}
    if not joined.complete:
        named = sorted(frozenset().union(*(named_in(label) for label in present)))
        wire["sources"] = [source.to_wire() for source in named[:MAX_LABEL_SOURCES]]
    return wire


def _statement(labels: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """What `labels` together say of reads their sources may leave out: yes when one does, no when all do, else
    nothing, which reads as not known: a skill saved before labels said it keeps that text, also through later edits."""
    from app.harness.labels import UNNAMED_READS_KEY

    said = [label.get(UNNAMED_READS_KEY) for label in labels]
    if any(answer is True for answer in said):
        return {UNNAMED_READS_KEY: True}
    return {UNNAMED_READS_KEY: False} if all(answer is False for answer in said) else {}


def stored_label(name: Any, text: Any, validator: SkillValidator | None = None) -> dict[str, Any] | None:  # noqa: ANN401
    """The label of a stored skill's text (`content_label`), which the listing's own columns don't hold."""
    try:
        stored = parse_skill_md(text, expected_name=name, validator=validator)
    except Exception:
        # Unparseable stored content cannot show it holds nothing a run wrote, whoever created the skill.
        return dict(UNKNOWN_LABEL)
    return content_label(stored.metadata)


async def _shown_label(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """The label of what the request's prompt and skill tools showed beside its reads. A request that doesn't say what
    it was shown is not known, nor is one whose prompt had a part that isn't known to bring no source, nor one in a chat
    with earlier turns: what an answer says of its sources leaves out what else its run was given."""
    from app.agents.agent_loop.section_order import (
        PROMPT_PARTS_STATE,
        SOURCE_FREE_PARTS,
    )
    from app.modules.agents.context.told_files import THIS_RUN_FILES_KEY

    follows = bool(state.get("previous_conversations") or state.get(THIS_RUN_FILES_KEY))
    shown: dict[tuple[str, str | None], Any] | None = state.get(SHOWN_SKILLS_STATE)
    parts = state.get(PROMPT_PARTS_STATE)
    known = shown is not None and not follows and bool(parts) and SOURCE_FREE_PARTS.issuperset(parts)
    # Hundreds of texts with long lists of sources take seconds, which the other requests don't wait for.
    read, label = await asyncio.to_thread(_read_texts, dict(shown or {}), None if known else UNKNOWN_LABEL)
    if shown is not None:
        shown.update(read)
    return label


def _read_texts(
    shown: dict[tuple[str, str | None], Any], own: dict[str, Any] | None,
) -> tuple[dict[tuple[str, str | None], Any], dict[str, Any] | None]:
    """The label of each text, those no save has read yet read now, and their join with ``own``."""
    read = {text: stored_label(*text) if label is NOT_READ else label for text, label in shown.items()}
    return read, join_wire([own, *read.values()])


def is_source_free(label: dict[str, Any] | None) -> bool:
    """Whether a wire label adds nothing to a run that loads its content."""
    from app.harness.labels import unnamed_reads

    return label is None or (label.get("complete") is True and label.get("sources") == [] and not unnamed_reads(label))


class RunSkillProvenance:
    """What a durable run's skill writes are stamped with: the run's label as its source ledger stands at the write
    with the sources of the skill texts it was shown (no event of the ledger holds the prompt's catalog), and its
    conversation. Bound to the ledger once the runtime has one; a run without one writes unknown."""

    def __init__(self, run_id: str, session_id: str | None, tool_state: Mapping[str, Any]) -> None:
        self._run_id = run_id
        self._session_id = session_id or None
        self._state = tool_state
        self._labels: LabelsContext | None = None

    def bind(self, labels: LabelsContext) -> None:
        self._labels = labels

    async def __call__(self) -> SkillProvenance:
        label = self._labels.context_label(self._run_id) if self._labels is not None else None
        if label is not None and label.get("complete") is not True:
            # What it names beside "not known" is for the files a child run makes.
            label = {**label, "sources": []}
        if label is not None:
            label = join_wire([label, await _shown_label(self._state)])
        return SkillProvenance(label=label, session_id=self._session_id)


class RequestSkillProvenance:
    """What the skill writes of a request that is no durable run are stamped with: the records the request's tools have
    read by the write and the sources of the skill texts it was shown, and "not known" beside them where something it
    read names no record, a schedule's request among it (an earlier run may have written that), and in a chat with
    earlier turns: what an answer says of its sources leaves out what else its run was given."""

    def __init__(self, tool_state: Mapping[str, Any]) -> None:
        self._state = tool_state

    async def __call__(self) -> SkillProvenance:
        from app.agents.agent_loop.artifact_provenance import (
            named_sources,
            request_sources,
        )
        from app.harness.labels import UNNAMED_READS_KEY
        from app.modules.agents.context.told_files import THIS_RUN_FILES_KEY
        from app.schedules.arguments import (
            SCHEDULE_CREATE_TOOL,
            SCHEDULE_TOOL_NAMES,
        )

        try:
            shown = await _shown_label(self._state)
            records = request_sources(self._state)
            if self._state.get("previous_conversations") or self._state.get(THIS_RUN_FILES_KEY):
                records = None
            if any(call.get("tool_name") in SCHEDULE_TOOL_NAMES - {SCHEDULE_CREATE_TOOL} for call in self._state.get("all_tool_results") or ()):
                records = None
            named = named_sources(self._state) if records is None else records
        except Exception as exc:
            log_failure(logger, "skills.sources_unreadable", exc, include_error_text=False)
            return SkillProvenance()
        sources = [{"kind": "indexed", "recordId": record_id} for record_id in sorted(named)]
        # The join bounds the list.
        return SkillProvenance(label=join_wire([
            {"complete": records is not None, "sources": sources, UNNAMED_READS_KEY: records is None},
            shown,
        ]))
