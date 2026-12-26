"""Tests for ``app.agents.agent_loop.skills.manager_factory``."""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.modules.providers.skills.manager import SkillManagerConfig
from app.agents.agent_loop.skills.graph_store import SkillVisibility


class TestSkillsManagerConfig:
    def test_default_config(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import skills_manager_config
        with patch.dict(os.environ, {}, clear=False):
            for key in [
                "PIPESHUB_SKILLS_AUTO_APPROVE",
                "PIPESHUB_SKILLS_WRITE_APPROVAL",
                "PIPESHUB_SKILLS_LEARNING_ENABLED",
                "PIPESHUB_SKILLS_CATALOG_RENDER_LIMIT",
            ]:
                os.environ.pop(key, None)
            config = skills_manager_config()
        assert config.auto_approve is False
        assert config.write_approval is True
        assert config.learning_enabled is False
        assert config.catalog_render_limit == 40

    def test_env_overrides(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import skills_manager_config
        with patch.dict(os.environ, {
            "PIPESHUB_SKILLS_WRITE_APPROVAL": "false",
            "PIPESHUB_SKILLS_LEARNING_ENABLED": "true",
            "PIPESHUB_SKILLS_CATALOG_RENDER_LIMIT": "100",
        }):
            config = skills_manager_config()
        assert config.write_approval is False
        assert config.learning_enabled is True
        assert config.catalog_render_limit == 100

    def test_auto_approve_flag_is_ignored_and_logged_once(self, caplog: pytest.LogCaptureFixture) -> None:
        """The product never auto-approves a learned skill, whatever the operator set."""
        from app.agents.agent_loop.skills import manager_factory
        from app.utils import logging_fields
        logging_fields._log_once_last.pop("skills.auto_approve_ignored", None)
        with patch.dict(os.environ, {"PIPESHUB_SKILLS_AUTO_APPROVE": "true", "PIPESHUB_SKILLS_WRITE_APPROVAL": "false"}):
            with caplog.at_level("WARNING", logger=manager_factory.logger.name):
                first = manager_factory.skills_manager_config()
                second = manager_factory.skills_manager_config()
        assert first.auto_approve is False and second.auto_approve is False
        assert [r.getMessage() for r in caplog.records].count("skills.auto_approve_ignored") == 1


class TestBuildGovernor:
    def test_manual_review_governor_by_default(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.governor import (
            ManualReviewGovernor,
        )
        from app.agents.agent_loop.skills.manager_factory import build_governor
        config = SkillManagerConfig(auto_approve=False, write_approval=True)
        gov = build_governor(config, graph_provider=None, org_id="o", user_id="u")
        assert isinstance(gov, ManualReviewGovernor)

    @pytest.mark.parametrize("write_approval", [True, False])
    def test_never_auto_approves(self, write_approval: bool) -> None:
        """Even a config asking for auto-approval with write approval off gets manual review."""
        from app.agent_loop_lib.modules.providers.skills.governor import (
            ManualReviewGovernor,
        )
        from app.agents.agent_loop.skills.manager_factory import build_governor
        config = SkillManagerConfig(auto_approve=True, write_approval=write_approval)
        assert isinstance(build_governor(config, graph_provider=None, org_id="o", user_id="u"), ManualReviewGovernor)
        audited = build_governor(config, graph_provider=MagicMock(), org_id="o", user_id="u")
        assert isinstance(audited._delegate, ManualReviewGovernor)

    def test_audit_governor_wraps_when_graph_provider_present(self) -> None:
        from app.agents.agent_loop.skills.audit_governor import AuditGovernor
        from app.agents.agent_loop.skills.manager_factory import build_governor
        config = SkillManagerConfig(auto_approve=False, write_approval=True)
        gov = build_governor(config, graph_provider=MagicMock(), org_id="o", user_id="u")
        assert isinstance(gov, AuditGovernor)

    def test_no_graph_provider_skips_audit(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.governor import (
            ManualReviewGovernor,
        )
        from app.agents.agent_loop.skills.manager_factory import build_governor
        config = SkillManagerConfig(auto_approve=False, write_approval=True)
        gov = build_governor(config, graph_provider=None, org_id="o", user_id="u")
        assert isinstance(gov, ManualReviewGovernor)


class TestGetBuiltinSeeder:
    def test_returns_none_when_packs_dir_missing(self) -> None:
        import app.agents.agent_loop.skills.manager_factory as mf
        old_seeder = mf._builtin_seeder
        old_failed = mf._builtin_seeder_load_failed
        try:
            mf._builtin_seeder = None
            mf._builtin_seeder_load_failed = False
            # No pack root at all: the in-repo one is missing and the edition adds none.
            with patch.object(mf, "_BUILTIN_PACKS_ROOT", "/nonexistent/path"),                     patch("app.edition_services.extra_builtin_pack_roots", return_value=[]):
                result = mf.get_builtin_seeder()
            assert result is None
            assert mf._builtin_seeder_load_failed is True
        finally:
            mf._builtin_seeder = old_seeder
            mf._builtin_seeder_load_failed = old_failed

    def test_caches_failure(self) -> None:
        import app.agents.agent_loop.skills.manager_factory as mf
        old_seeder = mf._builtin_seeder
        old_failed = mf._builtin_seeder_load_failed
        try:
            mf._builtin_seeder = None
            mf._builtin_seeder_load_failed = True
            result = mf.get_builtin_seeder()
            assert result is None
        finally:
            mf._builtin_seeder = old_seeder
            mf._builtin_seeder_load_failed = old_failed

    def test_returns_cached_seeder(self) -> None:
        import app.agents.agent_loop.skills.manager_factory as mf
        old_seeder = mf._builtin_seeder
        old_failed = mf._builtin_seeder_load_failed
        sentinel = MagicMock()
        try:
            mf._builtin_seeder = sentinel
            mf._builtin_seeder_load_failed = False
            result = mf.get_builtin_seeder()
            assert result is sentinel
        finally:
            mf._builtin_seeder = old_seeder
            mf._builtin_seeder_load_failed = old_failed


class TestSyncBuiltinSkills:
    @pytest.mark.asyncio
    async def test_noop_when_seeder_none(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import sync_builtin_skills
        manager = MagicMock()
        with patch(
            "app.agents.agent_loop.skills.manager_factory.get_builtin_seeder",
            return_value=None,
        ):
            await sync_builtin_skills(MagicMock(), "org-1", manager)
        manager.catalog_snapshot.assert_not_called()

    @pytest.mark.asyncio
    async def test_noop_when_versions_match(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import sync_builtin_skills
        seeder = MagicMock()
        seeder.pack_versions = {"pack1": "v1"}
        skill_meta = MagicMock()
        skill_meta.name = "pack1"
        skill_meta.pack_version = "v1"
        skill_meta.source = "builtin"

        manager = MagicMock()
        manager.catalog_snapshot.return_value = [skill_meta]

        with patch(
            "app.agents.agent_loop.skills.manager_factory.get_builtin_seeder",
            return_value=seeder,
        ), patch(
            "app.agents.agent_loop.skills.manager_factory.SkillSource",
        ) as mock_source:
            mock_source.BUILTIN = "builtin"
            await sync_builtin_skills(MagicMock(), "org-1", manager)
        seeder.sync.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_called_on_version_mismatch(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import sync_builtin_skills
        seeder = MagicMock()
        seeder.pack_versions = {"pack1": "v2"}
        seeder.sync = AsyncMock()

        skill_meta = MagicMock()
        skill_meta.name = "pack1"
        skill_meta.pack_version = "v1"
        skill_meta.source = "builtin"

        manager = MagicMock()
        manager.catalog_snapshot.return_value = [skill_meta]
        manager.refresh = AsyncMock()

        with patch(
            "app.agents.agent_loop.skills.manager_factory.get_builtin_seeder",
            return_value=seeder,
        ), patch(
            "app.agents.agent_loop.skills.manager_factory.SkillSource",
        ) as mock_source, patch(
            "app.edition_services.skill_store",
        ):
            mock_source.BUILTIN = "builtin"
            await sync_builtin_skills(MagicMock(), "org-1", manager)
        seeder.sync.assert_awaited_once()
        manager.refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_exception_swallowed(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import sync_builtin_skills
        seeder = MagicMock()
        seeder.pack_versions = {"pack1": "v2"}
        seeder.sync = AsyncMock(side_effect=RuntimeError("sync error"))

        manager = MagicMock()
        manager.catalog_snapshot.return_value = []

        with patch(
            "app.agents.agent_loop.skills.manager_factory.get_builtin_seeder",
            return_value=seeder,
        ), patch(
            "app.edition_services.skill_store",
        ):
            await sync_builtin_skills(MagicMock(), "org-1", manager)
        manager.refresh.assert_not_called()


# Graph users by key: the caller "u" in org "o", the same account in another org, another member of "o".
_USERS = {
    "key-u": {"_key": "key-u", "orgId": "o", "userId": "u"},
    "key-u-elsewhere": {"_key": "key-u-elsewhere", "orgId": "other-org", "userId": "u"},
    "key-other": {"_key": "key-other", "orgId": "o", "userId": "someone-else"},
}


class TestBuildRuntimeSkillManager:
    @pytest.mark.asyncio
    async def test_returns_none_when_no_graph_provider(self) -> None:
        from types import SimpleNamespace

        from app.agents.agent_loop.skills.manager_factory import (
            build_runtime_skill_manager,
        )
        context = SimpleNamespace(graph_provider=None, org_id="o", user_id="u", retrieval_service=None)
        registry = MagicMock()
        result = await build_runtime_skill_manager(context, registry)
        assert result is None

    @pytest.mark.asyncio
    async def test_no_graph_provider_is_warned_once_per_process(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging
        from types import SimpleNamespace

        from app.agents.agent_loop.skills.manager_factory import (
            build_runtime_skill_manager,
        )
        from app.utils import logging_fields

        monkeypatch.setattr(logging_fields, "_log_once_last", {})
        context = SimpleNamespace(graph_provider=None, org_id="o", user_id="u", retrieval_service=None)

        with caplog.at_level(logging.DEBUG):
            for _turn in range(2):
                assert await build_runtime_skill_manager(context, MagicMock()) is None

        lines = [
            (r.levelno, r.getMessage()) for r in caplog.records
            if r.name == "app.agents.agent_loop.skills.manager_factory"
        ]
        assert lines == [(logging.WARNING, "skills.unavailable")]

    @pytest.mark.asyncio
    async def test_builds_manager_with_graph_provider(self) -> None:
        from types import SimpleNamespace

        from app.agents.agent_loop.skills.manager_factory import (
            build_runtime_skill_manager,
        )
        fake_manager = MagicMock()
        fake_manager.start = AsyncMock()

        context = SimpleNamespace(
            graph_provider=MagicMock(), org_id="o", user_id="u", user_key="key-u", retrieval_service=MagicMock(),
            user_info={}, agent_skills=None,
        )
        registry = MagicMock()

        with patch(
            "app.agents.agent_loop.skills.manager_factory._build_manager",
            new_callable=AsyncMock,
            return_value=fake_manager,
        ), patch(
            "app.agents.agent_loop.skills.manager_factory.sync_builtin_skills",
            new_callable=AsyncMock,
        ):
            result = await build_runtime_skill_manager(context, registry)
        assert result is fake_manager

    @pytest.mark.asyncio
    async def test_runtime_reads_the_users_own_and_the_agents_shared_skills(self) -> None:
        """CPS SK-1/SK-2: the running user by their graph key and their vetted account id, plus what the agent
        assigns (A-7)."""
        from types import SimpleNamespace

        from app.agents.agent_loop.skills.manager_factory import (
            build_runtime_skill_manager,
        )

        graph = MagicMock()
        graph.get_document = AsyncMock(side_effect=lambda key, *_a, **_k: _USERS.get(key))
        teams = {"key-u": [{"teamId": "ops", "role": "MEMBER"}], "key-owner": [{"teamId": "leads", "role": "OWNER"}]}
        graph.get_user_team_roles = AsyncMock(side_effect=lambda key, _org: teams[key])
        context = SimpleNamespace(
            graph_provider=graph, org_id="o", user_id="u", user_key="key-u", retrieval_service=MagicMock(),
            agent_skills=["team-playbook"],
        )
        with patch(
            "app.agents.agent_loop.skills.manager_factory._build_manager", new_callable=AsyncMock,
        ) as build, patch("app.agents.agent_loop.skills.manager_factory.schedule_builtin_skill_reconcile"):
            await build_runtime_skill_manager(context, MagicMock())
        args, kwargs = build.call_args
        # Stamped by the graph user key, the kind a skill's `createdBy` holds; the account id only matches a
        # skill an earlier run stamped with it, and only once no user holds it as a key.
        assert args[2] == "key-u"
        assert kwargs["visibility"] == SkillVisibility.of(["key-u", "u"], shared=["team-playbook"], teams=["ops"])
        assert kwargs["account_id"] == "u"
        # The run's writes are the model's: it changes no shared skill.
        assert kwargs["run_writes"] is True

    @pytest.mark.asyncio
    async def test_a_key_from_the_request_is_used_only_when_it_is_the_callers_user_in_this_org(self) -> None:
        """The key the route read (on the context or in the details) is checked against its user record: another
        member's key, the caller's own user in another org, or no record at all falls back to the org-scoped
        lookup, which here finds the caller only in another org."""
        from types import SimpleNamespace

        from app.agents.agent_loop.skills.manager_factory import run_user_key

        graph = MagicMock()
        graph.get_document = AsyncMock(side_effect=lambda key, *_a, **_k: _USERS.get(key))
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "key-u-elsewhere", "orgId": "other-org", "userId": "u"})
        for cached, info in (
            ("key-other", {}), ("key-u-elsewhere", {}), ("key-gone", {}),
            ("", {"_key": "key-other", "orgId": "o"}), ("", {"userKey": "key-u-elsewhere", "orgId": "o"}),
        ):
            context = SimpleNamespace(graph_provider=graph, org_id="o", user_id="u", user_key=cached, user_info=info)
            assert await run_user_key(context) is None, (cached, info)
        for cached, info in (("key-u", {}), ("", {"_key": "key-u"}), ("key-u-elsewhere", {"userKey": "key-u"})):
            context = SimpleNamespace(graph_provider=graph, org_id="o", user_id="u", user_key=cached, user_info=info)
            assert await run_user_key(context) == "key-u", (cached, info)
            assert context.user_key == "key-u"

    @pytest.mark.asyncio
    async def test_an_account_id_that_is_someones_key_is_not_an_alias(self) -> None:
        from types import SimpleNamespace

        from app.agents.agent_loop.skills.manager_factory import (
            build_runtime_skill_manager,
        )

        graph = MagicMock()
        graph.get_document = AsyncMock(side_effect=lambda key, *_a, **_k: {**_USERS, "u": {"_key": "u", "orgId": "o"}}.get(key))
        graph.get_user_team_roles = AsyncMock(return_value=[])
        context = SimpleNamespace(
            graph_provider=graph, org_id="o", user_id="u", user_key="key-u", retrieval_service=MagicMock(),
            agent_skills=None,
        )
        with patch(
            "app.agents.agent_loop.skills.manager_factory._build_manager", new_callable=AsyncMock,
        ) as build, patch("app.agents.agent_loop.skills.manager_factory.schedule_builtin_skill_reconcile"):
            await build_runtime_skill_manager(context, MagicMock())
        args, kwargs = build.call_args
        assert args[2] == "key-u"
        assert kwargs["visibility"] == SkillVisibility.of(["key-u"], teams=[])
        assert kwargs["account_id"] is None

    @pytest.mark.asyncio
    async def test_an_unresolved_runner_writes_as_nobody(self) -> None:
        """No graph key, no write identity: the store gets an empty user id and the raw account id is never a viewer."""
        from types import SimpleNamespace

        from app.agents.agent_loop.skills.manager_factory import (
            build_runtime_skill_manager,
        )

        context = SimpleNamespace(
            graph_provider=MagicMock(), org_id="o", user_id="u", user_key="", retrieval_service=MagicMock(),
            agent_skills=None,
        )
        with patch(
            "app.agents.agent_loop.skills.manager_factory.run_user_key", new_callable=AsyncMock, return_value=None,
        ), patch(
            "app.agents.agent_loop.skills.manager_factory._build_manager", new_callable=AsyncMock,
        ) as build, patch("app.agents.agent_loop.skills.manager_factory.schedule_builtin_skill_reconcile"):
            await build_runtime_skill_manager(context, MagicMock())
        args, kwargs = build.call_args
        assert args[2] == ""
        assert kwargs["visibility"] == SkillVisibility.of([], teams=[])
        assert kwargs["account_id"] is None


class TestBuildManagerInternal:
    """Direct tests for ``_build_manager`` — covers lines 159-175."""

    @pytest.mark.asyncio
    async def test_no_extractor_when_transport_is_none(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import _build_manager

        mock_manager = MagicMock()
        mock_manager.start = AsyncMock()

        with patch("app.edition_services.skill_store") as mock_store, \
             patch("app.agents.agent_loop.skills.manager_factory.SemanticSkillIndex"), \
             patch("app.agents.agent_loop.skills.manager_factory.GraphUsageTracker"), \
             patch("app.agents.agent_loop.skills.manager_factory.RubricSkillEvaluator"), \
             patch("app.agents.agent_loop.skills.manager_factory.SkillValidator"), \
             patch("app.agents.agent_loop.skills.manager_factory.LLMSkillExtractor") as mock_extractor_cls, \
             patch("app.agents.agent_loop.skills.manager_factory.SkillManager", return_value=mock_manager), \
             patch("app.agents.agent_loop.skills.manager_factory.build_governor"):
            config = SkillManagerConfig(learning_enabled=True)
            result = await _build_manager(
                MagicMock(), "org", "user", config,
                retrieval_service=MagicMock(),
                extractor_transport=None,
                visibility=SkillVisibility.everyone(),
            )
        mock_extractor_cls.assert_not_called()
        assert result is mock_manager
        mock_manager.start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_extractor_created_when_transport_and_learning_enabled(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import _build_manager

        mock_manager = MagicMock()
        mock_manager.start = AsyncMock()
        mock_transport = MagicMock()

        with patch("app.edition_services.skill_store"), \
             patch("app.agents.agent_loop.skills.manager_factory.SemanticSkillIndex"), \
             patch("app.agents.agent_loop.skills.manager_factory.GraphUsageTracker"), \
             patch("app.agents.agent_loop.skills.manager_factory.RubricSkillEvaluator"), \
             patch("app.agents.agent_loop.skills.manager_factory.SkillValidator"), \
             patch("app.agents.agent_loop.skills.manager_factory.LLMSkillExtractor") as mock_extractor_cls, \
             patch("app.agents.agent_loop.skills.manager_factory.SkillManager", return_value=mock_manager) as mock_sm, \
             patch("app.agents.agent_loop.skills.manager_factory.build_governor"), \
             patch("app.agent_loop_lib.transport.registry.LazyTransport") as mock_lazy:
            config = SkillManagerConfig(learning_enabled=True)
            result = await _build_manager(
                MagicMock(), "org", "user", config,
                retrieval_service=MagicMock(),
                extractor_transport=mock_transport,
                visibility=SkillVisibility.everyone(),
            )
        mock_lazy.assert_called_once_with(mock_transport, "langchain")
        mock_extractor_cls.assert_called_once()
        call_kwargs = mock_sm.call_args[1]
        assert call_kwargs["extractor"] is mock_extractor_cls.return_value

    @pytest.mark.asyncio
    async def test_no_extractor_when_learning_disabled(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import _build_manager

        mock_manager = MagicMock()
        mock_manager.start = AsyncMock()

        with patch("app.edition_services.skill_store"), \
             patch("app.agents.agent_loop.skills.manager_factory.SemanticSkillIndex"), \
             patch("app.agents.agent_loop.skills.manager_factory.GraphUsageTracker"), \
             patch("app.agents.agent_loop.skills.manager_factory.RubricSkillEvaluator"), \
             patch("app.agents.agent_loop.skills.manager_factory.SkillValidator"), \
             patch("app.agents.agent_loop.skills.manager_factory.LLMSkillExtractor") as mock_extractor_cls, \
             patch("app.agents.agent_loop.skills.manager_factory.SkillManager", return_value=mock_manager) as mock_sm, \
             patch("app.agents.agent_loop.skills.manager_factory.build_governor"):
            config = SkillManagerConfig(learning_enabled=False)
            result = await _build_manager(
                MagicMock(), "org", "user", config,
                retrieval_service=MagicMock(),
                extractor_transport=MagicMock(),
                visibility=SkillVisibility.everyone(),
            )
        mock_extractor_cls.assert_not_called()
        call_kwargs = mock_sm.call_args[1]
        assert call_kwargs["extractor"] is None

    @pytest.mark.asyncio
    async def test_visibility_scope_passed_to_store(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import (
            _build_manager,
            _reserved_skill_names,
        )

        mock_manager = MagicMock()
        mock_manager.start = AsyncMock()

        with patch("app.edition_services.skill_store") as mock_store, \
             patch("app.agents.agent_loop.skills.manager_factory.SemanticSkillIndex"), \
             patch("app.agents.agent_loop.skills.manager_factory.GraphUsageTracker"), \
             patch("app.agents.agent_loop.skills.manager_factory.RubricSkillEvaluator"), \
             patch("app.agents.agent_loop.skills.manager_factory.SkillValidator"), \
             patch("app.agents.agent_loop.skills.manager_factory.LLMSkillExtractor"), \
             patch("app.agents.agent_loop.skills.manager_factory.SkillManager", return_value=mock_manager), \
             patch("app.agents.agent_loop.skills.manager_factory.build_governor"):
            gp = MagicMock()
            config = SkillManagerConfig(learning_enabled=False)
            await _build_manager(
                gp, "org", "user", config,
                retrieval_service=MagicMock(),
                extractor_transport=None,
                visibility=SkillVisibility.of(["creator-scope"]),
            )
        args, kwargs = mock_store.call_args
        assert args == (gp, "org", "user")
        assert kwargs == {
            "visibility": SkillVisibility.of(["creator-scope"]), "provenance": None,
            "also_visible": frozenset(), "origins": None, "own_skills": True,
            "is_admin": False, "reserved_names": _reserved_skill_names,
        }

    @pytest.mark.asyncio
    async def test_manager_start_awaited(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import _build_manager

        mock_manager = MagicMock()
        mock_manager.start = AsyncMock()

        with patch("app.edition_services.skill_store"), \
             patch("app.agents.agent_loop.skills.manager_factory.SemanticSkillIndex"), \
             patch("app.agents.agent_loop.skills.manager_factory.GraphUsageTracker"), \
             patch("app.agents.agent_loop.skills.manager_factory.RubricSkillEvaluator"), \
             patch("app.agents.agent_loop.skills.manager_factory.SkillValidator"), \
             patch("app.agents.agent_loop.skills.manager_factory.LLMSkillExtractor"), \
             patch("app.agents.agent_loop.skills.manager_factory.SkillManager", return_value=mock_manager), \
             patch("app.agents.agent_loop.skills.manager_factory.build_governor"):
            config = SkillManagerConfig(learning_enabled=False)
            await _build_manager(
                MagicMock(), "org", "user", config,
                retrieval_service=MagicMock(),
                extractor_transport=None,
                visibility=SkillVisibility.everyone(),
            )
        mock_manager.start.assert_awaited_once()


class TestBuildManagementSkillManager:
    @pytest.mark.asyncio
    async def test_builds_management_manager(self) -> None:
        from app.agents.agent_loop.skills.manager_factory import (
            build_management_skill_manager,
        )
        fake_manager = MagicMock()

        with patch(
            "app.agents.agent_loop.skills.manager_factory._build_manager",
            new_callable=AsyncMock,
            return_value=fake_manager,
        ):
            result = await build_management_skill_manager(
                graph_provider=MagicMock(),
                org_id="o",
                user_id="u",
                retrieval_service=MagicMock(),
            )
        assert result is fake_manager


class TestReservedSkillNames:
    @pytest.mark.asyncio
    async def test_a_pack_that_fails_to_load_still_keeps_its_name(self, tmp_path, monkeypatch) -> None:
        """The packs failing validation must not free their names for a member's skill."""
        import app.agents.agent_loop.skills.manager_factory as mf
        from app.agent_loop_lib.modules.providers.skills.base import (
            SkillNameReservedError,
        )
        from tests.support.skill_stores import skill_store
        from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

        (tmp_path / "broken-pack").mkdir()
        (tmp_path / "broken-pack" / "SKILL.md").write_text("not a skill")
        monkeypatch.setattr(mf, "_BUILTIN_PACKS_ROOT", str(tmp_path))
        monkeypatch.setattr(mf, "_builtin_seeder", None)
        monkeypatch.setattr(mf, "_builtin_seeder_load_failed", False)
        forget = getattr(mf._reserved_skill_names, "cache_clear", lambda: None)  # read once per process
        forget()
        try:
            assert mf.get_builtin_seeder() is None
            assert mf._reserved_skill_names() == frozenset({"broken-pack"})
            member = skill_store(FakeGraphProvider(), "org-1", "user-a", reserved_names=mf._reserved_skill_names)
            md = "---\nname: broken-pack\ndescription: Use when testing\n---\n\nBody.\n"
            with pytest.raises(SkillNameReservedError):
                await member.create_skill("broken-pack", md)
        finally:
            forget()

    @pytest.mark.asyncio
    async def test_no_pack_directory_refuses_every_create(self, tmp_path, monkeypatch) -> None:
        """Without the pack directory the reserved names are unknown: no create, and nothing cached as empty."""
        import app.agents.agent_loop.skills.manager_factory as mf
        from app.agent_loop_lib.core.exceptions import RegistryError
        from tests.support.skill_stores import skill_store
        from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

        monkeypatch.setattr(mf, "_BUILTIN_PACKS_ROOT", str(tmp_path / "missing"))
        mf._reserved_skill_names.cache_clear()
        try:
            member = skill_store(FakeGraphProvider(), "org-1", "user-a", reserved_names=mf._reserved_skill_names)
            md = "---\nname: my-skill\ndescription: Use when testing\n---\n\nBody.\n"
            with pytest.raises(RegistryError, match="unavailable"):
                await member.create_skill("my-skill", md)
            (tmp_path / "missing" / "a-pack").mkdir(parents=True)
            (tmp_path / "missing" / "a-pack" / "SKILL.md").write_text("x")
            await member.create_skill("my-skill", md)
            assert mf._reserved_skill_names() == frozenset({"a-pack"})
        finally:
            mf._reserved_skill_names.cache_clear()
