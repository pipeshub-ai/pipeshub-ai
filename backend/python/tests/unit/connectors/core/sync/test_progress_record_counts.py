"""``recordCounts`` of the progress answer: a custom source gets it, any other connector's answer is as it was."""
import json
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.sync import progress_view
from app.connectors.core.sync.progress_view import indexing_groups

_COUNTS = {"COMPLETED": 7, "NOT_STARTED": 2, "QUEUED": 1, "FAILED": 3, "AUTO_INDEX_OFF": 4}


def _provider(app_type: str, counts: dict[str, int]) -> AsyncMock:
    provider = AsyncMock()
    provider.get_document.return_value = {"type": app_type, "status": "IDLE", "isActive": True}
    provider.count_connector_records_by_status.side_effect = lambda _id, asked: {k: v for k, v in counts.items() if k in asked}
    provider.count_records_indexed_since.return_value = (0, None)
    provider.has_records_indexed_since.return_value = True
    return provider


@pytest.fixture(autouse=True)
def _nothing_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(progress_view, "_cache", {})
    monkeypatch.setattr(progress_view, "_locks", {})  # a lock belongs to the event loop that first waited on it


async def test_a_custom_source_counts_every_status_in_the_one_query() -> None:
    provider = _provider("Custom Source", _COUNTS)
    view = await progress_view.build_progress_view(provider, "org", "cs")
    assert view["recordCounts"] == {"total": 17, "indexed": 7, "indexing": 3, "failed": 3, "indexingStatus": _COUNTS}
    assert (view["indexing"]["waiting"], view["indexing"]["failed"]) == (3, 3)
    provider.count_connector_records_by_status.assert_awaited_once()
    assert sorted(provider.count_connector_records_by_status.await_args.args[1]) == sorted(s.value for s in ProgressStatus)


async def test_a_custom_source_says_when_its_indexing_is_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asked for this source, and only a sign beside the counts: what waits is counted as before."""
    held = AsyncMock(return_value=True)
    monkeypatch.setattr(progress_view, "work_held", held)
    view = await progress_view.build_progress_view(_provider("Custom Source", _COUNTS), "org", "cs")
    assert view["indexing"]["onHold"] is True
    assert view["indexing"]["waiting"] == view["recordCounts"]["indexing"] == 3
    held.assert_awaited_once_with("org", "cs", models=True)


async def test_another_connector_s_answer_is_unchanged() -> None:
    provider = _provider("Confluence", _COUNTS)
    view = await progress_view.build_progress_view(provider, "org", "wiki")
    assert json.dumps(view) == json.dumps({
        "connectorId": "wiki", "status": "IDLE", "isActive": True, "run": None, "lastRun": None, "recentRuns": [],
        "lastError": None, "awaitingFirstSync": False, "readyAt": None,
        "indexing": {
            "waiting": 3, "inProgress": 0, "failed": 3, "indexedRecently": 0, "perMinute": 0.0, "etaSeconds": None,
            "waitingInLine": True, "onHold": False,
        },
        "hasSearchableContent": True,
    })
    assert provider.count_connector_records_by_status.await_args.args[1] == [
        "NOT_STARTED", "QUEUED", "PAUSED", "IN_PROGRESS", "FAILED",
    ]


#: Counted in a total only: nothing to index, or indexing is off for the record.
_TOTAL_ONLY = {
    "FILE_TYPE_NOT_SUPPORTED", "AUTO_INDEX_OFF", "EMPTY", "ENABLE_MULTIMODAL_MODELS", "SKIPPED", "PASSWORD_PROTECTED",
}
_GROUPS = {
    "indexed": {"COMPLETED"},
    "indexing": {"NOT_STARTED", "QUEUED", "PAUSED", "IN_PROGRESS"},
    "failed": {"FAILED"},
}


def test_every_status_is_in_one_group_or_known_to_be_in_none() -> None:
    """A new status fails this until somebody says what the page and ``GET /ingest`` call it."""
    assert {s.value for s in ProgressStatus} == _TOTAL_ONLY.union(*_GROUPS.values())
    for status in ProgressStatus:
        assert indexing_groups({status.value: 1}) == {
            group: int(status.value in members) for group, members in _GROUPS.items()
        }, status


async def test_the_type_is_matched_as_everywhere_else() -> None:
    view = await progress_view.build_progress_view(_provider("CUSTOM SOURCE", _COUNTS), "org", "cs")
    assert view["recordCounts"]["total"] == 17
