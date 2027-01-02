"""Export format, extension and permission decisions for a Drive file."""

import pytest

from app.connectors.sources.google.drive.utils.drive_mime import (
    DriveNativeKind,
    classify_drive_mime,
    download_filename,
    drive_content_changed,
    export_extension_for,
    export_mime_for,
    is_not_exportable,
    permission_for_drive_item,
    permission_for_shared_drive,
    resolve_extension,
    shared_for_indexing,
)
from app.models.permission import PermissionType

DOC = "application/vnd.google-apps.document"
SHEET = "application/vnd.google-apps.spreadsheet"
SLIDES = "application/vnd.google-apps.presentation"
SHORTCUT = "application/vnd.google-apps.shortcut"
FORM = "application/vnd.google-apps.form"


@pytest.mark.parametrize(
    ("metadata", "extension"),
    [
        # Drive gives fileExtension only for binary content: a native file has none, whatever its name says.
        ({"mimeType": DOC, "name": "x.py"}, None),
        ({"mimeType": SHEET, "name": "budget"}, None),
        ({"mimeType": SLIDES, "name": "deck.pptx"}, None),
        ({"mimeType": "text/plain", "fileExtension": "TXT"}, "txt"),
        ({"mimeType": "text/plain", "name": "Notes.PDF"}, "pdf"),
        ({"mimeType": "image/png", "name": "photo"}, "png"),
        ({"mimeType": FORM, "name": "Survey"}, None),
        ({"mimeType": SHORTCUT, "name": "link.docx"}, None),
        ({"mimeType": "application/vnd.google-apps.folder", "name": "dir"}, None),
    ],
)
def test_resolve_extension(metadata: dict, extension: str | None) -> None:
    assert resolve_extension(metadata) == extension


@pytest.mark.parametrize(("mime", "export"), [(DOC, "docx"), (SHEET, "xlsx"), (SLIDES, "pptx")])
def test_a_native_file_is_still_exported_in_its_office_format(mime: str, export: str) -> None:
    assert export_extension_for(mime) == export
    assert export_extension_for(mime, pdf=True) == "pdf"


DRAWING = "application/vnd.google-apps.drawing"
SCRIPT = "application/vnd.google-apps.script"
SCRIPT_JSON = "application/vnd.google-apps.script+json"


@pytest.mark.parametrize(
    ("mime", "export", "pdf"),
    [
        # https://developers.google.com/workspace/drive/api/guides/ref-export-formats
        (DRAWING, "application/pdf", "application/pdf"),
        (SCRIPT, SCRIPT_JSON, SCRIPT_JSON),  # JSON is Apps Script's only export format: no PDF
    ],
)
def test_drawings_and_apps_script_are_exported_in_a_listed_format(mime: str, export: str, pdf: str) -> None:
    assert classify_drive_mime(mime) is DriveNativeKind.EXPORTABLE
    assert is_not_exportable(mime) is False
    assert export_mime_for(mime) == export
    assert export_mime_for(mime, pdf=True) == pdf


@pytest.mark.parametrize(
    "mime",
    [FORM, "application/vnd.google-apps.site", "application/vnd.google-apps.map", "application/vnd.google-apps.jam",
     "application/vnd.google-apps.vid", "application/vnd.google-apps.unknown"],
)
def test_types_the_export_table_does_not_list_stay_not_exportable(mime: str) -> None:
    assert classify_drive_mime(mime) is DriveNativeKind.NOT_EXPORTABLE
    assert export_mime_for(mime) is None


@pytest.mark.parametrize("mime", [DOC, SHEET, SLIDES, DRAWING, SCRIPT])
def test_the_indexer_reads_a_native_file_as_the_format_it_is_exported_in(mime: str) -> None:
    from app.config import file_types

    assert file_types.read_extension(mime, None) == export_extension_for(mime)


def test_native_types_are_classified() -> None:
    assert classify_drive_mime(DOC) is DriveNativeKind.EXPORTABLE
    assert classify_drive_mime(SHORTCUT) is DriveNativeKind.SHORTCUT
    assert classify_drive_mime(FORM) is DriveNativeKind.NOT_EXPORTABLE
    assert classify_drive_mime("application/vnd.google-apps.site") is DriveNativeKind.NOT_EXPORTABLE
    assert is_not_exportable("application/vnd.google-apps.map") is True
    assert is_not_exportable("text/plain") is False


def test_download_filename_adds_the_extension_once() -> None:
    assert download_filename("Notes", "docx") == "Notes.docx"
    assert download_filename("Notes.docx", "docx") == "Notes.docx"
    assert download_filename("Notes.DOCX", ".docx") == "Notes.DOCX"


def test_permissions_follow_owned_by_me_and_drive_capabilities() -> None:
    assert permission_for_drive_item({}, PermissionType.OWNER) is PermissionType.OWNER
    assert permission_for_drive_item({"ownedByMe": True}, PermissionType.READ) is PermissionType.OWNER
    assert permission_for_drive_item(
        {"ownedByMe": False, "capabilities": {"canEdit": True}}, PermissionType.OWNER
    ) is PermissionType.WRITE
    assert permission_for_drive_item({"ownedByMe": False}, PermissionType.OWNER) is PermissionType.READ
    assert permission_for_shared_drive({"canManageMembers": True}) is PermissionType.OWNER
    assert permission_for_shared_drive({"canEdit": True}) is PermissionType.WRITE
    assert permission_for_shared_drive({}) is PermissionType.READ


def test_sharing_a_file_out_does_not_make_it_shared_with_the_owner() -> None:
    owned = {"ownedByMe": True, "shared": True}
    incoming = {"ownedByMe": False, "shared": True}
    legacy = {"shared": True}

    assert shared_for_indexing(owned) is False
    assert shared_for_indexing(incoming) is True
    assert shared_for_indexing(legacy) is True


def test_content_changed_compares_revision_and_checksum() -> None:
    class Existing:
        external_revision_id = "rev-1"
        md5_hash = "aaa"

    same = Existing()
    assert drive_content_changed(same, {"headRevisionId": "rev-1", "md5Checksum": "aaa"}) is False
    assert drive_content_changed(same, {"headRevisionId": "rev-2", "md5Checksum": "aaa"}) is True
    assert drive_content_changed(same, {"headRevisionId": "rev-1", "md5Checksum": "bbb"}) is True
    assert drive_content_changed(same, {"version": "9"}) is True


def test_an_indexed_google_doc_is_unchanged_until_its_version_moves() -> None:
    class IndexedDoc:
        external_revision_id = "7"
        md5_hash = "worked-out-by-indexing"

    assert drive_content_changed(IndexedDoc(), {"version": "7"}) is False
    assert drive_content_changed(IndexedDoc(), {"version": "8"}) is True


def test_an_empty_file_with_no_stored_checksum_is_unchanged_until_its_revision_moves() -> None:
    class IndexedEmptyFile:
        external_revision_id = "rev-1"
        md5_hash = None

    assert drive_content_changed(IndexedEmptyFile(), {"headRevisionId": "rev-1", "md5Checksum": "aaa"}) is False
    assert drive_content_changed(IndexedEmptyFile(), {"headRevisionId": "rev-2", "md5Checksum": "aaa"}) is True
