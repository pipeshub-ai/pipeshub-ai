"""Skill files in blob storage: edge shapes, failures and races of the store, its migration and its erasure.

`test_skill_files_in_blob_storage.py` covers the main paths; this file covers what goes wrong around them: empty and
shared files, storage that fails halfway through a write, documents that cannot be paired up, writers racing the
migration, and erasure of a name that was deleted and created again.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import logging
import os
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.modules.providers.skills.base import (
    SkillConflictError,
    SkillStatus,
)
from app.agent_loop_lib.modules.providers.skills.validator import (
    MAX_RESOURCE_FILES,
    SkillFormatError,
)
from app.agents.agent_loop.skills.builtin_seeder import SEED_IDENTITY
from app.agents.agent_loop.skills.graph_store import (
    GraphSkillStore,
    SharedSkillRights,
    SkillVisibility,
    erase_session_learned_skills,
    erase_skill_author,
)
from app.agents.agent_loop.skills.resource_blobs import (
    TEXT_CONTENT_TYPE,
    SkillResourcesUnavailable,
    content_type_for,
)
from app.migrations.skill_resources_blob_migration import (
    migrate_all_orgs,
    migrate_org,
    run_skill_resources_blob_migration,
)
from tests.unit.agents.adapter.test_skills_graph_store import (
    _SKILL_MD,
    FakeGraphProvider,
)

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from pathlib import Path

    from tests.support.skill_blobs import InMemorySkillResourceBlobs

_PPTX = b"PK\x03\x04" + bytes(range(256)) * 4  # not UTF-8
_SKILLS = "agentSkills"
_VERSIONS = "agentSkillVersions"
_NAME = "deploy-service"
_KEY = "org-1_deploy-service"
_EDITED = _SKILL_MD.replace("Push it.", "Push it hard.")
_BLOB_ARRAYS = ("resourcePaths", "resourceDocIds", "resourceSizes", "resourceSha256", "resourceContentTypes")


def _md(name: str) -> str:
    return _SKILL_MD.replace("deploy-service", name)


def _store(graph: FakeGraphProvider, user: str = "user-1", **kw: bool | SharedSkillRights) -> GraphSkillStore:
    return GraphSkillStore(graph, "org-1", user, **kw)


def _migrator(graph: FakeGraphProvider) -> GraphSkillStore:
    return GraphSkillStore(graph, "org-1", "migration", visibility=SkillVisibility.everyone())


def _make_legacy(doc: dict[str, Any], files: dict[str, str]) -> None:
    """A document as written before blob storage: files inline."""
    for field in _BLOB_ARRAYS[1:]:
        doc.pop(field, None)
    doc["resourcePaths"] = sorted(files)
    doc["resourceContents"] = [files[p] for p in sorted(files)]


def _one_org(graph: FakeGraphProvider) -> None:
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])  # type: ignore[attr-defined]


def _named(graph: FakeGraphProvider) -> set[str]:
    """Every blob document a skill or version names."""
    return {
        str(d) for col in (_SKILLS, _VERSIONS) for doc in graph._col(col).values() for d in doc.get("resourceDocIds") or []
    }


def _a_later_clock() -> AbstractContextManager[object]:
    """The usage tracker's clock, a millisecond on with each activation (as it is between a read and a write)."""
    return patch(
        "app.agents.agent_loop.skills.graph_tracker.get_epoch_timestamp_in_ms",
        side_effect=itertools.count(4_000_000_000_000),
    )


def _fail_nth_put(skill_blobs: InMemorySkillResourceBlobs, nth: int) -> None:
    original = skill_blobs.put
    calls = 0

    async def put(*args: object) -> str:
        nonlocal calls
        calls += 1
        if calls == nth:
            raise SkillResourcesUnavailable("the storage service did not store a skill file")
        return await original(*args)

    skill_blobs.put = put  # type: ignore[method-assign]


class TestShapes:
    async def test_a_skill_without_files_is_blob_shaped_and_stores_nothing(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)

        doc = graph._col(_SKILLS)[_KEY]
        assert all(doc[f] == [] for f in (*_BLOB_ARRAYS, "resourceContents"))  # present and empty, not missing
        assert await store.get_resources(_NAME) == {}
        manifest = await store.content_manifest(_NAME)
        assert manifest is not None and list(manifest) == ["SKILL.md"]
        await store.update_skill(_NAME, _EDITED)
        (version,) = graph._col(_VERSIONS).values()
        assert version["resourceDocIds"] == [] and version["resourcePaths"] == []
        assert await _migrator(graph).move_inline_files(_NAME) == (0, 0, 0)
        await store.delete_skill(_NAME)
        assert await _migrator(graph).move_inline_files(_NAME) == (0, 0, 0)
        assert skill_blobs.puts == 0

    async def test_one_content_under_two_paths_is_stored_once_and_outlives_either_path(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a/x.txt": "same", "b/x.txt": "same"})

        assert skill_blobs.puts == 1
        first, second = graph._col(_SKILLS)[_KEY]["resourceDocIds"]
        assert first == second
        assert await store.remove_resource(_NAME, "a/x.txt") is True
        assert await store.get_resource(_NAME, "b/x.txt") == "same"

    async def test_the_same_bytes_as_text_and_as_binary_are_two_files(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        store = _store(FakeGraphProvider())
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.txt": "same", "b.bin": b"same"})
        assert skill_blobs.puts == 2
        assert await store.get_resources(_NAME) == {"a.txt": "same", "b.bin": b"same"}

    async def test_two_skills_never_share_a_file_and_erasing_one_keeps_the_others(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "n"})
        await store.create_skill("other", _md("other"), resources={"notes.md": "n"})
        assert graph._col(_SKILLS)[_KEY]["resourceDocIds"] != graph._col(_SKILLS)["org-1_other"]["resourceDocIds"]
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]

        assert await erase_session_learned_skills(graph, "org-1", "conv-1") == (1, False)
        assert await store.get_resource("other", "notes.md") == "n"
        assert set(skill_blobs.documents) == _named(graph)

    async def test_a_tampered_file_is_refused_on_every_read_path(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        store = _store(FakeGraphProvider())
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "n"})
        (doc_id,) = skill_blobs.documents
        skill_blobs.documents[doc_id] = b"tampered"

        with pytest.raises(SkillResourcesUnavailable):
            await store.get_resource(_NAME, "notes.md")
        with pytest.raises(SkillResourcesUnavailable):
            await store.content_files(_NAME)
        doc = await store.content_document(_NAME)
        assert doc is not None
        with pytest.raises(SkillResourcesUnavailable):
            await store.document_file_bytes(doc)

    async def test_text_reads_back_as_text_and_any_bytes_as_bytes(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        files: dict[str, str | bytes] = {"a.txt": "text", "b.txt": b"valid utf-8", "c.zzq": b"\x00", "LICENSE": b"MIT"}
        await store.create_skill(_NAME, _SKILL_MD, resources=files)

        doc = graph._col(_SKILLS)[_KEY]
        types = dict(zip(doc["resourcePaths"], doc["resourceContentTypes"], strict=True))
        assert types["a.txt"] == TEXT_CONTENT_TYPE
        assert types["c.zzq"] == types["LICENSE"] == "application/octet-stream"
        assert await store.get_resources(_NAME) == files  # bytes are never decoded, even valid UTF-8

    async def test_empty_files_round_trip(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"empty.txt": "", "empty.bin": b""})

        doc = graph._col(_SKILLS)[_KEY]
        assert doc["resourceSizes"] == [0, 0]
        assert set(doc["resourceSha256"]) == {hashlib.sha256(b"").hexdigest()}
        assert await store.get_resource(_NAME, "empty.txt") == ""
        assert await store.get_resource(_NAME, "empty.bin") == b""

    async def test_a_document_holding_only_the_nested_map_is_read_and_then_moved_with_the_map_removed(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        doc = graph._col(_SKILLS)[_KEY]
        for field in (*_BLOB_ARRAYS, "resourceContents"):
            doc.pop(field)
        doc["resources"] = {"scripts/run.py": "run"}  # the first Arango documents

        assert await store.get_resources(_NAME) == {"scripts/run.py": "run"}
        skill = await store.get_skill(_NAME)
        assert skill is not None and skill.resources == {"scripts": ["scripts/run.py"]}
        assert await _migrator(graph).move_inline_files(_NAME) == (1, 0, 0)
        doc = graph._col(_SKILLS)[_KEY]
        assert "resources" not in doc and doc["resourcePaths"] == ["scripts/run.py"] and len(doc["resourceDocIds"]) == 1
        assert await store.get_resources(_NAME) == {"scripts/run.py": "run"}

    async def test_a_write_to_a_document_holding_only_the_map_stores_its_files(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        doc = graph._col(_SKILLS)[_KEY]
        for field in (*_BLOB_ARRAYS, "resourceContents"):
            doc.pop(field)
        doc["resources"] = {"old.md": "old"}

        assert await store.write_resource(_NAME, "new.md", "new") is True
        doc = graph._col(_SKILLS)[_KEY]
        assert doc["resourceContents"] == [] and len(doc["resourceDocIds"]) == 2
        # A file change saves a new version: the whole document is written, without the old map.
        assert "resources" not in doc
        assert await store.get_resources(_NAME) == {"old.md": "old", "new.md": "new"}


class TestDocumentsThatCannotBeRead:
    @pytest.mark.parametrize(
        "bad", [{"resourceSizes": ["abc"]}, {"resourceSizes": [None]}, {"resourcePaths": [7]}],
    )
    async def test_a_value_of_the_wrong_type_is_unreadable_and_skipped_not_a_failed_org(
        self, bad: dict[str, Any], skill_blobs: InMemorySkillResourceBlobs, caplog: pytest.LogCaptureFixture,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "n"})
        await store.create_skill("good", _md("good"))
        _make_legacy(graph._col(_SKILLS)["org-1_good"], {"run.py": "run"})
        doc = graph._col(_SKILLS)[_KEY]
        doc.update(bad)
        doc["resources"] = "{}"  # a leftover legacy map, so the migration looks at it
        _one_org(graph)
        config = MagicMock(get_config=AsyncMock(return_value=None), set_config=AsyncMock())

        with caplog.at_level(logging.WARNING, logger="app.agents.agent_loop.skills.graph_store"):
            result = await run_skill_resources_blob_migration(config, graph, MagicMock())

        assert (result["moved"], result["unreadable"], result["failed_orgs"], result["done"]) == (1, 1, 0, True)
        assert any(_KEY in r.getMessage() for r in caplog.records)  # the skipped document is named
        with pytest.raises(SkillResourcesUnavailable):
            await store.get_resources(_NAME)
        with pytest.raises(SkillResourcesUnavailable):
            await store.write_resource(_NAME, "more.md", "m")
        assert await store.get_skill(_NAME) is not None  # the listing still reads

    def _broken(self, graph: FakeGraphProvider) -> dict[str, Any]:
        doc = graph._col(_SKILLS)[_KEY]
        _make_legacy(doc, {})
        doc.update({"resourcePaths": ["a.md", "b.md"], "resourceContents": ["a"]})
        return doc

    async def test_no_write_lands_partly_on_a_document_whose_files_cannot_be_paired(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        before = dict(self._broken(graph))

        with pytest.raises(SkillResourcesUnavailable):
            await store.write_resource(_NAME, "c.md", "c")
        with pytest.raises(SkillResourcesUnavailable):
            await store.remove_resource(_NAME, "a.md")
        with pytest.raises(SkillResourcesUnavailable):
            await store.update_skill(_NAME, _EDITED)  # it would keep files it cannot read
        assert graph._col(_SKILLS)[_KEY] == before
        assert graph._col(_VERSIONS) == {} and skill_blobs.puts == 0

    async def test_such_a_skill_is_repaired_by_writing_its_files_again(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        self._broken(graph)

        await store.update_skill(_NAME, _EDITED, resources={"a.md": "a", "b.md": "b"})
        assert await store.get_resources(_NAME) == {"a.md": "a", "b.md": "b"}
        # Its earlier version stays as unreadable as the document was, never paired up.
        with pytest.raises(SkillResourcesUnavailable):
            await store.content_files(_NAME, "1.0.0")

    async def test_such_a_skill_can_be_deleted(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        self._broken(graph)

        assert await store.delete_skill(_NAME) is True
        assert _KEY not in graph._col(_SKILLS)
        (version,) = graph._col(_VERSIONS).values()
        assert (version["resourcePaths"], version["resourceContents"]) == (["a.md", "b.md"], ["a"])
        with pytest.raises(SkillResourcesUnavailable):
            await store.content_files(_NAME, "1.0.0")

    async def test_a_null_content_is_not_written_into_the_snapshot(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        doc = graph._col(_SKILLS)[_KEY]
        _make_legacy(doc, {})
        doc.update({"resourcePaths": ["a.md"], "resourceContents": [None]})

        assert await store.delete_skill(_NAME) is True  # the fake refuses what Neo4j refuses: a null in a list
        (version,) = graph._col(_VERSIONS).values()
        assert (version["resourcePaths"], version["resourceContents"]) == (["a.md"], [])


class TestLimitsAtTheStore:
    async def test_an_edit_that_grows_only_skill_md_past_the_cap_writes_nothing(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.bin": b"x" * 10})
        before, puts = dict(graph._col(_SKILLS)[_KEY]), skill_blobs.puts
        skill_blobs.documents.clear()  # the budget reads no file

        with (
            patch("app.agent_loop_lib.modules.providers.skills.validator.MAX_SKILL_RESOURCE_BYTES", 2000),
            pytest.raises(SkillFormatError, match="per-skill limit"),
        ):
            await store.update_skill(_NAME, _SKILL_MD.replace("Push it.", "Push it. " + "x" * 3000))
        assert graph._col(_SKILLS)[_KEY] == before and graph._col(_VERSIONS) == {} and skill_blobs.puts == puts

    async def test_a_file_beyond_the_count_is_refused_by_every_write_and_nothing_is_stored(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        files = {f"f/{i}.txt": str(i) for i in range(MAX_RESOURCE_FILES)}
        await store.create_skill(_NAME, _SKILL_MD, resources=files)  # the most a skill holds
        puts = skill_blobs.puts

        with pytest.raises(SkillFormatError, match="at most"):
            await store.write_resource(_NAME, "f/extra.txt", "x")
        with pytest.raises(SkillFormatError, match="at most"):
            await store.update_skill(_NAME, _EDITED, resources={**files, "f/extra.txt": "x"})
        with pytest.raises(SkillFormatError, match="at most"):
            await store.create_skill("other", _md("other"), resources={**files, "f/extra.txt": "x"})
        assert skill_blobs.puts == puts and graph._col(_VERSIONS) == {}
        assert len(graph._col(_SKILLS)[_KEY]["resourcePaths"]) == MAX_RESOURCE_FILES

    async def test_a_path_one_case_away_from_a_held_one_is_refused_and_the_same_path_replaces(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        store = _store(FakeGraphProvider())
        await store.create_skill(_NAME, _SKILL_MD, resources={"assets/Deck.pptx": _PPTX})

        with pytest.raises(SkillFormatError, match="differ only"):
            await store.write_resource(_NAME, "assets/deck.pptx", b"other")
        assert skill_blobs.puts == 1
        assert await store.write_resource(_NAME, "assets/Deck.pptx", b"new") is True
        assert await store.get_resources(_NAME) == {"assets/Deck.pptx": b"new"}

    async def test_a_document_already_holding_two_aliases_is_still_moved_and_a_full_write_repairs_it(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"A.md": "a", "a.md": "b"})  # from before the rule

        with pytest.raises(SkillFormatError, match="differ only"):
            await store.write_resource(_NAME, "other.md", "o")
        assert await _migrator(graph).move_inline_files(_NAME) == (1, 0, 0)  # a move validates nothing
        await store.update_skill(_NAME, _EDITED, resources={"A.md": "a"})
        assert await store.write_resource(_NAME, "other.md", "o") is True


class TestStorageFailsDuringAWrite:
    """The file store fails on the second of three files: the graph and the version log stay as they were."""

    async def test_create(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        _fail_nth_put(skill_blobs, 2)
        with pytest.raises(SkillResourcesUnavailable):
            await _store(graph).create_skill(_NAME, _SKILL_MD, resources={"a.md": "a", "b.md": "b", "c.md": "c"})
        assert graph._col(_SKILLS) == {} and graph._col(_VERSIONS) == {}
        assert skill_blobs.documents == {}  # the first file is purged: nothing names it

    async def test_update_with_new_files(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"a.md": "a"})
        before = dict(graph._col(_SKILLS)[_KEY])
        _fail_nth_put(skill_blobs, 2)
        with pytest.raises(SkillResourcesUnavailable):
            await store.update_skill(_NAME, _EDITED, resources={"x.md": "x", "y.md": "y", "z.md": "z"})
        assert graph._col(_SKILLS)[_KEY] == before and graph._col(_VERSIONS) == {}

    async def test_update_of_an_inline_document(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"a.md": "a", "b.md": "b", "c.md": "c"})
        before = dict(graph._col(_SKILLS)[_KEY])
        _fail_nth_put(skill_blobs, 2)
        with pytest.raises(SkillResourcesUnavailable):
            await store.update_skill(_NAME, _EDITED)
        assert graph._col(_SKILLS)[_KEY] == before and graph._col(_VERSIONS) == {}

    async def test_write_resource_on_an_inline_document(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"a.md": "a", "b.md": "b"})
        before = dict(graph._col(_SKILLS)[_KEY])
        _fail_nth_put(skill_blobs, 2)
        with pytest.raises(SkillResourcesUnavailable):
            await store.write_resource(_NAME, "c.md", "c")
        assert graph._col(_SKILLS)[_KEY] == before

    async def test_rollback_to_an_inline_version(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        await store.update_skill(_NAME, _EDITED)
        (version,) = graph._col(_VERSIONS).values()
        _make_legacy(version, {"a.md": "a", "b.md": "b", "c.md": "c"})
        before, versions = dict(graph._col(_SKILLS)[_KEY]), {k: dict(v) for k, v in graph._col(_VERSIONS).items()}
        _fail_nth_put(skill_blobs, 2)
        with pytest.raises(SkillResourcesUnavailable):
            await store.rollback(_NAME, "1.0.0")
        assert graph._col(_SKILLS)[_KEY] == before and graph._col(_VERSIONS) == versions


class TestWritesAroundBothShapes:
    async def test_a_deleted_skills_version_still_serves_its_files(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"assets/deck.pptx": _PPTX})
        await store.delete_skill(_NAME)

        files = await store.content_files(_NAME, "1.0.0")
        assert files is not None and files["assets/deck.pptx"] == _PPTX

    async def test_a_rollback_from_an_inline_skill_to_a_moved_version_stores_nothing(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "n"})
        await store.update_skill(_NAME, _EDITED)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"notes.md": "m"})  # an older writer's
        skill_blobs.put = AsyncMock(side_effect=SkillResourcesUnavailable("down"))  # type: ignore[method-assign]

        await store.rollback(_NAME, "1.0.0")
        assert await store.get_resources(_NAME) == {"notes.md": "n"}
        archived = [v for v in graph._col(_VERSIONS).values() if v["version"] == "1.0.1"]
        assert archived and archived[0]["resourceContents"] == ["m"]  # kept inline, as it was

    async def test_of_two_edits_from_one_read_one_wins_and_the_losers_file_is_purged(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        token = int(graph._col(_SKILLS)[_KEY]["updatedAtTimestamp"])
        original = skill_blobs.put
        raced = False

        async def other_edit_lands_first(*args: object) -> str:
            nonlocal raced
            if not raced:
                raced = True
                await store.update_skill(_NAME, _EDITED, resources={"a.md": "a"}, expected_updated_at=token)
            return await original(*args)

        skill_blobs.put = other_edit_lands_first  # type: ignore[method-assign]
        with pytest.raises(SkillConflictError):
            await store.update_skill(
                _NAME, _SKILL_MD.replace("Push it.", "Push it gently."), resources={"b.md": "b"},
                expected_updated_at=token,
            )
        assert await store.get_resources(_NAME) == {"a.md": "a"}
        assert set(skill_blobs.documents) - _named(graph) == set()  # the loser's file went with its write


class TestMigrationRaces:
    async def test_a_deleted_skills_version_log_is_moved(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        await store.delete_skill(_NAME)  # its snapshot stays inline

        counts = await migrate_org(graph, "org-1")  # type: ignore[arg-type]
        assert (counts["skills"], counts["moved"]) == (1, 1)
        (version,) = graph._col(_VERSIONS).values()
        assert version["resourceContents"] == [] and len(version["resourceDocIds"]) == 1
        files = await store.content_files(_NAME, "1.0.0")
        assert files is not None and files["scripts/run.py"] == "run"

    async def test_a_move_that_stalled_does_not_write_over_one_that_finished(
        self, skill_blobs: InMemorySkillResourceBlobs
    ) -> None:
        """One move read a version, stalled past its lease; another moved it. The stale write misses, so the version
        keeps the files the other stored (which the orphan janitor already read), and the stalled move's go."""
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        await store.delete_skill(_NAME)  # its snapshot stays inline
        (key, version), = graph._col(_VERSIONS).items()
        stale = dict(version)

        assert await _migrator(graph).move_inline_files(_NAME) == (1, 0, 0)
        moved = list(graph._col(_VERSIONS)[key]["resourceDocIds"])

        assert await _migrator(graph)._move_document(_NAME, _VERSIONS, stale, {}) is None
        assert graph._col(_VERSIONS)[key]["resourceDocIds"] == moved
        assert set(skill_blobs.documents) - _named(graph) == set()

    async def test_a_move_that_stalled_on_a_version_naming_stored_files_beside_inline_ones_does_not_write_over_one_that_finished(
        self, skill_blobs: InMemorySkillResourceBlobs
    ) -> None:
        """The same race on a version that names stored files and holds inline ones too (an old snapshot write merged
        into it): the stale write expects the stored files it read, so it misses once the other move named its own."""
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        await store.delete_skill(_NAME)
        (key, version), = graph._col(_VERSIONS).items()
        version["resourceDocIds"] = ["an-old-doc"]
        stale = dict(version)

        assert await _migrator(graph).move_inline_files(_NAME) == (1, 0, 0)
        moved = list(graph._col(_VERSIONS)[key]["resourceDocIds"])
        assert moved != ["an-old-doc"]

        assert await _migrator(graph)._move_document(_NAME, _VERSIONS, stale, {}) is None
        assert graph._col(_VERSIONS)[key]["resourceDocIds"] == moved

    def _move_before_the_write(self, graph: FakeGraphProvider) -> None:
        """The migration moves the skill between a writer's read and its write (of the whole document, or of fields)."""
        moved = False

        def after_the_move(original: Any) -> Any:  # noqa: ANN401
            async def write(*args: object, **kwargs: object) -> bool:
                nonlocal moved
                if not moved:
                    moved = True
                    assert await _migrator(graph).move_inline_files(_NAME) == (1, 0, 0)
                return await original(*args, **kwargs)
            return write

        graph.update_node_if_match = after_the_move(graph.update_node_if_match)  # type: ignore[method-assign]
        graph.update_node_fields_if_match = after_the_move(graph.update_node_fields_if_match)  # type: ignore[method-assign]

    def _legacy_skill(self, graph: FakeGraphProvider) -> int:
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        return int(graph._col(_SKILLS)[_KEY]["updatedAtTimestamp"])

    async def test_a_stale_edit_misses_instead_of_writing_the_files_back(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        token = self._legacy_skill(graph)
        self._move_before_the_write(graph)

        with pytest.raises(SkillConflictError):
            await store.update_skill(_NAME, _EDITED, expected_updated_at=token)
        assert graph._col(_SKILLS)[_KEY]["resourceContents"] == []
        assert await store.get_resources(_NAME) == {"scripts/run.py": "run"}

    async def test_a_stale_status_change_misses(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        token = self._legacy_skill(graph)
        self._move_before_the_write(graph)

        # Same content, another status: only the status is written (`_keep_content`), under the same If-Match.
        with pytest.raises(SkillConflictError):
            await store.update_skill(_NAME, _SKILL_MD, status=SkillStatus.DISABLED, expected_updated_at=token)
        doc = graph._col(_SKILLS)[_KEY]
        assert doc["resourceContents"] == [] and doc["status"] == "active"

    async def test_a_stale_mute_misses(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        self._legacy_skill(graph)
        self._move_before_the_write(graph)

        assert await store.set_skill_status(_NAME, SkillStatus.DISABLED, from_status=SkillStatus.ACTIVE) is False
        doc = graph._col(_SKILLS)[_KEY]
        assert doc["resourceContents"] == [] and doc["status"] == "active"

    async def _skill_and_version_holding_one_file(self, graph: FakeGraphProvider, store: GraphSkillStore) -> None:
        await store.create_skill(_NAME, _SKILL_MD)
        await store.update_skill(_NAME, _EDITED)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        for version in graph._col(_VERSIONS).values():
            _make_legacy(version, {"scripts/run.py": "run"})

    @pytest.mark.parametrize("meanwhile", ["deleted", "written"])
    async def test_a_skill_gone_or_moved_by_another_writer_during_its_move_leaves_no_version_naming_a_purged_file(
        self, meanwhile: str, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await self._skill_and_version_holding_one_file(graph, store)
        original = skill_blobs.put
        raced = False

        async def other_writer(*args: object) -> str:
            nonlocal raced
            document_id = await original(*args)
            if not raced:
                raced = True
                if meanwhile == "deleted":
                    await store.delete_skill(_NAME)
                else:
                    await store.write_resource(_NAME, "notes.md", "n")  # moves the skill itself
            return document_id

        skill_blobs.put = other_writer  # type: ignore[method-assign]
        await _migrator(graph).move_inline_files(_NAME)

        assert _named(graph) <= set(skill_blobs.documents)  # every named file exists
        files = await store.content_files(_NAME, "1.0.0")
        assert files is not None and files["scripts/run.py"] == "run"

    async def test_a_usage_bump_during_the_move_is_kept_and_the_move_tried_again(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.graph_tracker import GraphUsageTracker

        graph = FakeGraphProvider()
        await _store(graph).create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        original = skill_blobs.put

        async def activated_meanwhile(*args: object) -> str:
            await GraphUsageTracker(graph, "org-1", "user-1", visible=lambda _doc: True).record_activation(_NAME, "conv-1")
            return await original(*args)

        skill_blobs.put = activated_meanwhile  # type: ignore[method-assign]
        with _a_later_clock():
            assert await _migrator(graph).move_inline_files(_NAME) == (1, 0, 0)
        doc = graph._col(_SKILLS)[_KEY]
        assert doc["usageTotalActivations"] == 1 and doc["resourceContents"] == []
        assert skill_blobs.puts == 1

    async def test_a_skill_used_throughout_its_move_is_left_for_later_and_named(
        self, skill_blobs: InMemorySkillResourceBlobs, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from app.agents.agent_loop.skills.graph_tracker import GraphUsageTracker

        graph = FakeGraphProvider()
        await _store(graph).create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        original = graph.update_node_fields_if_match

        async def activated_first(*args: object, **kwargs: object) -> bool:
            await GraphUsageTracker(graph, "org-1", "user-1", visible=lambda _doc: True).record_activation(_NAME, "conv-1")
            return await original(*args, **kwargs)

        graph.update_node_fields_if_match = activated_first  # type: ignore[method-assign]
        with _a_later_clock(), caplog.at_level(logging.INFO, logger="app.agents.agent_loop.skills.graph_store"):
            assert await _migrator(graph).move_inline_files(_NAME) == (0, 1, 0)
        assert any(_KEY in r.getMessage() and "next pass" in r.getMessage() for r in caplog.records)
        doc = graph._col(_SKILLS)[_KEY]
        assert doc["usageTotalActivations"] == 3 and doc["resourceContents"] == ["run"]

    async def test_a_delete_that_read_before_the_move_keeps_its_inline_snapshot_for_the_next_pass(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"scripts/run.py": "run"})
        original = graph.batch_upsert_nodes
        moved = False

        async def moved_before_the_snapshot(nodes: list[dict[str, Any]], collection: str, *a: object) -> bool:
            nonlocal moved
            if collection == _VERSIONS and not moved:
                moved = True
                assert await _migrator(graph).move_inline_files(_NAME) == (1, 0, 0)
            return await original(nodes, collection, *a)

        graph.batch_upsert_nodes = moved_before_the_snapshot  # type: ignore[method-assign]
        # The delete is bound to the doc it read, which the move wrote meanwhile: it misses, as any stale write does.
        with pytest.raises(SkillConflictError):
            await store.delete_skill(_NAME)
        (version,) = graph._col(_VERSIONS).values()
        assert version["resourceContents"] == ["run"]  # snapshotted as the delete read it
        assert (await migrate_org(graph, "org-1"))["moved"] == 1  # type: ignore[arg-type]
        assert await store.delete_skill(_NAME) is True
        files = await store.content_files(_NAME, "1.0.0")
        assert files is not None and files["scripts/run.py"] == "run"

    async def test_a_pass_cut_off_after_storing_a_file_is_finished_by_the_next(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        for name in ("alpha", _NAME):
            await store.create_skill(name, _md(name))
            _make_legacy(graph._col(_SKILLS)[f"org-1_{name}"], {"run.py": name})
        original = graph.update_node_fields_if_match
        graph.update_node_fields_if_match = AsyncMock(side_effect=asyncio.CancelledError)  # type: ignore[method-assign]

        with pytest.raises(asyncio.CancelledError):
            await migrate_org(graph, "org-1")  # type: ignore[arg-type]
        graph.update_node_fields_if_match = original  # type: ignore[method-assign]
        assert (await migrate_org(graph, "org-1"))["moved"] == 2  # type: ignore[arg-type]
        assert await store.get_resources("alpha") == {"run.py": "alpha"}
        assert len(set(skill_blobs.documents) - _named(graph)) == 1  # the cut-off file, unreferenced

    async def test_a_storage_failure_in_one_skill_stops_its_org_until_the_next_pass(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        for name in ("a-skill", "b-skill", "c-skill"):
            await store.create_skill(name, _md(name))
            _make_legacy(graph._col(_SKILLS)[f"org-1_{name}"], {"run.py": name})
        _one_org(graph)
        _fail_nth_put(skill_blobs, 2)

        counts = await migrate_all_orgs(graph, MagicMock())
        assert counts["failed_org_ids"] == ["org-1"] and counts["moved"] == 0
        assert graph._col(_SKILLS)["org-1_a-skill"]["resourceContents"] == []
        assert graph._col(_SKILLS)["org-1_b-skill"]["resourceContents"] == ["b-skill"]
        assert graph._col(_SKILLS)["org-1_c-skill"]["resourceContents"] == ["c-skill"]  # not tried this pass
        counts = await migrate_all_orgs(graph, MagicMock())
        assert (counts["moved"], counts["failed_org_ids"]) == (2, [])

    async def test_every_listed_org_is_moved(  # external organizations own no data, so for_each_org never lists them
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        for org in ("org-1", "org-2"):
            await GraphSkillStore(graph, org, "user-1").create_skill(_NAME, _SKILL_MD)
            _make_legacy(graph._col(_SKILLS)[f"{org}_{_NAME}"], {"run.py": org})
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}, {"_key": "org-2"}])  # type: ignore[attr-defined]

        counts = await migrate_all_orgs(graph, MagicMock())
        assert (counts["moved"], counts["failed_org_ids"]) == (2, [])
        assert all(graph._col(_SKILLS)[f"{o}_{_NAME}"]["resourceContents"] == [] for o in ("org-1", "org-2"))


class TestRunsOfTheMigration:
    def _counts(self, **kw: object) -> dict[str, object]:
        return {"skills": 1, "moved": 0, "later": 0, "unreadable": 0, "lead_lost": False, "failed_org_ids": [], **kw}

    async def _loop(
        self, passes: list[Any], *, config: MagicMock | None = None, stop_after: int = 4,
    ) -> tuple[list[float], MagicMock, MagicMock]:
        from app.migrations import skill_resources_blob_migration as migration

        lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock())
        container = MagicMock()
        container.config_service.return_value = config or MagicMock(
            get_config=AsyncMock(return_value=None), set_config=AsyncMock(),
        )
        delays: list[float] = []

        class Stop(Exception):
            pass

        async def sleep(seconds: float) -> None:
            delays.append(seconds)
            if len(delays) > stop_after:
                raise Stop

        with (
            patch("app.modules.indexing.vector_membership_backfill.VectorMembershipBackfillLeaderLock", return_value=lock),
            patch("app.services.messaging.utils.MessagingUtils._get_redis_config", AsyncMock(return_value={})),
            patch.object(migration, "migrate_all_orgs", AsyncMock(side_effect=passes)),
            patch.object(migration.asyncio, "sleep", sleep),
        ):
            with contextlib.suppress(Stop):
                await migration.run_skill_resources_blob_migration_loop(
                    container, MagicMock(), startup_grace_seconds=1, retry_seconds=10, max_retry_seconds=40,
                )
        return delays, lock, container.logger.return_value

    async def test_the_wait_goes_back_to_normal_after_a_pass_without_a_failed_org(self) -> None:
        failed = self._counts(failed_org_ids=["org-9"])
        delays, _lock, _logger = await self._loop([failed, failed, self._counts(later=1), failed], stop_after=4)
        assert delays == [1, 10, 20, 10, 10]

    async def test_a_lost_lead_stops_the_run_releases_the_lock_and_is_not_a_failure(self) -> None:
        delays, lock, _logger = await self._loop([self._counts(moved=1, lead_lost=True)], stop_after=1)
        lock.release.assert_awaited()
        lock.close.assert_awaited()
        assert delays == [1, 10]

    async def test_a_flag_that_could_not_be_written_is_written_by_a_later_run(self) -> None:
        config = MagicMock(
            get_config=AsyncMock(return_value=None), set_config=AsyncMock(side_effect=[RuntimeError("kv down"), None]),
        )
        delays, _lock, _logger = await self._loop([self._counts(), self._counts()], config=config)
        assert config.set_config.await_count == 2
        assert delays == [1, 10]  # one wait after the failed write, then the run ends

    async def test_the_summary_names_every_count(self) -> None:
        config = MagicMock(get_config=AsyncMock(return_value=None), set_config=AsyncMock())
        logger = MagicMock()
        passes = AsyncMock(side_effect=[self._counts(skills=4, moved=2, later=1, unreadable=1, failed_org_ids=["org-9"])])
        with patch("app.migrations.skill_resources_blob_migration.migrate_all_orgs", passes):
            result = await run_skill_resources_blob_migration(config, MagicMock(), logger)
        assert result["done"] is False
        (call,) = logger.info.call_args_list
        line = call.args[0] % call.args[1:]
        assert line == (
            "Skill files to blob storage: 4 skill(s), 2 document(s) moved, 1 left for the next pass, "
            "1 unreadable (skipped), 1 org(s) failed"
        )


class TestPurge:
    async def test_every_file_is_tried_once_and_the_failures_counted(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.agents.agent_loop.skills.resource_blobs import purge_many

        tried: list[str] = []

        async def purge(org_id: str, document_id: str) -> None:
            tried.append(document_id)
            if document_id in {"b", "d"}:
                raise RuntimeError("storage")

        skill_blobs.purge = purge  # type: ignore[method-assign]
        with pytest.raises(SkillResourcesUnavailable, match="2 skill file"):
            await purge_many("org-1", ["a", "b", "a", "", "c", "d"])
        assert tried == ["a", "b", "c", "d"]

    async def test_a_file_already_gone_is_not_an_error(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.agents.agent_loop.skills.resource_blobs import purge_many

        await purge_many("org-1", ["never-stored"])

    async def test_one_failed_read_fails_the_whole_read_and_reads_stay_few_at_a_time(self) -> None:
        from app.agents.agent_loop.skills import resource_blobs

        active = peak = 0

        class Blobs:
            async def get(self, org_id: str, document_id: str) -> bytes:
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.005)
                active -= 1
                if document_id == "d3":
                    raise SkillResourcesUnavailable("a skill file could not be read from storage")
                return b"x"

        resource_blobs.configure_skill_resource_blobs(Blobs())  # type: ignore[arg-type]
        with pytest.raises(SkillResourcesUnavailable):
            await resource_blobs.fetch_many("org-1", {f"p{i}": f"d{i}" for i in range(20)})
        await asyncio.sleep(0.05)  # the reads already started finish
        assert 1 < peak <= resource_blobs._FETCH_CONCURRENCY

    async def test_storage_reads_as_the_stores_org_and_a_refusal_is_unavailable(self) -> None:
        from app.agents.agent_loop.skills.resource_blobs import (
            StorageSkillResourceBlobs,
        )

        storage = MagicMock(
            read_binary_from_storage=AsyncMock(side_effect=RuntimeError("404 not this org's document")),
            save_binary_to_storage=AsyncMock(return_value=("doc-1", 0)),
        )
        with patch("app.modules.transformers.blob_storage.BlobStorage", return_value=storage):
            blobs = StorageSkillResourceBlobs(MagicMock(), logging.getLogger("test"))
        with pytest.raises(SkillResourcesUnavailable):
            await blobs.get("org-1", "doc-of-org-2")
        assert storage.read_binary_from_storage.await_args.args == ("org-1", "doc-of-org-2")

        assert await blobs.put("org-1", "org-1_s", "LICENSE", b"", "application/octet-stream") == "doc-1"
        call = storage.save_binary_to_storage.await_args
        assert call.args[:5] == ("org-1", "org-1_s", "resource.bin", "bin", "application/octet-stream")
        assert call.kwargs["document_path"] == "skills/org-1_s"
        # Whatever the path's extension, storage is asked for a type it admits: the graph keeps the real ones.
        for path in ("scripts/run.py", "schema/dml-chart.xsd", "pyproject.toml", "Makefile", "a.j2"):
            await blobs.put("org-1", "org-1_s", path, b"x", TEXT_CONTENT_TYPE)
            assert storage.save_binary_to_storage.await_args.args[2:5] == ("resource.txt", "txt", "text/plain")
        await blobs.put("org-1", "org-1_s", "assets/brand.xltx", b"PK", content_type_for("assets/brand.xltx", b"PK"))
        assert storage.save_binary_to_storage.await_args.args[2:5] == ("resource.bin", "bin", "application/octet-stream")
        storage.save_binary_to_storage = AsyncMock(return_value=(None, None))
        with pytest.raises(SkillResourcesUnavailable):
            await blobs.put("org-1", "org-1_s", "a.md", b"a", TEXT_CONTENT_TYPE)


class TestContentTypes:
    @pytest.mark.parametrize(("path", "expected"), [
        ("assets/Deck.POTX", "application/vnd.openxmlformats-officedocument.presentationml.template"),
        ("assets/brand.dotx", "application/vnd.openxmlformats-officedocument.wordprocessingml.template"),
        ("assets/brand.xltx", "application/octet-stream"),  # not in the registry: a type nobody guesses at
        ("assets/form.pdf", "application/pdf"),
        ("fonts/brand.woff2", "font/woff2"),
        ("assets/blob", "application/octet-stream"),
        ("assets/unknown.xyz", "application/octet-stream"),
    ])
    def test_a_binary_files_type_comes_from_the_registry_not_the_host(self, path: str, expected: str) -> None:
        with patch("mimetypes.guess_type", side_effect=AssertionError("host tables are not read")):
            assert content_type_for(path, b"\x00") == expected

    def test_text_is_text_whatever_the_name(self) -> None:
        assert content_type_for("assets/brand.xltx", "text") == TEXT_CONTENT_TYPE


class TestErasure:
    async def test_a_redelivered_erase_after_a_partial_purge_finds_nothing_and_the_rest_stays_unreferenced(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        """As designed: the graph goes first, so the erase cannot find the files again. What is left is unreferenced
        content in storage, which only a sweep of the skills storage path would reclaim."""
        graph = FakeGraphProvider()
        await _store(graph).create_skill(_NAME, _SKILL_MD, resources={"a.md": "a", "b.md": "b", "c.md": "c"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]
        original = skill_blobs.purge
        purged = 0

        async def first_only(org_id: str, document_id: str) -> None:
            nonlocal purged
            purged += 1
            if purged > 1:
                raise RuntimeError("storage")
            await original(org_id, document_id)

        skill_blobs.purge = first_only  # type: ignore[method-assign]
        with pytest.raises(SkillResourcesUnavailable):
            await erase_session_learned_skills(graph, "org-1", "conv-1")
        skill_blobs.purge = original  # type: ignore[method-assign]
        assert await erase_session_learned_skills(graph, "org-1", "conv-1") == (0, False)
        assert len(skill_blobs.documents) == 2 and _named(graph) == set()

    async def test_an_author_erasure_purges_personal_files_and_keeps_shared_ones_and_builtins(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        store = _store(graph, rights=SharedSkillRights(org_admin=True))
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "personal"})
        await store.update_skill(_NAME, _EDITED, resources={"notes.md": "personal 2"})
        await store.create_skill("shared-one", _md("shared-one"), resources={"notes.md": "shared"})
        graph._col(_SKILLS)["org-1_shared-one"].update({"scope": "team", "teamId": "team-1"})
        builtin = _md("pack-a").replace(
            "description: Use when deploying a service to the cluster",
            "description: Use pack-a when doing thing A\nmetadata:\n  agent-loop:\n    source: builtin",
        )
        await _store(graph, SEED_IDENTITY, allow_builtin_writes=True).create_skill("pack-a", builtin, resources={"run.py": "builtin"})

        assert await erase_skill_author(graph, "org-1", ["user-1"]) == (1, 1)
        assert _KEY not in graph._col(_SKILLS) and not [v for v in graph._col(_VERSIONS).values() if v["name"] == _NAME]
        shared = graph._col(_SKILLS)["org-1_shared-one"]
        assert (shared["createdBy"], shared["authorFormer"]) == (None, True)
        assert graph._col(_SKILLS)["org-1_pack-a"]["createdBy"] == SEED_IDENTITY  # a builtin is not anyone's
        reader = GraphSkillStore(graph, "org-1", "reader", visibility=SkillVisibility.everyone())
        assert await reader.get_resources("shared-one") == {"notes.md": "shared"}
        assert await reader.get_resources("pack-a") == {"run.py": "builtin"}
        assert set(skill_blobs.documents) == _named(graph)  # the personal skill's files, every version's, are gone
        assert await erase_skill_author(graph, "org-1", ["user-1"]) == (0, 0)

    async def test_a_deleted_skill_whose_versions_predate_the_owner_columns_is_kept(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        """A known residue: a version log written before versions carried their owner says nothing an erasure can
        decide by, so it is kept (with its files) rather than guessed at."""
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "n"})
        await store.delete_skill(_NAME)
        for version in graph._col(_VERSIONS).values():
            for field in ("createdBy", "scope", "sourceSessionIds"):
                version.pop(field, None)

        assert await erase_skill_author(graph, "org-1", ["user-1"]) == (0, 0)
        assert graph._col(_VERSIONS) and skill_blobs.documents

    async def test_erasure_pages_over_live_and_deleted_skills(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("gone", _md("gone"), resources={"a.md": "a"})
        graph._col(_SKILLS)["org-1_gone"]["sourceSessionIds"] = ["conv-1"]
        await store.delete_skill("gone")
        await store.create_skill(_NAME, _SKILL_MD, resources={"b.md": "b"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]

        assert await erase_session_learned_skills(graph, "org-1", "conv-1", page=1) == (1, True)
        assert _KEY not in graph._col(_SKILLS)  # the live one first
        assert await erase_session_learned_skills(graph, "org-1", "conv-1", page=1) == (1, False)
        assert await erase_session_learned_skills(graph, "org-1", "conv-1", page=1) == (0, False)
        assert graph._col(_VERSIONS) == {} and skill_blobs.documents == {}

    async def test_an_erase_that_read_the_skill_before_the_migration_moved_it_leaves_nothing_naming_a_purged_file(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        await _store(graph).create_skill(_NAME, _SKILL_MD)
        _make_legacy(graph._col(_SKILLS)[_KEY], {"run.py": "run"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]
        original = graph.get_nodes_by_filters
        moved = False

        async def moved_meanwhile(collection: str, filters: dict[str, Any], *a: object, **kw: object) -> list[dict[str, Any]]:
            nonlocal moved
            if collection == _VERSIONS and "name" in filters and not moved:
                moved = True
                graph.get_nodes_by_filters = original  # type: ignore[method-assign]
                await _migrator(graph).move_inline_files(_NAME)
            return await original(collection, filters, *a, **kw)

        graph.get_nodes_by_filters = moved_meanwhile  # type: ignore[method-assign]
        assert await erase_session_learned_skills(graph, "org-1", "conv-1") == (1, False)
        assert graph._col(_SKILLS) == {} and _named(graph) == set()
        assert len(skill_blobs.documents) == 1  # the file the move stored, unreferenced


class TestANameDeletedAndCreatedAgain:
    """User 1's personal skill is deleted and user 2 creates one of the same name: each keeps its own history."""

    async def _two_creations(self, graph: FakeGraphProvider) -> tuple[GraphSkillStore, GraphSkillStore]:
        first = _store(graph, "user-1")
        await first.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "user 1"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-1"]
        await first.update_skill(_NAME, _EDITED)  # version 1.0.0
        await first.delete_skill(_NAME)  # version 1.0.1
        await asyncio.sleep(0.005)  # created after the delete, as a person would
        second = _store(graph, "user-2")
        await second.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "user 2"})
        graph._col(_SKILLS)[_KEY]["sourceSessionIds"] = ["conv-2"]
        return first, second

    def _versions_of(self, graph: FakeGraphProvider, user: str) -> list[dict[str, Any]]:
        return [v for v in graph._col(_VERSIONS).values() if v.get("createdBy") == user]

    async def test_erasing_the_first_author_erases_their_versions_and_files_and_keeps_the_live_skill(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        _first, second = await self._two_creations(graph)
        assert len(self._versions_of(graph, "user-1")) == 2

        assert await erase_skill_author(graph, "org-1", ["user-1"]) == (0, 0)  # a deleted skill's history is not counted
        assert self._versions_of(graph, "user-1") == []
        assert await second.get_resources(_NAME) == {"notes.md": "user 2"}
        assert set(skill_blobs.documents) == _named(graph)

    async def test_erasing_the_first_authors_conversation_erases_their_versions_only(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        _first, second = await self._two_creations(graph)

        assert await erase_session_learned_skills(graph, "org-1", "conv-1") == (1, False)
        assert graph._col(_VERSIONS) == {}
        assert await second.get_resources(_NAME) == {"notes.md": "user 2"}
        assert set(skill_blobs.documents) == _named(graph)

    @pytest.mark.parametrize("erase", ["author", "conversation"])
    async def test_erasing_the_second_skill_keeps_the_first_authors_history(
        self, erase: str, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        await self._two_creations(graph)

        if erase == "author":
            assert await erase_skill_author(graph, "org-1", ["user-2"]) == (1, 0)
        else:
            assert await erase_session_learned_skills(graph, "org-1", "conv-2") == (1, False)
        assert _KEY not in graph._col(_SKILLS)
        assert len(self._versions_of(graph, "user-1")) == 2
        reader = GraphSkillStore(graph, "org-1", "reader", visibility=SkillVisibility.everyone())
        files = await reader.content_files(_NAME, "1.0.1")
        assert files is not None and files["notes.md"] == "user 1"
        assert set(skill_blobs.documents) == _named(graph)


class TestSeededBuiltins:
    _PACK = """---
name: pack-a
description: Use pack-a when doing thing A
metadata:
  agent-loop:
    source: builtin
    pack_name: pack-a
    pack_version: {version}
---

Do thing A.
"""

    def _pack(self, root: str, version: str, script: str) -> str:
        os.makedirs(os.path.join(root, "pack-a", "scripts"), exist_ok=True)
        with open(os.path.join(root, "pack-a", "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(self._PACK.format(version=version))
        for name, text in (("run.py", script), ("util.py", "util")):
            with open(os.path.join(root, "pack-a", "scripts", name), "w", encoding="utf-8") as f:
                f.write(text)
        return root

    async def test_each_org_gets_its_files_once_and_a_new_pack_version_stores_only_what_changed(
        self, tmp_path: Path, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.builtin_seeder import (
            SEED_IDENTITY,
            BuiltinSkillSeeder,
        )

        graph = FakeGraphProvider()
        v1 = BuiltinSkillSeeder(self._pack(str(tmp_path / "v1"), "1.0.0", "run 1"))
        v2 = BuiltinSkillSeeder(self._pack(str(tmp_path / "v2"), "2.0.0", "run 2"))

        def seeding(org: str) -> GraphSkillStore:
            return GraphSkillStore(graph, org, SEED_IDENTITY, allow_builtin_writes=True)

        assert await v1.sync(seeding("org-1")) is True
        assert skill_blobs.puts == 2
        assert await v1.sync(seeding("org-1")) is True
        assert skill_blobs.puts == 2  # nothing to write
        assert await v2.sync(seeding("org-1")) is True
        assert skill_blobs.puts == 3  # only the changed script
        assert await v1.sync(seeding("org-2")) is True
        assert skill_blobs.puts == 5
        org_1, org_2 = (set(graph._col(_SKILLS)[f"{o}_pack-a"]["resourceDocIds"]) for o in ("org-1", "org-2"))
        assert not org_1 & org_2

    async def test_seeding_while_storage_is_down_writes_no_document_and_a_later_seed_finishes(
        self, tmp_path: Path, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.builtin_seeder import (
            SEED_IDENTITY,
            BuiltinSkillSeeder,
        )

        graph = FakeGraphProvider()
        seeder = BuiltinSkillSeeder(self._pack(str(tmp_path / "v1"), "1.0.0", "run 1"))
        store = GraphSkillStore(graph, "org-1", SEED_IDENTITY, allow_builtin_writes=True)
        original = skill_blobs.put
        skill_blobs.put = AsyncMock(side_effect=SkillResourcesUnavailable("down"))  # type: ignore[method-assign]

        assert await seeder.sync(store) is False  # not settled: the caller tries again
        assert graph._col(_SKILLS) == {}
        skill_blobs.put = original  # type: ignore[method-assign]
        assert await seeder.sync(store) is True
        assert await store.get_resources("pack-a") == {"scripts/run.py": "run 1", "scripts/util.py": "util"}
