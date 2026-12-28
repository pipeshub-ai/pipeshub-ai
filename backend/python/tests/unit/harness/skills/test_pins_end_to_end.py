"""AD-4: a run pinned at admission sees the admission-time skill, whatever happens to the skill afterwards."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.agent_loop_lib.modules.providers.skills.base import SkillProvenance
from app.agents.agent_loop.skills.bundle_source import GraphSkillSource
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.agents.run_definition import (
    AgentRunDefinition,
    RunDefinitionSkill,
    pin_skill_content,
)
from app.harness.engines.durable import PipesHubEngineAssembler
from app.harness.skills.bundles import SkillBundleService, engine_skill_md
from harness_core.sandbox.types import LeaseRef
from harness_core.skills import (
    SkillBundleUnavailable,
    SkillPin,
    SkillRef,
    legacy_skill_pin_digest,
    skills_mount,
)
from harness_core.testing.clock import ManualClock
from harness_core.testing.sandbox import FakeContractEnv, FakeSandboxBroker
from harness_core.testing.sandbox.contract import run, with_mounts
from harness_core.workspace import ObjectScope
from harness_core.workspace.memory import (
    InMemoryBinaryObjectStore,
    InMemoryWorkspaceStore,
)
from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

ORG, SESSION = "org-1", "ses-1"
SKILL_MD = "---\nname: deploy\ndescription: Use when deploying ({marker})\n---\n\nStep 1. {marker}.\n"


class World:
    def __init__(self) -> None:
        clock = ManualClock(datetime(2026, 10, 3, tzinfo=UTC))
        self.graph = FakeGraphProvider()
        self.skills = GraphSkillStore(self.graph, ORG, "user-1")  # type: ignore[arg-type]
        self.source = GraphSkillSource(self.graph)  # type: ignore[arg-type]
        self.scope = ObjectScope(ORG, f"ws:{SESSION}")
        objects, workspaces = InMemoryBinaryObjectStore(), InMemoryWorkspaceStore(clock=clock)
        self.bundles = SkillBundleService(source=self.source, objects=objects, workspaces=workspaces, session_id=SESSION)
        self.materializer = PipesHubEngineAssembler._skill_materializer(objects, workspaces)  # type: ignore[arg-type]
        self.broker = FakeSandboxBroker(clock=clock)
        self.env = FakeContractEnv(clock)

    async def admit(self) -> SkillPin:
        definition = AgentRunDefinition(agentKey="a", definitionVersion=1, skills=(RunDefinitionSkill(name="deploy"),))
        skill = (await pin_skill_content(definition, self.source, ORG)).skills[0]
        assert skill.bundle_digest is not None
        return SkillPin(skill.name, skill.bundle_digest)

    async def skill_md_seen_by_the_run(self, pin: SkillPin) -> bytes:
        bundle = await self.bundles.resolve(self.scope, pin)
        sandbox = await self.broker.acquire(
            with_mounts(self.env.spec(), skills_mount("/skills")), lease=LeaseRef("w", 1), idempotency_key=pin.bundle_digest
        )
        await self.materializer.materialize(self.scope, sandbox, [bundle], skills_dir="/skills")
        out, _, code = await run(await sandbox.exec(self.env.argv_read_file("/skills/deploy/SKILL.md"), env={}))
        assert code == 0
        return out


@pytest.fixture
async def world() -> World:
    w = World()
    _ = await w.skills.create_skill("deploy", SKILL_MD.format(marker="admitted"), resources={"scripts/run.py": "v1"})
    return w


async def test_ad4_a_content_edit_after_admission_does_not_reach_the_run(world: World) -> None:
    pin = await world.admit()
    admitted = (await world.source.files(ORG, SkillRef("deploy")) or {})["SKILL.md"]
    _ = await world.skills.update_skill("deploy", SKILL_MD.format(marker="edited"))
    assert await world.skill_md_seen_by_the_run(pin) == admitted


async def test_ad4_a_delete_after_admission_refuses_the_pin(world: World) -> None:
    """A delete takes the skill's history with it: the pin is refused with a typed error, not served or crashed."""
    pin = await world.admit()
    _ = await world.skills.update_skill("deploy", SKILL_MD.format(marker="edited"))
    assert await world.skills.delete_skill("deploy")
    with pytest.raises(SkillBundleUnavailable):
        _ = await world.skill_md_seen_by_the_run(pin)


async def test_ad4_once_materialized_the_session_holds_the_bundle(world: World) -> None:
    pin = await world.admit()
    admitted = await world.skill_md_seen_by_the_run(pin)
    _ = await world.skills.write_resource("deploy", "scripts/run.py", "v2")
    assert await world.skill_md_seen_by_the_run(pin) == admitted


async def test_ad4_a_resource_edit_before_the_first_materialization_serves_the_admitted_content(world: World) -> None:
    # A file edit is a new version: the admitted content stays in the history, so the pin still finds it.
    pin = await world.admit()
    admitted = (await world.source.files(ORG, SkillRef("deploy")) or {})["SKILL.md"]
    _ = await world.skills.write_resource("deploy", "scripts/run.py", "v2")
    assert await world.skill_md_seen_by_the_run(pin) == admitted


async def test_ad4_a_legacy_pin_still_resolves_to_the_version_it_named(world: World) -> None:
    v1 = (await world.source.files(ORG, SkillRef("deploy")) or {})["SKILL.md"]
    _ = await world.skills.update_skill("deploy", SKILL_MD.format(marker="edited"))
    assert await world.skill_md_seen_by_the_run(SkillPin("deploy", legacy_skill_pin_digest("deploy", "1.0.0"))) == v1


async def test_an_engine_is_given_a_skill_that_says_it_has_sources_and_not_which(world: World) -> None:
    label = {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-1"}], "unnamedReads": False}
    by_a_run = GraphSkillStore(world.graph, ORG, "user-1", provenance=AsyncMock(return_value=SkillProvenance(label=label)))  # type: ignore[arg-type]
    _ = await by_a_run.update_skill("deploy", SKILL_MD.format(marker="learned"))
    pin = await world.admit()
    assert b"rec-1" in (await world.source.files(ORG, SkillRef("deploy")) or {})["SKILL.md"]
    seen = await world.skill_md_seen_by_the_run(pin)
    assert (b"Step 1. learned." in seen, b"complete: false" in seen, b"rec-1" in seen) == (True, True, False)


@pytest.mark.parametrize(("source", "marked"), [("agent_created", True), ("manual", False)])
def test_an_engine_is_told_that_an_agents_text_from_before_labels_may_have_sources(source: str, marked: bool) -> None:
    text = SKILL_MD.format(marker="old").replace("\n---\n\n", f"\nmetadata:\n  agent-loop:\n    source: {source}\n---\n\n").encode()
    seen = engine_skill_md(text)
    assert (b"complete: false" in seen, seen == text) == (marked, not marked)


@pytest.mark.parametrize("text", [b"---\nlabel: [rec-1\n---\n\nStep 1.\n", b"---\nlabel: rec-1\n"])
def test_a_frontmatter_that_cannot_be_read_is_left_out(text: bytes) -> None:
    assert b"rec-1" not in engine_skill_md(text)
