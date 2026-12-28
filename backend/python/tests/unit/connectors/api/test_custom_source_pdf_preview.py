"""A pushed record is never converted for preview: its bytes and its title are whatever a client sent.

LibreOffice is stood in for by a call that fails the test. A built-in connector's record with the same title is the
control: it is still converted.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Response

import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.config.constants.arangodb import Connectors, MimeTypes
from app.connectors.api import router as router_mod
from app.models.entities import Record, RecordType

DOCX = MimeTypes.DOCX.value
TITLES = ["x.doc", "x.ppt", "x.pptx", "x.rtf", "x.odt", "X.DOC"]
#: Inline text, and files /uploads accepts.
STORED = ["text/plain", "text/markdown", "text/html", DOCX, "image/png", "application/pdf"]
NAMED_FOR_CONVERSION = {"x.doc", "x.ppt", "x.pptx", "X.DOC"}
BYTES = b"{\\rtf1 the renewal of the contract}"


@pytest.fixture
def office(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    stand_in = AsyncMock(side_effect=AssertionError("LibreOffice was started"))
    monkeypatch.setattr(router_mod, "libreoffice_to_pdf", stand_in)
    return stand_in


def _record(title: str, mime: str, connector: Connectors = Connectors.CUSTOM_SOURCE) -> Record:
    return Record(
        id="r1", org_id="org-1", record_name=title, record_type=RecordType.FILE, external_record_id="e", version=1,
        origin="CONNECTOR", connector_name=connector, connector_id="conn-1", mime_type=mime,
    )


async def _open(record: Record, convert_to: str | None, monkeypatch: pytest.MonkeyPatch) -> Response:
    """Download, preview and an agent reading the file: the one dispatch they share."""
    served = AsyncMock(return_value=Response(BYTES))
    connector = SimpleNamespace(stream_record=served, set_instance_name=MagicMock())
    monkeypatch.setattr(router_mod, "_tag_instance_name", MagicMock())
    monkeypatch.setattr(router_mod, "_invoke_connector_stream", served)
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={
        "_key": "conn-1", "type": "Custom Source", "isActive": True, "name": "Feed",
    })
    request = SimpleNamespace(
        app=SimpleNamespace(
            container=SimpleNamespace(connectors_map={"conn-1": connector}),
            state=SimpleNamespace(connector_registry=MagicMock()),
        ),
        headers={}, state=SimpleNamespace(user={}),
    )
    return await router_mod._resolve_record_content_response(
        record=record, org_id="org-1", user_id="u1", is_admin=False, convert_to=convert_to, version=None,
        request=request, config_service=MagicMock(), graph_provider=graph,
    )


@pytest.mark.parametrize("mime", STORED)
@pytest.mark.parametrize("title", TITLES)
async def test_a_pushed_record_is_never_converted_and_still_downloads(
    title: str, mime: str, office: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record(title, mime)

    assert (await _open(record, None, monkeypatch)).body == BYTES
    if title in NAMED_FOR_CONVERSION and mime != "application/pdf":
        with pytest.raises(HTTPException) as refused:
            await _open(record, "application/pdf", monkeypatch)
        # The app's answer to a conversion that failed: it offers the file itself.
        assert refused.value.status_code == 422 and refused.value.detail["reasonCode"] == "conversion_failed"
    else:
        assert (await _open(record, "application/pdf", monkeypatch)).body == BYTES
    office.assert_not_called()


@pytest.mark.parametrize("mime", [MimeTypes.DOC.value, MimeTypes.PPT.value, MimeTypes.PPTX.value])
async def test_a_stored_type_that_needs_conversion_is_refused_whatever_the_title(
    mime: str, office: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No such type is accepted now; a record that has one must not be converted either."""
    with pytest.raises(HTTPException) as refused:
        await _open(_record("notes", mime), "application/pdf", monkeypatch)

    assert refused.value.detail["reasonCode"] == "conversion_failed"
    office.assert_not_called()


@pytest.mark.parametrize("title", ["x.doc", "x.pptx"])
async def test_the_converting_step_itself_leaves_a_pushed_record_alone(
    title: str, office: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "_invoke_connector_stream", AsyncMock(return_value=Response(BYTES)))

    reader = router_mod._openable_by_caller(MagicMock(), MagicMock(), "u1", "org-1")
    answer = await router_mod._serve_record_bytes(
        MagicMock(), _record(title, "text/plain"), "u1", "application/pdf", open_ids=reader,
    )

    assert answer.body == BYTES
    office.assert_not_called()


@pytest.mark.parametrize(("opens", "kept"), [(set(), False), ({"other"}, True)], ids=["closed", "open"])
async def test_a_pushed_record_s_blocks_name_only_what_the_reader_can_open(
    opens: set[str], kept: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocks = {"blocks": [{"type": "text", "data": "see", "children_records": [{"child_id": "other", "child_name": "Plan"}]}]}
    asked = AsyncMock(return_value=opens)
    monkeypatch.setattr(router_mod, "accessible_node_ids", asked)
    monkeypatch.setattr(router_mod, "_tag_instance_name", MagicMock())
    monkeypatch.setattr(router_mod, "_invoke_connector_stream", AsyncMock(
        return_value=Response(json.dumps(blocks), media_type=MimeTypes.BLOCKS.value)))
    request = SimpleNamespace(state=SimpleNamespace(user={}))

    answer = await router_mod._serve_record_bytes(
        MagicMock(), _record("x", MimeTypes.BLOCKS.value), "u1", None,
        open_ids=router_mod._openable_by_caller(request, MagicMock(), "u1", "org-1"),
    )

    assert (b"other" in answer.body, b"Plan" in answer.body) == (kept, kept)
    assert asked.await_args.args[1:] == ({"other"}, "u1", "org-1")


async def test_a_built_in_connector_s_document_is_still_converted(
    office: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(HTTPException):
        await _open(_record("x.doc", MimeTypes.DOC.value, Connectors.GOOGLE_DRIVE), "application/pdf", monkeypatch)

    office.assert_awaited_once()


@pytest.mark.parametrize(("mime", "served"), [("application/pdf", True), ("application/epub+zip", False)])
async def test_a_stored_pdf_with_an_epub_title_is_served_as_it_is(
    mime: str, served: bool, office: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record("book.epub", mime)

    if served:
        assert (await _open(record, "application/pdf", monkeypatch)).body == BYTES
    else:
        with pytest.raises(HTTPException) as refused:
            await _open(record, "application/pdf", monkeypatch)
        assert refused.value.status_code == 422
    office.assert_not_called()
