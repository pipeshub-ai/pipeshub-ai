"""Deleting a skill deletes its versions and its stored files at once; a run that pinned it is refused, not crashed."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.agents.agent_loop.skills.pinned_manager import PinnedSkillManager
from tests.unit.agents.adapter.test_skills_graph_store import (
    _SKILL_MD,
    FakeGraphProvider,
)

if TYPE_CHECKING:
    from tests.support.skill_blobs import InMemorySkillResourceBlobs

_SKILLS, _VERSIONS = "agentSkills", "agentSkillVersions"
NAME = "deploy-service"


async def _skill_with_history(graph: FakeGraphProvider) -> GraphSkillStore:
    store = GraphSkillStore(graph, "org-1", "user-1")
    await store.create_skill(NAME, _SKILL_MD, resources={"notes.md": "v1"})
    assert await store.write_resource(NAME, "notes.md", "v2")
    await store.update_skill(NAME, _SKILL_MD.replace("Push it.", "Push it hard."))
    return store


async def test_a_delete_takes_every_version_and_stored_file(skill_blobs: InMemorySkillResourceBlobs) -> None:
    graph = FakeGraphProvider()
    store = await _skill_with_history(graph)
    assert graph._col(_VERSIONS) and skill_blobs.documents

    assert await store.delete_skill(NAME) is True
    assert graph._col(_SKILLS) == {}
    assert graph._col(_VERSIONS) == {}
    assert skill_blobs.documents == {}


async def test_another_skills_files_stay(skill_blobs: InMemorySkillResourceBlobs) -> None:
    graph = FakeGraphProvider()
    store = await _skill_with_history(graph)
    await store.create_skill("other-one", _SKILL_MD.replace(NAME, "other-one"), resources={"keep.md": "k"})

    await store.delete_skill(NAME)
    assert list(skill_blobs.documents.values()) == [b"k"]
    assert await store.get_resource("other-one", "keep.md") == "k"


async def test_a_purge_that_fails_still_deletes_the_skill(skill_blobs: InMemorySkillResourceBlobs) -> None:
    graph = FakeGraphProvider()
    store = await _skill_with_history(graph)
    with patch.object(type(skill_blobs), "purge", new=AsyncMock(side_effect=OSError("storage down"))):
        assert await store.delete_skill(NAME) is True
    assert graph._col(_SKILLS) == {}


async def test_a_failed_purge_leaves_the_versions_for_the_janitor_which_then_removes_them_and_the_files(
    skill_blobs: InMemorySkillResourceBlobs,
) -> None:
    from app.services.janitor.tasks.skill_orphans import SkillOrphansTask
    from tests.unit.services.janitor.support import DAY, NOW, FakeGraph, make_ctx

    graph = FakeGraphProvider()
    store = await _skill_with_history(graph)
    with patch.object(type(skill_blobs), "purge", new=AsyncMock(side_effect=OSError("storage down"))):
        assert await store.delete_skill(NAME) is True
    left = dict(graph._col(_VERSIONS))
    assert left and skill_blobs.documents, "the versions still name the files the purge could not take"

    janitor_graph = FakeGraph(orgs=["org-1"])
    for key, version in left.items():
        janitor_graph.put(_VERSIONS, key, **{**version, "createdAtTimestamp": NOW - 10 * DAY})
    await SkillOrphansTask().run_batch(make_ctx(janitor_graph))

    assert janitor_graph.docs[_VERSIONS] == {}
    assert skill_blobs.documents == {}


async def test_a_name_created_again_during_the_delete_keeps_its_own_history(
    skill_blobs: InMemorySkillResourceBlobs,
) -> None:
    """The delete reads the name's live skill after removing its own; one created (and edited) right after that read
    is not the deleted creation, so its versions and files stay."""
    graph = FakeGraphProvider()
    store = await _skill_with_history(graph)
    other = GraphSkillStore(graph, "org-1", "user-2")
    read = store._get_unscoped_org_doc

    async def read_then_race(name: str, **kwargs: object) -> dict | None:
        doc = await read(name, **kwargs)
        if kwargs.get("raise_on_error") and doc is None:
            await other.create_skill(NAME, _SKILL_MD, resources={"notes.md": "theirs"})
            await other.update_skill(NAME, _SKILL_MD.replace("Push it.", "Push it gently."))
        return doc

    with patch.object(store, "_get_unscoped_org_doc", new=read_then_race):
        assert await store.delete_skill(NAME) is True

    assert len(await other.list_versions(NAME)) == 1
    assert list(skill_blobs.documents.values()) == [b"theirs"]
    assert await other.get_resource(NAME, "notes.md") == "theirs"


async def test_a_run_that_pinned_the_deleted_skill_gets_a_clear_refusal(skill_blobs: InMemorySkillResourceBlobs) -> None:
    from app.agents.agent_loop.skills.bundle_source import (
        GraphSkillSource,
        PinnedSkills,
    )
    from harness_core.skills import SkillRef

    graph = FakeGraphProvider()
    store = await _skill_with_history(graph)
    pin = await GraphSkillSource(graph).content_digest("org-1", SkillRef(NAME))
    assert pin is not None

    await store.delete_skill(NAME)
    pinned = PinnedSkillManager(AsyncMock(), PinnedSkills(graph, "org-1", None), {NAME: pin})  # type: ignore[arg-type]
    with pytest.raises(RegistryError, match="no longer available"):
        await pinned.activate_skill(NAME)
