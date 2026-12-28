"""`LedgerSkillManager`: the run's skill manager, which tells the request's
label ledger about every skill whose name, description, body or files it hands
back, with where that skill came from (`SkillOrigin`).

What the manager returns is what can reach a prompt: the skills overview and
the preloaded skills in the system prompt, the five skill tools, and the files
`load_skill` stages for code. Labelling at this one surface follows the skills
themselves, however a run reaches them, and a new path that reads through the
manager is labelled without anyone listing it. It wraps the run's outermost
manager (after `ScopedSkillManager`), so it sees only what the run can see.

`GraphSkillStore` records each skill's origin in `SkillOrigins` as it reads or
creates it, and whether the asker can open it by themself; a name with no record
counts as a person's own, which the asker can't open. A read that gives the
skill's body or a file of it, more than its name and description, says so when
the asker can't open it (`note_closed_skill`): a run of an agent loads the skills
assigned to it whoever may open them. Writes pass straight through, but for a
patch, whose answer tells whether the body holds a text. What the shown texts were
written from is kept in the request's state (`SHOWN_SKILL_LABELS_STATE`), for the
skills the run saves: a description can end up in one. `catalog_size()` counts
the catalog for a log line without telling the ledger, since no model is given it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from app.agent_loop_lib.modules.providers.skills.base import SkillInUseError
from app.agents.agent_loop.skills.provenance import (
    SHOWN_SKILL_LABELS_STATE,
    UNKNOWN_LABEL,
    is_source_free,
)
from app.modules.agents.privacy.ledger import (
    SkillOrigin,
    note_closed_skill,
    note_skills,
)
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Iterable, MutableMapping

    from app.agent_loop_lib.modules.providers.skills.base import (
        Skill,
        SkillCandidate,
        SkillFilter,
        SkillMatch,
        SkillMetadata,
        SkillVersionInfo,
    )

__all__ = ["LedgerSkillManager", "SkillOrigins"]

logger = logging.getLogger(__name__)


_RESTRICTS: Final[dict[SkillOrigin, int]] = {
    SkillOrigin.BUILTIN: 0, SkillOrigin.RUN: 0, SkillOrigin.AGENT: 1, SkillOrigin.PERSON: 2,
}


class SkillOrigins:
    """Where each skill a run's store read or created came from, by name, and whether the asker can
    open it by themself. A name keeps the most restrictive of any document read under it: the catalog
    can still list a document the name no longer holds, and what the run was shown under the name came
    from one of them."""

    def __init__(self) -> None:
        self._of: dict[str, SkillOrigin] = {}
        self._closed: set[str] = set()
        self._labels: dict[str, list[dict[str, Any] | None]] = {}

    def record(
        self, name: str, origin: SkillOrigin, *, opens: bool = False, label: dict[str, Any] | None = UNKNOWN_LABEL,
    ) -> None:
        """`opens`: the asker can open that document by themself; not known counts as no. `label`: what its text was
        written from (`content_label`); not said counts as not known."""
        labels = self._labels.setdefault(name, [])
        if label not in labels:
            labels.append(label)
        held = self._of.get(name)
        if held is None or _RESTRICTS[origin] > _RESTRICTS[held]:
            self._of[name] = origin
        if not opens:
            self._closed.add(name)

    def of(self, name: str) -> SkillOrigin:
        return self._of.get(name, SkillOrigin.PERSON)

    def labels(self, name: str) -> list[dict[str, Any] | None]:
        """The labels of every document read under the name; a name never read is not known."""
        return self._labels.get(name, [UNKNOWN_LABEL])

    def names(self) -> list[str]:
        """Every skill read so far."""
        return list(self._labels)

    def closed(self, name: str) -> bool:
        return name in self._closed or name not in self._of


class LedgerSkillManager:
    def __init__(
        self, manager: Any, origins: SkillOrigins, *, agent_key: str | None = None,  # noqa: ANN401
        state: MutableMapping[str, Any] | None = None,
    ) -> None:
        """`agent_key`: the run's agent, which a skill assigned to it belongs to; None when the run
        has no saved agent. `state`: the request's, which keeps the labels of what it was shown."""
        self._manager = manager
        self._origins = origins
        self._agent_key = agent_key
        # There from the start: a request without the list doesn't say what it was shown.
        self._shown_labels: list[dict[str, Any]] = ({} if state is None else state).setdefault(SHOWN_SKILL_LABELS_STATE, [])

    def __getattr__(self, item: str) -> Any:  # noqa: ANN401 - transparent delegation
        return getattr(self._manager, item)

    def _shown(self, names: Iterable[str]) -> None:
        names = list(names)
        self._keep_labels(names)
        note_skills(((name, self._origins.of(name)) for name in names), agent_key=self._agent_key)

    def _keep_labels(self, names: Iterable[str]) -> None:
        for label in (label for name in names for label in self._origins.labels(name)):
            if label is not None and not is_source_free(label) and label not in self._shown_labels:
                self._shown_labels.append(label)

    async def count_listed(self) -> None:
        """An earlier attempt or turn listed the skills, and the model still holds the list: it may name some that the
        catalog doesn't (a disabled one). One that is gone since can't be found."""
        try:
            listed = [m.name for m in await self._manager.list_skills()]
        except Exception as exc:
            log_failure(logger, "skills.listing_unreadable", exc, include_error_text=False)
            listed = [""]  # no skill's name: not known
        self._keep_labels(listed)

    def _given(self, name: str) -> None:
        """The run was handed the skill's body or a file of it, not only its name and description."""
        self._shown([name])
        self._closed_text(name)

    def _closed_text(self, name: str) -> None:
        if self._origins.closed(name):
            note_closed_skill(name, self._origins.of(name), agent_key=self._agent_key)

    def catalog_size(self) -> int:
        return len(self._manager.catalog_snapshot())

    # ---- what the run is shown ------------------------------------------

    def catalog_snapshot(self) -> list[SkillMetadata]:
        catalog = self._manager.catalog_snapshot()
        self._shown(m.name for m in catalog)
        return catalog

    async def list_skills(self, filter: SkillFilter | None = None) -> list[SkillMetadata]:  # noqa: A002
        metadatas = await self._manager.list_skills(filter)
        self._shown(m.name for m in metadatas)
        return metadatas

    async def search(self, query: str = "", **kwargs: Any) -> list[SkillMatch]:  # noqa: ANN401
        matches = await self._manager.search(query, **kwargs)
        self._shown(m.skill.name for m in matches)
        return matches

    async def get_skill(self, name: str) -> Skill:
        skill = await self._manager.get_skill(name)
        self._given(name)
        return skill

    async def activate_skill(self, name: str, session_id: str | None = None) -> Skill:
        skill = await self._manager.activate_skill(name, session_id)
        self._given(name)
        return skill

    async def load_resource(self, name: str, path: str) -> str:
        content = await self._manager.load_resource(name, path)
        self._given(name)
        return content

    async def get_resources(self, name: str) -> dict[str, str]:
        resources = await self._manager.get_resources(name)
        self._given(name)
        return resources

    async def list_versions(self, name: str) -> list[SkillVersionInfo]:
        versions = await self._manager.list_versions(name)
        if versions:
            self._shown([name])
        return versions

    async def get_version(self, name: str, version: str) -> Skill | None:
        skill = await self._manager.get_version(name, version)
        if skill is not None:
            self._given(name)
        return skill

    async def evaluate_skill_health(self, name: str) -> tuple[str, str]:
        health = await self._manager.evaluate_skill_health(name)
        self._given(name)
        return health

    async def learn_from_execution(self, *args: Any, **kwargs: Any) -> list[SkillCandidate]:  # noqa: ANN401
        # The learning's own model call is given the person's whole catalog, also where the run saw its agent's skills
        # alone. Its answer is no part of this run's.
        self._keep_labels(self._origins.names())
        return await self._manager.learn_from_execution(*args, **kwargs)

    async def patch(self, name: str, old_string: str, new_string: str, **kwargs: Any) -> bool:  # noqa: ANN401
        try:
            return await self._manager.patch(name, old_string, new_string, **kwargs)
        finally:
            # Done, refused or not found: each says whether the body holds `old_string`.
            self._closed_text(name)

    async def delete(self, name: str, *, detach: bool = False) -> bool:
        try:
            return await self._manager.delete(name, detach=detach)
        except SkillInUseError:
            # Its message names the agents and skills that use this one, as the asker may see them.
            note_skills([(name, SkillOrigin.PERSON)], agent_key=self._agent_key)
            raise
