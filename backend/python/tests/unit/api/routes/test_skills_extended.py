"""Extended tests for app.api.routes.skills — covers lines 207-641."""

import json
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import (
    SkillConflictError,
    SkillPermissionError,
    SkillReferentialUsage,
)
from app.agent_loop_lib.modules.providers.skills.validator import SkillFormatError
from app.agents.agent_loop.skills.graph_store import collect_referential_usage
from app.agents.agent_loop.skills.graph_store import edge_source_key as _edge_source_key
from app.api.routes.skills import (
    DeprecateRequest,
    FinalizeImportRequest,
    NpmImportRequest,
    PatchBodyRequest,
    ResourceWriteRequest,
    RollbackRequest,
    SkillWriteRequest,
    UrlImportRequest,
    _get_user_context,
    _get_user_key,
    _handle_format_error,
    _handle_registry_error,
    _require_skills_enabled,
)
from tests.support.bound_org import another_request, bind_test_org

MODULE = "app.api.routes.skills"


async def _check_usage(name: str, org_id: str, graph_provider) -> dict:
    """The org-wide collector `GraphSkillStore.get_referential_usage` narrows to its caller."""
    usage = await collect_referential_usage(graph_provider, org_id, name, skill={})
    return {"usedByAgents": usage.used_by_agents, "requiredBySkills": usage.required_by_skills}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mock_metadata():
    m = MagicMock()
    m.name = "test-skill"
    m.description = "A test skill"
    m.version = "1.0.0"
    m.category = "general"
    m.subcategory = None
    m.tags = ["test"]
    m.status.value = "active"
    m.source.value = "manual"
    m.license = None
    m.compatibility = None
    m.allowed_tools = None
    m.related = []
    m.requires = []
    m.concepts = []
    m.deprecated_reason = None
    m.replaced_by = None
    m.created_at = "2024-01-01"
    m.updated_at = "2024-01-01"
    m.pack_name = None
    m.pack_version = None
    return m


def _caller_ctx(**extra: object) -> dict:
    """What `_build_manager` adds: a store that sees no shared skill, and the caller's ids and teams."""
    store = MagicMock()
    store.sharing = AsyncMock(return_value=None)
    store.sharings = AsyncMock(return_value={})
    store.label = AsyncMock(return_value=None)
    store.file_warnings = AsyncMock(return_value={})
    store.labels = AsyncMock(return_value={})
    store.get_provenance = AsyncMock(return_value=None)
    return {"store": store, "teams": {}, "userKey": "uk1", "userId": "u1", **extra}


def _mock_skill():
    skill = MagicMock()
    skill.metadata = _mock_metadata()
    skill.body = "# Test body"
    skill.resources = {}
    return skill


def _mock_version_entry(version="1.0.0"):
    v = MagicMock()
    v.version = version
    v.updated_by = "user1"
    v.created_at = "2024-01-01"
    v.summary = "initial"
    return v


def _mock_request():
    req = MagicMock()
    container = MagicMock()
    container.logger.return_value = MagicMock()
    retrieval_svc = AsyncMock()
    container.retrieval_service = AsyncMock(return_value=retrieval_svc)
    graph_provider = AsyncMock()
    container.graph_provider = AsyncMock(return_value=graph_provider)
    req.app.container = container
    req.state.user = {"userId": "u1", "orgId": "o1", "email": "test@example.com"}
    return req


def _mock_manager_and_ctx():
    manager = AsyncMock()
    # `catalog_snapshot` is a SYNC read model on the real `SkillManager` (see
    # `sync_builtin_skills`, called from `list_skills`); left as a bare
    # AsyncMock attribute it would return a coroutine instead of a list.
    manager.catalog_snapshot = MagicMock(return_value=[])
    ctx = {
        "retrieval_service": AsyncMock(),
        "graph_provider": AsyncMock(),
        "logger": MagicMock(),
        "userId": "u1",
        "orgId": "o1",
        "email": "test@example.com",
        "domain": "example.com",
        "userKey": "uk1",
        **_caller_ctx(),
    }
    return manager, ctx


# ============================================================================
# _get_user_context
# ============================================================================

class TestGetUserContext:
    def test_success(self):
        req = _mock_request()
        ctx = _get_user_context(req)
        assert ctx["userId"] == "u1"
        assert ctx["orgId"] == "o1"

    def test_missing_user_id_raises_401(self):
        req = _mock_request()
        req.state.user = {"orgId": "o1"}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(req)
        assert exc.value.status_code == 401

    def test_missing_org_id_raises_401(self):
        req = _mock_request()
        req.state.user = {"userId": "u1"}
        with another_request(None), pytest.raises(HTTPException) as exc:
            _get_user_context(req)
        assert exc.value.status_code == 401

    def test_no_user_attr_raises_401(self):
        req = _mock_request()
        req.state.user = {}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(req)
        assert exc.value.status_code == 401


# ============================================================================
# _get_user_key
# ============================================================================

class TestGetUserKey:
    @pytest.mark.asyncio
    async def test_success(self):
        gp = AsyncMock()
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "name": "Test"})
        logger = MagicMock()
        result = await _get_user_key("u1", gp, logger)
        assert result == "uk1"

    @pytest.mark.asyncio
    async def test_user_not_found_raises_404(self):
        gp = AsyncMock()
        gp.get_user_by_user_id = AsyncMock(return_value=None)
        logger = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await _get_user_key("u1", gp, logger)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_user_not_dict_raises_404(self):
        gp = AsyncMock()
        gp.get_user_by_user_id = AsyncMock(return_value="not-a-dict")
        logger = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await _get_user_key("u1", gp, logger)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_a_failed_user_read_is_503(self) -> None:
        gp = AsyncMock()
        gp.get_user_by_user_id = AsyncMock(side_effect=RuntimeError("db down"))
        logger = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await _get_user_key("u1", gp, logger)
        assert exc.value.status_code == 503
        gp.get_user_by_user_id.assert_awaited_once_with("u1", raise_on_error=True)


# ============================================================================
# _edge_source_key
# ============================================================================

class TestEdgeSourceKey:
    def test_from_id_present(self):
        assert _edge_source_key({"from_id": "agent123"}) == "agent123"

    def test_arango_from_field(self):
        assert _edge_source_key({"_from": "agentInstances/agent123"}) == "agent123"

    def test_neither_field_returns_empty(self):
        assert _edge_source_key({}) == ""

    def test_from_id_takes_precedence(self):
        assert _edge_source_key({"from_id": "neo4j-key", "_from": "col/arango-key"}) == "neo4j-key"

    def test_arango_from_no_slash(self):
        assert _edge_source_key({"_from": "barekey"}) == "barekey"


# ============================================================================
# _handle_registry_error / _handle_format_error
# ============================================================================

class TestHandleErrors:
    def test_registry_not_found(self):
        exc = _handle_registry_error(RegistryError("skill 'foo' not found"))
        assert exc.status_code == 404

    def test_registry_conflict(self):
        exc = _handle_registry_error(RegistryError("skill already exists"))
        assert exc.status_code == 409

    def test_format_error(self):
        exc = _handle_format_error(SkillFormatError("bad format"))
        assert exc.status_code == 400


# ============================================================================
# _require_skills_enabled
# ============================================================================

class TestRequireSkillsEnabled:
    """Router-level `Depends(_require_skills_enabled)` — every Skills
    endpoint is gated on this (see `router = APIRouter(dependencies=...)`
    in `app.api.routes.skills`), mirroring `mcp_servers.py`'s
    `_require_mcp_enabled`."""

    def _request_with_config_service(self, config_service) -> MagicMock:
        req = MagicMock()
        req.app.container.config_service = MagicMock(return_value=config_service)
        return req

    @pytest.mark.asyncio
    async def test_raises_403_when_the_platform_flag_is_disabled(self) -> None:
        req = self._request_with_config_service(MagicMock())
        with patch(f"{MODULE}.is_skills_enabled", new_callable=AsyncMock, return_value=False):
            with pytest.raises(HTTPException) as exc:
                await _require_skills_enabled(req)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_passes_through_when_the_platform_flag_is_enabled(self) -> None:
        req = self._request_with_config_service(MagicMock())
        with patch(f"{MODULE}.is_skills_enabled", new_callable=AsyncMock, return_value=True):
            await _require_skills_enabled(req)  # must not raise

    @pytest.mark.asyncio
    async def test_reads_config_service_from_the_request_container(self) -> None:
        config_service = MagicMock(name="config_service")
        req = self._request_with_config_service(config_service)
        with patch(f"{MODULE}.is_skills_enabled", new_callable=AsyncMock, return_value=True) as mock_enabled:
            await _require_skills_enabled(req)
        mock_enabled.assert_awaited_once_with(config_service)


# ============================================================================
# list_skills
# ============================================================================

class TestListSkills:
    """`list_skills` is the one management route that also calls
    `sync_builtin_skills` (see `app.api.routes.skills.list_skills`) — that
    seeding path has its own dedicated tests against a real
    `BuiltinSkillSeeder`/`GraphSkillStore`, so here it's patched to a no-op
    to keep these tests focused on the route's own request/response
    handling."""

    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        metadata = _mock_metadata()
        manager.list_skills = AsyncMock(return_value=[metadata])

        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}.sync_builtin_skills", new_callable=AsyncMock),
        ):
            from app.api.routes.skills import list_skills
            resp = await list_skills(req)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_with_filters(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.list_skills = AsyncMock(return_value=[])

        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}.sync_builtin_skills", new_callable=AsyncMock),
        ):
            from app.api.routes.skills import list_skills
            resp = await list_skills(req, category="general", tag="test", q="search")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_calls_sync_builtin_skills_for_a_fresh_org(self):
        """A brand-new org's first `GET /api/v1/skills` must see builtin
        skills without waiting for its first chat turn — see the
        `builtin-seed-on-list` implementation note in
        `app.api.routes.skills.list_skills`."""
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.list_skills = AsyncMock(return_value=[])
        sync_mock = AsyncMock()

        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}.sync_builtin_skills", sync_mock),
        ):
            from app.api.routes.skills import list_skills
            await list_skills(req)

        sync_mock.assert_awaited_once_with(ctx["graph_provider"], ctx["orgId"], manager)


# ============================================================================
# get_categories
# ============================================================================

class TestGetCategories:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.get_categories = AsyncMock(return_value=["general"])
        manager.get_tags = AsyncMock(return_value=["test"])

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_categories
            resp = await get_categories(req)
        assert resp.status_code == 200
        body = resp.body.decode()
        assert "general" in body
        assert "test" in body


# ============================================================================
# search_skills
# ============================================================================

class TestSearchSkills:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        match = MagicMock()
        match.skill = _mock_metadata()
        match.relevance = 0.9
        match.match_reason = "name"
        manager.search = AsyncMock(return_value=[match])

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import search_skills
            resp = await search_skills(req, q="test")
        assert resp.status_code == 200


# ============================================================================
# get_skill
# ============================================================================

class TestGetSkill:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.get_skill = AsyncMock(return_value=_mock_skill())

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_skill
            resp = await get_skill(req, "test-skill")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_not_found(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.get_skill = AsyncMock(side_effect=RegistryError("skill 'x' not found"))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_skill
            with pytest.raises(HTTPException) as exc:
                await get_skill(req, "x")
            assert exc.value.status_code == 404


# ============================================================================
# export_skill
# ============================================================================

class TestExportSkill:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.get_skill = AsyncMock(return_value=_mock_skill())

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.render_shared_skill_md", return_value="---\nname: test\n---\nbody"):
            from app.api.routes.skills import export_skill
            resp = await export_skill(req, "test-skill")
        assert resp.status_code == 200
        assert resp.media_type == "text/markdown"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["cache-control"] == "private, no-store"

    @pytest.mark.asyncio
    async def test_not_found(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.get_skill = AsyncMock(side_effect=RegistryError("not found"))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import export_skill
            with pytest.raises(HTTPException) as exc:
                await export_skill(req, "x")
            assert exc.value.status_code == 404


# ============================================================================
# create_skill
# ============================================================================

class TestCreateSkill:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.create = AsyncMock(return_value=_mock_metadata())
        payload = SkillWriteRequest(name="new-skill", description="desc", body="body")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}._build_content", return_value="---\nname: new-skill\n---\nbody"):
            from app.api.routes.skills import create_skill
            resp = await create_skill(req, payload)
        assert resp.status_code == 201

    @pytest.mark.asyncio
    async def test_missing_name_raises_400(self):
        req = _mock_request()
        payload = SkillWriteRequest(name="", description="desc", body="body")

        from app.api.routes.skills import create_skill
        with pytest.raises(HTTPException) as exc:
            await create_skill(req, payload)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_whitespace_name_raises_400(self):
        req = _mock_request()
        payload = SkillWriteRequest(name="   ", description="desc", body="body")

        from app.api.routes.skills import create_skill
        with pytest.raises(HTTPException) as exc:
            await create_skill(req, payload)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_registry_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.create = AsyncMock(side_effect=RegistryError("already exists"))
        payload = SkillWriteRequest(name="dup", description="desc", body="body")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}._build_content", return_value="content"):
            from app.api.routes.skills import create_skill
            with pytest.raises(HTTPException) as exc:
                await create_skill(req, payload)
            assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_format_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.create = AsyncMock(side_effect=SkillFormatError("bad yaml"))
        payload = SkillWriteRequest(name="bad", description="desc", body="body")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}._build_content", return_value="content"):
            from app.api.routes.skills import create_skill
            with pytest.raises(HTTPException) as exc:
                await create_skill(req, payload)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_reserved_builtin_name_raises_409_before_touching_the_manager(self):
        """A user must not be able to create a custom skill named `pdf`
        before builtins are seeded — the seeder's `_is_unmodified` check
        would then treat the real builtin as "has org edits" and never
        seed it (see `_reject_if_builtin_name`)."""
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        payload = SkillWriteRequest(name="pdf", description="desc", body="body")
        seeder = MagicMock(pack_versions={"pdf": "1.0.0", "office-utils": "1.0.0"})

        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}.get_builtin_seeder", return_value=seeder),
        ):
            from app.api.routes.skills import create_skill
            with pytest.raises(HTTPException) as exc:
                await create_skill(req, payload)
        assert exc.value.status_code == 409
        manager.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_reserved_name_is_unaffected_by_the_builtin_check(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.create = AsyncMock(return_value=_mock_metadata())
        payload = SkillWriteRequest(name="my-custom-skill", description="desc", body="body")
        seeder = MagicMock(pack_versions={"pdf": "1.0.0"})

        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}._build_content", return_value="content"),
            patch(f"{MODULE}.get_builtin_seeder", return_value=seeder),
        ):
            from app.api.routes.skills import create_skill
            resp = await create_skill(req, payload)
        assert resp.status_code == 201


# ============================================================================
# update_skill
# ============================================================================

class TestUpdateSkill:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.update = AsyncMock(return_value=_mock_metadata())
        payload = SkillWriteRequest(description="updated", body="new body")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}._build_content", return_value="content"):
            from app.api.routes.skills import update_skill
            resp = await update_skill(req, "test-skill", payload)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_registry_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.update = AsyncMock(side_effect=RegistryError("not found"))
        payload = SkillWriteRequest(description="x", body="y")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}._build_content", return_value="content"):
            from app.api.routes.skills import update_skill
            with pytest.raises(HTTPException) as exc:
                await update_skill(req, "x", payload)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_format_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.update = AsyncMock(side_effect=SkillFormatError("invalid"))
        payload = SkillWriteRequest(description="x", body="y")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}._build_content", return_value="content"):
            from app.api.routes.skills import update_skill
            with pytest.raises(HTTPException) as exc:
                await update_skill(req, "x", payload)
            assert exc.value.status_code == 400


# ============================================================================
# patch_skill_body
# ============================================================================

class TestPatchSkillBody:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.patch = AsyncMock(return_value=True)
        payload = PatchBodyRequest(old_string="old", new_string="new")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import patch_skill_body
            resp = await patch_skill_body(req, "test-skill", payload)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_patch_fails_raises_400(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.patch = AsyncMock(return_value=False)
        payload = PatchBodyRequest(old_string="missing", new_string="new")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import patch_skill_body
            with pytest.raises(HTTPException) as exc:
                await patch_skill_body(req, "test-skill", payload)
            assert exc.value.status_code == 400


# ============================================================================
# deprecate_skill
# ============================================================================

class TestDeprecateSkill:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.deprecate = AsyncMock(return_value=True)
        payload = DeprecateRequest(reason="outdated", replaced_by="new-skill")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import deprecate_skill
            resp = await deprecate_skill(req, "old-skill", payload)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_not_found(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.deprecate = AsyncMock(return_value=False)
        payload = DeprecateRequest(reason="gone")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import deprecate_skill
            with pytest.raises(HTTPException) as exc:
                await deprecate_skill(req, "missing", payload)
            assert exc.value.status_code == 404


# ============================================================================
# collect_referential_usage (what the store narrows)
# ============================================================================

class TestCheckUsage:
    @pytest.mark.asyncio
    async def test_no_usage(self):
        gp = AsyncMock()
        gp.get_edges_to_node = AsyncMock(return_value=[])

        usage = await _check_usage("my-skill", "o1", gp)
        assert usage["usedByAgents"] == []
        assert usage["requiredBySkills"] == []

    @pytest.mark.asyncio
    async def test_agent_usage(self):
        gp = AsyncMock()
        gp.get_edges_to_node = AsyncMock(side_effect=[
            [{"from_id": "agent1"}],
            [],
        ])
        gp.get_document = AsyncMock(return_value={"name": "My Agent"})

        usage = await _check_usage("my-skill", "o1", gp)
        assert len(usage["usedByAgents"]) == 1
        assert usage["usedByAgents"][0]["id"] == "agent1"
        assert usage["usedByAgents"][0]["name"] == "My Agent"

    @pytest.mark.asyncio
    async def test_skill_dependency(self):
        gp = AsyncMock()
        gp.get_edges_to_node = AsyncMock(side_effect=[
            [],
            [{"from_id": "o1_other-skill", "type": "requires"}],
        ])

        usage = await _check_usage("my-skill", "o1", gp)
        assert "other-skill" in usage["requiredBySkills"]

    @pytest.mark.asyncio
    async def test_edge_with_empty_source_key_skipped(self):
        gp = AsyncMock()
        gp.get_edges_to_node = AsyncMock(side_effect=[
            [{}],
            [],
        ])

        usage = await _check_usage("my-skill", "o1", gp)
        assert usage["usedByAgents"] == []

    @pytest.mark.asyncio
    async def test_agent_doc_none_skipped(self):
        gp = AsyncMock()
        gp.get_edges_to_node = AsyncMock(side_effect=[
            [{"from_id": "agent1"}],
            [],
        ])
        gp.get_document = AsyncMock(return_value=None)

        usage = await _check_usage("my-skill", "o1", gp)
        assert usage["usedByAgents"] == []

    @pytest.mark.asyncio
    async def test_relation_non_requires_type_ignored(self):
        gp = AsyncMock()
        gp.get_edges_to_node = AsyncMock(side_effect=[
            [],
            [{"from_id": "o1_other", "type": "related"}],
        ])

        usage = await _check_usage("my-skill", "o1", gp)
        assert usage["requiredBySkills"] == []


# ============================================================================
# get_skill_usage
# ============================================================================

class TestGetSkillUsage:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()

        manager.get_referential_usage = AsyncMock(return_value=SkillReferentialUsage(other_agent_count=2))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_skill_usage
            resp = await get_skill_usage(req, "test-skill")
        assert resp.status_code == 200
        assert json.loads(resp.body) == {
            "usedByAgents": [], "requiredBySkills": [], "otherAgentCount": 2, "otherSkillCount": 0,
        }
        manager.get_skill.assert_awaited_once_with("test-skill")


# ============================================================================
# delete_skill
# ============================================================================

class TestDeleteSkill:
    @pytest.mark.asyncio
    async def test_simple_delete_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.delete = AsyncMock(return_value=True)

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import delete_skill
            resp = await delete_skill(req, "test-skill")
        assert resp.status_code == 200
        manager.delete.assert_awaited_once_with("test-skill", detach=False)

    @pytest.mark.asyncio
    async def test_required_by_skills_blocks_409(self):
        from app.agent_loop_lib.modules.providers.skills.base import SkillInUseError
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.delete = AsyncMock(side_effect=SkillInUseError(
            "base-skill", used_by_agents=[], required_by_skills=["dep-skill"],
        ))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import delete_skill
            with pytest.raises(HTTPException) as exc:
                await delete_skill(req, "base-skill")
            assert exc.value.status_code == 409
            assert "required by" in str(exc.value.detail["message"])

    @pytest.mark.asyncio
    async def test_used_by_agents_without_detach_blocks_409(self):
        from app.agent_loop_lib.modules.providers.skills.base import SkillInUseError
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.delete = AsyncMock(side_effect=SkillInUseError(
            "used-skill",
            used_by_agents=[{"id": "a1", "name": "Agent1"}],
            required_by_skills=[],
        ))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import delete_skill
            with pytest.raises(HTTPException) as exc:
                await delete_skill(req, "used-skill", detach=False)
            assert exc.value.status_code == 409
            assert "assigned to" in str(exc.value.detail["message"])

    @pytest.mark.asyncio
    async def test_used_by_agents_with_detach_succeeds(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.delete = AsyncMock(return_value=True)

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import delete_skill
            resp = await delete_skill(req, "used-skill", detach=True)
        assert resp.status_code == 200
        manager.delete.assert_awaited_once_with("used-skill", detach=True)

    @pytest.mark.asyncio
    async def test_delete_not_found_raises_404(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.delete = AsyncMock(return_value=False)

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import delete_skill
            with pytest.raises(HTTPException) as exc:
                await delete_skill(req, "ghost")
            assert exc.value.status_code == 404


# ============================================================================
# list_versions
# ============================================================================

class TestListVersions:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.list_versions = AsyncMock(return_value=[_mock_version_entry()])
        # Found when the route checks the caller may see it; gone by the time it reads the current version.
        manager.get_skill = AsyncMock(side_effect=[_mock_skill(), RegistryError("not visible")])

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import list_versions
            resp = await list_versions(req, "test-skill")
        assert resp.status_code == 200
        [entry] = json.loads(resp.body)["versions"]
        assert entry["version"] == "1.0.0" and entry["current"] is False

    @pytest.mark.asyncio
    async def test_registry_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.list_versions = AsyncMock(side_effect=RegistryError("not found"))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import list_versions
            with pytest.raises(HTTPException) as exc:
                await list_versions(req, "x")
            assert exc.value.status_code == 404


# ============================================================================
# get_version
# ============================================================================

class TestGetVersion:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.get_version = AsyncMock(return_value=_mock_skill())

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_version
            resp = await get_version(req, "test-skill", "1.0.0")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_version_none_raises_404(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.get_version = AsyncMock(return_value=None)

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_version
            with pytest.raises(HTTPException) as exc:
                await get_version(req, "test-skill", "9.9.9")
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_registry_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.get_version = AsyncMock(side_effect=RegistryError("not found"))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_version
            with pytest.raises(HTTPException) as exc:
                await get_version(req, "x", "1.0.0")
            assert exc.value.status_code == 404


# ============================================================================
# rollback_skill
# ============================================================================

class TestRollbackSkill:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.rollback = AsyncMock(return_value=_mock_metadata())
        payload = RollbackRequest(version="1.0.0")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import rollback_skill
            resp = await rollback_skill(req, "test-skill", payload)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_registry_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.rollback = AsyncMock(side_effect=RegistryError("not found"))
        payload = RollbackRequest(version="0.0.1")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import rollback_skill
            with pytest.raises(HTTPException) as exc:
                await rollback_skill(req, "x", payload)
            assert exc.value.status_code == 404


# ============================================================================
# get_resource / write_resource / remove_resource
# ============================================================================

class TestResourceRoutes:
    @pytest.mark.asyncio
    async def test_get_resource_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.load_resource = AsyncMock(return_value="resource content")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_resource
            resp = await get_resource(req, "test-skill", path="data.json")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_get_resource_registry_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.load_resource = AsyncMock(side_effect=RegistryError("not found"))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_resource
            with pytest.raises(HTTPException) as exc:
                await get_resource(req, "x", path="data.json")
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_write_resource_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.write_resource = AsyncMock(return_value=True)
        payload = ResourceWriteRequest(path="data.json", content='{"key": "value"}')

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import write_resource
            resp = await write_resource(req, "test-skill", payload)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_write_resource_not_found(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.write_resource = AsyncMock(return_value=False)
        payload = ResourceWriteRequest(path="data.json", content="x")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import write_resource
            with pytest.raises(HTTPException) as exc:
                await write_resource(req, "ghost", payload)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_remove_resource_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.remove_resource = AsyncMock(return_value=True)

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import remove_resource
            resp = await remove_resource(req, "test-skill", path="data.json")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_remove_resource_not_found(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.remove_resource = AsyncMock(return_value=False)

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import remove_resource
            with pytest.raises(HTTPException) as exc:
                await remove_resource(req, "x", path="missing.json")
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_get_binary_resource_is_a_download(self) -> None:
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.load_resource = AsyncMock(return_value=b"PK\x03\x04\xff")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_resource
            resp = await get_resource(req, "test-skill", path="assets/deck.pptx")
        assert resp.body == b"PK\x03\x04\xff"
        assert resp.media_type == "application/octet-stream"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["content-disposition"] == 'attachment; filename="deck.pptx"'

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (SkillPermissionError("x"), 403),
            (RegistryError("Skill 'x' not found"), 404),
            (SkillConflictError("changed meanwhile", current_updated_at=2, current_version="1.0.1"), 409),
            (SkillFormatError("bad path"), 400),
        ],
    )
    async def test_write_routes_map_store_errors(self, error: Exception, status: int) -> None:
        from app.api.routes.skills import upload_resource, write_resource

        for call in (
            lambda req: write_resource(req, "x", ResourceWriteRequest(path="a.md", content="x")),
            lambda req: upload_resource(req, "x", path="a.md", file=_upload(b"x")),
        ):
            req = _mock_request()
            manager, ctx = _mock_manager_and_ctx()
            manager.write_resource = AsyncMock(side_effect=error)
            with (
                patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
                patch(f"{MODULE}._reject_if_builtin_skill", new_callable=AsyncMock),
            ):
                with pytest.raises(HTTPException) as exc:
                    await call(req)
            assert exc.value.status_code == status

    @pytest.mark.asyncio
    async def test_upload_stores_utf8_as_text_and_refuses_binary_without_a_policy(self) -> None:
        from app.api.routes.skills import upload_resource

        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.write_resource = AsyncMock(return_value=True)
        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}._reject_if_builtin_skill", new_callable=AsyncMock),
            patch("app.services.skills.binary_resources.binary_resource_policy", return_value=None),
        ):
            resp = await upload_resource(req, "x", path="notes.md", file=_upload("héllo".encode()))
            assert resp.status_code == 200
            manager.write_resource.assert_awaited_once_with("x", "notes.md", "héllo")
            with pytest.raises(HTTPException) as exc:
                await upload_resource(req, "x", path="assets/deck.pptx", file=_upload(b"\xff\xfe"))
        assert exc.value.status_code == 415


def _upload(data: bytes) -> MagicMock:
    file = MagicMock()
    file.read = AsyncMock(return_value=data)
    return file


class TestSkillFilesUnavailable:
    """Storage that can't store or read skill files answers 503 on every skill route (`_SkillRoute`)."""

    def test_every_skill_route_answers_503(self) -> None:
        from fastapi import APIRouter, FastAPI
        from fastapi.testclient import TestClient

        from app.agents.agent_loop.skills.resource_blobs import (
            SkillResourcesUnavailable,
        )
        from app.api.routes.skills import SKILL_FILES_UNAVAILABLE, _SkillRoute, router

        assert router.route_class is _SkillRoute
        probe = APIRouter(route_class=_SkillRoute)

        @probe.get("/down")
        async def down() -> None:
            raise SkillResourcesUnavailable("a skill file could not be read from storage")

        @probe.get("/up")
        async def up() -> dict[str, str]:
            return {"status": "ok"}

        app = FastAPI()
        app.include_router(probe)
        client = TestClient(app)
        resp = client.get("/down")
        assert resp.status_code == 503
        assert resp.json() == {"detail": SKILL_FILES_UNAVAILABLE}
        assert client.get("/up").json() == {"status": "ok"}

    def test_a_skill_the_graph_cannot_read_answers_503(self) -> None:
        from fastapi import APIRouter, FastAPI
        from fastapi.testclient import TestClient

        from app.agents.agent_loop.skills.graph_store import SkillGraphUnreadable
        from app.api.routes.skills import _SkillRoute

        probe = APIRouter(route_class=_SkillRoute)

        @probe.get("/down")
        async def down() -> None:
            raise SkillGraphUnreadable("Skill 'x' could not be read")

        app = FastAPI()
        app.include_router(probe)
        resp = TestClient(app).get("/down")
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "5"


# ============================================================================
# Candidates
# ============================================================================

class TestCandidateRoutes:
    @pytest.mark.asyncio
    async def test_get_pending_candidates(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        candidate = MagicMock()
        candidate.model_dump.return_value = {"id": "c1", "status": "pending"}
        candidate.proposed_by = "uk1"
        manager.get_pending_candidates = AsyncMock(return_value=[candidate])

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import get_pending_candidates
            resp = await get_pending_candidates(req)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_approve_candidate_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        # UI-B4: the caller is the person the candidate was learned for, so they decide it.
        manager.find_candidate = AsyncMock(return_value=MagicMock(proposed_by="uk1"))
        manager.approve_candidate = AsyncMock(return_value=_mock_metadata())

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import approve_candidate
            resp = await approve_candidate(req, "c1")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_approve_candidate_registry_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        # UI-B4: the caller is the person the candidate was learned for, so they decide it.
        manager.find_candidate = AsyncMock(return_value=MagicMock(proposed_by="uk1"))
        manager.approve_candidate = AsyncMock(side_effect=RegistryError("not found"))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import approve_candidate
            with pytest.raises(HTTPException) as exc:
                await approve_candidate(req, "c1")
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_reject_candidate(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        # UI-B4: the caller is the person the candidate was learned for, so they decide it.
        manager.find_candidate = AsyncMock(return_value=MagicMock(proposed_by="uk1"))
        manager.reject_candidate = AsyncMock()

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import reject_candidate
            resp = await reject_candidate(req, "c1")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_reject_unknown_or_foreign_candidate_is_404(self) -> None:
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        # The org's lookup finds no such pending candidate (unknown, or another org's): the decider check answers 404
        # before anyone's role is asked.
        manager.find_candidate = AsyncMock(return_value=None)
        manager.reject_candidate = AsyncMock(side_effect=RegistryError("Candidate 'c1' not found"))

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import reject_candidate
            with pytest.raises(HTTPException) as exc:
                await reject_candidate(req, "c1")
        assert exc.value.status_code == 404


# ============================================================================
# Import routes
# ============================================================================

class TestImportRoutes:
    @pytest.mark.asyncio
    async def test_preview_npm_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        mock_preview = MagicMock()
        mock_preview.name = "pkg"
        mock_preview.description = "desc"
        mock_preview.version = "1.0.0"
        mock_preview.content = "---\nname: pkg\n---\nbody"
        mock_preview.resources = {}
        mock_preview.warnings = []
        mock_preview.skipped_binary_resources = []
        mock_preview.refused = {}
        mock_preview.file_warnings = {}
        mock_preview.digest = "sha256:" + "0" * 64
        mock_preview.source_label = "npm:pkg"

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.parse_npm_command", return_value=MagicMock()), \
             patch(f"{MODULE}.SkillPackageImporter") as MockImporter:
            MockImporter.return_value.preview_npm = AsyncMock(return_value=mock_preview)
            payload = NpmImportRequest(command_or_name="@scope/pkg")
            from app.api.routes.skills import preview_npm_import
            resp = await preview_npm_import(req, payload)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_preview_npm_parse_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()

        from app.services.skills.npm_command_parser import NpmCommandParseError
        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.parse_npm_command", side_effect=NpmCommandParseError("bad command")):
            payload = NpmImportRequest(command_or_name="???")
            from app.api.routes.skills import preview_npm_import
            with pytest.raises(HTTPException) as exc:
                await preview_npm_import(req, payload)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_preview_npm_import_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()

        from app.services.skills.package_importer import PackageImportError
        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.parse_npm_command", return_value=MagicMock()), \
             patch(f"{MODULE}.SkillPackageImporter") as MockImporter:
            MockImporter.return_value.preview_npm = AsyncMock(side_effect=PackageImportError("fetch failed"))
            payload = NpmImportRequest(command_or_name="@scope/pkg")
            from app.api.routes.skills import preview_npm_import
            with pytest.raises(HTTPException) as exc:
                await preview_npm_import(req, payload)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_preview_npm_url_spec_forwards_skill_filter(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        mock_preview = MagicMock()
        mock_preview.name = "pptx"
        mock_preview.description = "d"
        mock_preview.version = "1.0.0"
        mock_preview.content = "c"
        mock_preview.resources = {}
        mock_preview.warnings = []
        mock_preview.skipped_binary_resources = []
        mock_preview.refused = {}
        mock_preview.file_warnings = {}
        mock_preview.digest = "sha256:" + "0" * 64
        mock_preview.source_label = "url"

        from app.services.skills.npm_command_parser import UrlSpec
        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.parse_npm_command", return_value=UrlSpec(
                 url="https://github.com/anthropics/skills", skill_filter="pptx",
             )), \
             patch(f"{MODULE}.SkillPackageImporter") as MockImporter:
            MockImporter.return_value.preview_url = AsyncMock(return_value=mock_preview)
            payload = NpmImportRequest(command_or_name="npx skills add anthropics/skills --skill pptx")
            from app.api.routes.skills import preview_npm_import
            resp = await preview_npm_import(req, payload)
        assert resp.status_code == 200
        MockImporter.return_value.preview_url.assert_awaited_once_with(
            "https://github.com/anthropics/skills", skill_filter="pptx",
        )

    @pytest.mark.asyncio
    async def test_preview_npm_catalog_spec_uses_catalog_importer(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        mock_preview = MagicMock()
        mock_preview.name = "frontend-slides"
        mock_preview.description = "d"
        mock_preview.version = "1.0.0"
        mock_preview.content = "c"
        mock_preview.resources = {}
        mock_preview.warnings = []
        mock_preview.skipped_binary_resources = []
        mock_preview.refused = {}
        mock_preview.file_warnings = {}
        mock_preview.digest = "sha256:" + "0" * 64
        mock_preview.source_label = "catalog"

        from app.services.skills.npm_command_parser import CatalogSpec
        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.parse_npm_command", return_value=CatalogSpec(
                 slug="zarazhangrui-frontend-slides",
             )), \
             patch(f"{MODULE}.SkillPackageImporter") as MockImporter:
            MockImporter.return_value.preview_catalog_slug = AsyncMock(return_value=mock_preview)
            payload = NpmImportRequest(command_or_name="npx --yes https://example.com/cli.tgz add zarazhangrui-frontend-slides")
            from app.api.routes.skills import preview_npm_import
            resp = await preview_npm_import(req, payload)
        assert resp.status_code == 200
        MockImporter.return_value.preview_catalog_slug.assert_awaited_once_with(
            "zarazhangrui-frontend-slides", skill_filter=None,
        )

    @pytest.mark.asyncio
    async def test_preview_url_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        mock_preview = MagicMock()
        mock_preview.name = "url-skill"
        mock_preview.description = "desc"
        mock_preview.version = "1.0.0"
        mock_preview.content = "content"
        mock_preview.resources = {}
        mock_preview.warnings = []
        mock_preview.skipped_binary_resources = []
        mock_preview.refused = {}
        mock_preview.file_warnings = {}
        mock_preview.digest = "sha256:" + "0" * 64
        mock_preview.source_label = "url"

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.SkillPackageImporter") as MockImporter:
            MockImporter.return_value.preview_url = AsyncMock(return_value=mock_preview)
            payload = UrlImportRequest(url="https://example.com/skill.md")
            from app.api.routes.skills import preview_url_import
            resp = await preview_url_import(req, payload)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_preview_url_import_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()

        from app.services.skills.package_importer import PackageImportError
        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.SkillPackageImporter") as MockImporter:
            MockImporter.return_value.preview_url = AsyncMock(side_effect=PackageImportError("fail"))
            payload = UrlImportRequest(url="https://bad.com")
            from app.api.routes.skills import preview_url_import
            with pytest.raises(HTTPException) as exc:
                await preview_url_import(req, payload)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_preview_upload_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        mock_preview = MagicMock()
        mock_preview.name = "upload-skill"
        mock_preview.description = "desc"
        mock_preview.version = "1.0.0"
        mock_preview.content = "content"
        mock_preview.resources = {}
        mock_preview.warnings = []
        mock_preview.skipped_binary_resources = []
        mock_preview.refused = {}
        mock_preview.file_warnings = {}
        mock_preview.digest = "sha256:" + "0" * 64
        mock_preview.source_label = "upload"

        mock_file = MagicMock()
        mock_file.filename = "skill.zip"
        mock_file.read = AsyncMock(return_value=b"zipdata")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.SkillPackageImporter") as MockImporter:
            MockImporter.return_value.preview_upload = MagicMock(return_value=mock_preview)
            from app.api.routes.skills import preview_upload_import
            resp = await preview_upload_import(req, mock_file)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_preview_upload_import_error(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()

        mock_file = MagicMock()
        mock_file.filename = "bad.zip"
        mock_file.read = AsyncMock(return_value=b"data")

        from app.services.skills.package_importer import PackageImportError
        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)), \
             patch(f"{MODULE}.SkillPackageImporter") as MockImporter:
            MockImporter.return_value.preview_upload = MagicMock(side_effect=PackageImportError("corrupt"))
            from app.api.routes.skills import preview_upload_import
            with pytest.raises(HTTPException) as exc:
                await preview_upload_import(req, mock_file)
            assert exc.value.status_code == 400


# ============================================================================
# finalize_import
# ============================================================================

class TestFinalizeImport:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.create = AsyncMock(return_value=_mock_metadata())
        manager.write_resource = AsyncMock(return_value=True)
        payload = FinalizeImportRequest(
            content="---\nname: imported-skill\n---\nbody",
            resources={"ref.md": "# ref"},
        )

        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}._import_review", new_callable=AsyncMock, return_value=None),
        ):
            from app.api.routes.skills import finalize_import
            resp = await finalize_import(req, payload)
        assert resp.status_code == 201
        # One write: the files go in with the skill, so a failed import leaves nothing half-made.
        assert manager.create.await_args.args[4] == {"ref.md": "# ref"}
        manager.write_resource.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_frontmatter_raises_400(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        payload = FinalizeImportRequest(content="no frontmatter here")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import finalize_import
            with pytest.raises(HTTPException) as exc:
                await finalize_import(req, payload)
            assert exc.value.status_code == 400
            assert "missing a 'name'" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_missing_name_in_frontmatter_raises_400(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        payload = FinalizeImportRequest(content="---\ndescription: no name\n---\nbody")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import finalize_import
            with pytest.raises(HTTPException) as exc:
                await finalize_import(req, payload)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_reserved_builtin_name_raises_409_before_creating(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        payload = FinalizeImportRequest(content="---\nname: pdf\n---\nbody")
        seeder = MagicMock(pack_versions={"pdf": "1.0.0"})

        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}.get_builtin_seeder", return_value=seeder),
        ):
            from app.api.routes.skills import finalize_import
            with pytest.raises(HTTPException) as exc:
                await finalize_import(req, payload)
        assert exc.value.status_code == 409
        manager.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_invalid_yaml_raises_400(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        payload = FinalizeImportRequest(content="---\n: :\n: bad yaml [[\n---\nbody")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import finalize_import
            with pytest.raises(HTTPException) as exc:
                await finalize_import(req, payload)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_registry_error_on_create(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.create = AsyncMock(side_effect=RegistryError("already exists"))
        payload = FinalizeImportRequest(content="---\nname: dup\n---\nbody")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import finalize_import
            with pytest.raises(HTTPException) as exc:
                await finalize_import(req, payload)
            assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_name_override_rewrites_frontmatter_past_reserved_original(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.create = AsyncMock(return_value=_mock_metadata())
        manager.write_resource = AsyncMock(return_value=True)
        payload = FinalizeImportRequest(
            content="---\nname: pdf\n---\nbody",
            name="pdf-anthropic",
        )
        seeder = MagicMock(pack_versions={"pdf": "1.0.0"})

        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}.get_builtin_seeder", return_value=seeder),
            patch(f"{MODULE}._import_review", new_callable=AsyncMock, return_value=None),
        ):
            from app.api.routes.skills import finalize_import
            resp = await finalize_import(req, payload)
        assert resp.status_code == 201
        called_name, called_content = manager.create.await_args.args[:2]
        assert called_name == "pdf-anthropic"
        assert "name: pdf-anthropic" in called_content

    @pytest.mark.asyncio
    async def test_invalid_name_override_raises_400(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        payload = FinalizeImportRequest(
            content="---\nname: pdf\n---\nbody",
            name="Not A Valid Name",
        )

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import finalize_import
            with pytest.raises(HTTPException) as exc:
                await finalize_import(req, payload)
            assert exc.value.status_code == 400
            manager.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_preview_warns_when_name_is_reserved(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        mock_preview = MagicMock()
        mock_preview.name = "pptx"
        mock_preview.description = "d"
        mock_preview.version = "1.0.0"
        mock_preview.content = "c"
        mock_preview.resources = {}
        mock_preview.warnings = []
        mock_preview.skipped_binary_resources = []
        mock_preview.refused = {}
        mock_preview.file_warnings = {}
        mock_preview.digest = "sha256:" + "0" * 64
        mock_preview.source_label = "url"
        seeder = MagicMock(pack_versions={"pptx": "1.0.0"})

        from app.services.skills.npm_command_parser import UrlSpec
        with (
            patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)),
            patch(f"{MODULE}.parse_npm_command", return_value=UrlSpec(
                url="https://github.com/anthropics/skills", skill_filter="pptx",
            )),
            patch(f"{MODULE}.SkillPackageImporter") as MockImporter,
            patch(f"{MODULE}.get_builtin_seeder", return_value=seeder),
        ):
            MockImporter.return_value.preview_url = AsyncMock(return_value=mock_preview)
            payload = NpmImportRequest(command_or_name="npx skills add anthropics/skills --skill pptx")
            from app.api.routes.skills import preview_npm_import
            resp = await preview_npm_import(req, payload)
        assert resp.status_code == 200
        warnings = json.loads(resp.body)["warnings"]
        assert any("built-in skill name" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_format_error_on_create(self):
        req = _mock_request()
        manager, ctx = _mock_manager_and_ctx()
        manager.create = AsyncMock(side_effect=SkillFormatError("invalid format"))
        payload = FinalizeImportRequest(content="---\nname: bad\n---\nbody")

        with patch(f"{MODULE}._build_manager", new_callable=AsyncMock, return_value=(manager, ctx)):
            from app.api.routes.skills import finalize_import
            with pytest.raises(HTTPException) as exc:
                await finalize_import(req, payload)
            assert exc.value.status_code == 400


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org("o1")
