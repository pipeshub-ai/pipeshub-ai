"""Skill files live in blob storage; the graph keeps metadata only (`resource_blobs.py`, `graph_store.py`).

Covers the store's reads and writes, documents written before blob storage, their migration,
erasure, the import of binary files, and the sandbox uploading a skill's files once.
"""

from __future__ import annotations

import asyncio
import contextvars
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.agent_loop.skills.graph_store import (
    GraphSkillStore,
    SkillVisibility,
    erase_session_learned_skills,
)
from app.migrations.skill_resources_blob_migration import (
    run_skill_resources_blob_migration,
)
from tests.support.skill_stores import delete_keeping_history
from tests.unit.agents.adapter.test_skills_graph_store import (
    _SKILL_MD,
    FakeGraphProvider,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.support.skill_blobs import InMemorySkillResourceBlobs

_PPTX = b"PK\x03\x04" + bytes(range(256)) * 4  # not UTF-8
_SKILLS = "agentSkills"
_VERSIONS = "agentSkillVersions"
_KEY = "org-1_deploy-service"


def _store(graph: FakeGraphProvider) -> GraphSkillStore:
    return GraphSkillStore(graph, "org-1", "user-1")


def _make_legacy(doc: dict[str, Any], files: dict[str, str]) -> None:
    """A document as written before blob storage: files inline."""
    for field in ("resourceDocIds", "resourceSizes", "resourceSha256", "resourceContentTypes"):
        doc.pop(field, None)
    doc["resourcePaths"] = sorted(files)
    doc["resourceContents"] = [files[p] for p in sorted(files)]


class TestStore:
    async def test_files_go_to_blob_storage_and_the_graph_keeps_metadata(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(
            "deploy-service", _SKILL_MD, resources={"scripts/run.py": "print('hi')", "assets/deck.pptx": _PPTX},
        )

        doc = graph._col(_SKILLS)[_KEY]
        assert doc["resourceContents"] == []
        assert doc["resourcePaths"] == ["assets/deck.pptx", "scripts/run.py"]
        assert doc["resourceSizes"] == [len(_PPTX), len("print('hi')")]
        assert sorted(skill_blobs.documents.values()) == sorted([_PPTX, b"print('hi')"])
        # Text reads back as text, a binary file as its bytes.
        assert await store.get_resource("deploy-service", "scripts/run.py") == "print('hi')"
        assert await store.get_resources("deploy-service") == {"scripts/run.py": "print('hi')", "assets/deck.pptx": _PPTX}
        files = await store.content_files("deploy-service")
        assert files is not None and files["assets/deck.pptx"] == _PPTX

    async def test_a_listing_reads_no_file(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"assets/deck.pptx": _PPTX})
        skill_blobs.documents.clear()  # any read of a file now fails

        skill = await store.get_skill("deploy-service")
        assert skill is not None and skill.resources == {"assets": ["assets/deck.pptx"]}
        assert [m.name for m in await store.list_skills()] == ["deploy-service"]

    async def test_versions_name_the_same_documents_and_an_unchanged_file_is_not_stored_again(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"assets/deck.pptx": _PPTX})
        await store.update_skill(
            "deploy-service", _SKILL_MD.replace("Push it.", "Push it hard."),
            resources={"assets/deck.pptx": _PPTX, "notes.md": "n"},
        )

        assert skill_blobs.puts == 2  # the deck once, the note once
        current = graph._col(_SKILLS)[_KEY]
        (archived,) = graph._col(_VERSIONS).values()
        assert archived["resourceDocIds"] == [current["resourceDocIds"][0]]
        await store.rollback("deploy-service", "1.0.0")
        assert await store.get_resources("deploy-service") == {"assets/deck.pptx": _PPTX}
        assert skill_blobs.puts == 2

    async def test_a_file_that_does_not_match_its_hash_is_refused(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.agents.agent_loop.skills.resource_blobs import (
            SkillResourcesUnavailable,
        )

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        (doc_id,) = skill_blobs.documents
        skill_blobs.documents[doc_id] = b"tampered"

        with pytest.raises(SkillResourcesUnavailable):
            await store.get_resources("deploy-service")

    async def test_a_create_whose_skill_write_fails_purges_the_files_it_stored(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        # Whichever call the store writes a new skill with (an upsert, or a conditional insert) fails.
        down = AsyncMock(side_effect=RuntimeError("graph down"))
        with (
            patch.object(graph, "batch_upsert_nodes", down),
            patch.object(graph, "create_node_if_absent", down),
            pytest.raises(RuntimeError, match="graph down"),
        ):
            await store.create_skill("deploy-service", _SKILL_MD, resources={"assets/deck.pptx": _PPTX, "a.md": "a"})

        assert skill_blobs.puts == 2
        assert skill_blobs.documents == {}
        assert _KEY not in graph._col(_SKILLS)

    async def test_a_create_whose_write_landed_before_it_failed_keeps_its_files(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        upsert = graph.batch_upsert_nodes
        insert = getattr(graph, "create_node_if_absent", None)

        async def upsert_lands_then_fails(nodes: list[dict[str, Any]], collection: str, *a: object, **kw: object) -> bool:
            await upsert(nodes, collection, *a, **kw)
            raise TimeoutError("no answer")

        async def insert_lands_then_fails(key: str, collection: str, node: dict[str, Any], *a: object, **kw: object) -> bool:
            assert insert is not None
            await insert(key, collection, node, *a, **kw)
            raise TimeoutError("no answer")

        # Whichever call the store writes a new skill with lands, and then its answer is lost.
        with (
            patch.object(graph, "batch_upsert_nodes", upsert_lands_then_fails),
            patch.object(graph, "create_node_if_absent", insert_lands_then_fails, create=True),
            pytest.raises(TimeoutError),
        ):
            await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})

        assert list(skill_blobs.documents.values()) == [b"n"]
        assert graph._col(_SKILLS)[_KEY]["resourceDocIds"] == list(skill_blobs.documents)

    async def test_a_failed_purge_after_a_failed_create_is_logged_and_the_create_error_raised(
        self, skill_blobs: InMemorySkillResourceBlobs, caplog: pytest.LogCaptureFixture,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        down = AsyncMock(side_effect=RuntimeError("graph down"))
        with (
            patch.object(graph, "batch_upsert_nodes", down),
            patch.object(graph, "create_node_if_absent", down, create=True),
            patch.object(skill_blobs, "purge", AsyncMock(side_effect=OSError("storage down"))),
            pytest.raises(RuntimeError, match="graph down"),
        ):
            await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})

        assert list(skill_blobs.documents.values()) == [b"n"]
        assert "left unreferenced" in caplog.text

    async def test_the_budget_counts_stored_sizes_without_reading_files(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.agent_loop_lib.modules.providers.skills.validator import (
            SkillFormatError,
        )

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"assets/deck.pptx": _PPTX})
        skill_blobs.documents.clear()
        with (
            patch("app.agent_loop_lib.modules.providers.skills.validator.MAX_SKILL_RESOURCE_BYTES", len(_PPTX) + 1),
            pytest.raises(SkillFormatError, match="per-skill limit"),
        ):
            await store.write_resource("deploy-service", "notes.md", "nn")

    async def test_a_document_from_before_blob_storage_is_read_inline_and_moved_by_its_next_write(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/old.py": "old"})

        assert await store.get_resources("deploy-service") == {"scripts/old.py": "old"}
        assert skill_blobs.puts == 0

        await store.write_resource("deploy-service", "scripts/new.py", "new")
        doc = graph._col(_SKILLS)[_KEY]
        assert doc["resourceContents"] == []
        assert len(doc["resourceDocIds"]) == 2
        assert await store.get_resources("deploy-service") == {"scripts/old.py": "old", "scripts/new.py": "new"}


class TestMigration:
    async def test_moves_skills_and_versions_once_each_file(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it hard."))
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        for version in graph._col(_VERSIONS).values():
            _make_legacy(version, {"scripts/run.py": "run"})
        token = graph._col(_SKILLS)[_KEY]["updatedAtTimestamp"]

        reader = GraphSkillStore(graph, "org-1", "migration", visibility=SkillVisibility.everyone())
        assert await reader.move_inline_files("deploy-service") == (2, 0, 0)
        assert skill_blobs.puts == 1  # the same file in the skill and its version is stored once
        doc = graph._col(_SKILLS)[_KEY]
        # The token moves on: a writer that read the inline document misses instead of writing it back.
        assert doc["resourceContents"] == [] and doc["updatedAtTimestamp"] > token
        assert await store.get_resources("deploy-service") == {"scripts/run.py": "run"}
        # A second pass finds nothing to move.
        assert await reader.move_inline_files("deploy-service") == (0, 0, 0)

    async def test_a_skill_edited_throughout_its_move_is_left_for_the_next_pass(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        reader = GraphSkillStore(graph, "org-1", "migration", visibility=SkillVisibility.everyone())

        original = graph.update_node_fields_if_match
        graph.update_node_fields_if_match = AsyncMock(return_value=False)  # type: ignore[method-assign]
        assert await reader.move_inline_files("deploy-service") == (0, 1, 0)
        assert graph.update_node_fields_if_match.await_count == 3
        assert skill_blobs.puts == 1  # each try reuses the file stored by the first
        graph.update_node_fields_if_match = original  # type: ignore[method-assign]
        assert await reader.move_inline_files("deploy-service") == (1, 0, 0)

    async def test_the_flag_is_set_only_once_nothing_is_left(self) -> None:
        graph = FakeGraphProvider()
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])  # type: ignore[attr-defined]
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        config = MagicMock()
        config.get_config = AsyncMock(return_value=None)
        config.set_config = AsyncMock()

        result = await run_skill_resources_blob_migration(config, graph, MagicMock())

        assert result["done"] is True and result["moved"] == 1
        config.set_config.assert_awaited_once()
        assert graph._col(_SKILLS)[_KEY]["resourceContents"] == []

        config.get_config = AsyncMock(return_value={"done": True})
        assert (await run_skill_resources_blob_migration(config, graph, MagicMock()))["skipped"] is True


class TestErasure:
    async def test_erasing_a_conversations_skills_purges_their_files(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        await store.update_skill("deploy-service", _SKILL_MD, resources={"notes.md": "m"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]

        assert await erase_session_learned_skills(graph, "org-1", "conv-1") == (1, False)
        assert skill_blobs.documents == {}
        assert graph._col(_VERSIONS) == {}

    async def test_the_graph_goes_before_the_files_so_a_failed_purge_leaves_no_document_naming_them(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.resource_blobs import (
            SkillResourcesUnavailable,
        )

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]
        skill_blobs.purge = AsyncMock(side_effect=RuntimeError("storage down"))  # type: ignore[method-assign]

        with pytest.raises(SkillResourcesUnavailable):
            await erase_session_learned_skills(graph, "org-1", "conv-1")
        assert _KEY not in graph._col(_SKILLS)
        skill_blobs.purge.assert_awaited_once()  # type: ignore[attr-defined]


class TestImport:
    def _archive(self) -> bytes:
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("SKILL.md", "---\nname: deck\ndescription: Builds decks from our template\n---\nUse it.")
            archive.writestr("assets/template.pptx", _PPTX)
            archive.writestr("notes.md", "notes")
        return buffer.getvalue()

    def test_binary_files_are_skipped_without_a_policy(self) -> None:
        from app.services.skills.package_importer import SkillPackageImporter

        preview = SkillPackageImporter().preview_upload("deck.zip", self._archive())
        assert preview.resources == {"notes.md": "notes"}
        assert preview.skipped_binary_resources == ["assets/template.pptx"]

    def test_binary_files_the_policy_admits_are_kept(self) -> None:
        from app.services.skills.package_importer import SkillPackageImporter

        class Pptx:
            def admits(self, path: str, data: bytes) -> bool:
                return path.endswith(".pptx")

        with patch("app.edition_services.skill_binary_resource_policy", return_value=Pptx()):
            preview = SkillPackageImporter().preview_upload("deck.zip", self._archive())
        assert preview.resources["assets/template.pptx"] == _PPTX
        assert preview.skipped_binary_resources == []

    def test_the_digest_names_the_content(self) -> None:
        from app.services.skills.package_importer import SkillPackageImporter

        first = SkillPackageImporter().preview_upload("deck.zip", self._archive())
        again = SkillPackageImporter().preview_upload("other-name.zip", self._archive())
        assert first.digest == again.digest
        first.resources["notes.md"] = "changed"
        assert first.digest != again.digest

    async def test_save_refuses_content_other_than_the_preview(self) -> None:
        from app.api.routes.skills import _save_preview
        from app.services.skills.package_importer import SkillPackageImporter

        preview = SkillPackageImporter().preview_upload("deck.zip", self._archive())
        request = MagicMock()
        request.query_params = {"digest": "sha256:" + "0" * 64}
        with pytest.raises(HTTPException) as refused:
            await _save_preview(request, preview)
        assert refused.value.status_code == 409

    async def test_save_stores_the_preview(self) -> None:
        from app.api.routes.skills import _save_preview
        from app.services.skills.package_importer import SkillPackageImporter

        preview = SkillPackageImporter().preview_upload("deck.zip", self._archive())
        request = MagicMock()
        # The template is refused here (no binary-file policy installed): saved only without it, as the user confirmed.
        request.query_params = {"digest": preview.digest, "name": "deck-copy", "acceptRefusals": "true"}
        persist = AsyncMock(return_value=MagicMock(status_code=201))
        with patch("app.api.routes.skills._persist_import", persist):
            await _save_preview(request, preview)
        assert persist.await_args.args[1:4] == (preview.content, preview.resources, "deck-copy")


class TestSandboxUploadsSkillFilesOnce:
    async def test_an_unchanged_skill_file_is_not_uploaded_again(self) -> None:
        from app.agent_loop_lib.tools.builtin.sandbox import (
            coding_sandbox,
            input_staging,
        )

        async def run() -> list[list[str]]:
            backend = MagicMock()
            backend.upload_file = AsyncMock()
            backend.file_size = AsyncMock(return_value=len(_PPTX))
            input_staging.add_staged_skill_resources({"skills/deck/assets/template.pptx": _PPTX})
            calls = [await coding_sandbox._upload_staged_files(backend)]
            calls.append(await coding_sandbox._upload_staged_files(backend))
            input_staging.add_staged_skill_resources({"skills/deck/assets/template.pptx": _PPTX + b"!"})
            calls.append(await coding_sandbox._upload_staged_files(backend))
            calls.append(await coding_sandbox._upload_staged_files(MagicMock(upload_file=AsyncMock())))
            return calls

        # Its own context: staged skill files last for the run that staged them.
        first, second, changed, other_sandbox = await asyncio.create_task(run(), context=contextvars.copy_context())
        assert first == ["skills/deck/assets/template.pptx"]
        assert second == []
        assert changed == ["skills/deck/assets/template.pptx"]
        assert other_sandbox == ["skills/deck/assets/template.pptx"]

    async def test_a_sandbox_that_lost_the_file_gets_it_again(self) -> None:
        from app.agent_loop_lib.tools.builtin.sandbox import (
            coding_sandbox,
            input_staging,
        )

        async def run() -> list[list[str]]:
            backend = MagicMock()
            backend.upload_file = AsyncMock()
            backend.file_size = AsyncMock(return_value=len(_PPTX))
            input_staging.add_staged_skill_resources({"skills/deck/assets/template.pptx": _PPTX})
            calls = [await coding_sandbox._upload_staged_files(backend)]
            # Torn down and provisioned again: the same backend, an empty sandbox.
            backend.file_size = AsyncMock(side_effect=FileNotFoundError("skills/deck/assets/template.pptx"))
            calls.append(await coding_sandbox._upload_staged_files(backend))
            # A backend that cannot tell a file's size gets it on every call.
            backend.file_size = AsyncMock(return_value=None)
            calls.append(await coding_sandbox._upload_staged_files(backend))
            return calls

        calls = await asyncio.create_task(run(), context=contextvars.copy_context())
        assert calls == [["skills/deck/assets/template.pptx"]] * 3


class TestPinsFromMetadata:
    async def test_the_digest_from_metadata_is_the_digest_of_the_files(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.agents.agent_loop.skills.bundle_source import GraphSkillSource
        from harness_core.skills import (
            SkillRef,
            skill_bundle_digest,
            validate_skill_files,
        )

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n", "assets/deck.pptx": _PPTX})
        source = GraphSkillSource(graph)
        files = await source.files("org-1", SkillRef("deploy-service", None))
        assert files is not None

        skill_blobs.documents.clear()  # the digest reads no file
        assert await source.content_digest("org-1", SkillRef("deploy-service", None)) == skill_bundle_digest(
            validate_skill_files(files)
        )

    async def test_a_pin_downloads_only_the_version_it_names(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.agents.agent_loop.skills.bundle_source import GraphSkillSource
        from harness_core.skills import SkillPin, SkillRef

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"assets/deck.pptx": _PPTX})
        source = GraphSkillSource(graph)
        old = await source.content_digest("org-1", SkillRef("deploy-service", None))
        await store.update_skill("deploy-service", _SKILL_MD, resources={"assets/deck.pptx": _PPTX + b"v2"})
        assert old is not None

        reads: list[str] = []
        original = skill_blobs.get

        async def counted(org_id: str, document_id: str) -> bytes:
            reads.append(document_id)
            return await original(org_id, document_id)

        skill_blobs.get = counted  # type: ignore[method-assign]
        files = await source.pinned_files("org-1", SkillPin("deploy-service", old))
        assert files["assets/deck.pptx"] == _PPTX
        assert len(reads) == 1


def _migrator(graph: FakeGraphProvider) -> GraphSkillStore:
    return GraphSkillStore(graph, "org-1", "migration", visibility=SkillVisibility.everyone())


class TestMoveWritesOnlyTheFileColumns:
    async def test_an_author_erasure_and_an_audit_entry_written_during_the_move_stay(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        original = skill_blobs.put

        async def erased_meanwhile(*args: str | bytes) -> str:
            graph._col(_SKILLS)[_KEY].update({"createdBy": None, "authorFormer": True, "auditActions": ["created"]})
            return await original(*args)

        skill_blobs.put = erased_meanwhile  # type: ignore[method-assign]
        assert await _migrator(graph).move_inline_files("deploy-service") == (1, 0, 0)
        doc = graph._col(_SKILLS)[_KEY]
        assert (doc["createdBy"], doc["authorFormer"], doc["auditActions"]) == (None, True, ["created"])
        assert doc["resourceContents"] == []

    async def test_a_writer_that_read_before_the_move_misses_instead_of_writing_the_files_back(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        stale = int(graph._col(_SKILLS)[_KEY]["updatedAtTimestamp"])

        await _migrator(graph).move_inline_files("deploy-service")
        with pytest.raises(SkillConflictError):
            await store.rename("deploy-service", "Deploy", expected_updated_at=stale)
        assert graph._col(_SKILLS)[_KEY]["resourceContents"] == []

    async def test_a_skill_written_once_during_its_move_is_read_again_and_moved_in_the_same_pass(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        original = graph.update_node_fields_if_match
        calls = 0

        async def edited_once(*args: object, **kwargs: object) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                graph._col(_SKILLS)[_KEY]["updatedAtTimestamp"] += 1  # an edit lands first
                return False
            return await original(*args, **kwargs)

        graph.update_node_fields_if_match = edited_once  # type: ignore[method-assign]
        assert await _migrator(graph).move_inline_files("deploy-service") == (1, 0, 0)
        assert skill_blobs.puts == 1

    async def test_a_version_holding_both_shapes_is_finished_and_its_legacy_map_cleared(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "old"})
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it hard."))
        (version,) = graph._col(_VERSIONS).values()
        # An older writer merged its inline files into a moved version (Neo4j and PostgreSQL merge an upsert).
        version.update({"resourcePaths": ["notes.md"], "resourceContents": ["newer"], "resources": "{}"})

        files = await store.content_files("deploy-service", "1.0.0")
        assert files is not None and files["notes.md"] == "newer"  # the inline files are the last written
        assert await _migrator(graph).move_inline_files("deploy-service") == (1, 0, 0)
        (version,) = graph._col(_VERSIONS).values()
        assert version["resourceContents"] == [] and "resources" not in version
        files = await store.content_files("deploy-service", "1.0.0")
        assert files is not None and files["notes.md"] == "newer"

    async def test_a_version_erased_during_its_move_fails_nothing_and_its_new_files_go(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it hard."))
        (key,) = graph._col(_VERSIONS)
        _make_legacy(graph._col(_VERSIONS)[key], {"scripts/only-here.py": "x"})
        original = skill_blobs.put

        async def erased_meanwhile(*args: str | bytes) -> str:
            graph._col(_VERSIONS).pop(key)
            return await original(*args)

        skill_blobs.put = erased_meanwhile  # type: ignore[method-assign]
        assert await _migrator(graph).move_inline_files("deploy-service") == (0, 0, 0)
        assert skill_blobs.documents == {}


class TestMalformedDocuments:
    @pytest.mark.parametrize(
        "columns",
        [
            {"resourcePaths": ["a.md", "b.md"], "resourceContents": ["a"]},
            {"resourcePaths": ["a.md"], "resourceContents": [None]},
        ],
    )
    async def test_one_is_skipped_and_counted_and_the_others_still_move(self, columns: dict[str, Any]) -> None:
        from app.agents.agent_loop.skills.resource_blobs import (
            SkillResourcesUnavailable,
        )

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.create_skill("broken", _SKILL_MD.replace("deploy-service", "broken"))
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        broken = graph._col(_SKILLS)["org-1_broken"]
        _make_legacy(broken, {})
        broken.update(columns)
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])  # type: ignore[attr-defined]
        config = MagicMock(get_config=AsyncMock(return_value=None), set_config=AsyncMock())

        result = await run_skill_resources_blob_migration(config, graph, MagicMock())

        assert (result["moved"], result["unreadable"], result["failed_orgs"]) == (1, 1, 0)
        assert result["done"] is True  # no pass can move it, so it does not keep the job running
        with pytest.raises(SkillResourcesUnavailable):
            await store.get_resources("broken")
        assert await store.get_skill("broken") is not None  # the listing still reads


class TestMisalignedBlobColumns:
    async def test_misaligned_arrays_are_refused_never_paired_up(self) -> None:
        from app.agents.agent_loop.skills.resource_blobs import (
            SkillResourcesUnavailable,
        )

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"a.md": "a", "b.md": "b"})
        doc = graph._col(_SKILLS)[_KEY]
        doc["resourceDocIds"] = doc["resourceDocIds"][1:]  # an older writer's partial write
        with pytest.raises(SkillResourcesUnavailable):
            await store.get_resources("deploy-service")
        with pytest.raises(SkillResourcesUnavailable):
            await store.content_manifest("deploy-service")

    async def test_no_paths_left_reads_as_no_files(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"a.md": "a"})
        # An older writer removed the last file: it writes the inline arrays empty, and leaves the others.
        graph._col(_SKILLS)[_KEY].update({"resourcePaths": [], "resourceContents": []})
        assert await store.get_resources("deploy-service") == {}


class TestWritesOnDocumentsFromBeforeBlobStorage:
    async def test_delete_of_an_inline_document_needs_no_blob_storage(self) -> None:
        from app.agents.agent_loop.skills.resource_blobs import (
            configure_skill_resource_blobs,
        )

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        configure_skill_resource_blobs(None)  # storage is not reachable from here

        assert await store.delete_skill("deploy-service") is True
        assert graph._col(_SKILLS) == {} and graph._col(_VERSIONS) == {}

    async def test_rollback_stores_none_of_the_archived_files_the_skill_already_holds(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it hard."))
        (version,) = graph._col(_VERSIONS).values()
        _make_legacy(version, {"notes.md": "n"})
        puts = skill_blobs.puts

        await store.rollback("deploy-service", "1.0.0")
        assert skill_blobs.puts == puts
        assert await store.get_resources("deploy-service") == {"notes.md": "n"}

    async def test_a_removed_or_replaced_file_is_kept_for_the_version_a_file_change_saves(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"keep.md": "keep", "gone.md": "gone", "swap.md": "old"})

        assert await store.remove_resource("deploy-service", "gone.md") is True
        # The version saved by the change names every file the skill had, so a rollback brings gone.md back.
        assert sorted(skill_blobs.documents.values()) == [b"gone", b"keep", b"old"]
        _make_legacy(graph._col(_SKILLS)[_KEY], {"keep.md": "keep", "swap.md": "old"})
        skill_blobs.documents.clear()
        assert await store.write_resource("deploy-service", "swap.md", "new") is True
        assert sorted(skill_blobs.documents.values()) == [b"keep", b"new", b"old"]

    async def test_skill_md_counts_towards_the_per_skill_cap(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.validator import (
            SkillFormatError,
        )

        store = _store(FakeGraphProvider())
        with (
            patch("app.agent_loop_lib.modules.providers.skills.validator.MAX_SKILL_RESOURCE_BYTES", 10),
            pytest.raises(SkillFormatError, match="per-skill limit"),
        ):
            await store.create_skill("deploy-service", _SKILL_MD, resources={"a.md": "a"})


class TestErasureOfDeletedSkills:
    async def test_a_deleted_skill_of_the_conversation_loses_its_version_log_and_files(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]
        await delete_keeping_history(store, "deploy-service")
        assert graph._col(_VERSIONS) and skill_blobs.documents

        assert await erase_session_learned_skills(graph, "org-1", "conv-2") == (0, False)
        assert graph._col(_VERSIONS)
        assert await erase_session_learned_skills(graph, "org-1", "conv-1") == (1, False)
        assert graph._col(_VERSIONS) == {} and skill_blobs.documents == {}

    async def test_a_skill_created_again_during_the_sweep_keeps_its_versions_and_files(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]
        await delete_keeping_history(store, "deploy-service")
        gone = set(graph._col(_VERSIONS))
        read, created = graph.get_nodes_by_filters, []

        async def successor_mid_sweep(collection: str, filters: dict, *args: object, **kwargs: object) -> list:
            if collection == _VERSIONS and "name" in filters and not created:
                created.append(True)  # after the sweep picked its targets, as the erase reads the versions
                await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "successor"})
                await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it hard."))
            return await read(collection, filters, *args, **kwargs)

        graph.get_nodes_by_filters = successor_mid_sweep  # type: ignore[method-assign]
        assert await erase_session_learned_skills(graph, "org-1", "conv-1") == (1, False)
        graph.get_nodes_by_filters = read  # type: ignore[method-assign]
        kept = set(graph._col(_VERSIONS))
        assert kept and not kept & gone
        assert await store.get_resource("deploy-service", "notes.md") == "successor"
        assert (await store.get_version("deploy-service", "1.0.0")) is not None

    @staticmethod
    def _recreated_at(graph: FakeGraphProvider, store: GraphSkillStore, when: Callable[[str, dict], bool]) -> list:
        """Deletes the skill and creates it again under its name, once, when the read ``when`` selects runs."""
        read, done = graph.get_nodes_by_filters, []

        async def recreate_first(collection: str, filters: dict, *args: object, **kwargs: object) -> list:
            if not done and when(collection, filters):
                done.append(True)
                await store.delete_skill("deploy-service")
                await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "successor"})
                await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it hard."))
            return await read(collection, filters, *args, **kwargs)

        graph.get_nodes_by_filters = recreate_first  # type: ignore[method-assign]
        return done

    @staticmethod
    async def _the_successor_is_whole(graph: FakeGraphProvider, store: GraphSkillStore, gone: str) -> None:
        doc = graph._col(_SKILLS)[_KEY]
        assert doc["generation"] != gone
        assert {v.get("generation") for v in graph._col(_VERSIONS).values()} == {doc["generation"]}
        assert await store.get_resource("deploy-service", "notes.md") == "successor"

    async def test_a_conversation_skill_created_again_before_its_erase_is_left_whole(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it now."))
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]
        gone = graph._col(_SKILLS)[_KEY]["generation"]
        # As the erase reads the skill's versions: after it chose the skill and read it again.
        done = self._recreated_at(graph, store, lambda c, f: c == _VERSIONS and "name" in f)
        await erase_session_learned_skills(graph, "org-1", "conv-1")
        assert done
        await self._the_successor_is_whole(graph, store, gone)

    async def test_an_author_erasure_leaves_a_skill_created_again_after_it_listed_them(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.graph_store import erase_skill_author

        graph = FakeGraphProvider()
        store = GraphSkillStore(graph, "org-1", "user-1")
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        gone = graph._col(_SKILLS)[_KEY]["generation"]
        # As the erasure reads the versions: after it listed the skills.
        done = self._recreated_at(graph, store, lambda c, f: c == _VERSIONS and "name" not in f)
        assert await erase_skill_author(graph, "org-1", ["user-1"]) == (0, 0)
        assert done
        await self._the_successor_is_whole(graph, store, gone)

    async def test_an_author_erasure_judges_a_deleted_skill_by_its_last_version(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.graph_store import erase_skill_author

        graph = FakeGraphProvider()
        store = GraphSkillStore(graph, "org-1", "user-1")
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        await delete_keeping_history(store, "deploy-service")
        await store.create_skill("shared-one", _SKILL_MD.replace("deploy-service", "shared-one"))
        graph._col(_SKILLS)["org-1_shared-one"]["scope"] = "org"
        await delete_keeping_history(store, "shared-one")

        assert await erase_skill_author(graph, "org-1", ["user-1"]) == (0, 0)  # a deleted skill's history is not counted
        (left,) = graph._col(_VERSIONS).values()
        assert left["name"] == "shared-one" and left.get("createdBy") is None
        assert skill_blobs.documents == {}


class TestRunsOfTheMigration:
    def _counts(self, **kw: object) -> dict[str, object]:
        return {"skills": 1, "moved": 0, "later": 0, "unreadable": 0, "lead_lost": False, "failed_org_ids": [], **kw}

    async def test_the_flag_waits_for_a_pass_that_moved_nothing(self) -> None:
        config = MagicMock(get_config=AsyncMock(return_value=None), set_config=AsyncMock())
        reverted = AsyncMock(side_effect=[self._counts(moved=3), self._counts(moved=1)])
        with patch("app.migrations.skill_resources_blob_migration.migrate_all_orgs", reverted):
            result = await run_skill_resources_blob_migration(config, MagicMock(), MagicMock())
        assert (result["done"], result["moved"]) == (False, 4)
        config.set_config.assert_not_awaited()

        confirmed = AsyncMock(side_effect=[self._counts(moved=3), self._counts(moved=0)])
        with patch("app.migrations.skill_resources_blob_migration.migrate_all_orgs", confirmed):
            assert (await run_skill_resources_blob_migration(config, MagicMock(), MagicMock()))["done"] is True
        config.set_config.assert_awaited_once()

    async def test_losing_the_lock_stops_the_pass(self) -> None:
        from app.migrations.skill_resources_blob_migration import migrate_all_orgs

        graph = FakeGraphProvider()
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}, {"_key": "org-2"}])  # type: ignore[attr-defined]
        for org in ("org-1", "org-2"):
            await GraphSkillStore(graph, org, "user-1").create_skill("deploy-service", _SKILL_MD)
            _make_legacy(graph._col(_SKILLS)[f"{org}_deploy-service"], {"scripts/run.py": "run"})

        counts = await migrate_all_orgs(graph, MagicMock(), AsyncMock(return_value=False))
        assert counts["lead_lost"] is True and counts["moved"] == 1 and counts["failed_org_ids"] == []
        assert graph._col(_SKILLS)["org-2_deploy-service"]["resourceContents"] == ["run"]

    async def test_an_org_lists_only_names_before_its_skills_turn(self) -> None:
        from app.migrations.skill_resources_blob_migration import migrate_org

        graph = FakeGraphProvider()
        await _store(graph).create_skill("deploy-service", _SKILL_MD)
        reads: list[tuple[dict[str, Any], Any]] = []
        original = graph.get_nodes_by_filters

        async def spied(
            collection: str, filters: dict[str, Any], return_fields: list[str] | None = None, **kw: bool,
        ) -> list[dict[str, Any]]:
            reads.append((filters, return_fields))
            return await original(collection, filters, return_fields, **kw)

        graph.get_nodes_by_filters = spied  # type: ignore[method-assign]
        await migrate_org(graph, "org-1")  # type: ignore[arg-type]
        assert [fields for filters, fields in reads if "name" not in filters] == [["name"], ["name"]]

    async def test_a_failing_run_waits_longer_each_time_and_names_the_failed_orgs(self) -> None:
        from app.migrations import skill_resources_blob_migration as migration

        lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock())
        container = MagicMock()
        logger = container.logger.return_value
        container.config_service.return_value = MagicMock(get_config=AsyncMock(return_value=None), set_config=AsyncMock())
        failing = AsyncMock(side_effect=[self._counts(failed_org_ids=["org-9"])] * 3 + [RuntimeError("storage")] * 3)
        delays: list[float] = []

        class Stop(Exception):
            pass

        async def sleep(seconds: float) -> None:
            delays.append(seconds)
            if len(delays) > 6:
                raise Stop

        with (
            patch("app.modules.indexing.vector_membership_backfill.VectorMembershipBackfillLeaderLock", return_value=lock),
            patch("app.services.messaging.utils.MessagingUtils._get_redis_config", AsyncMock(return_value={})),
            patch.object(migration, "migrate_all_orgs", failing),
            patch.object(migration.asyncio, "sleep", sleep),
            pytest.raises(Stop),
        ):
            await migration.run_skill_resources_blob_migration_loop(
                container, MagicMock(), startup_grace_seconds=1, retry_seconds=10, max_retry_seconds=40,
            )
        assert delays == [1, 10, 20, 40, 40, 40, 40]
        assert any("org-9" in str(c.args) for c in logger.warning.call_args_list)


class TestDamagedFilesAndToolErrors:
    async def test_a_file_that_no_longer_matches_its_hash_is_damaged_not_unavailable(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.resource_blobs import SkillResourcesDamaged

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        (doc_id,) = skill_blobs.documents
        skill_blobs.documents[doc_id] = b"tampered"

        with pytest.raises(SkillResourcesDamaged):
            await store.get_resources("deploy-service")

    async def test_a_file_gone_from_storage_is_damaged(self) -> None:
        from app.agents.agent_loop.skills.resource_blobs import (
            SkillResourcesDamaged,
            SkillResourcesUnavailable,
            StorageSkillResourceBlobs,
        )
        from app.modules.transformers.blob_storage import StorageDocumentNotFoundError

        blobs = StorageSkillResourceBlobs(MagicMock(), MagicMock())
        blobs._blobs = MagicMock()  # pyright: ignore[reportPrivateUsage]
        blobs._blobs.read_binary_from_storage = AsyncMock(side_effect=StorageDocumentNotFoundError("gone"))  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(SkillResourcesDamaged):
            await blobs.get("org-1", "doc")
        blobs._blobs.read_binary_from_storage = AsyncMock(side_effect=TimeoutError())  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(SkillResourcesUnavailable) as down:
            await blobs.get("org-1", "doc")
        assert not isinstance(down.value, SkillResourcesDamaged)

    async def test_the_runtime_manager_turns_unreadable_files_into_tool_errors(self) -> None:
        from app.agent_loop_lib.core.exceptions import RegistryError
        from app.agents.agent_loop.skills.labelled_manager import (
            ReadableFilesSkillManager,
        )
        from app.agents.agent_loop.skills.resource_blobs import (
            SkillResourcesDamaged,
            SkillResourcesUnavailable,
        )

        inner = AsyncMock()
        inner.get_resources.side_effect = SkillResourcesUnavailable("down")
        inner.load_resource.side_effect = SkillResourcesDamaged("gone")
        manager = ReadableFilesSkillManager(inner)
        with pytest.raises(RegistryError, match="can't be read right now"):
            await manager.get_resources("deploy-service")
        with pytest.raises(RegistryError, match="missing or damaged"):
            await manager.load_resource("deploy-service", "notes.md")

    async def test_load_skill_reports_an_unreadable_file_instead_of_failing(self) -> None:
        from app.agent_loop_lib.tools.builtin.data.skills import LoadSkillTool
        from app.agents.agent_loop.skills.labelled_manager import (
            ReadableFilesSkillManager,
        )
        from app.agents.agent_loop.skills.resource_blobs import SkillResourcesDamaged

        graph = FakeGraphProvider()
        await _store(graph).create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        inner = AsyncMock()
        inner.activate_skill.return_value = await _store(graph).get_skill("deploy-service")
        inner.get_resources.side_effect = SkillResourcesDamaged("a skill file is gone from storage")

        out = await asyncio.create_task(
            LoadSkillTool(ReadableFilesSkillManager(inner)).execute(name="deploy-service"),  # type: ignore[arg-type]
            context=contextvars.copy_context(),
        )
        assert out.success is True
        assert "missing or damaged" in str(out.data["error"])


class TestFileAndFolderOfOneName:
    @pytest.mark.parametrize(
        "paths",
        [["notes.txt", "notes.txt/x.txt"], ["data", "data/inner.txt"], ["a/b", "a/b/c/d.txt"], ["Data", "data/x"]],
    )
    def test_a_path_that_is_a_file_and_a_folder_is_refused(self, paths: list[str]) -> None:
        from app.agent_loop_lib.modules.providers.skills.validator import (
            SkillFormatError,
            SkillValidator,
        )

        with pytest.raises(SkillFormatError, match="is a file"):
            SkillValidator().validate_resource_sizes(dict.fromkeys(paths, 1))

    def test_siblings_and_shared_prefixes_are_fine(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.validator import SkillValidator

        SkillValidator().validate_resource_sizes(dict.fromkeys(["data.txt", "data/x", "datax/y", "a/b/c", "a/bc"], 1))

    async def test_upload_into_a_file_path_is_refused(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.agent_loop_lib.modules.providers.skills.validator import (
            SkillFormatError,
        )

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.txt": "n"})
        with pytest.raises(SkillFormatError):
            await store.write_resource("deploy-service", "notes.txt/x.txt", "x")
        assert len(skill_blobs.documents) == 1


class TestStoredFilesOfAFailedWriteArePurged:
    async def test_a_create_whose_later_file_fails_leaves_no_stored_files(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.resource_blobs import (
            SkillResourcesUnavailable,
        )

        original = skill_blobs.put
        calls = 0

        async def second_fails(*args: object) -> str:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise SkillResourcesUnavailable("storage down")
            return await original(*args)  # type: ignore[arg-type]

        skill_blobs.put = second_fails  # type: ignore[method-assign]
        graph = FakeGraphProvider()
        with pytest.raises(SkillResourcesUnavailable):
            await _store(graph).create_skill("deploy-service", _SKILL_MD, resources={"a.md": "a", "b.md": "b"})
        assert skill_blobs.documents == {}
        assert _KEY not in graph._col(_SKILLS)  # pyright: ignore[reportPrivateUsage]


class TestFileChangesAreVersions:
    async def test_each_version_keeps_the_files_it_had_and_rollback_restores_them(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"t.docx": _PPTX, "a.md": "a"})
        await store.write_resource("deploy-service", "t.docx", _PPTX + b"v2")
        await store.write_resource("deploy-service", "b.md", "b")
        await store.remove_resource("deploy-service", "a.md")

        assert (await store.get_skill("deploy-service")).metadata.version == "1.0.3"  # type: ignore[union-attr]
        first = await store.get_version("deploy-service", "1.0.0")
        assert first is not None and sorted(p for ps in first.resources.values() for p in ps) == ["a.md", "t.docx"]

        await store.rollback("deploy-service", "1.0.0")
        assert await store.get_resources("deploy-service") == {"t.docx": _PPTX, "a.md": "a"}
        versions = {v.version: v.summary for v in await store.list_versions("deploy-service")}
        assert versions["1.0.1"] == "Updated file t.docx"

    async def test_a_file_write_that_loses_a_race_is_a_conflict_and_leaves_no_stored_file(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"a.md": "a"})
        before = set(skill_blobs.documents)

        async def lost(*_args: object, **_kwargs: object) -> bool:
            return False

        graph.update_node_if_match = lost  # type: ignore[method-assign]
        with pytest.raises(SkillConflictError):
            await store.write_resource("deploy-service", "b.md", "b")
        assert set(skill_blobs.documents) == before

    @pytest.mark.parametrize(("path", "message"), [
        ("a<b>.md", "'<' or '>'"), ("a//b.md", "plain file path"), ("./a.md", "plain file path"),
        ("dir/", "plain file path"), ("a/../b.md", "traversal"),
    ])
    def test_path_messages_name_the_problem(self, path: str, message: str) -> None:
        from app.agent_loop_lib.modules.providers.skills.validator import (
            SkillFormatError,
            SkillValidator,
        )

        with pytest.raises(SkillFormatError, match=message):
            SkillValidator().validate_resource_path(path)


class TestRequiredSkillsTheAgentCantUse:
    async def test_load_skill_names_a_required_skill_it_could_not_stage(self) -> None:
        from app.agent_loop_lib.core.exceptions import RegistryError
        from app.agent_loop_lib.tools.builtin.data.skills import LoadSkillTool

        graph = FakeGraphProvider()
        store = _store(graph)
        md = _SKILL_MD.replace("description:", "metadata:\n  agent-loop:\n    requires: [hidden-helper]\ndescription:", 1)
        await store.create_skill("deploy-service", md)
        skill = await store.get_skill("deploy-service")
        assert skill is not None and skill.metadata.requires == ["hidden-helper"]
        manager = AsyncMock()

        async def activate(name: str, *_args: object) -> object:
            if name == "deploy-service":
                return skill
            raise RegistryError(f"Skill {name!r} is not assigned to this agent")

        manager.activate_skill.side_effect = activate
        manager.get_resources.return_value = {}

        out = await asyncio.create_task(
            LoadSkillTool(manager).execute(name="deploy-service"), context=contextvars.copy_context(),  # type: ignore[arg-type]
        )
        assert out.data["missing_required_skills"] == ["hidden-helper"]
