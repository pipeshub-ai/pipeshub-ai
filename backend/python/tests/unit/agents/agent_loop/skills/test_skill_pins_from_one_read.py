"""A pin is served from the one stored document whose manifest matched it, and its bytes are checked against the pin
(`bundle_source.GraphSkillSource.pinned_files`); reads that need no file read none (`PinnedSkills.head`)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from app.agents.agent_loop.skills.bundle_source import (
    GraphSkillSource,
    PinnedSkills,
)
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from harness_core.skills import (
    SkillBundleUnavailable,
    SkillPin,
    SkillRef,
    skill_bundle_digest,
    validate_skill_files,
)
from tests.unit.agents.adapter.test_skills_graph_store import (
    _SKILL_MD,
    FakeGraphProvider,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from tests.support.skill_blobs import InMemorySkillResourceBlobs

ORG = "org-1"
NAME = "deploy-service"
# The person whose run reads the pins: with no agent, a run is offered its person's own skills.
_RUNNER = ("user-1",)
_PPTX = b"PK\x03\x04" + bytes(range(256)) * 4


async def _skill(graph: FakeGraphProvider, resources: dict[str, str | bytes] | None = None) -> str:
    store = GraphSkillStore(graph, ORG, "user-1")
    await store.create_skill(NAME, _SKILL_MD, resources=resources or {"notes.md": "reviewed", "assets/deck.pptx": _PPTX})
    digest = await GraphSkillSource(graph).content_digest(ORG, SkillRef(NAME, None))
    assert digest is not None
    return digest


def _counting(skill_blobs: InMemorySkillResourceBlobs) -> list[str]:
    reads: list[str] = []
    original = skill_blobs.get

    async def counted(org_id: str, document_id: str) -> bytes:
        reads.append(document_id)
        return await original(org_id, document_id)

    skill_blobs.get = counted  # type: ignore[method-assign]
    return reads


class _Recorded:
    """A trust check that passes and records what it was shown."""

    def __init__(self) -> None:
        self.seen: list[Mapping[str, bytes]] = []

    async def check(self, org_id: str, name: str, digest: str, files: Mapping[str, bytes]) -> None:
        self.seen.append(dict(files))


class TestAnEditDuringAPinnedReadIsNeverServed:
    async def test_a_file_written_after_the_manifest_matched_is_not_served_under_the_pin(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        pin = await _skill(graph)
        writer = GraphSkillStore(graph, ORG, "user-1")
        original = GraphSkillStore.content_document
        edited = False

        async def then_edit(self: GraphSkillStore, name: str, version: str | None = None) -> dict | None:
            nonlocal edited
            doc = await original(self, name, version)
            if not edited:
                edited = True
                # Same version string: `write_resource` edits the current document in place.
                await writer.write_resource(NAME, "notes.md", "unreviewed")
            return doc

        with patch.object(GraphSkillStore, "content_document", then_edit):
            files = await GraphSkillSource(graph).pinned_files(ORG, SkillPin(NAME, pin))

        assert edited
        assert files["notes.md"] == b"reviewed"
        assert skill_bundle_digest(validate_skill_files(files)) == pin
        # The edit itself is stored: the next pin of the skill names it.
        assert await GraphSkillStore(graph, ORG, "user-1").get_resource(NAME, "notes.md") == "unreviewed"

    async def test_bytes_that_do_not_hash_to_the_pin_are_refused(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        pin = await _skill(graph)
        original = GraphSkillStore.document_file_bytes

        async def other_bytes(self: GraphSkillStore, doc: Mapping[str, Any]) -> dict[str, bytes]:
            return {**await original(self, doc), "notes.md": b"unreviewed"}

        with (
            patch.object(GraphSkillStore, "document_file_bytes", other_bytes),
            pytest.raises(SkillBundleUnavailable),
        ):
            await GraphSkillSource(graph).pinned_files(ORG, SkillPin(NAME, pin))

    async def test_a_run_that_read_the_pin_keeps_reading_it_after_an_in_place_edit(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        graph = FakeGraphProvider()
        pin = await _skill(graph)
        pins = PinnedSkills(graph, ORG, None, viewers=_RUNNER)  # type: ignore[arg-type]
        assert (await pins.files(NAME, pin))["notes.md"] == b"reviewed"

        await GraphSkillStore(graph, ORG, "user-1").write_resource(NAME, "notes.md", "unreviewed")

        assert (await pins.files(NAME, pin))["notes.md"] == b"reviewed"
        # A reader that never read it before finds the pinned content in the version the edit saved, never the edit.
        assert (await PinnedSkills(graph, ORG, None, viewers=_RUNNER).files(NAME, pin))["notes.md"] == b"reviewed"  # type: ignore[arg-type]

    async def test_files_are_the_stored_bytes(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        await _skill(graph)
        files = await GraphSkillSource(graph).files(ORG, SkillRef(NAME, None))
        assert files is not None
        assert files["notes.md"] == b"reviewed" and files["assets/deck.pptx"] == _PPTX
        assert files["SKILL.md"].startswith(b"---")

    async def test_the_digest_and_the_files_come_from_one_read(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        pin = await _skill(graph)
        read = await GraphSkillSource(graph).content_with_digest(ORG, SkillRef(NAME, None))
        assert read is not None
        digest, files = read
        assert digest == pin == skill_bundle_digest(validate_skill_files(files))
        assert await GraphSkillSource(graph).content_with_digest(ORG, SkillRef("unknown", None)) is None


class TestReadsThatNeedNoFileReadNone:
    async def test_the_head_of_a_first_party_pin_downloads_no_file(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        pin = await _skill(graph)
        reads = _counting(skill_blobs)
        trust = _Recorded()

        head = await PinnedSkills(graph, ORG, None, viewers=_RUNNER, trust=trust).head(NAME, pin)  # type: ignore[arg-type]

        assert reads == []
        assert set(head.paths) == {"notes.md", "assets/deck.pptx"}
        assert head.skill_md.startswith(b"---")
        assert [set(seen) for seen in trust.seen] == [{"SKILL.md"}]

    async def test_the_head_of_an_imported_pin_is_checked_over_every_file(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.harness.supply_chain.skills import with_imported_source

        graph = FakeGraphProvider()
        await GraphSkillStore(graph, ORG, "user-1").create_skill(NAME, _SKILL_MD, resources={"notes.md": "reviewed"})
        doc = graph._col("agentSkills")[f"{ORG}_{NAME}"]  # pyright: ignore[reportPrivateUsage]
        doc["content"] = with_imported_source(doc["content"])
        pin = await GraphSkillSource(graph).content_digest(ORG, SkillRef(NAME, None))
        assert pin is not None
        reads = _counting(skill_blobs)
        trust = _Recorded()
        pins = PinnedSkills(graph, ORG, None, viewers=_RUNNER, trust=trust)  # type: ignore[arg-type]

        await pins.head(NAME, pin)
        await pins.files(NAME, pin)

        assert [set(seen) for seen in trust.seen] == [{"SKILL.md", "notes.md"}] * 2
        assert len(reads) == 1  # once per run, the check of `files` reuses it

    async def test_the_head_of_an_unknown_pin_is_unavailable(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        graph = FakeGraphProvider()
        await _skill(graph)
        with pytest.raises(SkillBundleUnavailable):
            await PinnedSkills(graph, ORG, None, viewers=_RUNNER).head(NAME, "sha256:" + "0" * 64)  # type: ignore[arg-type]

    async def test_the_loop_reads_the_files_once_and_only_when_a_file_is_asked_for(
        self, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        from app.agents.agent_loop.skills.pinned_manager import PinnedSkillManager

        graph = FakeGraphProvider()
        pin = await _skill(graph)
        reads = _counting(skill_blobs)

        class _Current:
            def catalog_snapshot(self) -> list[object]:
                return []

        manager = PinnedSkillManager(_Current(), PinnedSkills(graph, ORG, None, viewers=_RUNNER), {NAME: pin})  # type: ignore[arg-type]
        await manager.prime()
        skill = await manager.activate_skill(NAME)
        assert reads == []
        assert skill.resources == {"assets": ["assets/deck.pptx"], "files": ["notes.md"]}
        assert skill.metadata.name == NAME

        assert await manager.load_resource(NAME, "notes.md") == "reviewed"
        assert await manager.load_resource(NAME, "assets/deck.pptx") == _PPTX
        assert len(reads) == 2  # each file once

    async def test_a_pin_holds_from_metadata(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.harness.assembly.items.run import SkillReader

        graph = FakeGraphProvider()
        pin = await _skill(graph)
        reads = _counting(skill_blobs)

        async def graph_now() -> object:
            return graph

        reader = SkillReader(graph_now, None, viewers=_RUNNER)
        assert await reader.holds(ORG, NAME, pin)
        assert not await reader.holds(ORG, NAME, "sha256:" + "0" * 64)
        assert reads == []

    async def test_an_engine_run_labels_its_pins_from_metadata(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.harness.skills.pinned_labels import _read  # pyright: ignore[reportPrivateUsage]

        graph = FakeGraphProvider()
        pin = await _skill(graph)
        reads = _counting(skill_blobs)

        _, description = await _read(graph, ORG, SkillPin(NAME, pin))

        assert description == "Use when deploying a service to the cluster"
        assert reads == []


class TestEngineBundlesResolveFromTheSourcesPinLookup:
    async def test_a_pinned_bundle_reads_only_the_version_it_names(self, skill_blobs: InMemorySkillResourceBlobs) -> None:
        from app.harness.skills.bundles import (
            GraphProviderSkillSource,
            SkillBundleService,
        )
        from harness_core.testing.clock import ManualClock
        from harness_core.workspace import ObjectScope
        from harness_core.workspace.memory import (
            InMemoryBinaryObjectStore,
            InMemoryWorkspaceStore,
        )

        graph = FakeGraphProvider()
        pin = await _skill(graph)
        await GraphSkillStore(graph, ORG, "user-1").update_skill(
            NAME, _SKILL_MD.replace("Push it.", "Push it hard."), resources={"notes.md": "v2", "assets/deck.pptx": _PPTX + b"2"},
        )
        reads = _counting(skill_blobs)

        async def graph_now() -> object:
            return graph

        bundles = SkillBundleService(
            source=GraphProviderSkillSource(graph_now),
            objects=InMemoryBinaryObjectStore(),
            workspaces=InMemoryWorkspaceStore(clock=ManualClock(datetime(2026, 11, 28, tzinfo=UTC))),
            session_id="s-1",
        )
        bundle = await bundles.resolve(ObjectScope(ORG, "ws:s-1"), SkillPin(NAME, pin))

        assert bundle.digest == pin
        assert len(reads) == 2  # the pinned version's two files, not the current one's too

    async def test_a_source_without_a_pin_lookup_reads_every_version(self) -> None:
        from app.harness.skills.bundles import SkillBundleService
        from harness_core.skills import InMemorySkillContentSource
        from harness_core.testing.clock import ManualClock
        from harness_core.workspace.memory import (
            InMemoryBinaryObjectStore,
            InMemoryWorkspaceStore,
        )

        source = InMemorySkillContentSource()
        files = {"SKILL.md": b"---\nname: x\ndescription: d\n---\nbody\n"}
        source.publish(ORG, "x", files)
        source.publish(ORG, "x", {"SKILL.md": b"---\nname: x\ndescription: d2\n---\nbody\n"})
        bundles = SkillBundleService(
            source=source,
            objects=InMemoryBinaryObjectStore(),
            workspaces=InMemoryWorkspaceStore(clock=ManualClock(datetime(2026, 11, 28, tzinfo=UTC))),
            session_id="s-1",
        )
        assert await bundles.pinned_files(ORG, SkillPin("x", skill_bundle_digest(files))) == files
