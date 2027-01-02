"""driveItem facts OneDrive and SharePoint read the same way (``common/drive_items.py``)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from msgraph.generated.models.drive_item import DriveItem
from msgraph.generated.models.folder import Folder
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.package import Package
from msgraph.generated.models.page_layout_type import PageLayoutType
from msgraph.generated.models.page_promotion_type import PagePromotionType
from msgraph.generated.models.root import Root

from app.connectors.sources.microsoft.common.drive_items import (
    enum_text,
    is_delta_resync,
    is_drive_file,
)


@pytest.mark.parametrize(
    ("item", "is_file"),
    [
        (DriveItem(name="a.pdf"), True),
        (DriveItem(name="Docs", folder=Folder()), False),
        (DriveItem(name="Team Notes", package=Package(type="oneNote")), False),
        (DriveItem(name="root", root=Root(), folder=Folder()), False),
    ],
)
def test_a_package_is_a_container_like_a_folder(item: DriveItem, is_file: bool) -> None:
    assert is_drive_file(item) is is_file


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (PageLayoutType.Article, "article"),
        (PagePromotionType.NewsPost, "newsPost"),
        ("home", "home"),
        (None, None),
        (SimpleNamespace(type="Article"), None),
    ],
)
def test_a_graph_enum_is_read_as_its_wire_text(value: object, text: str | None) -> None:
    assert enum_text(value) == text


def _odata_error(status: int, code: str) -> ODataError:
    error = ODataError()
    error.response_status_code = status
    error.error = SimpleNamespace(code=code, message=code)
    return error


def test_only_a_410_is_a_refused_delta_token() -> None:
    assert is_delta_resync(_odata_error(410, "resyncChangesApplyDifferences"))
    assert not is_delta_resync(_odata_error(400, "resyncRequired"))
    assert not is_delta_resync(RuntimeError("resyncRequired (status 410)"))
