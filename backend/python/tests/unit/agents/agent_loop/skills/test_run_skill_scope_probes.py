"""More cases for what a run's skill catalog holds (see `test_run_skill_catalog_scope.py` for the model).

Each case builds the run's skill wiring over the real graph store and index: the user details a request carries,
missing or empty ids, managers built one after another in one process, the learning queue, usage and health of a
skill, an agent whose creator is gone, and the run-definition offer and pin checks the durable runs use.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from app.agent_loop_lib.agent.prompt import render_skills_overview
from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.hooks.middleware.builtin.skill_learning import SkillLearning
from app.agent_loop_lib.hooks.middleware.builtin.skill_preloading import (
    _render_preload_section,
)
from app.agent_loop_lib.modules.providers.skills.base import SkillCandidate
from app.agent_loop_lib.tools.builtin.data.skills import SkillManageTool
from app.agents.agent_loop.skills.bundle_source import (
    GraphSkillSource,
    PinnedSkills,
    SkillWithdrawn,
)
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.agents.agent_loop.skills.manager_factory import reset_builtin_reconcile_state
from app.agents.agent_loop.skills.offer import offered_skills
from app.agents.run_definition import ASSISTANT_AGENT_KEY
from tests.support.bound_org import bind_test_org
from tests.unit.agents.agent_loop.skills.test_run_skill_catalog_scope import (
    ALICE_ACCOUNT,
    ALICE_ASSIGNED,
    ALICE_BODY,
    ALICE_KEY,
    ALICE_SKILL,
    BOB_ACCOUNT,
    BOB_KEY,
    BOB_SKILL,
    BUILTIN,
    ORG,
    OTHER_ORG,
    _alices_agent,
    _context,
    _graph,
    _load,
    _names,
    _run,
    _sees_nothing_of_alices,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    yield from bind_test_org(ORG)


@pytest.fixture(autouse=True)
def _fresh_reconcile() -> Iterator[None]:
    reset_builtin_reconcile_state()
    yield
    reset_builtin_reconcile_state()


def _candidate(candidate_id: str) -> SkillCandidate:
    return SkillCandidate(
        candidate_id=candidate_id, name="learned-notes", description="Use for notes", body="Steps.", created_at="0",
    )


class TestTheUserDetailsOnTheRequest:
    async def test_details_naming_another_org_do_not_give_the_key_they_carry(self) -> None:
        # The details name another org and carry a member's key: the key is read from the user record instead.
        info = {"userId": BOB_ACCOUNT, "orgId": OTHER_ORG, "_key": ALICE_KEY}
        manager = await _run(_context(await _graph(), BOB_ACCOUNT, user_info=info))

        assert _names(manager) == {BOB_SKILL, BUILTIN}
        await _sees_nothing_of_alices(manager)

    async def test_details_with_no_org_do_not_give_the_key_they_carry(self) -> None:
        manager = await _run(_context(await _graph(), BOB_ACCOUNT, user_info={"userId": BOB_ACCOUNT, "_key": ALICE_KEY}))

        assert _names(manager) == {BOB_SKILL, BUILTIN}

    async def test_a_key_in_this_orgs_details_is_used(self) -> None:
        info = {"userId": BOB_ACCOUNT, "orgId": ORG, "userKey": BOB_KEY}
        manager = await _run(_context(await _graph(), BOB_ACCOUNT, user_info=info))

        assert _names(manager) == {BOB_SKILL, BUILTIN}


class TestAnAccountWithAUserInTwoOrgs:
    """The route may read the account's user in another org: that key never becomes this run's owner."""

    BOB_ELSEWHERE = "3f9e2db0-0000-4000-8000-0000000000b2"

    async def _graph(self) -> Any:  # noqa: ANN401
        graph = await _graph()
        graph._col("users")[self.BOB_ELSEWHERE] = {
            "id": self.BOB_ELSEWHERE, "_key": self.BOB_ELSEWHERE, "userId": BOB_ACCOUNT, "orgId": OTHER_ORG,
        }
        return graph

    @pytest.mark.parametrize("where", ["context", "details"])
    async def test_the_other_orgs_key_is_replaced_by_this_orgs_user(self, where: str) -> None:
        graph = await self._graph()
        info = {"userId": BOB_ACCOUNT, "orgId": ORG}
        if where == "details":
            info["_key"] = self.BOB_ELSEWHERE
        context = _context(graph, BOB_ACCOUNT, self.BOB_ELSEWHERE if where == "context" else "", user_info=info)
        manager = await _run(context)

        await manager.queue_candidate(_candidate("cand-two-orgs"))
        assert graph._col("agentSkillCandidates")["cand-two-orgs"]["proposedBy"] == BOB_KEY
        assert context.user_key == BOB_KEY
        assert _names(manager) == {BOB_SKILL, BUILTIN}

    async def test_another_members_key_on_the_context_is_not_taken(self) -> None:
        graph = await self._graph()
        manager = await _run(_context(graph, BOB_ACCOUNT, ALICE_KEY))

        assert _names(manager) == {BOB_SKILL, BUILTIN}
        await _sees_nothing_of_alices(manager)


class TestMissingIds:
    @pytest.mark.parametrize("account", ["", None])
    @pytest.mark.parametrize("info", [{}, None, {"_key": "", "orgId": ORG}])
    async def test_no_account_and_no_key_offers_only_builtins(self, account: Any, info: Any) -> None:  # noqa: ANN401
        graph = await _graph()
        context = _context(graph, "", user_info=info or {})
        context.user_id = account
        manager = await _run(context)

        assert _names(manager) == {BUILTIN}
        await _sees_nothing_of_alices(manager)

    async def test_a_store_with_no_user_queues_no_candidate(self) -> None:
        graph = await _graph()

        with pytest.raises(RegistryError):
            await GraphSkillStore(graph, ORG, "").queue_candidate(_candidate("cand-none"))
        assert "cand-none" not in graph._col("agentSkillCandidates")

    async def test_an_unknown_askers_run_queues_no_candidate(self) -> None:
        graph = await _graph()
        manager = await _run(_context(graph, "6650f0aa00000000000000ff"))

        with pytest.raises(RegistryError):
            await manager.queue_candidate(_candidate("cand-unknown"))
        assert "cand-unknown" not in graph._col("agentSkillCandidates")

    async def test_a_known_askers_candidate_is_proposed_by_their_key(self) -> None:
        graph = await _graph()
        manager = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))

        await manager.queue_candidate(_candidate("cand-bob"))
        assert graph._col("agentSkillCandidates")["cand-bob"]["proposedBy"] == BOB_KEY


class TestManagersBuiltOneAfterAnother:
    async def test_each_run_sees_only_its_own_askers_skills(self) -> None:
        graph = await _graph()
        for _ in range(2):
            alice = await _run(_context(graph, ALICE_ACCOUNT, ALICE_KEY))
            bob = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))
            assert _names(alice) == {ALICE_SKILL, ALICE_ASSIGNED, BUILTIN}
            assert _names(bob) == {BOB_SKILL, BUILTIN}
            await _sees_nothing_of_alices(bob)

    async def test_preloading_matches_only_what_the_run_offers(self) -> None:
        bob = await _run(_context(await _graph(), BOB_ACCOUNT, BOB_KEY))

        matches = await bob.search("pricing floor percent", limit=10)
        assert ALICE_SKILL not in {m.skill.name for m in matches}
        section, loaded = await _render_preload_section(
            bob, matches, session_id=None, preload_body_threshold=0.0, mention_threshold=0.0,
        )
        assert ALICE_SKILL not in section and ALICE_BODY not in section
        assert ALICE_SKILL not in loaded


class TestAnAgentWhoseCreatorIsGone:
    async def test_the_creators_unassigned_skills_stay_out(self) -> None:
        graph = await _graph()
        del graph._col("users")[ALICE_KEY]
        manager = await _run(_alices_agent(graph))

        await _sees_nothing_of_alices(manager)
        assert BOB_SKILL not in _names(manager)

    async def test_the_assignment_once_its_creator_is_gone(self) -> None:
        graph = await _graph()
        del graph._col("users")[ALICE_KEY]
        context = _alices_agent(graph)
        manager = await _run(context)

        # A context that records the agent's owner ends the assignment with them; otherwise the assignment stands.
        ends_with_owner = "agent_owner_key" in type(context).model_fields
        assert (ALICE_ASSIGNED in _names(manager)) is not ends_with_owner
        assert (await _load(manager, ALICE_ASSIGNED))[0] is not ends_with_owner


_CUSTOM = frozenset({ALICE_SKILL, ALICE_ASSIGNED, BOB_SKILL, "other-org-notes"})


async def _offered(graph: Any, viewers: Any, assigned: Any = ()) -> set[str]:  # noqa: ANN401
    """The members' skills a run definition is offered (the seeded builtin packs left out)."""
    return {m.name for m in await offered_skills(graph, ORG, viewers, assigned)} & _CUSTOM


class TestTheRunDefinitionOffer:
    async def test_another_members_skill_is_not_offered_or_held(self) -> None:
        graph = await _graph()

        assert await _offered(graph, (BOB_ACCOUNT, BOB_KEY)) == {BOB_SKILL}
        digest = await GraphSkillSource(graph).content_digest(ORG, SimpleNamespace(name=ALICE_SKILL, version=None))  # type: ignore[arg-type]
        with pytest.raises(SkillWithdrawn):
            await PinnedSkills(graph, ORG, ASSISTANT_AGENT_KEY, viewers=(BOB_ACCOUNT, BOB_KEY)).files(ALICE_SKILL, digest)

    async def test_an_assignment_offers_only_the_assigned_skill(self) -> None:
        graph = await _graph()

        assert await _offered(graph, (BOB_ACCOUNT, BOB_KEY), {ALICE_ASSIGNED}) == {ALICE_ASSIGNED}

    async def test_another_orgs_skill_is_not_offered_by_a_guessed_name(self) -> None:
        graph = await _graph()
        await GraphSkillStore(graph, OTHER_ORG, BOB_KEY).create_skill(
            "other-org-notes", "---\nname: other-org-notes\ndescription: Use x\n---\n\nx\n",
        )

        # The name is assigned, so the asker's own skills give way, and the other org's skill is not this org's.
        assert await _offered(graph, (BOB_ACCOUNT, BOB_KEY), {"other-org-notes"}) == set()

    async def test_no_viewer_is_offered_no_members_skill(self) -> None:
        graph = await _graph()

        for viewers in ((), (None, None), ("", "")):
            assert await _offered(graph, viewers) == set()


class TestTheOverview:
    async def test_bobs_overview_names_none_of_alices_skills(self) -> None:
        bob = await _run(_context(await _graph(), BOB_ACCOUNT, BOB_KEY))

        overview = render_skills_overview(SimpleNamespace(skills=bob))
        assert ALICE_SKILL not in overview and ALICE_ASSIGNED not in overview


_USAGE = ("usageTotalActivations", "usageSuccessfulOutcomes", "usageFailedOutcomes", "usageLastActivated")


class TestUsageOfAnotherMembersSkill:
    async def test_its_health_reads_like_an_unknown_skill(self) -> None:
        graph = await _graph()
        graph._col("agentSkills")[f"{ORG}_{ALICE_SKILL}"].update(
            {"usageSuccessfulOutcomes": 2, "usageFailedOutcomes": 9, "usageTotalActivations": 11},
        )
        bob = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))

        hers = await SkillManageTool(bob).execute(action="health", name=ALICE_SKILL)
        unknown = await SkillManageTool(bob).execute(action="health", name="no-such-skill")
        assert {k: v for k, v in (hers.data or {}).items() if k != "name"} == {
            k: v for k, v in (unknown.data or {}).items() if k != "name"
        }
        assert "11" not in str(hers.data)

    async def test_a_run_that_names_it_does_not_change_its_usage(self) -> None:
        graph = await _graph()
        before = {k: graph._col("agentSkills")[f"{ORG}_{ALICE_SKILL}"].get(k) for k in _USAGE}
        bob = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))
        call = SimpleNamespace(name="load_skill", arguments={"name": ALICE_SKILL})
        result = SimpleNamespace(turns=[SimpleNamespace(tool_calls=[call])], success=False)

        await SkillLearning(bob, spawn_skill_writer=None)._record_outcomes(result, "ses-bob")  # type: ignore[arg-type]

        assert {k: graph._col("agentSkills")[f"{ORG}_{ALICE_SKILL}"].get(k) for k in _USAGE} == before

    async def test_the_askers_own_skill_still_counts_its_usage(self) -> None:
        graph = await _graph()
        bob = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))
        call = SimpleNamespace(name="load_skill", arguments={"name": BOB_SKILL})
        result = SimpleNamespace(turns=[SimpleNamespace(tool_calls=[call])], success=True)

        await SkillLearning(bob, spawn_skill_writer=None)._record_outcomes(result, "ses-bob")  # type: ignore[arg-type]

        doc = graph._col("agentSkills")[f"{ORG}_{BOB_SKILL}"]
        assert doc["usageTotalActivations"] == 1 and doc["usageSuccessfulOutcomes"] == 1

    async def test_the_usage_lists_hold_only_skills_the_asker_can_see(self) -> None:
        graph = await _graph()
        for name in (ALICE_SKILL, BOB_SKILL):
            graph._col("agentSkills")[f"{ORG}_{name}"].update(
                {"usageSuccessfulOutcomes": 1, "usageFailedOutcomes": 9, "usageTotalActivations": 10},
            )
        bob = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))

        underperforming = {e.skill_name for e in await bob._tracker.get_underperforming(threshold=0.5)}
        for doc in graph._col("agentSkills").values():
            doc.pop("usageLastActivated", None)
        unused = {e.skill_name for e in await bob._tracker.get_unused(since_days=30)}

        assert BOB_SKILL in underperforming and BOB_SKILL in unused
        assert ALICE_SKILL not in underperforming and ALICE_SKILL not in unused
