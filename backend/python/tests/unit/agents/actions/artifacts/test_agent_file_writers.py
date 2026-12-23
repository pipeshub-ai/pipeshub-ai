"""A file the agent's own tools write records, for every version, the run that wrote it.

Who besides the file's owner may open a version is judged by the answer of the run that wrote it, so each save path the
agent uses must leave that run on the version: a new file (`save_artifact`), a second version written by the same answer
(`update_artifact`, or `save_artifact` with the same name), a regenerate or an edit that saves the same bytes again
(the save keeps the version, and its first writer), and an edit that writes new bytes. The run that only re-saved the
same bytes is noted as having read the file the first run wrote, which is how the answer it rewrote is found.

These run the model-facing tools (`ArtifactManager`) over the real `ArtifactRegistryService` with the in-memory graph
and blob fakes.
"""
from __future__ import annotations

import json

import pytest

from app.agents.actions.artifacts.artifacts import ArtifactManager
from app.config.constants.arangodb import CollectionNames
from app.models.entities import artifact_version_writer
from app.modules.agents.privacy.ledger import LabelLedger, bind_ledger
from app.utils.conversation_tasks import await_and_collect_results
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider

ORG = "org-1"
USER = "user-1"
CONV = "conv-agent-file"
RUN1 = "run-writes"
RUN2 = "run-regenerates"
RUN3 = "run-edits"


class _Reads(LabelLedger):
    """A labelling ledger that keeps the file reads it is told of."""

    labels = True

    def __init__(self) -> None:
        self.reads: list[tuple[str, str | None]] = []

    def artifact_read(
        self, artifact_id: str, run_id: str | None = None, *, conversation_id: str | None = None,
        written_at: int | None = None,
    ) -> None:
        self.reads.append((artifact_id, run_id))


@pytest.fixture
def world() -> tuple[FakeGraphProvider, FakeBlobStore]:
    graph = FakeGraphProvider()
    graph.add_user(USER, key="ukey-1")
    return graph, FakeBlobStore()


def _tools(world: tuple[FakeGraphProvider, FakeBlobStore], run_id: str) -> ArtifactManager:
    graph, blob = world
    return ArtifactManager({
        "org_id": ORG, "user_id": USER, "conversation_id": CONV, "run_id": run_id,
        "graph_provider": graph, "blob_store": blob,
    })


def _body(result: tuple[bool, str]) -> dict:
    ok, payload = result
    assert ok is True, payload
    return json.loads(payload)


def _writers(graph: FakeGraphProvider, artifact_id: str) -> dict[int, str | None]:
    doc = graph.nodes[CollectionNames.ARTIFACTS.value][artifact_id]
    current = graph.nodes[CollectionNames.RECORDS.value][artifact_id]["version"]
    return {
        v: (w.run_id if (w := artifact_version_writer(doc, v)) is not None else None)
        for v in range(1, current + 1)
    }


async def _markers_done() -> None:
    await await_and_collect_results(CONV)


class TestTheAgentsSavePathsRecordTheWriter:
    async def test_a_new_file_names_the_run_that_saved_it(self, world) -> None:
        graph, _ = world
        made = _body(await _tools(world, RUN1).save_artifact(name="launch-notes.txt", content="orchid launch"))
        await _markers_done()

        assert (made["version"], made["deduplicated"]) == (1, False)
        assert _writers(graph, made["artifact_id"]) == {1: RUN1}

    async def test_one_answer_that_writes_version_one_then_two_names_its_run_on_both(self, world) -> None:
        graph, _ = world
        tools = _tools(world, RUN1)
        made = _body(await tools.save_artifact(name="launch-notes.txt", content="draft"))
        updated = _body(await tools.update_artifact(artifact_id=made["artifact_id"], content="final"))
        await _markers_done()

        assert (updated["version"], updated["deduplicated"]) == (2, False)
        assert _writers(graph, made["artifact_id"]) == {1: RUN1, 2: RUN1}

    async def test_the_same_name_saved_twice_by_one_answer_names_its_run_on_both(self, world) -> None:
        graph, _ = world
        tools = _tools(world, RUN1)
        first = _body(await tools.save_artifact(name="launch-notes.txt", content="draft"))
        second = _body(await tools.save_artifact(name="launch-notes.txt", content="final"))
        await _markers_done()

        assert second["artifact_id"] == first["artifact_id"]
        assert second["version"] == 2
        assert _writers(graph, first["artifact_id"]) == {1: RUN1, 2: RUN1}

    async def test_a_regenerate_that_saves_the_same_bytes_keeps_the_writer_and_notes_it_as_read(self, world) -> None:
        graph, _ = world
        made = _body(await _tools(world, RUN1).save_artifact(name="launch-notes.txt", content="orchid launch"))
        await _markers_done()

        ledger = _Reads()
        with bind_ledger(ledger):
            again = _body(await _tools(world, RUN2).save_artifact(name="launch-notes.txt", content="orchid launch"))
            await _markers_done()

        # The live chat's shape: the second run's save is deduplicated and leaves version 1 as run 1 wrote it.
        assert (again["artifact_id"], again["version"], again["deduplicated"]) == (made["artifact_id"], 1, True)
        assert _writers(graph, made["artifact_id"]) == {1: RUN1}
        # The rewritten answer's label names run 1 as the file's parent: what lets its readers open version 1.
        assert ledger.reads == [(made["artifact_id"], RUN1)]

    async def test_a_regenerate_of_an_answer_that_wrote_two_versions_keeps_both_writers(self, world) -> None:
        graph, _ = world
        tools = _tools(world, RUN1)
        made = _body(await tools.save_artifact(name="launch-notes.txt", content="draft"))
        _body(await tools.update_artifact(artifact_id=made["artifact_id"], content="final"))
        await _markers_done()

        ledger = _Reads()
        with bind_ledger(ledger):
            again = _body(await _tools(world, RUN2).save_artifact(name="launch-notes.txt", content="final"))
            await _markers_done()

        assert (again["version"], again["deduplicated"]) == (2, True)
        assert _writers(graph, made["artifact_id"]) == {1: RUN1, 2: RUN1}
        assert ledger.reads == [(made["artifact_id"], RUN1)]

    async def test_an_edit_that_writes_new_bytes_names_its_own_run_on_the_new_version(self, world) -> None:
        graph, _ = world
        made = _body(await _tools(world, RUN1).save_artifact(name="launch-notes.txt", content="orchid launch"))
        edited = _body(await _tools(world, RUN3).save_artifact(name="launch-notes.txt", content="orchid launch, edited"))
        await _markers_done()

        assert (edited["version"], edited["deduplicated"]) == (2, False)
        assert _writers(graph, made["artifact_id"]) == {1: RUN1, 2: RUN3}
