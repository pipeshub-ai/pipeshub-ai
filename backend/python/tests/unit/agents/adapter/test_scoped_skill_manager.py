"""Tests for app.agents.agent_loop.skills.scoped_manager.ScopedSkillManager —
verifies the per-agent assignment allowlist narrows catalog/search/activation
without touching the underlying SkillManager's other surface (delegated
transparently via __getattr__)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import SkillSource
from app.agents.agent_loop.skills.scoped_manager import ScopedSkillManager


def _metadata(name: str, source: SkillSource = SkillSource.MANUAL) -> SimpleNamespace:
    return SimpleNamespace(name=name, source=source)


def _match(name: str, source: SkillSource = SkillSource.MANUAL) -> SimpleNamespace:
    return SimpleNamespace(skill=_metadata(name, source))


class TestCatalogSnapshot:
    def test_filters_to_allowed_names(self) -> None:
        manager = MagicMock()
        manager.catalog_snapshot = MagicMock(
            return_value=[_metadata("pdf-extractor"), _metadata("csv-summarizer"), _metadata("web-search")]
        )
        scoped = ScopedSkillManager(manager, {"pdf-extractor", "web-search"})
        result = scoped.catalog_snapshot()
        assert {m.name for m in result} == {"pdf-extractor", "web-search"}

    def test_an_assignment_keeps_the_builtin_packs(self) -> None:
        """FIX-SKILLS: an assignment narrows the person's own skills away, never the org's builtins."""
        manager = MagicMock()
        manager.catalog_snapshot = MagicMock(
            return_value=[_metadata("pdf", SkillSource.BUILTIN), _metadata("mine"), _metadata("assigned")]
        )
        scoped = ScopedSkillManager(manager, {"assigned"})
        assert {m.name for m in scoped.catalog_snapshot()} == {"pdf", "assigned"}

    @pytest.mark.asyncio
    async def test_a_builtin_loads_under_an_assignment(self) -> None:
        manager = MagicMock()
        manager.catalog_snapshot = MagicMock(return_value=[_metadata("pdf", SkillSource.BUILTIN), _metadata("mine")])
        manager.activate_skill = AsyncMock(return_value="pdf-body")
        scoped = ScopedSkillManager(manager, {"assigned"})
        assert await scoped.activate_skill("pdf") == "pdf-body"
        with pytest.raises(RegistryError):
            await scoped.activate_skill("mine")

    def test_empty_allowlist_hides_everything(self) -> None:
        manager = MagicMock()
        manager.catalog_snapshot = MagicMock(return_value=[_metadata("pdf-extractor")])
        scoped = ScopedSkillManager(manager, set())
        assert scoped.catalog_snapshot() == []


class TestListSkills:
    @pytest.mark.asyncio
    async def test_filters_async_results(self) -> None:
        manager = MagicMock()
        manager.list_skills = AsyncMock(
            return_value=[_metadata("pdf-extractor"), _metadata("csv-summarizer")]
        )
        scoped = ScopedSkillManager(manager, {"csv-summarizer"})
        result = await scoped.list_skills()
        assert [m.name for m in result] == ["csv-summarizer"]
        manager.list_skills.assert_awaited_once_with(None)


class TestSearch:
    @pytest.mark.asyncio
    async def test_overfetches_and_filters_to_limit(self) -> None:
        manager = MagicMock()
        # Simulate the underlying index returning a mix of visible/invisible
        # matches beyond the requested limit — scoped search must still
        # return up to `limit` VISIBLE matches, not truncate before filtering.
        manager.search = AsyncMock(
            return_value=[
                _match("not-allowed-1"),
                _match("pdf-extractor"),
                _match("not-allowed-2"),
                _match("csv-summarizer"),
                _match("web-search"),
            ]
        )
        manager.catalog_snapshot = MagicMock(return_value=[_metadata(f"s{i}") for i in range(7)])
        scoped = ScopedSkillManager(manager, {"pdf-extractor", "csv-summarizer", "web-search"})
        result = await scoped.search("extract", limit=2)
        assert [m.skill.name for m in result] == ["pdf-extractor", "csv-summarizer"]
        # Every match is asked for (the catalog's size), never the raw requested limit.
        _, kwargs = manager.search.await_args
        assert kwargs["limit"] == 7

    @pytest.mark.asyncio
    async def test_matches_the_agent_may_not_see_never_hide_one_it_may(self) -> None:
        """Four out-of-scope matches ahead of a builtin, limit 1: the builtin is the answer."""
        others = [_match(f"theirs-{i}") for i in range(4)]
        manager = MagicMock()
        manager.catalog_snapshot = MagicMock(return_value=[m.skill for m in others] + [_metadata("pack", SkillSource.BUILTIN)])
        manager.search = AsyncMock(side_effect=lambda *_a, limit, **_k: [*others, _match("pack", SkillSource.BUILTIN)][:limit])
        scoped = ScopedSkillManager(manager, set())
        assert [m.skill.name for m in await scoped.search("q", limit=1)] == ["pack"]

    @pytest.mark.asyncio
    async def test_forwards_filter_kwargs(self) -> None:
        manager = MagicMock()
        manager.search = AsyncMock(return_value=[])
        scoped = ScopedSkillManager(manager, {"pdf-extractor"})
        await scoped.search("q", category="documents", subcategory="pdf", tags=["a"], limit=5)
        _, kwargs = manager.search.await_args
        assert kwargs["category"] == "documents"
        assert kwargs["subcategory"] == "pdf"
        assert kwargs["tags"] == ["a"]


class TestGetSkill:
    @pytest.mark.asyncio
    async def test_allowed_skill_delegates(self) -> None:
        manager = MagicMock()
        manager.get_skill = AsyncMock(return_value=SimpleNamespace(metadata=_metadata("pdf-extractor")))
        scoped = ScopedSkillManager(manager, {"pdf-extractor"})
        result = await scoped.get_skill("pdf-extractor")
        manager.get_skill.assert_awaited_once_with("pdf-extractor")
        assert result.metadata.name == "pdf-extractor"

    @pytest.mark.asyncio
    async def test_disallowed_skill_raises_without_calling_manager(self) -> None:
        manager = MagicMock()
        manager.get_skill = AsyncMock()
        scoped = ScopedSkillManager(manager, {"pdf-extractor"})
        with pytest.raises(RegistryError, match="not assigned"):
            await scoped.get_skill("csv-summarizer")
        manager.get_skill.assert_not_called()


class TestActivateSkill:
    @pytest.mark.asyncio
    async def test_allowed_skill_delegates(self) -> None:
        manager = MagicMock()
        manager.activate_skill = AsyncMock(return_value=SimpleNamespace(metadata=_metadata("pdf-extractor")))
        scoped = ScopedSkillManager(manager, {"pdf-extractor"})
        result = await scoped.activate_skill("pdf-extractor", session_id="s1")
        manager.activate_skill.assert_awaited_once_with("pdf-extractor", "s1")
        assert result.metadata.name == "pdf-extractor"

    @pytest.mark.asyncio
    async def test_disallowed_skill_raises_without_calling_manager(self) -> None:
        manager = MagicMock()
        manager.activate_skill = AsyncMock()
        scoped = ScopedSkillManager(manager, {"pdf-extractor"})
        with pytest.raises(RegistryError, match="not assigned"):
            await scoped.activate_skill("csv-summarizer")
        manager.activate_skill.assert_not_called()


class TestLoadResource:
    @pytest.mark.asyncio
    async def test_allowed_skill_delegates(self) -> None:
        manager = MagicMock()
        manager.load_resource = AsyncMock(return_value="print('hi')")
        scoped = ScopedSkillManager(manager, {"pdf-extractor"})
        result = await scoped.load_resource("pdf-extractor", "scripts/run.py")
        assert result == "print('hi')"
        manager.load_resource.assert_awaited_once_with("pdf-extractor", "scripts/run.py")

    @pytest.mark.asyncio
    async def test_disallowed_skill_raises_without_calling_manager(self) -> None:
        manager = MagicMock()
        manager.load_resource = AsyncMock()
        scoped = ScopedSkillManager(manager, {"pdf-extractor"})
        with pytest.raises(RegistryError, match="not assigned"):
            await scoped.load_resource("csv-summarizer", "scripts/run.py")
        manager.load_resource.assert_not_called()


class TestTransparentDelegation:
    @pytest.mark.asyncio
    async def test_unscoped_methods_pass_through_via_getattr(self) -> None:
        """update/delete/versions/etc. aren't overridden — the wrapper
        must forward them untouched to the underlying manager."""
        manager = MagicMock()
        manager.update = AsyncMock(return_value="updated")
        scoped = ScopedSkillManager(manager, {"pdf-extractor"})
        result = await scoped.update(name="pdf-extractor")
        manager.update.assert_awaited_once_with(name="pdf-extractor")
        assert result == "updated"

    @pytest.mark.asyncio
    async def test_a_skill_the_run_creates_is_the_runs_to_use(self) -> None:
        """Even a run offered no skills edits and loads the one it just made."""
        manager = MagicMock()
        manager.create = AsyncMock(return_value=_metadata("new-skill"))
        manager.get_skill = AsyncMock(return_value=SimpleNamespace(metadata=_metadata("new-skill")))
        scoped = ScopedSkillManager(manager, set())
        await scoped.create("new-skill", "content")
        manager.create.assert_awaited_once_with("new-skill", "content")
        assert (await scoped.get_skill("new-skill")).metadata.name == "new-skill"

    def test_attribute_access_delegates(self) -> None:
        manager = MagicMock()
        manager.some_property = "value"
        scoped = ScopedSkillManager(manager, set())
        assert scoped.some_property == "value"
