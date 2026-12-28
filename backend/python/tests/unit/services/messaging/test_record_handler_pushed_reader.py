"""A pushed record is read by its stored type, never by an ending in its title.

An inline text has no extension, and a reader takes one from the name where there is none: a pushed text titled
``a.rtf`` would be opened by LibreOffice. The title is the client's.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config import file_types
from app.config.constants.arangodb import Connectors
from tests.unit.services.messaging import (
    test_record_handler_stored_mime as handler_tests,
)

TITLES = ["a.doc", "a.ppt", "a.pptx", "a.xls", "a.rtf", "a.odt"]
#: Inline text, and a file /uploads accepts.
STORED = [("text/plain", "txt"), ("text/markdown", "md"), ("text/html", "html"), ("application/pdf", "pdf")]
_CONVERTING = {file_types.Route.DOC, file_types.Route.PPT, file_types.Route.XLS, file_types.Route.LIBREOFFICE_DOCX}


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch) -> None:
    real = handler_tests._record

    def record(*args: Any) -> dict[str, Any]:  # noqa: ANN401
        # A pushed item with content names its stored document; without one there is nothing to read.
        return real(*args) | {"connectorName": Connectors.CUSTOM_SOURCE.value, "storageDocumentId": "stored-1"}

    monkeypatch.setattr(handler_tests, "_record", record)


@pytest.mark.parametrize(("mime", "ending"), STORED)
@pytest.mark.parametrize("title", TITLES)
async def test_the_title_does_not_choose_the_reader(title: str, mime: str, ending: str, pushed: None) -> None:
    read = await handler_tests._read(name=title, ext=None, event_mime=mime, stored=mime, service=True)

    assert read["error"] is None, read
    assert read["service"]["extension"] == ending
    route = file_types.legacy_route(mime, read["service"]["extension"], code_ext=ending, reads_as_code_file=False).route
    assert route not in _CONVERTING


@pytest.mark.parametrize("title", TITLES)
async def test_without_the_service_pipeline_the_converter_is_not_reached(title: str, pushed: None) -> None:
    read = await handler_tests._read(name=title, ext=None, event_mime="text/plain", stored="text/plain")

    assert read["error"] is None, read
    assert read["reader"] == "process_txt_document", read
