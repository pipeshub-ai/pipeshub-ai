"""A skill name is held org-wide, whoever can see the skill that holds it.

Skills are stored under `{org}_{name}`. A create decides on the org's document for the name and writes with one
conditional insert, so a create never replaces a stored skill, in either read profile (a caller who sees only
their own skills, or one who reads the whole org). The skill that holds the name keeps its content, its creator,
its history and its place in its creator's list, and an org-wide read keeps serving it. Another organization's
names are its own. A store with no user or no organization creates nothing.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import SkillAlreadyExistsError
from app.agents.agent_loop.skills.graph_store import GraphSkillStore, erase_skill_author
from tests.support.skill_stores import skill_store
from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

_NAME = "deploy-runbook"
_KEY = f"org-1_{_NAME}"
_SEED = "system:builtin-seeder"

_FIRST_MD = """---
name: deploy-runbook
description: Use when deploying the service
---

First step 1. Build the image.
"""

_SECOND_MD = """---
name: deploy-runbook
description: Use when deploying the service
---

Second step 1. Something else.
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


def _store(graph: FakeGraphProvider, user: str, *, scoped: bool, org: str = "org-1", **kwargs: object) -> GraphSkillStore:
    return skill_store(graph, org, user, visibility_scope=user if scoped else None, reserved_names=lambda: frozenset(), **kwargs)


def _state(graph: FakeGraphProvider) -> dict[str, Any]:
    return copy.deepcopy({"nodes": graph._collections, "edges": graph._edges})


async def _first(graph: FakeGraphProvider) -> GraphSkillStore:
    first = _store(graph, "user-b", scoped=True)
    await first.create_skill(_NAME, _FIRST_MD)
    return first


class TestASecondCreatorOfANameIsRefused:
    @_PROFILES
    async def test_the_create_is_refused_and_nothing_changes(self, scoped: bool) -> None:
        graph = FakeGraphProvider()
        first = await _first(graph)
        before = _state(graph)

        with pytest.raises(SkillAlreadyExistsError):
            await _store(graph, "user-a", scoped=scoped).create_skill(_NAME, _SECOND_MD)

        assert _state(graph) == before
        doc = graph._col("agentSkills")[_KEY]
        assert doc["createdBy"] == "user-b"
        assert "First step 1" in doc["content"]
        assert [m.name for m in await first.list_skills()] == [_NAME]
        assert "First step 1" in (await first.get_skill(_NAME)).body
        assert "First step 1" in (await _store(graph, "reader", scoped=False).get_skill(_NAME)).body

    @_PROFILES
    async def test_the_refusal_names_nothing_of_the_holder(self, scoped: bool) -> None:
        graph = FakeGraphProvider()
        await _first(graph)
        with pytest.raises(SkillAlreadyExistsError) as refused:
            await _store(graph, "user-a", scoped=scoped).create_skill(_NAME, _SECOND_MD)
        for hidden in ("user-b", "First step"):
            assert hidden not in str(refused.value)

    async def test_the_insert_refuses_even_when_the_name_check_missed_the_holder(self) -> None:
        """The write itself never replaces a stored skill: a name check that read no holder (one created just
        after it read) still ends in a refusal, with the holder untouched."""

        class _CheckMisses(FakeGraphProvider):
            async def get_document(self, document_key: str, collection: str, *args: object, **kwargs: object) -> dict | None:
                if collection == "agentSkills":
                    return None
                return await super().get_document(document_key, collection, *args, **kwargs)

        graph = _CheckMisses()
        await _first(graph)
        before = _state(graph)

        with pytest.raises(SkillAlreadyExistsError):
            await _store(graph, "user-a", scoped=True).create_skill(_NAME, _SECOND_MD)

        assert _state(graph) == before


class TestOtherOrganizationsHoldTheirOwnNames:
    @_PROFILES
    async def test_the_same_name_is_created_and_kept_apart(self, scoped: bool) -> None:
        graph = FakeGraphProvider()
        first = await _first(graph)

        other = _store(graph, "user-a", scoped=scoped, org="org-2")
        await other.create_skill(_NAME, _SECOND_MD)

        assert graph._col("agentSkills")[_KEY]["createdBy"] == "user-b"
        assert graph._col("agentSkills")[f"org-2_{_NAME}"]["createdBy"] == "user-a"
        assert "First step 1" in (await first.get_skill(_NAME)).body
        assert "Second step 1" in (await other.get_skill(_NAME)).body
        assert "First step 1" in (await _store(graph, "reader", scoped=False).get_skill(_NAME)).body
        assert "Second step 1" in (await _store(graph, "reader", scoped=False, org="org-2").get_skill(_NAME)).body


class TestAfterTheCreatorIsRemoved:
    async def test_their_erased_personal_skill_frees_the_name_for_a_new_creation(self) -> None:
        graph = FakeGraphProvider()
        await _first(graph)
        await erase_skill_author(graph, "org-1", ["user-b"])

        second = _store(graph, "user-a", scoped=True)
        await second.create_skill(_NAME, _SECOND_MD)

        doc = graph._col("agentSkills")[_KEY]
        assert doc["createdBy"] == "user-a"
        assert "First step" not in doc["content"]
        assert [v.version for v in await second.list_versions(_NAME)] in ([], ["1.0.0"])
        for version in await second.list_versions(_NAME):
            assert "First step" not in (await second.get_version(_NAME, version.version)).body

    @_PROFILES
    async def test_their_org_skill_that_passed_to_the_org_still_holds_the_name(self, scoped: bool) -> None:
        graph = FakeGraphProvider()
        await _first(graph)
        graph._col("agentSkills")[_KEY]["scope"] = "org"
        await erase_skill_author(graph, "org-1", ["user-b"])
        assert graph._col("agentSkills")[_KEY]["authorFormer"] is True
        before = _state(graph)

        with pytest.raises(SkillAlreadyExistsError):
            await _store(graph, "user-a", scoped=scoped).create_skill(_NAME, _SECOND_MD)

        assert _state(graph) == before


class TestAStoreWithoutAnIdentityCreatesNothing:
    @pytest.mark.parametrize(
        ("org", "user"),
        [("org-1", ""), ("org-1", None), ("", "user-a"), (None, "user-a"), ("", "")],
        ids=["empty-user", "no-user", "empty-org", "no-org", "neither"],
    )
    async def test_the_create_is_refused(self, org: str | None, user: str | None) -> None:
        graph = FakeGraphProvider()
        with pytest.raises(RegistryError):
            await skill_store(graph, org, user, visibility_scope=None, reserved_names=lambda: frozenset()).create_skill(
                _NAME, _SECOND_MD,
            )
        assert graph._col("agentSkills") == {}

    async def test_it_cannot_take_a_held_name_either(self) -> None:
        graph = FakeGraphProvider()
        await _first(graph)
        before = _state(graph)
        with pytest.raises(RegistryError):
            await skill_store(graph, "org-1", "", visibility_scope=None, reserved_names=lambda: frozenset()).create_skill(
                _NAME, _SECOND_MD,
            )
        assert _state(graph) == before


class TestABuiltinHoldsItsName:
    @_PROFILES
    async def test_a_member_cannot_create_over_a_seeded_builtin(self, scoped: bool) -> None:
        graph = FakeGraphProvider()
        await skill_store(graph, "org-1", _SEED, reserved_names=lambda: frozenset()).create_skill(_NAME, _BUILTIN_MD)
        before = _state(graph)

        with pytest.raises(SkillAlreadyExistsError):
            await _store(graph, "user-a", scoped=scoped).create_skill(_NAME, _SECOND_MD)

        assert _state(graph) == before
        assert "Builtin step 1" in (await _store(graph, "user-b", scoped=True).get_skill(_NAME)).body

    @_PROFILES
    async def test_a_builtin_pack_name_is_refused_before_it_is_seeded(self, scoped: bool) -> None:
        graph = FakeGraphProvider()
        member = skill_store(
            graph, "org-1", "user-a", visibility_scope="user-a" if scoped else None,
            reserved_names=lambda: frozenset({_NAME}),
        )
        with pytest.raises(RegistryError):
            await member.create_skill(_NAME, _SECOND_MD)
        assert graph._col("agentSkills") == {}
