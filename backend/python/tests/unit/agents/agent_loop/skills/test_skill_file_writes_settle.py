"""What a skill file write leaves behind when it fails or meets damaged storage (`graph_store.py`), and the paths
and sizes it refuses (`validator.py`, `builtin_seeder.py`).

A write whose commit misses purges the files it stored; one whose commit may have landed (a lost reply) keeps
those its saved version names. Uploading a file again repairs a missing one, a rollback never replaces a working
version with one whose files are gone, and a full replacement repairs file columns that can't be read.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.agent_loop_lib.modules.providers.skills import validator as validator_module
from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError
from app.agent_loop_lib.modules.providers.skills.validator import (
    SkillFormatError,
    SkillValidator,
)
from app.agents.agent_loop.skills.builtin_seeder import BuiltinSkillSeeder
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.agents.agent_loop.skills.resource_blobs import SkillResourcesDamaged
from tests.support.skill_stores import delete_keeping_history
from tests.unit.agents.adapter.test_skills_graph_store import (
    _SKILL_MD,
    FakeGraphProvider,
)

if TYPE_CHECKING:
    from pathlib import Path

    from tests.support.skill_blobs import InMemorySkillResourceBlobs

_NAME = "deploy-service"
_KEY = "org-1_deploy-service"
_SKILLS = "agentSkills"
_VERSIONS = "agentSkillVersions"


def _store(graph: FakeGraphProvider) -> GraphSkillStore:
    return GraphSkillStore(graph, "org-1", "user-1")


def _id_of(blobs: InMemorySkillResourceBlobs, data: bytes) -> str:
    return next(d for d, b in blobs.documents.items() if b == data)


class TestPaths:
    @pytest.mark.parametrize("path", [".", "skill.md/note.txt", "SKILL.MD/x.md", "SKILL.md"])
    def test_a_path_that_cannot_sit_beside_skill_md_is_refused(self, path: str) -> None:
        with pytest.raises(SkillFormatError):
            SkillValidator().validate_resource_path(path)

    def test_a_nested_path_is_still_valid(self) -> None:
        SkillValidator().validate_resource_path("assets/note.txt")
        SkillValidator().validate_resource_path("docs/skill.md")

    def test_skill_md_is_held_to_the_per_file_limit(self) -> None:
        with (
            patch.object(validator_module, "MAX_RESOURCE_FILE_BYTES", 10),
            pytest.raises(SkillFormatError, match="SKILL.md is 11 bytes"),
        ):
            SkillValidator().validate_resource_sizes({"a.md": 1}, skill_md_bytes=11)


class TestSeeder:
    def test_two_packs_of_one_name_are_refused(self, tmp_path: Path) -> None:
        for root in ("one", "two"):
            pack = tmp_path / root / _NAME
            pack.mkdir(parents=True)
            (pack / "SKILL.md").write_text(_SKILL_MD, encoding="utf-8")
        with pytest.raises(RuntimeError, match=f"more than one pack named {_NAME}"):
            BuiltinSkillSeeder([str(tmp_path / "one"), str(tmp_path / "two")])


class TestFailedCommits:
    async def test_a_file_write_that_loses_purges_its_file(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        with (
            patch.object(graph, "update_node_if_match", return_value=False),
            pytest.raises(SkillConflictError),
        ):
            await store.write_resource(_NAME, "b.md", "b")
        assert sorted(skill_blobs.documents.values()) == [b"a"]

    async def test_a_file_write_whose_reply_was_lost_keeps_the_file_it_saved(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        landed = graph.update_node_if_match

        async def lost_reply(*args: object, **kwargs: object) -> bool:
            assert await landed(*args, **kwargs)  # type: ignore[arg-type]
            raise TimeoutError("reply lost")

        with patch.object(graph, "update_node_if_match", lost_reply), pytest.raises(TimeoutError):
            await store.write_resource(_NAME, "b.md", "b")
        assert await store.get_resource(_NAME, "b.md") == "b"

    async def test_a_lost_reply_then_a_failed_read_of_the_skill_keeps_the_file(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        landed = graph.update_node_if_match
        read = graph.get_document
        graph_down = False

        async def lost_reply(*args: object, **kwargs: object) -> bool:
            nonlocal graph_down
            assert await landed(*args, **kwargs)  # type: ignore[arg-type]
            graph_down = True
            raise TimeoutError("reply lost")

        async def failing_read(key: str, collection: str, transaction: str | None = None, *,
                               raise_on_error: bool = False) -> dict | None:
            if graph_down:
                if raise_on_error:
                    raise TimeoutError("graph down")
                return None  # what a provider answers for a failed read without raise_on_error
            return await read(key, collection, transaction, raise_on_error=raise_on_error)

        with (
            patch.object(graph, "update_node_if_match", lost_reply),
            patch.object(graph, "get_document", failing_read),
            pytest.raises(TimeoutError),
        ):
            await store.write_resource(_NAME, "b.md", "b")
        assert await store.get_resource(_NAME, "b.md") == "b"

    async def test_a_create_whose_reply_was_lost_keeps_its_files_when_the_skill_cannot_be_read(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        landed = graph.create_node_if_absent
        read = graph.get_document
        graph_down = False

        async def lost_reply(*args: object, **kwargs: object) -> bool:
            nonlocal graph_down
            assert await landed(*args, **kwargs)  # type: ignore[arg-type]
            graph_down = True
            raise TimeoutError("reply lost")

        async def failing_read(key: str, collection: str, transaction: str | None = None, *,
                               raise_on_error: bool = False) -> dict | None:
            if graph_down:
                if raise_on_error:
                    raise TimeoutError("graph down")
                return None
            return await read(key, collection, transaction, raise_on_error=raise_on_error)

        with (
            patch.object(graph, "create_node_if_absent", lost_reply),
            patch.object(graph, "get_document", failing_read),
            pytest.raises(TimeoutError),
        ):
            await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        assert await store.get_resource(_NAME, "a.md") == "a"

    async def test_a_create_whose_reply_was_lost_keeps_files_a_version_names_after_a_delete(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        landed = graph.create_node_if_absent

        async def landed_then_deleted(*args: object, **kwargs: object) -> bool:
            assert await landed(*args, **kwargs)  # type: ignore[arg-type]
            # archives the version that names the files, and leaves it (as a delete whose cleanup failed)
            assert await delete_keeping_history(_store(graph), _NAME)
            raise TimeoutError("reply lost")

        with patch.object(graph, "create_node_if_absent", landed_then_deleted), pytest.raises(TimeoutError):
            await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        archived = list(graph._col(_VERSIONS).values())
        assert archived and all(doc in skill_blobs.documents for doc in archived[0]["resourceDocIds"])

    async def test_a_full_update_that_loses_purges_what_it_stored(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        with (
            patch.object(graph, "update_node_if_match", return_value=False),
            pytest.raises(SkillConflictError),
        ):
            await store.update_skill(_NAME, _SKILL_MD, resources={"a.md": "a", "c.md": "c"})
        assert sorted(skill_blobs.documents.values()) == [b"a"]

    async def test_files_are_kept_when_the_graph_cannot_say_which_are_named(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        with (
            patch.object(graph, "update_node_if_match", side_effect=TimeoutError("graph down")),
            patch.object(graph, "get_nodes_by_filters", side_effect=TimeoutError("graph down")),
            pytest.raises(TimeoutError),
        ):
            await store.write_resource(_NAME, "b.md", "b")
        assert b"b" in skill_blobs.documents.values()

    async def test_the_size_checked_is_the_saved_versions(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        graph._col(_SKILLS)[_KEY]["version"] = "1.0.9"  # its next version, 1.0.10, is one byte longer
        seen: list[int] = []
        check = SkillValidator.validate_resource_sizes

        def spy(self: SkillValidator, sizes: dict[str, int], *, skill_md_bytes: int = 0) -> None:
            seen.append(skill_md_bytes)
            check(self, sizes, skill_md_bytes=skill_md_bytes)

        with patch.object(SkillValidator, "validate_resource_sizes", spy):
            await store.write_resource(_NAME, "a.md", "a")
        assert seen[-1] == len(graph._col(_SKILLS)[_KEY]["content"].encode("utf-8"))


class TestDamagedFiles:
    async def test_uploading_a_missing_file_again_repairs_it(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"guide.txt": "g"})
        del skill_blobs.documents[_id_of(skill_blobs, b"g")]
        with pytest.raises(SkillResourcesDamaged):
            await store.get_resource(_NAME, "guide.txt")

        assert await store.write_resource(_NAME, "guide.txt", "g")
        assert await store.get_resource(_NAME, "guide.txt") == "g"

    async def test_a_tampered_file_uploaded_again_is_stored_anew(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"guide.txt": "g"})
        skill_blobs.documents[_id_of(skill_blobs, b"g")] = b"tampered"

        assert await store.write_resource(_NAME, "guide.txt", "g")
        assert await store.get_resource(_NAME, "guide.txt") == "g"

    async def test_a_rollback_to_a_version_whose_file_is_gone_changes_nothing(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "old"})
        await store.write_resource(_NAME, "a.md", "new")
        del skill_blobs.documents[_id_of(skill_blobs, b"old")]
        before = dict(graph._col(_SKILLS)[_KEY])

        with pytest.raises(SkillResourcesDamaged):
            await store.rollback(_NAME, "1.0.0")
        assert graph._col(_SKILLS)[_KEY] == before
        assert await store.get_resource(_NAME, "a.md") == "new"

    async def test_a_rollback_to_the_same_content_repairs_a_current_file_that_is_gone(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "g"})
        await store.write_resource(_NAME, "a.md", "h")
        await store.write_resource(_NAME, "a.md", "g")  # the same bytes as 1.0.0, in a blob of its own
        del skill_blobs.documents[graph._col(_SKILLS)[_KEY]["resourceDocIds"][0]]

        await store.rollback(_NAME, "1.0.0")
        assert await store.get_resource(_NAME, "a.md") == "g"

    async def test_a_rollback_to_the_same_content_with_working_files_changes_nothing(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "g"})
        await store.write_resource(_NAME, "a.md", "h")
        await store.write_resource(_NAME, "a.md", "g")
        before = dict(graph._col(_SKILLS)[_KEY])

        await store.rollback(_NAME, "1.0.0")
        assert graph._col(_SKILLS)[_KEY] == before

    async def test_a_rollback_checks_the_size_of_the_version_it_saves(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        await store.write_resource(_NAME, "a.md", "b")
        graph._col(_SKILLS)[_KEY]["version"] = "1.0.9"  # the restored copy saves as 1.0.10, one byte longer
        seen: list[int] = []
        check = SkillValidator.validate_resource_sizes

        def spy(self: SkillValidator, sizes: dict[str, int], *, skill_md_bytes: int = 0) -> None:
            seen.append(skill_md_bytes)
            check(self, sizes, skill_md_bytes=skill_md_bytes)

        with patch.object(SkillValidator, "validate_resource_sizes", spy):
            await store.rollback(_NAME, "1.0.0")
        assert graph._col(_SKILLS)[_KEY]["version"] == "1.0.10"
        assert seen[-1] == len(graph._col(_SKILLS)[_KEY]["content"].encode("utf-8"))

    async def test_a_rollback_over_the_size_limit_writes_nothing(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        await store.write_resource(_NAME, "a.md", "b")
        before = dict(graph._col(_SKILLS)[_KEY])
        versions = len(graph._col(_VERSIONS))
        with (
            patch.object(validator_module, "MAX_SKILL_RESOURCE_BYTES", 1),
            pytest.raises(SkillFormatError),
        ):
            await store.rollback(_NAME, "1.0.0")
        assert graph._col(_SKILLS)[_KEY] == before
        assert len(graph._col(_VERSIONS)) == versions

    async def test_a_full_replacement_repairs_columns_that_cannot_be_paired(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a", "b.md": "b"})
        doc = graph._col(_SKILLS)[_KEY]
        doc["resourceDocIds"] = doc["resourceDocIds"][:1]  # two paths, one document

        await store.update_skill(_NAME, _SKILL_MD.replace("Push it.", "Push it hard."), resources={"c.md": "c"})
        assert await store.get_resources(_NAME) == {"c.md": "c"}
        (archived,) = graph._col(_VERSIONS).values()
        assert len(archived["resourcePaths"]) == 2 and len(archived["resourceDocIds"]) == 1


class TestMigration:
    async def test_the_move_is_bound_to_the_creation_it_read(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        doc = graph._col(_SKILLS)[_KEY]
        for field in ("resourceDocIds", "resourceSizes", "resourceSha256", "resourceContentTypes"):
            doc.pop(field, None)
        doc["resourceContents"] = ["a"]
        expectations: list[dict] = []
        write = graph.update_node_fields_if_match

        async def recorded(key: str, collection: str, updates: dict, expected: dict, *a: object, **kw: object) -> bool:
            expectations.append(expected)
            return await write(key, collection, updates, expected, *a, **kw)  # type: ignore[arg-type]

        with patch.object(graph, "update_node_fields_if_match", recorded):
            moved = await store.move_inline_files(_NAME)
        assert moved.moved == 1
        assert expectations[0]["generation"] == doc["generation"]
        assert hashlib.sha256(b"a").hexdigest() in graph._col(_SKILLS)[_KEY]["resourceSha256"]
