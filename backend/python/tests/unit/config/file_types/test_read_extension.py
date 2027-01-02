"""A Google Docs, Sheets or Slides file stores no extension (Drive gives `fileExtension` only for binary content), yet
its bytes are the export: everything that picks a reader by extension reads it as the export's format, never by the
suffix a person typed into its name."""

import pytest

from app.config import file_types
from app.modules.pipeline import parser_identity
from app.services.messaging.config import StreamMessage

DOC = "application/vnd.google-apps.document"
SHEET = "application/vnd.google-apps.spreadsheet"
SLIDES = "application/vnd.google-apps.presentation"


@pytest.mark.parametrize(
    ("mime", "stored", "read"),
    [
        (DOC, None, "docx"),
        (DOC, "docx", "docx"),  # stored before the extension was dropped
        (DOC, "py", "docx"),
        (SHEET, None, "xlsx"),
        (SLIDES, "", "pptx"),
        ("text/plain", "py", "py"),
        ("application/pdf", None, None),
        (None, "txt", "txt"),
        ("application/vnd.google-apps.form", None, None),
    ],
)
def test_read_extension(mime: str | None, stored: str | None, read: str | None) -> None:
    assert file_types.read_extension(mime, stored) == read


@pytest.mark.parametrize("name", ["Quarterly plan", "main.py", "report.pdf", "data.csv"])
@pytest.mark.parametrize("service", [False, True])
def test_a_native_doc_keeps_its_parser_key_without_an_extension(name: str, service: bool) -> None:
    before = parser_identity.parser_key(DOC, "docx", name, "FILE", service=service)
    assert before is not None
    assert parser_identity.parser_key(DOC, None, name, "FILE", service=service) == before
    assert parser_identity.graph_parser_key(
        {"mimeType": DOC, "recordName": name, "recordType": "FILE"}, {"extension": None}, service=service
    ) == before
    assert parser_identity.untracked_key(DOC, None, name, "FILE", service=service) == parser_identity.untracked_key(
        DOC, "docx", name, "FILE", service=service
    )


@pytest.mark.parametrize(("mime", "read"), [(DOC, "docx"), (SHEET, "xlsx"), (SLIDES, "pptx")])
def test_a_record_event_of_a_native_file_carries_the_export_extension(mime: str, read: str) -> None:
    message = StreamMessage(eventType="newRecord", payload={"recordId": "r1", "mimeType": mime, "extension": None,
                                                           "recordName": "main.py"})
    assert message.payload["extension"] == read
    assert file_types.parse_format(message.payload["mimeType"], message.payload["extension"]) == read


def test_other_events_are_left_as_they_came() -> None:
    payload = {"recordId": "r1", "mimeType": "text/plain", "extension": None, "recordName": "main.py"}
    assert StreamMessage(eventType="newRecord", payload=dict(payload)).payload == payload
    assert StreamMessage(eventType="appDisabled", payload={"orgId": "o1"}).payload == {"orgId": "o1"}


@pytest.mark.parametrize("name", ["Quarterly plan", "main.py"])
def test_a_native_doc_is_read_and_scheduled_as_before(name: str) -> None:
    for mime, ext in ((DOC, "docx"), (SHEET, "xlsx"), (SLIDES, "pptx")):
        read = file_types.read_extension(mime, None)
        assert file_types.tier(read, mime) == file_types.tier(ext, mime)
        assert file_types.kind(read, mime) == file_types.kind(ext, mime)
        assert file_types.labels_route(read, mime, record_name=name) == file_types.labels_route(ext, mime, record_name=name)


DRAWING = "application/vnd.google-apps.drawing"
SCRIPT = "application/vnd.google-apps.script"


@pytest.mark.parametrize(("mime", "read", "route"), [(DRAWING, "pdf", file_types.Route.PDF),
                                                      (SCRIPT, "json", file_types.Route.JSON)])
def test_a_drawing_and_an_apps_script_file_are_read_as_their_export(mime: str, read: str, route: object) -> None:
    payload = StreamMessage(eventType="newRecord", payload={"recordId": "r1", "mimeType": mime, "extension": None,
                                                           "recordName": "Sketch.py"}).payload
    assert payload["extension"] == read
    dispatch = file_types.labels_route(payload["extension"], mime, record_name="Sketch.py")
    assert dispatch is not None and dispatch.route is route
    assert file_types.parse_format(mime, read) == read
    decision = file_types.gate_decision(mime=mime, extension=read, record_name="Sketch.py", is_code_file=False,
                                        code_file_extension=None)
    assert decision.supported
    assert parser_identity.parser_key(mime, None, "Sketch.py", "FILE") == parser_identity.parser_key(
        "application/pdf" if mime == DRAWING else "application/json", read, "Sketch", "FILE")
