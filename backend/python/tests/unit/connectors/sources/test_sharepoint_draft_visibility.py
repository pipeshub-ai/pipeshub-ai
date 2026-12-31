"""A SharePoint library can show drafts only to the people who edit or approve its items. Everyone who can read a
file gets its content in PipesHub, so the connector must read the version a reader sees, never a draft.

The world below is a fake source: Microsoft Graph (the file, its versions and their download links) and SharePoint
REST (the item's version and approval, its library's draft settings, a page's versions) answer as Microsoft
documents they do. What the connector hands to indexing is the text behind the URL ``get_signed_url`` answers (a
file) or what ``_get_page_content`` answers (a page)."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.connectors.sources.microsoft.common.msgraph_client import MSGraphClient
from app.connectors.sources.microsoft.sharepoint_online import (
    connector as connector_module,
)
from app.connectors.sources.microsoft.sharepoint_online.draft_visibility import (
    CURRENT,
    DraftState,
    published_as_listed,
    settings_digest,
    version_label,
)
from app.ee.permission_sync.sharepoint_online import role_bindings_to_permission_type
from app.models.entities import RecordType
from app.models.permission import PermissionType

if TYPE_CHECKING:
    from collections.abc import Callable

SITE = "https://contoso.sharepoint.com/sites/finance"
UNIQUE_ID = "8c1e3b0a-1111-4222-8333-944455556666"
DRIVE, ITEM = "drive-1", "item-1"
PUBLISHED = "Q3 budget: 100 units."
DRAFT = "DRAFT Q3 budget: 999 units, cut the Leeds team."

EDITORS_ONLY, ANY_READER, APPROVERS_ONLY = 1, 0, 2
APPROVED, DENIED, PENDING = 0, 1, 2


class FakeSharePoint:
    """One file and one page in one library of a fake SharePoint site, with the library's draft settings."""

    def __init__(self, *, versions: dict[str, str], current: str, library: dict | None, status: int = APPROVED,
                 rest_fails: bool = False, taken_back: bool = False) -> None:
        self.versions = versions  # label -> text; ``current`` is the newest
        self.current = current
        majors = [label for label in versions if label != current and label.endswith(".0")]
        self.published = None if taken_back or not majors else max(majors, key=version_label)  # under the newest one
        self.library = library
        self.status = status
        self.rest_fails = rest_fails
        self.downloads: dict[str, str] = {"https://dl.example/current": versions[current]}
        for label, text in versions.items():
            if label != current:
                self.downloads[f"https://dl.example/v/{label}"] = text

    # --- SharePoint REST
    def rest(self, request: httpx.Request) -> httpx.Response:
        if self.rest_fails:
            return httpx.Response(403)
        path = request.url.path
        fields = {"OData__UIVersionString": self.current, "OData__ModerationStatus": self.status}
        if self.library is not None:
            fields["ParentList"] = self.library
        if path.endswith("/ListItemAllFields/versions"):
            results = [
                {"VersionLabel": label, "IsCurrentVersion": label in (self.current, self.published), "CanvasContent1": f"<p>{text}</p>"}
                for label, text in sorted(self.versions.items(), key=lambda kv: version_label(kv[0]), reverse=True)
            ]
            return httpx.Response(200, json={"d": {"results": results}})
        if path.endswith("/ListItemAllFields"):
            fields["CanvasContent1"] = f"<p>{self.versions[self.current]}</p>"
            return httpx.Response(200, json={"d": fields})
        return httpx.Response(404)

    # --- Microsoft Graph
    def graph(self) -> SimpleNamespace:
        source = self

        def by_drive_item_version_id(label: str) -> SimpleNamespace:
            def to_get_request_information(config: object) -> SimpleNamespace:
                return SimpleNamespace(label=label, options=config.options)
            return SimpleNamespace(content=SimpleNamespace(to_get_request_information=to_get_request_information))

        async def get_item() -> SimpleNamespace:
            return SimpleNamespace(additional_data={"@microsoft.graph.downloadUrl": "https://dl.example/current"})

        async def send(request: SimpleNamespace, _span: object) -> httpx.Response:
            # Graph refuses the current version here, and answers an earlier one with a redirect.
            assert request.options[0].should_redirect is False
            if request.label == source.current:
                return httpx.Response(400, request=httpx.Request("GET", "https://graph.example"))
            return httpx.Response(302, headers={"Location": f"https://dl.example/v/{request.label}"})

        item = SimpleNamespace(
            get=get_item, versions=SimpleNamespace(by_drive_item_version_id=by_drive_item_version_id),
        )
        drive = SimpleNamespace(items=SimpleNamespace(by_drive_item_id=lambda _id: item))
        return SimpleNamespace(
            drives=SimpleNamespace(by_drive_id=lambda _id: drive),
            request_adapter=SimpleNamespace(
                get_http_response_message=send, start_tracing_span=lambda *_: SimpleNamespace(end=lambda: None),
            ),
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Callable[..., object]:
    def build(source: FakeSharePoint, *, synced: dict | None | str = "same") -> object:
        """``synced``: the library's settings as the last complete sync kept them; by default the library's own."""
        real_client = httpx.AsyncClient

        def client(*_args: object, **kwargs: object) -> httpx.AsyncClient:
            return real_client(transport=httpx.MockTransport(source.rest), timeout=kwargs.get("timeout"))

        monkeypatch.setattr(connector_module.httpx, "AsyncClient", client)
        c = connector_module.SharePointConnector.__new__(connector_module.SharePointConnector)
        c.logger = logging.getLogger("test.sharepoint.drafts")
        c.rate_limiter = asyncio.Semaphore(1)
        c.connector_name = "SharePoint Online"
        c.connector_id = "conn-1"
        c.config_service = SimpleNamespace(get_config=AsyncMock(return_value={}))  # "Include unpublished files" was never saved
        c.msgraph_client = MSGraphClient("SharePoint Online", "conn-1", source.graph(), c.logger)
        library_ids = SimpleNamespace(share_point_ids=SimpleNamespace(site_url=SITE, list_id="list-1"))
        c.client = SimpleNamespace(
            sites=SimpleNamespace(
                by_site_id=lambda _id: SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(web_url=SITE)))
            ),
            drives=SimpleNamespace(by_drive_id=lambda _id: SimpleNamespace(get=AsyncMock(return_value=library_ids))),
        )
        c._reinitialize_credential_if_needed = AsyncMock()
        c._get_sharepoint_access_token = AsyncMock(return_value="token")
        kept = source.library if synced == "same" else synced
        c.drive_delta_sync_point = SimpleNamespace(read_sync_point=AsyncMock(
            return_value={"digest": settings_digest(kept)} if kept is not None else None
        ))
        return c
    return build


def _file_record() -> SimpleNamespace:
    return SimpleNamespace(
        id="rec-1", record_type=RecordType.FILE, external_record_group_id=DRIVE, external_record_id=ITEM,
        external_revision_id=f'"{{{UNIQUE_ID.upper()}}},7"', record_name="budget.docx",
    )


async def _indexed_file_text(connector: object, source: FakeSharePoint) -> str:
    return source.downloads[await connector.get_signed_url(_file_record())]


def _library(visibility: int, *, minor: bool = True, approval: bool = False) -> dict:
    return {"EnableMinorVersions": minor, "EnableModeration": approval, "DraftVersionVisibility": visibility}


class TestTheReaderSeesThePublishedVersion:
    def test_a_reader_is_granted_the_file(self) -> None:
        # The record's content reaches every principal granted on it; a SharePoint reader is granted.
        def level(name: str, kind: int, low: int) -> list[dict]:
            return [{"Name": name, "RoleTypeKind": kind, "BasePermissions": {"High": "176", "Low": str(low)}}]

        assert role_bindings_to_permission_type(level("Read", 2, 138612833)) is PermissionType.READ
        assert role_bindings_to_permission_type(level("Edit", 6, 1011030767)) is PermissionType.WRITE

    async def test_a_minor_draft_hidden_from_readers_is_not_read(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(EDITORS_ONLY))

        assert await _indexed_file_text(world(source), source) == PUBLISHED

    async def test_drafts_hidden_to_all_but_approvers_read_the_last_major(self, world) -> None:
        source = FakeSharePoint(
            versions={"1.0": "old", "2.0": PUBLISHED, "2.1": DRAFT, "2.2": DRAFT + " more"},
            current="2.2", library=_library(APPROVERS_ONLY),
        )

        assert await _indexed_file_text(world(source), source) == PUBLISHED

    async def test_a_library_that_shows_drafts_to_readers_reads_the_current_version(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(ANY_READER))

        assert await _indexed_file_text(world(source), source) == DRAFT

    async def test_a_published_current_version_is_read(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": "old", "1.1": "draft", "2.0": PUBLISHED}, current="2.0",
                            library=_library(EDITORS_ONLY))

        assert await _indexed_file_text(world(source), source) == PUBLISHED

    async def test_a_file_never_published_is_not_read(self, world) -> None:
        source = FakeSharePoint(versions={"0.1": DRAFT, "0.2": DRAFT}, current="0.2", library=_library(EDITORS_ONLY))

        with pytest.raises(HTTPException) as refused:
            await world(source).get_signed_url(_file_record())

        assert refused.value.status_code == 422

    async def test_a_version_waiting_for_approval_is_not_read(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", status=PENDING,
                            library=_library(APPROVERS_ONLY, approval=True))

        assert await _indexed_file_text(world(source), source) == PUBLISHED

    async def test_approval_without_minor_versions_keeps_the_last_approved_version_while_one_waits(self, world) -> None:
        # What waits for approval is numbered as a draft (1.1), with or without minor versions: 1.0 was approved.
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", status=PENDING,
                                library=_library(APPROVERS_ONLY, minor=False, approval=True))

        assert await _indexed_file_text(world(source), source) == PUBLISHED

    async def test_approval_without_minor_versions_reads_an_approved_current_version(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": "old", "2.0": PUBLISHED}, current="2.0", status=APPROVED,
                            library=_library(APPROVERS_ONLY, minor=False, approval=True))

        assert await _indexed_file_text(world(source), source) == PUBLISHED

    async def test_unknown_draft_visibility_reads_the_last_major_version(self, world) -> None:
        library = {"EnableMinorVersions": True, "EnableModeration": False}
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=library)

        assert await _indexed_file_text(world(source), source) == PUBLISHED

    async def test_unknown_library_settings_read_no_draft(self, world) -> None:
        # Whether the library asks for approval is unknown, so no older version is known to be approved.
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=None)

        with pytest.raises(HTTPException) as refused:
            await world(source).get_signed_url(_file_record())

        assert refused.value.status_code == 422

    async def test_unknown_library_settings_still_read_an_approved_major(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": "old", "2.0": PUBLISHED}, current="2.0", library=None)

        assert await _indexed_file_text(world(source), source) == PUBLISHED

    async def test_unreadable_draft_settings_read_nothing(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1",
                            library=_library(EDITORS_ONLY), rest_fails=True)

        with pytest.raises(HTTPException):
            await world(source).get_signed_url(_file_record())

    async def test_a_file_whose_list_item_cannot_be_found_is_not_read(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED}, current="1.0", library=_library(EDITORS_ONLY))
        record = _file_record()
        record.external_revision_id = None

        with pytest.raises(HTTPException) as refused:
            await world(source).get_signed_url(record)

        assert refused.value.status_code == 422


class TestDraftsShownSinceTheLastSync:
    """Draft settings at fetch time that differ from the ones the last complete sync kept (or none kept yet), in either
    direction: no sync has read them. The fetch reads neither the draft nor the published version, and refuses
    nothing for good: it answers 429 with a Retry-After, which indexing waits out for this record and tries again,
    by when the next sync has kept the settings or read the library again."""

    @staticmethod
    def _not_settled(refused: pytest.ExceptionInfo[HTTPException]) -> None:
        assert refused.value.status_code == 429
        assert (refused.value.headers or {}).get("Retry-After") == "300"
        # A wait for the library to settle, for this item alone: not a rate limit, and no pause of the connector.
        assert refused.value.headers.get("X-Source-Wait") == "settling"
        assert "X-Source-Paused-Scope" not in refused.value.headers
        assert "draft settings to settle" in refused.value.detail

    async def test_a_file_waits_for_the_next_sync(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(ANY_READER))

        with pytest.raises(HTTPException) as refused:
            await world(source, synced=_library(EDITORS_ONLY)).get_signed_url(_file_record())

        self._not_settled(refused)

    async def test_a_file_with_no_settings_kept_yet_waits_for_the_next_sync(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(ANY_READER))

        with pytest.raises(HTTPException) as refused:
            await world(source, synced=None).get_signed_url(_file_record())

        self._not_settled(refused)

    async def test_a_page_waits_for_the_next_sync(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(ANY_READER))

        with pytest.raises(HTTPException) as refused:
            await world(source, synced=_library(EDITORS_ONLY))._get_page_content("site-1", UNIQUE_ID)

        self._not_settled(refused)

    async def test_drafts_shown_as_the_sync_read_them_are_read(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(ANY_READER))

        assert await _indexed_file_text(world(source), source) == DRAFT

    # The other direction. Drafts hidden now, shown as the last sync kept them: the published version (or
    # nothing) read now would stay indexed if drafts are shown again before the next sync, which then sees no change.
    async def test_drafts_hidden_since_the_last_sync_wait_for_the_next_sync(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(EDITORS_ONLY))

        with pytest.raises(HTTPException) as refused:
            await world(source, synced=_library(ANY_READER)).get_signed_url(_file_record())

        self._not_settled(refused)

    async def test_a_never_published_file_with_drafts_hidden_since_the_last_sync_waits_too(self, world) -> None:
        source = FakeSharePoint(versions={"0.1": DRAFT}, current="0.1", library=_library(EDITORS_ONLY))

        with pytest.raises(HTTPException) as refused:
            await world(source, synced=_library(ANY_READER)).get_signed_url(_file_record())

        self._not_settled(refused)

    async def test_a_page_with_drafts_hidden_since_the_last_sync_waits_too(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(EDITORS_ONLY))

        with pytest.raises(HTTPException) as refused:
            await world(source, synced=_library(ANY_READER))._get_page_content("site-1", UNIQUE_ID)

        self._not_settled(refused)

    async def test_drafts_shown_with_an_unread_approval_setting_still_wait_for_the_next_sync(self, world) -> None:
        library = {"EnableMinorVersions": True, "DraftVersionVisibility": ANY_READER}  # EnableModeration not given
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=library)

        with pytest.raises(HTTPException) as refused:
            await world(source, synced=_library(EDITORS_ONLY)).get_signed_url(_file_record())

        self._not_settled(refused)

    async def test_a_published_current_version_is_read_whatever_the_sync_kept(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": "old", "2.0": PUBLISHED}, current="2.0", library=_library(ANY_READER))

        assert await _indexed_file_text(world(source, synced=_library(EDITORS_ONLY)), source) == PUBLISHED


class TestPages:
    async def test_a_draft_page_shows_its_readers_the_published_canvas(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(EDITORS_ONLY))

        html = await world(source)._get_page_content("site-1", UNIQUE_ID)

        assert PUBLISHED in html and DRAFT not in html

    async def test_a_page_never_published_is_not_read(self, world) -> None:
        source = FakeSharePoint(versions={"0.1": DRAFT}, current="0.1", library=_library(EDITORS_ONLY))

        with pytest.raises(HTTPException) as refused:
            await world(source)._get_page_content("site-1", UNIQUE_ID)

        assert refused.value.status_code == 422

    async def test_a_library_that_shows_drafts_reads_the_current_canvas(self, world) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=_library(ANY_READER))

        assert DRAFT in await world(source)._get_page_content("site-1", UNIQUE_ID)


class TestDraftState:
    @pytest.mark.parametrize(("fields", "versions", "shown"), [
        # No drafts in the library: the current version, whatever its label says.
        ({"OData__UIVersionString": "3.0", "ParentList": _library(EDITORS_ONLY, minor=False)}, {}, CURRENT),
        # Unknown visibility, minor draft: the last major.
        ({"OData__UIVersionString": "1.3", "ParentList": {"EnableMinorVersions": True}}, {"1.3": True, "1.2": False, "1.0": True}, "1.0"),
        # Nothing known at all: a published label is not enough while approval is unknown.
        ({"OData__UIVersionString": "2.0"}, {"2.0": True, "1.0": True}, None),
        # An unreadable label orders nothing.
        ({"OData__UIVersionString": "draft", "ParentList": _library(EDITORS_ONLY)}, {"1.0": True}, None),
        # A denied major in a library that approves with minor versions: the older major, which is still published.
        ({"OData__UIVersionString": "2.0", "OData__ModerationStatus": DENIED,
          "ParentList": _library(APPROVERS_ONLY, approval=True)}, {"2.0": True, "1.0": True}, "1.0"),
        # Labels compare as numbers: 10.0 is newer than 9.0.
        ({"OData__UIVersionString": "10.1", "ParentList": _library(EDITORS_ONLY)}, {"10.1": True, "10.0": True, "9.0": True}, "10.0"),
        # The same draft 1.1 over a version 1.0: that one is published, or 2.0 was and has been taken back.
        ({"OData__UIVersionString": "1.1", "ParentList": _library(EDITORS_ONLY)}, {"1.1": True, "1.0": True}, "1.0"),
        ({"OData__UIVersionString": "1.1", "ParentList": _library(EDITORS_ONLY)}, {"1.1": True, "1.0": False}, None),
        # Which version is published is not said, or not in a way that is known.
        ({"OData__UIVersionString": "1.1", "ParentList": _library(EDITORS_ONLY)}, {"1.1": None, "1.0": None}, None),
        ({"OData__UIVersionString": "1.1", "ParentList": _library(EDITORS_ONLY)}, {"1.1": "true", "1.0": "true"}, None),
        # A visibility that is not a number is not "any reader".
        ({"OData__UIVersionString": "1.1", "ParentList": {**_library(EDITORS_ONLY), "DraftVersionVisibility": True}},
         {"1.1": True, "1.0": True}, "1.0"),
    ])
    def test_the_version_shown_to_readers(self, fields: dict, versions: dict[str, object], shown: str | None) -> None:
        told = {label: {"IsCurrentVersion": current} for label, current in versions.items()}
        assert DraftState.from_item(fields).shown_version(told) == shown

    @pytest.mark.parametrize(("level", "version", "published"), [
        ("published", "1.0", True), ("published", "12.0", True),
        ("checkout", "0.1", False), ("draft", "0.4", False),
        ("draft", "1.1", None), ("checkout", "2.3", None),  # an older version is published, or was taken back
        ("published", "0.1", None), ("published", "1.1", None), ("draft", "2.0", None), (None, None, None), ("published", None, None),
    ])
    def test_what_the_listing_says_of_a_page(self, level: str | None, version: str | None, published: bool | None) -> None:
        assert published_as_listed(SimpleNamespace(level=level, version_id=version)) is published
        assert published_as_listed(None) is None


class TestVersionDownload:
    async def test_a_refused_version_download_raises(self) -> None:
        source = FakeSharePoint(versions={"1.0": PUBLISHED, "1.1": DRAFT}, current="1.1", library=None)
        client = MSGraphClient("SharePoint Online", "conn-1", source.graph(), logging.getLogger("test"))

        with pytest.raises(httpx.HTTPStatusError):
            await client.get_version_download_url(DRIVE, ITEM, "1.1")
