"""A date filter means the same moment whatever time zone the server runs in: its date is UTC and does not say so."""

import time
from types import SimpleNamespace

import pytest

from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.google.drive.utils.drive_filters import parse_drive_datetime
from app.connectors.sources.microsoft.onedrive.connector import OneDriveConnector
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)

CHOSEN_MS = 1766224800000  # 2025-12-20T10:00:00Z


@pytest.fixture(params=["UTC", "America/Los_Angeles", "Asia/Kolkata"])
def server_zone(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> object:
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", request.param)
            time.tzset()
            yield request.param
    finally:
        time.tzset()


@pytest.mark.parametrize("read", [
    lambda text: SharePointConnector._parse_datetime(SimpleNamespace(), text),
    lambda text: OneDriveConnector._parse_datetime(SimpleNamespace(), text),
    parse_drive_datetime,
], ids=["sharepoint", "onedrive", "google-drive"])
def test_the_date_of_a_filter_is_read_as_utc(server_zone: str, read: object) -> None:
    chosen = {"modified": {"operator": "is_after", "type": "datetime", "value": {"start": CHOSEN_MS, "end": None}}}
    start, _ = FilterCollection.from_dict(chosen).get("modified").get_datetime_iso()

    assert read(start) == CHOSEN_MS
    assert read("2025-12-20T10:00:00Z") == CHOSEN_MS
    assert read("2025-12-20T12:00:00+02:00") == CHOSEN_MS
