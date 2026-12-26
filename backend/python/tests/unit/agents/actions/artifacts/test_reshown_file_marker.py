"""A file an answer shows carries, as a parent of that answer, the run that wrote the version shown.

The marker task asks the registry for a download link, and authorizing that link notes the read
(`get_download_url` -> `_note_read_by_id`). A run that only re-shows a file (`promote_artifact` on a visible file, or a
save of bytes the file already holds) did not make the version it shows. When the link can't be made the marker is
still delivered, so the read must be noted all the same: otherwise the answer shows a version without the run that
wrote it, and is judged as if it had made it. If even the note fails, the marker is dropped.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.actions.artifacts.artifacts import ArtifactManager
from app.models.entities import ArtifactVisibility, serialize_artifact_versions
from app.modules.agents.privacy.ledger import LabelLedger, bind_ledger
from app.services.artifact_registry.registry import ArtifactRegistryService
from app.utils.conversation_tasks import await_and_collect_results
from tests.support.log_capture import failure_line

CONV = "conv-reshown-file"
FILE = "art-report"
# Version 1 was written by run-1, version 2 by run-2; the run re-showing version 2 is another one.
DOC = {
    "_key": FILE,
    "runId": "run-1",
    "conversationId": CONV,
    "versions": serialize_artifact_versions([
        {"registryVersion": 1, "runId": "run-1", "createdAt": 1_000},
        {"registryVersion": 2, "runId": "run-2", "createdAt": 2_000},
    ]),
}


class _Reads(LabelLedger):
    """A labelling ledger that keeps the artifact reads it is told of."""

    labels = True

    def __init__(self) -> None:
        self.reads: list[tuple[str, str | None, str | None, int | None]] = []

    def artifact_read(
        self, artifact_id: str, run_id: str | None = None, *, conversation_id: str | None = None,
        written_at: int | None = None,
    ) -> None:
        self.reads.append((artifact_id, run_id, conversation_id, written_at))


def _metadata(version: int = 2) -> SimpleNamespace:
    return SimpleNamespace(
        artifact_id=FILE, version=version, visibility=ArtifactVisibility.VISIBLE, document_id="doc-1",
        name="report.md", mime_type="text/markdown", size_bytes=10, artifact_type=SimpleNamespace(value="document"),
    )


def _registry(*, authorize: AsyncMock, document: AsyncMock | None = None) -> ArtifactRegistryService:
    """The real registry, its access check and graph read stubbed."""
    service = ArtifactRegistryService.__new__(ArtifactRegistryService)
    service._access = SimpleNamespace(authorize_version=authorize, opens_every_version=AsyncMock(return_value=False))
    service._graph_provider = SimpleNamespace(get_document=document or AsyncMock(return_value=dict(DOC)))
    service._blob_store = SimpleNamespace(get_record_stream_url=AsyncMock(return_value="/stream/art-report"))
    return service


async def _markers(registry: object, version: int = 2) -> list[dict]:
    manager = ArtifactManager({"conversation_id": CONV})
    with patch.object(ArtifactManager, "_registry", return_value=registry), \
            patch.object(ArtifactManager, "_actor", return_value=SimpleNamespace(user_id="dana", org_id="org")):
        manager._schedule_marker(CONV, _metadata(version))
        results = await await_and_collect_results(CONV)
    return [a for r in results for a in r.get("artifacts", [])]


class TestAReshownFileNamesItsWriter:
    @pytest.mark.asyncio
    async def test_a_marker_whose_link_fails_still_notes_the_run_that_wrote_its_version(self) -> None:
        ledger = _Reads()
        registry = _registry(authorize=AsyncMock(side_effect=RuntimeError("graph unavailable")))
        with bind_ledger(ledger):
            markers = await _markers(registry)

        # The scenario: no link was made, and the marker still names version 2.
        assert [(m["recordId"], m["version"], m["downloadUrl"]) for m in markers] == [(FILE, 2, "")]
        # Version 2's writer, not version 1's or the newest the asker may open.
        assert ledger.reads == [(FILE, "run-2", None, None)]

    @pytest.mark.asyncio
    async def test_a_marker_whose_link_works_notes_the_read_once(self) -> None:
        ledger = _Reads()
        registry = _registry(authorize=AsyncMock(return_value=({"version": 2, "externalRecordId": "ext-1"}, 2)))
        with bind_ledger(ledger):
            markers = await _markers(registry)

        assert [(m["recordId"], m["version"], m["downloadUrl"]) for m in markers] == [
            (FILE, 2, "/stream/art-report"),
        ]
        assert ledger.reads == [(FILE, "run-2", None, None)]

    @pytest.mark.asyncio
    async def test_a_version_whose_writer_was_never_kept_is_noted_by_its_chat_and_time(self) -> None:
        ledger = _Reads()
        doc = {**DOC, "versions": serialize_artifact_versions([
            {"registryVersion": 1, "runId": "run-1", "createdAt": 1_000},
            {"registryVersion": 2, "createdAt": 2_000},
        ])}
        registry = _registry(
            authorize=AsyncMock(side_effect=RuntimeError("graph unavailable")), document=AsyncMock(return_value=doc),
        )
        with bind_ledger(ledger):
            markers = await _markers(registry)

        assert [m["version"] for m in markers] == [2]
        assert ledger.reads == [(FILE, None, CONV, 2_000)]

    @pytest.mark.asyncio
    async def test_a_document_that_cannot_be_read_either_notes_a_read_with_no_run(self) -> None:
        ledger = _Reads()
        registry = _registry(
            authorize=AsyncMock(side_effect=RuntimeError("graph unavailable")),
            document=AsyncMock(side_effect=RuntimeError("graph unavailable")),
        )
        with bind_ledger(ledger):
            markers = await _markers(registry)

        # A read naming no run hides the answer from everyone but its asker: never shown to more.
        assert [m["version"] for m in markers] == [2]
        assert ledger.reads == [(FILE, None, None, None)]

    @pytest.mark.asyncio
    async def test_the_marker_is_dropped_when_the_read_cannot_be_noted(self, caplog: pytest.LogCaptureFixture) -> None:
        registry = SimpleNamespace(
            get_download_url=AsyncMock(side_effect=RuntimeError("graph unavailable")),
            note_shown_version=AsyncMock(side_effect=RuntimeError("ledger unavailable")),
        )
        markers = await _markers(registry)

        registry.note_shown_version.assert_awaited_once_with(FILE, 2)
        assert markers == []
        fields = failure_line(
            caplog.records, "artifact.note_shown_version_failed", "internal", logging.WARNING, "ledger unavailable",
        )
        assert fields["artifact_id"] == FILE
