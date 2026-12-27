"""Built-in skills work whatever blob storage holds.

Local storage keeps a skill's files on the disk of the replica that stored them: another replica never has them, and a
replica without a persistent volume loses them when it restarts. A file whose stored sha256 is that of a file the
built-in packs ship is served from the pack (`bundled_files`), so built-in skills keep working there; every other file
is still read from storage, and its loss or a storage outage still fails as before.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

import app.agents.agent_loop.skills.bundled_files as bundled
from app.agent_loop_lib.modules.providers.skills.loader import load_skills_from_dir
from app.agents.agent_loop.skills.builtin_seeder import (
    SEED_IDENTITY,
    BuiltinSkillSeeder,
    builtin_pack_roots,
)
from app.agents.agent_loop.skills.bundle_source import (
    GraphSkillSource,
    PinnedSkills,
    SkillFilesUnreadable,
)
from app.agents.agent_loop.skills.resource_blobs import (
    SkillResourcesDamaged,
    SkillResourcesUnavailable,
    StorageSkillResourceBlobs,
    configure_skill_resource_blobs,
)
from app.utils.logger import log_record_fields
from harness_core.skills import SkillPin, SkillRef
from tests.support.log_capture import assert_text_free, failure_line, logged_line
from tests.support.skill_blobs import InMemorySkillResourceBlobs
from tests.support.skill_stores import skill_store
from tests.unit.agents.adapter.test_skills_graph_store import (
    _SKILL_MD,
    FakeGraphProvider,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

ORG = "org-1"
PACK = "office-utils"
PACKS_ROOT = Path(bundled.__file__).with_name("builtin_packs")
_LEFT_BEHIND = "0" * 64
SHIPPED = {
    "scripts/unpack.py": (PACKS_ROOT / PACK / "scripts" / "unpack.py").read_bytes(),
    "scripts/pack.py": (PACKS_ROOT / PACK / "scripts" / "pack.py").read_bytes(),
}


class _Counting(InMemorySkillResourceBlobs):
    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def get(self, org_id: str, document_id: str) -> bytes:
        self.reads += 1
        return await super().get(org_id, document_id)


class _Down(_Counting):
    """Storage that cannot be reached: every read is an outage, not a not-found."""

    async def get(self, org_id: str, document_id: str) -> bytes:
        self.reads += 1
        raise SkillResourcesUnavailable("a skill file could not be read from storage")


async def _seed(graph: FakeGraphProvider) -> InMemorySkillResourceBlobs:
    """Seeds the real packs for ORG on one replica, whose disk is the storage returned."""
    replica_a = InMemorySkillResourceBlobs()
    configure_skill_resource_blobs(replica_a)
    seeder = BuiltinSkillSeeder(builtin_pack_roots(str(PACKS_ROOT)))
    assert await seeder.sync(skill_store(graph, ORG, SEED_IDENTITY))
    assert replica_a.documents, "the seeder stores the pack files in blob storage"
    return replica_a


async def _pinned(graph: FakeGraphProvider, name: str = PACK) -> Mapping[str, bytes]:
    digest = await GraphSkillSource(graph).content_digest(ORG, SkillRef(name, None))
    assert digest is not None
    return await GraphSkillSource(graph).pinned_files(ORG, SkillPin(name, digest))


class TestABuiltinIsServedFromThePack:
    async def test_on_a_replica_whose_storage_never_held_its_files(self) -> None:
        graph = FakeGraphProvider()
        await _seed(graph)
        replica_b = _Counting()  # another replica's own disk: empty
        configure_skill_resource_blobs(replica_b)

        files = await _pinned(graph)
        reader = skill_store(graph, ORG, "user-1")

        for path, data in SHIPPED.items():
            assert files[path] == data
            assert await reader.get_resource(PACK, path) == data.decode("utf-8")
        assert replica_b.reads == 0

    async def test_after_storage_lost_its_files(self) -> None:
        graph = FakeGraphProvider()
        replica = await _seed(graph)
        replica.documents.clear()  # a restart without a persistent volume

        digest = await GraphSkillSource(graph).content_digest(ORG, SkillRef(PACK, None))
        assert digest is not None
        files = await PinnedSkills(graph, ORG, None).files(PACK, digest)

        assert {p: files[p] for p in SHIPPED} == SHIPPED
        assert (await skill_store(graph, ORG, "user-1").get_resources(PACK)).keys() >= SHIPPED.keys()

    async def test_while_storage_is_down(self) -> None:
        graph = FakeGraphProvider()
        await _seed(graph)
        down = _Down()
        configure_skill_resource_blobs(down)

        files = await _pinned(graph)

        assert {p: files[p] for p in SHIPPED} == SHIPPED
        assert down.reads == 0

    async def test_with_no_storage_configured_in_the_service(self) -> None:
        graph = FakeGraphProvider()
        await _seed(graph)
        configure_skill_resource_blobs(None)

        assert {p: (await _pinned(graph))[p] for p in SHIPPED} == SHIPPED

    async def test_a_members_copy_of_a_pack_file_is_served_the_same_way(self) -> None:
        graph = FakeGraphProvider()
        configure_skill_resource_blobs(InMemorySkillResourceBlobs())
        await skill_store(graph, ORG, "user-1").create_skill(
            "deploy-service", _SKILL_MD, resources={"scripts/unpack.py": SHIPPED["scripts/unpack.py"].decode("utf-8")},
        )
        configure_skill_resource_blobs(InMemorySkillResourceBlobs())  # another replica

        assert (await _pinned(graph, "deploy-service"))["scripts/unpack.py"] == SHIPPED["scripts/unpack.py"]


class TestAFileThePacksDoNotShipStillComesFromStorage:
    async def test_a_members_file_gone_from_storage_is_refused_as_damaged(self) -> None:
        graph = FakeGraphProvider()
        blobs = InMemorySkillResourceBlobs()
        configure_skill_resource_blobs(blobs)
        await skill_store(graph, ORG, "user-1").create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "mine"})
        blobs.documents.clear()

        with pytest.raises(SkillFilesUnreadable) as caught:
            await _pinned(graph, "deploy-service")
        assert isinstance(caught.value.__cause__, SkillResourcesDamaged)
        with pytest.raises(SkillResourcesDamaged):
            await skill_store(graph, ORG, "user-1").get_resource("deploy-service", "notes.md")

    async def test_a_storage_outage_is_not_read_as_a_missing_file(self) -> None:
        graph = FakeGraphProvider()
        configure_skill_resource_blobs(InMemorySkillResourceBlobs())
        await skill_store(graph, ORG, "user-1").create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "mine"})
        configure_skill_resource_blobs(_Down())

        with pytest.raises(SkillResourcesUnavailable) as caught:
            await skill_store(graph, ORG, "user-1").get_resource("deploy-service", "notes.md")
        assert not isinstance(caught.value, SkillResourcesDamaged)

    async def test_a_builtin_file_an_older_pack_shipped_is_read_from_storage(self) -> None:
        graph = FakeGraphProvider()
        await _seed(graph)
        key = f"{ORG}_{PACK}"
        doc = graph._col("agentSkills")[key]  # pyright: ignore[reportPrivateUsage]
        older = b"# the unpack script an older pack shipped\n"
        replica = _Counting()
        configure_skill_resource_blobs(replica)
        document_id = await replica.put(ORG, key, "scripts/unpack.py", older, "text/plain; charset=utf-8")
        index = doc["resourcePaths"].index("scripts/unpack.py")
        doc["resourceDocIds"][index] = document_id
        doc["resourceSha256"][index] = hashlib.sha256(older).hexdigest()
        doc["resourceSizes"][index] = len(older)

        assert await skill_store(graph, ORG, "user-1").get_resource(PACK, "scripts/unpack.py") == older.decode("utf-8")
        assert replica.reads == 1

        replica.documents.clear()
        with pytest.raises(SkillResourcesDamaged):
            await skill_store(graph, ORG, "user-1").get_resource(PACK, "scripts/unpack.py")


class TestThePackIndex:
    def test_every_shipped_file_is_indexed_by_its_digest_and_hidden_folders_are_skipped(self, tmp_path: Path) -> None:
        pack = tmp_path / "deploy-service"
        (pack / "scripts").mkdir(parents=True)
        (pack / "SKILL.md").write_text(_SKILL_MD)
        (pack / "scripts" / "run.py").write_bytes(b"print(1)\n")
        (pack / "__pycache__").mkdir()
        (pack / "__pycache__" / "run.pyc").write_bytes(b"\x00compiled")
        (pack / ".git").mkdir()
        (pack / ".git" / "HEAD").write_bytes(b"ref")

        files = bundled.read_pack_files([str(tmp_path)])

        assert files == {hashlib.sha256(b"print(1)\n").hexdigest(): b"print(1)\n"}

    def test_the_index_holds_exactly_the_files_the_seeder_stores(self, tmp_path: Path) -> None:
        """A folder inside a skill whose name starts with ``_`` is stored, so it is indexed; ``node_modules`` is not."""
        pack = tmp_path / "deploy-service"
        (pack / "_helpers").mkdir(parents=True)
        (pack / "SKILL.md").write_text(_SKILL_MD)
        (pack / "_helpers" / "notes.md").write_bytes(b"helper\n")
        (pack / "node_modules").mkdir()
        (pack / "node_modules" / "dep.js").write_bytes(b"module.exports = 1\n")

        files = bundled.read_pack_files([str(tmp_path)])
        stored = load_skills_from_dir(str(tmp_path))[0].resources

        assert stored == {"_helpers": ["_helpers/notes.md"]}
        assert files == {hashlib.sha256(b"helper\n").hexdigest(): b"helper\n"}

    async def test_an_index_that_cannot_be_built_leaves_every_file_to_storage(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        graph = FakeGraphProvider()
        configure_skill_resource_blobs(InMemorySkillResourceBlobs())
        await skill_store(graph, ORG, "user-1").create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "mine"})
        monkeypatch.setattr(bundled, "_index", None)

        where = "/".join(("", "secret", "path"))  # not in this file's source, which the logged stack quotes

        def broken(roots: object) -> dict[str, bytes]:
            raise RuntimeError(f"pack reader failed at {where}")

        monkeypatch.setattr(bundled, "read_pack_files", broken)
        reader = skill_store(graph, ORG, "user-1")

        with caplog.at_level(logging.WARNING):
            assert await reader.get_resource("deploy-service", "notes.md") == "mine"
            assert await reader.get_resource("deploy-service", "notes.md") == "mine"

        failure_line(caplog.records, "skill_packs.index_unavailable", "internal", logging.ERROR, where)
        assert [r.getMessage() for r in caplog.records].count("skill_packs.index_unavailable") == 1

    async def test_the_packs_are_read_once_per_process(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(bundled, "_index", None)
        reads: list[object] = []
        real = bundled.read_pack_files
        monkeypatch.setattr(bundled, "read_pack_files", lambda roots: reads.append(roots) or real(roots))

        first = await bundled.bundled_files()
        second = await bundled.bundled_files()

        assert first is second
        assert len(reads) == 1
        assert hashlib.sha256(SHIPPED["scripts/pack.py"]).hexdigest() in first

    # The two tests below run in this order: the first leaves an index of its own, and the shared `skill_blobs`
    # fixture must drop it before the second (and any other test on the worker) reads one.
    def test_a_test_may_leave_an_index_of_its_own(self) -> None:
        bundled._index = {_LEFT_BEHIND: b"left by a test"}  # pyright: ignore[reportPrivateUsage]

    async def test_the_next_test_builds_the_index_from_the_packs(self) -> None:
        index = await bundled.bundled_files()

        assert _LEFT_BEHIND not in index
        assert hashlib.sha256(SHIPPED["scripts/pack.py"]).hexdigest() in index


class _ConfigStore:
    """`ConfigurationService.get_config` as it answers: a failed read raises only with ``raise_on_error``; without it
    the failure answers ``default``, as an unset key does."""

    def __init__(self, stored: object) -> None:
        self._stored = stored

    async def get_config(
        self, key: str, default: object = None, use_cache: bool = False, *, raise_on_error: bool = False,
    ) -> object:
        if isinstance(self._stored, Exception):
            if raise_on_error:
                raise self._stored
            return default
        return default if self._stored is None else self._stored


def _storage_without(file: str = "Failed to read binary object", stored: object = None) -> StorageSkillResourceBlobs:
    """`StorageSkillResourceBlobs` over a storage service that has no file of that id, with ``stored`` as the storage
    setting (an exception is the setting's read failing)."""
    from app.modules.transformers.blob_storage import StorageDocumentNotFoundError

    blobs = object.__new__(StorageSkillResourceBlobs)
    blobs._blobs = AsyncMock()  # pyright: ignore[reportPrivateUsage]
    blobs._blobs.read_binary_from_storage.side_effect = StorageDocumentNotFoundError(file)
    blobs._config_service = _ConfigStore(stored)  # pyright: ignore[reportPrivateUsage]
    return blobs


def _field(line: logging.LogRecord, name: str) -> object:
    """A field as the formatter renders it (`log_record_fields`), not the record's raw attribute."""
    return log_record_fields(line).get(name)


class TestAFileGoneFromStorageNamesTheStorageType:
    async def test_the_line_carries_the_storage_type_and_no_content(self, caplog: pytest.LogCaptureFixture) -> None:
        blobs = _storage_without(stored={"storageType": "local", "secret": "s3cr3t"})

        with caplog.at_level(logging.WARNING), pytest.raises(SkillResourcesDamaged):
            await blobs.get(ORG, "doc-7")

        line = logged_line(caplog.records, logging.WARNING, "skill_file.gone_from_storage", "doc-7", "local")
        assert line.getMessage() == "skill_file.gone_from_storage"
        assert _field(line, "likely_cause") == "local_storage_not_shared_or_not_persistent"
        assert_text_free(caplog.records, "s3cr3t", "Failed to read binary object")

    @pytest.mark.parametrize("stored", [{}, {"storageType": None}, {"storageType": ""}, None])
    async def test_a_setting_without_a_type_is_local_storage(
        self, stored: object, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.WARNING), pytest.raises(SkillResourcesDamaged):
            await _storage_without(stored=stored).get(ORG, "doc-9")

        line = logged_line(caplog.records, logging.WARNING, "skill_file.gone_from_storage", "doc-9")
        assert _field(line, "storage_type") == "local"
        assert _field(line, "likely_cause") == "local_storage_not_shared_or_not_persistent"

    async def test_shared_storage_names_no_local_cause(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING), pytest.raises(SkillResourcesDamaged):
            await _storage_without(stored={"storageType": "s3"}).get(ORG, "doc-9")

        line = logged_line(caplog.records, logging.WARNING, "skill_file.gone_from_storage", "doc-9")
        assert _field(line, "storage_type") == "s3"
        assert _field(line, "likely_cause") is None

    async def test_an_unreadable_storage_setting_leaves_the_type_out(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING), pytest.raises(SkillResourcesDamaged):
            await _storage_without(stored=RuntimeError("kv down")).get(ORG, "doc-7")

        line = logged_line(caplog.records, logging.WARNING, "skill_file.gone_from_storage", "doc-7")
        assert _field(line, "storage_type") is None
        assert _field(line, "likely_cause") is None

    async def test_the_line_says_whether_the_file_is_a_builtins(self, caplog: pytest.LogCaptureFixture) -> None:
        graph = FakeGraphProvider()
        await _seed(graph)
        doc = graph._col("agentSkills")[f"{ORG}_{PACK}"]  # pyright: ignore[reportPrivateUsage]
        older = b"# the unpack script an older pack shipped\n"
        index = doc["resourcePaths"].index("scripts/unpack.py")
        doc["resourceDocIds"][index] = "builtin-doc"
        doc["resourceSha256"][index] = hashlib.sha256(older).hexdigest()
        doc["resourceSizes"][index] = len(older)
        configure_skill_resource_blobs(InMemorySkillResourceBlobs())
        await skill_store(graph, ORG, "user-1").create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "mine"})
        member = graph._col("agentSkills")[f"{ORG}_deploy-service"]  # pyright: ignore[reportPrivateUsage]
        member["resourceDocIds"][0] = "member-doc"
        configure_skill_resource_blobs(_storage_without(stored={"storageType": "local"}))
        reader = skill_store(graph, ORG, "user-1")

        with caplog.at_level(logging.WARNING):
            with pytest.raises(SkillResourcesDamaged):
                await reader.get_resource(PACK, "scripts/unpack.py")
            with pytest.raises(SkillResourcesDamaged):
                await reader.get_resource("deploy-service", "notes.md")
            with pytest.raises(SkillFilesUnreadable):
                await _pinned(graph)

        lines = [r for r in caplog.records if r.getMessage() == "skill_file.gone_from_storage"]
        assert [(_field(r, "document_id"), _field(r, "builtin")) for r in lines] == [
            ("builtin-doc", True), ("member-doc", False), ("builtin-doc", True),
        ]
