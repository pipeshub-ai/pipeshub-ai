"""More cases for a skill name held org-wide: concurrent creates, other spellings of a held name, builtin names
and a holder who has left the organization."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import TYPE_CHECKING, Any

import pytest

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import (
    SkillAlreadyExistsError,
    SkillMetadata,
)
from app.agent_loop_lib.modules.providers.skills.validator import (
    SkillFormatError,
    SkillValidator,
)
from app.agent_loop_lib.tools.builtin.data.skills import SkillManageTool
from tests.support.skill_stores import skill_store
from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

if TYPE_CHECKING:
    from app.agents.agent_loop.skills.graph_store import GraphSkillStore

_NAME = "deploy-runbook"
_KEY = f"org-1_{_NAME}"
_SEED = "system:builtin-seeder"

_MD = """---
name: {name}
description: Use when deploying the service
---

{body} step 1. Build the image.
"""

_BUILTIN_MD = """---
name: deploy-runbook
description: Use when deploying the service
metadata:
  agent-loop:
    source: builtin
    pack_name: deploy-runbook
    pack_version: 1.0.0
---

Builtin step 1. Build the image.
"""

_PROFILES = pytest.mark.parametrize("scoped", [True, False], ids=["own-skills-view", "org-wide-view"])

# Spellings that read as the held name, or differ from it only by case, space, separator or look-alike characters.
_SPELLINGS = pytest.mark.parametrize(
    "spelling",
    [
        "Deploy-Runbook", "DEPLOY-RUNBOOK", "deploy-runbook ", " deploy-runbook", "deploy-runbook\n", "deploy-runbook\r\n",
        "deploy-runbook\t", "deploy_runbook", "deploy\u2010runbook", "\uff44eploy-runbook", "deploy-runbook\u200b",
        "de\u0301ploy-runbook",
    ],
    ids=[
        "title-case", "upper-case", "trailing-space", "leading-space", "trailing-newline", "trailing-crlf", "trailing-tab",
        "underscore", "unicode-hyphen", "fullwidth-letter", "zero-width-space", "combining-accent",
    ],
)


def _md(name: str, body: str) -> str:
    return _MD.format(name=json.dumps(name), body=body)


def _store(graph: FakeGraphProvider, user: str, *, scoped: bool, org: str = "org-1", **kwargs: object) -> GraphSkillStore:
    kwargs.setdefault("reserved_names", lambda: frozenset())
    return skill_store(graph, org, user, visibility_scope=user if scoped else None, **kwargs)


def _state(graph: FakeGraphProvider) -> dict[str, Any]:
    return copy.deepcopy({"nodes": graph._collections, "edges": graph._edges})


class _ChecksInterleave(FakeGraphProvider):
    """Every read gives way to the other tasks after it reads, so concurrent creates all read 'no such skill'
    before any of them writes."""

    async def get_document(self, *args: object, **kwargs: object) -> dict | None:
        found = await super().get_document(*args, **kwargs)
        await asyncio.sleep(0)
        return found

    async def get_nodes_by_filters(self, *args: object, **kwargs: object) -> list[dict[str, Any]]:
        found = await super().get_nodes_by_filters(*args, **kwargs)
        await asyncio.sleep(0)
        return found


class TestTwoConcurrentCreatesOfOneName:
    """The name check of each create reads before any create writes: only the conditional insert can decide."""

    @_PROFILES
    async def test_exactly_one_lands_and_the_other_is_refused(self, scoped: bool) -> None:
        graph = _ChecksInterleave()
        a = _store(graph, "user-a", scoped=scoped)
        b = _store(graph, "user-b", scoped=scoped)

        results = await asyncio.gather(
            a.create_skill(_NAME, _md(_NAME, "A")), b.create_skill(_NAME, _md(_NAME, "B")), return_exceptions=True,
        )

        landed = [i for i, r in enumerate(results) if not isinstance(r, BaseException)]
        refused = [r for r in results if isinstance(r, SkillAlreadyExistsError)]
        assert len(landed) == 1 and len(refused) == 1, results
        winner, body = (("user-a", "A"), ("user-b", "B"))[landed[0]]
        loser = "user-b" if winner == "user-a" else "user-a"
        assert list(graph._col("agentSkills")) == [_KEY]
        doc = graph._col("agentSkills")[_KEY]
        assert doc["createdBy"] == winner
        assert f"{body} step 1" in doc["content"]
        # The refused creator was given nothing on the skill that holds the name.
        assert loser not in json.dumps(graph._edges)
        assert [m.name for m in await (a if winner == "user-a" else b).list_skills()] == [_NAME]

    async def test_many_concurrent_creators_one_lands(self) -> None:
        graph = _ChecksInterleave()
        users = [f"user-{i}" for i in range(16)]
        results = await asyncio.gather(
            *(_store(graph, u, scoped=True).create_skill(_NAME, _md(_NAME, u)) for u in users), return_exceptions=True,
        )
        landed = [users[i] for i, r in enumerate(results) if not isinstance(r, BaseException)]
        assert len(landed) == 1
        assert all(isinstance(r, SkillAlreadyExistsError) for r in results if isinstance(r, BaseException))
        assert graph._col("agentSkills")[_KEY]["createdBy"] == landed[0]


class TestAnotherSpellingOfAHeldName:
    @_SPELLINGS
    async def test_the_validator_refuses_the_spelling(self, spelling: str) -> None:
        with pytest.raises(SkillFormatError):
            SkillValidator().validate_name(spelling)

    @_SPELLINGS
    async def test_it_neither_replaces_the_holder_nor_is_stored_beside_it(self, spelling: str) -> None:
        graph = FakeGraphProvider()
        await _store(graph, "user-b", scoped=True).create_skill(_NAME, _md(_NAME, "First"))
        before = _state(graph)

        with pytest.raises((SkillFormatError, RegistryError)):
            await _store(graph, "user-a", scoped=True).create_skill(spelling, _md(spelling, "Second"))

        assert _state(graph) == before

    @pytest.mark.parametrize(
        "spelling",
        ["Deploy-Runbook", "DEPLOY-RUNBOOK", "deploy-runbook ", "deploy-runbook\n"],
        ids=["title-case", "upper-case", "trailing-space", "trailing-newline"],
    )
    async def test_a_seeded_builtin_name_is_not_taken_by_another_spelling(self, spelling: str) -> None:
        graph = FakeGraphProvider()
        await skill_store(graph, "org-1", _SEED, reserved_names=lambda: frozenset()).create_skill(_NAME, _BUILTIN_MD)
        before = _state(graph)

        with pytest.raises((SkillFormatError, RegistryError)):
            await _store(graph, "user-a", scoped=True, reserved_names=lambda: frozenset({_NAME})).create_skill(
                spelling, _md(spelling, "Second"),
            )

        assert _state(graph) == before

    async def test_the_agent_skill_tool_cannot_create_another_spelling(self) -> None:
        graph = FakeGraphProvider()
        await _store(graph, "user-b", scoped=True).create_skill(_NAME, _md(_NAME, "First"))
        before = _state(graph)
        store = _store(graph, "user-a", scoped=True)

        class _Manager:
            async def create(self, name: str, content: str, *args: object, **kwargs: object) -> SkillMetadata:
                return await store.create_skill(name, content, *args, **kwargs)

        out = await SkillManageTool(_Manager()).execute(
            action="create", name="Deploy-Runbook", description="Use when deploying the service", body="Second step 1.",
        )

        assert not out.success
        assert _state(graph) == before


class TestAHolderWhoLeftTheOrganization:
    @_PROFILES
    async def test_their_skill_still_holds_the_name_until_it_is_erased(self, scoped: bool) -> None:
        """Leaving the organization takes nothing from the graph by itself: the skill stays, and so does its name."""
        graph = FakeGraphProvider()
        await _store(graph, "user-b", scoped=True).create_skill(_NAME, _md(_NAME, "First"))
        graph._edges.clear()  # the leaver's permission edges are gone
        before = _state(graph)

        with pytest.raises(SkillAlreadyExistsError):
            await _store(graph, "user-a", scoped=scoped).create_skill(_NAME, _md(_NAME, "Second"))

        assert _state(graph) == before
        assert graph._col("agentSkills")[_KEY]["createdBy"] == "user-b"
