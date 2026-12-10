"""The stray pass collects replaced ``metadata_<vrid>`` documents when the ``metadataStrays`` switch allows it."""

from __future__ import annotations

import logging

from app.modules.artifacts.stored_retention import StoredRecordRetention
from app.services.janitor.settings import TaskSettings
from app.services.messaging.membership import MembershipVerdict
from tests.support.stored_retention_fakes import NOW, FakeBlob, FakeGraph

ON = TaskSettings(enabled=True, dry_run=False)
DRY = TaskSettings(enabled=True, dry_run=True)
OFF = TaskSettings(enabled=False, dry_run=False)


def _sweep(graph: FakeGraph, blob: FakeBlob) -> StoredRecordRetention:
    async def membership() -> MembershipVerdict:
        return MembershipVerdict(True)

    return StoredRecordRetention(graph, blob, logging.getLogger("t"), membership=membership, now_ms=lambda: NOW)  # type: ignore[arg-type]


def _setup(**mapping: object) -> tuple[FakeGraph, FakeBlob]:
    graph, blob = FakeGraph(), FakeBlob()
    graph.add("v1", **mapping)
    blob.listing = [
        {"_id": "m-live", "documentName": "metadata_v1", "retiredAt": None},
        {"_id": "m-old", "documentName": "metadata_v1", "retiredAt": None},
    ]
    return graph, blob


async def test_replaced_metadata_doc_purged() -> None:
    graph, blob = _setup(record_metadata_doc_id="m-live")
    _, report = await _sweep(graph, blob).run_strays(None, metadata=ON)
    assert blob.purged == ["m-old"]
    assert report.metadata_strays_purged == 1
    assert report.strays_purged == 0


async def test_mapped_metadata_doc_kept() -> None:
    graph, blob = _setup(record_metadata_doc_id="m-live")
    await _sweep(graph, blob).run_strays(None, metadata=ON)
    assert "m-live" not in blob.purged


async def test_mapping_without_metadata_id_skips_metadata_docs() -> None:
    graph, blob = _setup()
    _, report = await _sweep(graph, blob).run_strays(None, metadata=ON)
    assert blob.purged == []
    assert report.metadata_strays_purged == 0


async def test_dry_run_counts_only() -> None:
    graph, blob = _setup(record_metadata_doc_id="m-live")
    _, report = await _sweep(graph, blob).run_strays(None, metadata=DRY)
    assert blob.purged == []
    assert report.metadata_strays_would_purge == 1


async def test_switch_off_or_absent_leaves_metadata_docs() -> None:
    for switch in (None, OFF):
        graph, blob = _setup(record_metadata_doc_id="m-live")
        _, report = await _sweep(graph, blob).run_strays(None, metadata=switch)
        assert blob.purged == []
        assert report.metadata_strays_would_purge == 0


async def test_record_strays_still_collected_beside_metadata() -> None:
    graph, blob = _setup(record_metadata_doc_id="m-live")
    blob.listing.append({"_id": "d-stray", "documentName": "record_v1", "retiredAt": None})
    _, report = await _sweep(graph, blob).run_strays(None, metadata=ON)
    assert sorted(blob.purged) == ["d-stray", "m-old"]
    assert (report.strays_purged, report.metadata_strays_purged) == (1, 1)
