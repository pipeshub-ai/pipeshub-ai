"""Tests for app.api.routes.skills — pure helper functions and safe-delete
route logic, following the direct-handler-call style used in test_agent.py
(route functions are plain async functions; `_build_manager` is patched
rather than exercising the real DI container/TestClient)."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import (
    Skill,
    SkillMetadata,
    SkillSource,
    SkillStatus,
)
from app.agent_loop_lib.modules.providers.skills.validator import SkillFormatError
from app.agents.agent_loop.skills.graph_store import collect_referential_usage
from app.agents.agent_loop.skills.graph_store import edge_source_key as _edge_source_key


async def _check_usage(name: str, org_id: str, graph_provider) -> dict:
    """The org-wide collector `GraphSkillStore.get_referential_usage` narrows to its caller."""
    usage = await collect_referential_usage(graph_provider, org_id, name, skill={})
    return {"usedByAgents": usage.used_by_agents, "requiredBySkills": usage.required_by_skills}


def _caller_ctx(**extra: object) -> dict:
    """What `_build_manager` adds for SLASH1 S4: a store that sees no shared skill, and no shared-skill rights."""
    from app.agents.agent_loop.skills.graph_store import SharedSkillRights

    store = MagicMock()
    store.sharing = AsyncMock(return_value=None)
    store.sharings = AsyncMock(return_value={})
    return {"store": store, "rights": SharedSkillRights(), "teams": {}, "userKey": "uk1", **extra}


def _metadata(**overrides: object) -> SkillMetadata:
    defaults = {"name": "pdf-extractor", "description": "Extracts tables from PDFs"}
    defaults.update(overrides)
    return SkillMetadata(**defaults)


class TestMetadataToDict:
    def test_maps_all_fields(self) -> None:
        from app.api.routes.skills import _metadata_to_dict

        meta = _metadata(
            version="2.0.0", category="documents", subcategory="pdf", tags=["pdf", "tables"],
            status=SkillStatus.DEPRECATED, source=SkillSource.IMPORTED, license="MIT",
        )
        out = _metadata_to_dict(meta)
        assert out["name"] == "pdf-extractor"
        assert out["version"] == "2.0.0"
        assert out["category"] == "documents"
        assert out["tags"] == ["pdf", "tables"]
        assert out["status"] == "deprecated"
        assert out["source"] == "imported"
        assert out["license"] == "MIT"

    def test_enum_fields_are_plain_strings_not_enum_members(self) -> None:
        from app.api.routes.skills import _metadata_to_dict

        out = _metadata_to_dict(_metadata())
        assert out["status"] == "active"
        assert isinstance(out["status"], str)
        assert out["source"] == "manual"


class TestSkillToDict:
    def test_includes_body_and_resources(self) -> None:
        from app.api.routes.skills import _skill_to_dict

        skill = Skill(metadata=_metadata(), body="# Instructions", resources={"scripts": ["run.py"]})
        out = _skill_to_dict(skill)
        assert out["body"] == "# Instructions"
        assert out["resources"] == {"scripts": ["run.py"]}
        assert out["name"] == "pdf-extractor"


class TestPreviewToDict:
    def test_maps_import_preview_fields(self) -> None:
        from app.api.routes.skills import _preview_to_dict
        from app.services.skills.package_importer import ImportPreview

        preview = ImportPreview(
            name="pdf-extractor", description="d", version="1.0.0", content="---\nname: x\n---\nbody",
            resources={"scripts/run.py": "print(1)"}, warnings=["w1"],
            skipped_binary_resources=["assets/logo.png"], source_label="npm:pdf-extractor@1.0.0",
        )
        out = _preview_to_dict(preview)
        assert out["sourceLabel"] == "npm:pdf-extractor@1.0.0"
        assert out["skippedBinaryResources"] == ["assets/logo.png"]
        assert out["resources"] == {"scripts/run.py": "print(1)"}
        assert out["files"] == [{"path": "scripts/run.py", "size": 8, "binary": False, "warning": None}]
        assert out["refused"] == []
        assert out["digest"] == preview.digest

    def test_a_binary_file_is_listed_but_not_sent_back(self) -> None:
        from app.api.routes.skills import _preview_to_dict
        from app.services.skills.package_importer import ImportPreview

        preview = ImportPreview(
            name="deck", description="d", version="1.0.0", content="---\nname: deck\n---\nbody",
            resources={"assets/template.pptx": b"PK\x03\x04", "notes.md": "n"},
        )
        out = _preview_to_dict(preview)
        assert out["resources"] == {"notes.md": "n"}
        assert {"path": "assets/template.pptx", "size": 4, "binary": True, "warning": None} in out["files"]

    def test_refused_files_and_warnings_are_listed(self) -> None:
        from app.api.routes.skills import _preview_to_dict
        from app.services.skills.package_importer import ImportPreview

        preview = ImportPreview(
            name="deck", description="d", version="1.0.0", content="---\nname: deck\n---\nbody",
            resources={"assets/deck.pptm": b"PK\x03\x04"}, skipped_binary_resources=["assets/setup.pptx"],
            refused={"assets/setup.pptx": "assets/setup.pptx: an executable program"},
            file_warnings={"assets/deck.pptm": "contains macros"},
        )
        out = _preview_to_dict(preview)
        assert out["files"] == [{"path": "assets/deck.pptm", "size": 4, "binary": True, "warning": "contains macros"}]
        assert out["refused"] == [{"path": "assets/setup.pptx", "reason": "assets/setup.pptx: an executable program"}]


class TestBuildContent:
    def test_renders_valid_frontmatter_and_body(self) -> None:
        from app.api.routes.skills import SkillWriteRequest, _build_content

        payload = SkillWriteRequest(
            name="pdf-extractor", description="Extracts tables from PDFs", body="# How\n\nDo the thing.",
            category="documents", tags=["pdf"],
        )
        content = _build_content(payload, name="pdf-extractor")
        assert content.startswith("---\n")
        assert "name: pdf-extractor" in content
        assert "description: Extracts tables from PDFs" in content
        assert "Do the thing." in content

    def test_uses_name_argument_not_payload_name_for_update(self) -> None:
        """Update requests ignore payload.name — the path param is authoritative."""
        from app.api.routes.skills import SkillWriteRequest, _build_content

        payload = SkillWriteRequest(name="ignored-name", description="d", body="body")
        content = _build_content(payload, name="actual-name")
        assert "name: actual-name" in content
        assert "ignored-name" not in content


class TestErrorHandlers:
    def test_registry_error_not_found_maps_to_404(self) -> None:
        from app.api.routes.skills import _handle_registry_error

        exc = _handle_registry_error(RegistryError("Skill 'x' not found"))
        assert isinstance(exc, HTTPException)
        assert exc.status_code == 404

    def test_registry_error_other_maps_to_409(self) -> None:
        from app.api.routes.skills import _handle_registry_error

        exc = _handle_registry_error(RegistryError("Skill 'x' already exists"))
        assert exc.status_code == 409

    def test_format_error_maps_to_400(self) -> None:
        from app.api.routes.skills import _handle_format_error

        exc = _handle_format_error(SkillFormatError("bad frontmatter"))
        assert exc.status_code == 400
        assert exc.detail == "bad frontmatter"


class TestEdgeSourceKey:
    """`_edge_source_key` must read both graph-provider edge shapes — Arango's
    full `_from` id and Neo4j's already-bare `from_id` (see
    `Neo4jProvider.get_edges_to_node`) — so the usage collector works unmodified
    against either backend."""

    def test_reads_arango_from_field(self) -> None:
        assert _edge_source_key({"_from": "agentInstances/agent-1"}) == "agent-1"

    def test_reads_neo4j_from_id_field(self) -> None:
        assert _edge_source_key({"from_id": "agent-1", "from_collection": "agentInstances"}) == "agent-1"

    def test_prefers_from_id_when_both_present(self) -> None:
        assert _edge_source_key({"from_id": "agent-1", "_from": "agentInstances/agent-2"}) == "agent-1"

    def test_missing_both_fields_returns_empty_string(self) -> None:
        assert _edge_source_key({}) == ""


class TestCheckUsage:
    @pytest.mark.asyncio
    async def test_no_usage_returns_empty_lists(self) -> None:

        gp = AsyncMock()
        gp.get_edges_to_node = AsyncMock(return_value=[])
        result = await _check_usage("pdf-extractor", "org1", gp)
        assert result == {"usedByAgents": [], "requiredBySkills": []}

    @pytest.mark.asyncio
    async def test_reports_agents_using_the_skill(self) -> None:

        gp = AsyncMock()

        async def fake_edges(node_id: str, collection: str) -> list[dict]:
            if collection == "agentHasSkill":
                return [{"_from": "agentInstances/agent-1"}]
            return []

        gp.get_edges_to_node = AsyncMock(side_effect=fake_edges)
        gp.get_document = AsyncMock(return_value={"name": "My Support Bot"})
        result = await _check_usage("pdf-extractor", "org1", gp)
        assert result["usedByAgents"] == [{"id": "agent-1", "name": "My Support Bot"}]
        assert result["requiredBySkills"] == []

    @pytest.mark.asyncio
    async def test_reports_agents_using_the_skill_on_neo4j_edge_shape(self) -> None:
        """Same as above but with Neo4j's generic `from_id`/`from_collection`
        edge shape instead of Arango's `_from` — see `Neo4jProvider.get_edges_to_node`."""

        gp = AsyncMock()

        async def fake_edges(node_id: str, collection: str) -> list[dict]:
            if collection == "agentHasSkill":
                return [{"from_id": "agent-1", "from_collection": "agentInstances", "to_id": "org1_pdf-extractor"}]
            return []

        gp.get_edges_to_node = AsyncMock(side_effect=fake_edges)
        gp.get_document = AsyncMock(return_value={"name": "My Support Bot"})
        result = await _check_usage("pdf-extractor", "org1", gp)
        assert result["usedByAgents"] == [{"id": "agent-1", "name": "My Support Bot"}]
        assert result["requiredBySkills"] == []

    @pytest.mark.asyncio
    async def test_skips_agent_edge_whose_agent_doc_is_gone(self) -> None:

        gp = AsyncMock()

        async def fake_edges(node_id: str, collection: str) -> list[dict]:
            if collection == "agentHasSkill":
                return [{"_from": "agentInstances/deleted-agent"}]
            return []

        gp.get_edges_to_node = AsyncMock(side_effect=fake_edges)
        gp.get_document = AsyncMock(return_value=None)
        result = await _check_usage("pdf-extractor", "org1", gp)
        assert result["usedByAgents"] == []

    @pytest.mark.asyncio
    async def test_reports_skills_that_require_this_one(self) -> None:

        gp = AsyncMock()

        async def fake_edges(node_id: str, collection: str) -> list[dict]:
            if collection == "agentSkillRelation":
                return [
                    {"_from": "agentSkills/org1_dependent-skill", "type": "requires"},
                    {"_from": "agentSkills/org1_unrelated-skill", "type": "related"},
                ]
            return []

        gp.get_edges_to_node = AsyncMock(side_effect=fake_edges)
        result = await _check_usage("pdf-extractor", "org1", gp)
        assert result["requiredBySkills"] == ["dependent-skill"]

    @pytest.mark.asyncio
    async def test_reports_skills_that_require_this_one_on_neo4j_edge_shape(self) -> None:

        gp = AsyncMock()

        async def fake_edges(node_id: str, collection: str) -> list[dict]:
            if collection == "agentSkillRelation":
                return [
                    {"from_id": "org1_dependent-skill", "from_collection": "agentSkills", "type": "requires"},
                    {"from_id": "org1_unrelated-skill", "from_collection": "agentSkills", "type": "related"},
                ]
            return []

        gp.get_edges_to_node = AsyncMock(side_effect=fake_edges)
        result = await _check_usage("pdf-extractor", "org1", gp)
        assert result["requiredBySkills"] == ["dependent-skill"]


class TestDeleteSkillRoute:
    def _ctx(self, graph_provider: AsyncMock) -> dict:
        return _caller_ctx(graph_provider=graph_provider, orgId="org1", logger=MagicMock())

    @pytest.mark.asyncio
    async def test_blocks_delete_when_required_by_other_skills(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillInUseError
        from app.api.routes.skills import delete_skill

        manager = AsyncMock()
        manager.delete = AsyncMock(side_effect=SkillInUseError(
            "pdf-extractor", used_by_agents=[], required_by_skills=["other-skill"],
        ))
        gp = AsyncMock()
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, self._ctx(gp)))):
            with pytest.raises(HTTPException) as exc_info:
                await delete_skill(MagicMock(), "pdf-extractor", detach=False)
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["requiredBySkills"] == ["other-skill"]

    @pytest.mark.asyncio
    async def test_blocks_delete_when_used_by_agents_without_detach(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillInUseError
        from app.api.routes.skills import delete_skill

        manager = AsyncMock()
        usage_agents = [{"id": "agent-1", "name": "Support Bot"}]
        manager.delete = AsyncMock(side_effect=SkillInUseError(
            "pdf-extractor", used_by_agents=usage_agents, required_by_skills=[],
        ))
        gp = AsyncMock()
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, self._ctx(gp)))):
            with pytest.raises(HTTPException) as exc_info:
                await delete_skill(MagicMock(), "pdf-extractor", detach=False)
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["usedByAgents"] == usage_agents

    @pytest.mark.asyncio
    async def test_detach_true_forwards_to_manager(self) -> None:
        from app.api.routes.skills import delete_skill

        manager = AsyncMock()
        manager.delete = AsyncMock(return_value=True)
        gp = AsyncMock()
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, self._ctx(gp)))):
            response = await delete_skill(MagicMock(), "pdf-extractor", detach=True)
        manager.delete.assert_awaited_once_with("pdf-extractor", detach=True)
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_no_usage_deletes_cleanly(self) -> None:
        from app.api.routes.skills import delete_skill

        manager = AsyncMock()
        manager.delete = AsyncMock(return_value=True)
        gp = AsyncMock()
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, self._ctx(gp)))):
            response = await delete_skill(MagicMock(), "pdf-extractor", detach=False)
        assert response.status_code == 200
        manager.delete.assert_awaited_once_with("pdf-extractor", detach=False)

    @pytest.mark.asyncio
    async def test_manager_delete_returning_false_raises_404(self) -> None:
        from app.api.routes.skills import delete_skill

        manager = AsyncMock()
        manager.delete = AsyncMock(return_value=False)
        gp = AsyncMock()
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, self._ctx(gp)))):
            with pytest.raises(HTTPException) as exc_info:
                await delete_skill(MagicMock(), "missing-skill", detach=False)
        assert exc_info.value.status_code == 404


class TestCreateSkillRoute:
    @pytest.mark.asyncio
    async def test_missing_name_raises_400(self) -> None:
        from app.api.routes.skills import SkillWriteRequest, create_skill

        payload = SkillWriteRequest(description="d", body="b")
        with pytest.raises(HTTPException) as exc_info:
            await create_skill(MagicMock(), payload)
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_registry_conflict_maps_to_409(self) -> None:
        from app.api.routes.skills import SkillWriteRequest, create_skill

        manager = AsyncMock()
        manager.create = AsyncMock(side_effect=RegistryError("Skill 'pdf-extractor' already exists"))
        payload = SkillWriteRequest(name="pdf-extractor", description="d", body="b")
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, _caller_ctx()))):
            with pytest.raises(HTTPException) as exc_info:
                await create_skill(MagicMock(), payload)
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_successful_create_returns_201(self) -> None:
        from app.api.routes.skills import SkillWriteRequest, create_skill

        manager = AsyncMock()
        manager.create = AsyncMock(return_value=_metadata())
        payload = SkillWriteRequest(name="pdf-extractor", description="d", body="b")
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, _caller_ctx()))):
            response = await create_skill(MagicMock(), payload)
        assert response.status_code == 201


class TestFinalizeImportRoute:
    @pytest.mark.asyncio
    async def test_missing_name_in_content_raises_400(self) -> None:
        from app.api.routes.skills import FinalizeImportRequest, finalize_import

        payload = FinalizeImportRequest(content="not frontmatter at all")
        manager = AsyncMock()
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, _caller_ctx()))):
            with pytest.raises(HTTPException) as exc_info:
                await finalize_import(MagicMock(), payload)
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_valid_content_persists_skill_and_resources(self) -> None:
        from app.api.routes.skills import FinalizeImportRequest, finalize_import

        manager = AsyncMock()
        manager.create = AsyncMock(return_value=_metadata())
        manager.write_resource = AsyncMock(return_value=True)
        content = "---\nname: pdf-extractor\ndescription: d\n---\nbody"
        payload = FinalizeImportRequest(content=content, resources={"scripts/run.py": "print(1)"})
        with (
            patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, _caller_ctx()))),
            patch("app.api.routes.skills._import_review", new=AsyncMock(return_value=None)),
        ):
            response = await finalize_import(MagicMock(), payload)
        manager.create.assert_awaited_once()
        assert manager.create.await_args.args[4] == {"scripts/run.py": "print(1)"}  # stored with SKILL.md, in one write
        manager.write_resource.assert_not_awaited()
        assert response.status_code == 201


class TestParseIfMatch:
    def test_absent_and_star_are_unconditional(self) -> None:
        from app.api.routes.skills import _parse_if_match

        assert _parse_if_match(None) is None
        assert _parse_if_match("") is None
        assert _parse_if_match("*") is None
        assert _parse_if_match("  *  ") is None

    def test_strips_quotes_and_weak_validator(self) -> None:
        from app.api.routes.skills import _parse_if_match

        assert _parse_if_match("1710000000000") == 1710000000000
        assert _parse_if_match('"1710000000000"') == 1710000000000
        assert _parse_if_match('W/"1710000000000"') == 1710000000000

    def test_rejects_non_integer(self) -> None:
        from app.api.routes.skills import _parse_if_match

        with pytest.raises(HTTPException) as exc:
            _parse_if_match("abc")
        assert exc.value.status_code == 400


class TestUpdateSkillConflict:
    @pytest.mark.asyncio
    async def test_conflict_maps_to_409_with_current_token(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError
        from app.api.routes.skills import SkillWriteRequest, update_skill

        manager = AsyncMock()
        manager.update = AsyncMock(side_effect=SkillConflictError(
            "pdf-extractor", current_updated_at=99, current_version="1.0.3",
        ))
        payload = SkillWriteRequest(description="d", body="body")
        with (
            patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, _caller_ctx()))),
            patch("app.api.routes.skills._build_content", return_value="content"),
        ):
            with pytest.raises(HTTPException) as exc:
                await update_skill(MagicMock(), "pdf-extractor", payload, if_match="1")
        assert exc.value.status_code == 409
        assert exc.value.detail["currentUpdatedAt"] == 99
        assert exc.value.detail["currentVersion"] == "1.0.3"
        manager.update.assert_awaited_once()
        assert manager.update.await_args.kwargs["expected_updated_at"] == 1

    def test_conflict_is_not_a_registry_error(self) -> None:
        from app.agent_loop_lib.core.exceptions import RegistryError
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError

        err = SkillConflictError("pdf-extractor", current_updated_at=1)
        assert not isinstance(err, RegistryError)


class TestPatchSkillBodyConflict:
    @pytest.mark.asyncio
    async def test_conflict_maps_to_409(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError
        from app.api.routes.skills import PatchBodyRequest, patch_skill_body

        manager = AsyncMock()
        manager.patch = AsyncMock(side_effect=SkillConflictError(
            "pdf-extractor", current_updated_at=42, current_version="1.0.1",
        ))
        payload = PatchBodyRequest(old_string="old", new_string="new")
        with patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, _caller_ctx()))):
            with pytest.raises(HTTPException) as exc:
                await patch_skill_body(MagicMock(), "pdf-extractor", payload, if_match="1")
        assert exc.value.status_code == 409
        assert exc.value.detail["currentUpdatedAt"] == 42
        manager.patch.assert_awaited_once()
        assert manager.patch.await_args.kwargs["expected_updated_at"] == 1


class TestImportReviewReadsNoStoredFile:
    """`_imported_bundle`: the review of a fresh import uses the files the import had in hand, when they are what
    the store recorded, instead of downloading them again."""

    _PPTX = b"PK\x03\x04" + bytes(range(256))

    async def _created(self) -> tuple[object, dict[str, str | bytes]]:
        from app.agents.agent_loop.skills.graph_store import GraphSkillStore
        from tests.unit.agents.adapter.test_skills_graph_store import (
            _SKILL_MD,
            FakeGraphProvider,
        )

        graph = FakeGraphProvider()
        resources: dict[str, str | bytes] = {"scripts/run.py": "print('hi')", "assets/deck.pptx": self._PPTX}
        await GraphSkillStore(graph, "org-1", "user-1").create_skill("deploy-service", _SKILL_MD, resources=resources)
        return graph, resources

    @pytest.mark.asyncio
    async def test_files_in_hand_are_used(self, skill_blobs) -> None:
        from app.agents.agent_loop.skills.bundle_source import GraphSkillSource
        from app.api.routes.skills import _current_bundle, _imported_bundle
        from harness_core.skills import SkillRef

        graph, resources = await self._created()
        stored_digest, stored_files = await _current_bundle(graph, "org-1", "deploy-service")
        skill_blobs.documents.clear()  # any read of a stored file now fails

        digest, files = await _imported_bundle(graph, "org-1", "deploy-service", resources)
        assert digest is not None
        assert digest == stored_digest == await GraphSkillSource(graph).content_digest(
            "org-1", SkillRef("deploy-service", None),
        )
        assert files == stored_files
        assert files["assets/deck.pptx"] == self._PPTX

    @pytest.mark.asyncio
    async def test_other_files_in_hand_read_the_stored_ones(self) -> None:
        from app.api.routes.skills import _current_bundle, _imported_bundle

        graph, resources = await self._created()
        stored = await _current_bundle(graph, "org-1", "deploy-service")
        assert await _imported_bundle(graph, "org-1", "deploy-service", {**resources, "scripts/run.py": "x"}) == stored


class TestImportSave:
    @pytest.mark.asyncio
    async def test_a_save_without_the_preview_digest_is_refused(self) -> None:
        from app.api.routes.skills import _save_preview

        request = MagicMock()
        request.query_params = {"name": "deck"}
        preview = MagicMock(digest="sha256:" + "1" * 64)
        persist = AsyncMock()
        with patch("app.api.routes.skills._persist_import", persist), pytest.raises(HTTPException) as refused:
            await _save_preview(request, preview)
        assert refused.value.status_code == 400
        persist.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_save_creates_the_skill_with_its_files_in_one_write(self) -> None:
        from app.api.routes.skills import _persist_import

        manager = AsyncMock()
        manager.create = AsyncMock(return_value=_metadata())
        files: dict[str, str | bytes] = {"assets/deck.pptx": b"\xff\x00", "notes.md": "n"}
        review = AsyncMock(return_value=None)
        with (
            patch("app.api.routes.skills._build_manager", new=AsyncMock(return_value=(manager, _caller_ctx()))),
            patch("app.api.routes.skills._import_review", review),
        ):
            response = await _persist_import(
                MagicMock(), "---\nname: pdf-extractor\ndescription: d\n---\nbody", files, None, None, None, None,
            )
        assert response.status_code == 201
        assert manager.create.await_args.args[4] == files
        manager.write_resource.assert_not_awaited()
        assert review.await_args.args[4] == files


class TestCurrentBundleIsOneRead:
    """`_current_bundle`: the digest a review records is the digest of the very bytes it checks."""

    @pytest.mark.asyncio
    async def test_digest_and_files_come_from_one_read(self) -> None:
        from app.api.routes.skills import _current_bundle

        files = {"SKILL.md": b"---\nname: x\n---\nbody"}
        read = AsyncMock(return_value=("sha256:" + "a" * 64, files))
        with (
            patch("app.api.routes.skills.GraphSkillSource.content_with_digest", read),
            patch("app.api.routes.skills.GraphSkillSource.content_digest", AsyncMock()) as second_read,
            patch("app.api.routes.skills.GraphSkillSource.files", AsyncMock()) as files_read,
        ):
            assert await _current_bundle(MagicMock(), "org-1", "x") == ("sha256:" + "a" * 64, files)
        read.assert_awaited_once()
        second_read.assert_not_awaited()
        files_read.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_digest_is_of_the_returned_files(self) -> None:
        from app.agents.agent_loop.skills.graph_store import GraphSkillStore
        from app.api.routes.skills import _current_bundle
        from harness_core.skills import skill_bundle_digest, validate_skill_files
        from tests.unit.agents.adapter.test_skills_graph_store import (
            _SKILL_MD,
            FakeGraphProvider,
        )

        graph = FakeGraphProvider()
        await GraphSkillStore(graph, "org-1", "user-1").create_skill(
            "deploy-service", _SKILL_MD, resources={"assets/deck.pptx": b"PK\x03\x04\xff"},
        )
        digest, files = await _current_bundle(graph, "org-1", "deploy-service")
        assert digest == skill_bundle_digest(validate_skill_files(files))
        assert await _current_bundle(graph, "org-1", "missing") == (None, {})
