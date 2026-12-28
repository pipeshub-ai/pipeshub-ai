"""`LabelledSkillManager`: a durable run's skill reads, each noting the label of the content it hands the model.

Wraps the run's manager (plain, scoped or pinned) the way `PinnedSkillManager` does. A skill a run's model wrote
carries that run's label (``provenance.py``); every agent-facing read of its content (``load_skill``, the bundles it
stages for code, ``load_skill_resource``, the start hooks' preload) appends ``{"skill", "label"}`` to the request's
``tool_state``, which the citation journal records with the call (``skillLabels``) and the run's own-work label joins
(FOLLOWUPS1-1). A skill a person put in the catalog notes nothing. When the run's journal cannot record the label (an
older Node), such a skill is not handed over at all. A source known to be deleted is noted as "not known", not by its id:
the answer would lose its text with it. One that could not be looked up keeps its id, so a later deletion finds the answer.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agents.agent_loop.skills.provenance import (
    content_label,
    is_source_free,
)
from app.agents.agent_loop.skills.resource_blobs import (
    SkillResourcesUnavailable,
    skill_files_refusal_text,
)
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from app.agent_loop_lib.modules.providers.skills.base import Skill
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = [
    "SKILL_LABELS_STATE",
    "LabelledSkillManager",
    "ReadableFilesSkillManager",
    "RequestSkillManager",
    "label_of_held_sources",
]

logger = logging.getLogger(__name__)

# The request's ``tool_state`` list of the labels of skill content handed to the model; absent: the run's journal
# cannot record them.
SKILL_LABELS_STATE = "skill_labels"


async def _gone(graph: IGraphDBProvider, ids: set[str]) -> set[str] | None:
    """Those of ``ids`` the graph no longer holds; None when it can't say. A skill outlives the records it was written
    from: an answer that named a deleted one would lose its text with it."""
    from app.modules.indexing.conversation_redaction import (
        container_ids,
        gone_record_ids,
    )

    try:
        missing = await gone_record_ids(graph, ids)
        return set(missing) - await container_ids(graph, missing)
    except Exception as exc:
        log_failure(logger, "skills.sources_not_checked", exc, include_error_text=False)
        return None


async def label_of_held_sources(graph: IGraphDBProvider, label: dict[str, Any]) -> dict[str, Any]:
    """``label`` (as ``content_label`` gives it) without the sources the graph no longer holds, "not known" when one of
    them is gone, when the graph can't say, or when not every one is named. A live item is no record of the graph: it
    stays."""
    from app.harness.labels import UNNAMED_READS_KEY, unnamed_reads
    from app.models.citation_source import LIVE_SOURCE_KIND

    ids = {s["recordId"] for s in label["sources"] if s["kind"] != LIVE_SOURCE_KIND}
    gone = await _gone(graph, ids)
    if gone or gone is None:
        kept = [s for s in label["sources"] if s.get("recordId") not in (gone or ())]
        return {**label, "complete": False, "sources": kept, UNNAMED_READS_KEY: True}
    # Nor is one whole that says, or does not deny, that its run read something it leaves out.
    return {**label, "complete": False} if unnamed_reads(label) else label


class LabelledSkillManager:
    def __init__(self, manager: Any, state: MutableMapping[str, Any], graph: IGraphDBProvider) -> None:  # noqa: ANN401 - a SkillManager or its wrapper
        self._manager = manager
        self._state = state
        self._graph = graph

    def __getattr__(self, item: str) -> Any:  # noqa: ANN401 - transparent delegation
        return getattr(self._manager, item)

    async def _note(self, skill: Skill) -> None:
        from app.modules.agents.privacy.ledger import note_untagged

        label = content_label(skill.metadata)
        if label is None or is_source_free(label):
            return
        noted = self._state.get(SKILL_LABELS_STATE)
        if not isinstance(noted, list):
            raise RegistryError(
                f"Skill {skill.name!r} was written by an agent from a conversation and can't be used until "
                "this deployment's server is upgraded"
            )
        label = await label_of_held_sources(self._graph, label)
        if not label["complete"]:
            note_untagged("skill_sources")
        entry = {"skill": skill.name, "label": label}
        # One load reads a skill more than once (its body, then the bundle it stages): the label once is enough.
        if entry not in noted:
            noted.append(entry)

    async def activate_skill(self, name: str, session_id: str | None = None) -> Skill:
        skill = await self._manager.activate_skill(name, session_id)
        await self._note(skill)
        return skill

    async def _unchanged(self, name: str, before: Skill) -> None:
        """After a file of ``before`` is read: refuses it when the skill was edited, or made again under its name, in
        between. The file can then be of a version neither read saw, whose sources nothing would name. What the skill
        is by now is noted only with the file: a pin by version can serve another skill made again at that version."""
        after = await self._manager.activate_skill(name)
        if (after.metadata.created_at, after.metadata.version) != (before.metadata.created_at, before.metadata.version):
            raise RegistryError(skill_files_refusal_text(name, None))
        await self._note(after)

    async def load_resource(self, name: str, path: str) -> str | bytes:
        before = await self.activate_skill(name)
        try:
            content = await self._manager.load_resource(name, path)
        except SkillResourcesUnavailable as exc:
            raise _unreadable(name, exc) from exc
        await self._unchanged(name, before)
        return content

    async def get_resources(self, name: str) -> dict[str, str | bytes]:
        before = await self.activate_skill(name)
        try:
            contents = await self._manager.get_resources(name)
        except SkillResourcesUnavailable as exc:
            raise _unreadable(name, exc) from exc
        await self._unchanged(name, before)
        return contents


class RequestSkillManager(LabelledSkillManager):
    """`LabelledSkillManager` for a request that is no durable run. It has no journal: what a loaded skill was written
    from joins the request's own reads, so the answer names it (``sourcesRead``)."""

    def __init__(self, manager: Any, state: MutableMapping[str, Any], graph: IGraphDBProvider) -> None:  # noqa: ANN401 - a SkillManager or its wrapper
        super().__init__(manager, state, graph)
        self._named: list[dict[str, Any] | None] = []

    async def _note(self, skill: Skill) -> None:
        from app.models.citation_source import LIVE_SOURCE_KIND
        from app.modules.agents.privacy.ledger import (
            note_named,
            note_unnamed,
            note_untagged,
        )

        wire = content_label(skill.metadata)
        # One load reads a skill more than once: its sources are looked up and named once.
        if wire is None or is_source_free(wire) or wire in self._named:
            return
        state = cast("dict[str, Any]", self._state)
        label = await label_of_held_sources(self._graph, wire)
        records = [s["recordId"] for s in label["sources"] if s["kind"] != LIVE_SOURCE_KIND]
        if records:
            note_named(state, records=records)
        if not label["complete"] or len(records) < len(label["sources"]):
            note_unnamed(state)
            note_untagged("skill_sources")
        self._named.append(wire)


class ReadableFilesSkillManager:
    """The agent runtime's manager with file read failures as the tool error the skill tools answer with, the way
    `LabelledSkillManager` gives them in a durable run: a tool that reads files then reports instead of failing."""

    def __init__(self, manager: Any) -> None:  # noqa: ANN401 - a SkillManager or its wrapper
        self._manager = manager

    def __getattr__(self, item: str) -> Any:  # noqa: ANN401 - transparent delegation
        return getattr(self._manager, item)

    async def load_resource(self, name: str, path: str) -> str | bytes:
        try:
            return await self._manager.load_resource(name, path)
        except SkillResourcesUnavailable as exc:
            raise _unreadable(name, exc) from exc

    async def get_resources(self, name: str) -> dict[str, str | bytes]:
        try:
            return await self._manager.get_resources(name)
        except SkillResourcesUnavailable as exc:
            raise _unreadable(name, exc) from exc

    async def write_resource(self, name: str, path: str, content: str | bytes) -> bool:
        try:
            return await self._manager.write_resource(name, path, content)
        except SkillResourcesUnavailable as exc:
            raise RegistryError(f"The file can't be stored in skill {name!r} right now; try again shortly") from exc


def _unreadable(name: str, exc: SkillResourcesUnavailable) -> RegistryError:
    """A skill's current files that blob storage cannot hand out: a tool error the model can act on, as a pinned
    read gives (``pinned_manager._refusal``)."""
    return RegistryError(skill_files_refusal_text(name, exc))
