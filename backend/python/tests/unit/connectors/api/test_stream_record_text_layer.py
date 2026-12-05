# ruff: noqa: ANN201, ANN202, ANN401
"""The stream route's ``textLayer`` variant: a scanned PDF's OCR'd copy for the viewer, after every access check.

The route, the dispatch and the localKB connector are real (the harness of ``test_stream_record_conditional``); the
storage service is faked at ``BlobStorage``. A layered copy is served only to a caller who would get the original,
only while it is of the record's current revision, and never to a request that leaves the parameter out (downloads).
"""

from __future__ import annotations

import io
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pypdfium2 as pdfium
import pytest
from fastapi import HTTPException
from starlette.responses import Response

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.api import router as router_mod
from app.modules.ocr.viewing import OCR_LAYER_DOCUMENT_ID, OCR_LAYER_REV
from tests.support.pdf_samples import text_pdf
from tests.unit.connectors.api.test_stream_record_conditional import (
    RECORD_ID,
    World,
    _record,
)

ORIGINAL = b"%PDF-1.7 the scanned original"
LAYERED = text_pdf(pages=1)
REV = "rev-2"


def _text_of(pdf: bytes) -> str:
    doc = pdfium.PdfDocument(io.BytesIO(pdf))
    try:
        return "".join(doc[i].get_textpage().get_text_range() for i in range(len(doc)))
    finally:
        doc.close()


class LayerWorld(World):
    def __init__(self, *, layer: dict[str, Any] | None, content_rev: str = REV, record=None) -> None:
        super().__init__(record)
        self.kb.read = AsyncMock(return_value=Response(ORIGINAL, media_type="application/pdf"))
        self.record_doc = {"_key": RECORD_ID, "contentRev": content_rev, **(layer or {})}
        self.blob = MagicMock()
        self.blob.read_binary_from_storage = AsyncMock(return_value=LAYERED)
        self.record_reads = 0

    def graph(self):
        graph = super().graph()
        app_lookup = graph.get_document.side_effect

        async def get_document(key, collection, *a, **k):
            if collection == CollectionNames.RECORDS.value:
                self.record_reads += 1
                return dict(self.record_doc)
            return await app_lookup(key, collection, *a, **k)

        graph.get_document = AsyncMock(side_effect=get_document)
        return graph

    async def open(self, *, text_layer: Any = True, asks: bool = True) -> Any:
        kwargs = {} if text_layer is None else {"textLayer": text_layer}
        with patch("app.connectors.sources.localKB.connector.StorageDocuments") as sd, \
                patch("app.modules.transformers.blob_storage.BlobStorage", return_value=self.blob), \
                patch.object(router_mod, "preview_pdf_pipeline", return_value="lo:test|conv:1"), \
                patch.object(router_mod, "refuse_hidden_demo_record", new=AsyncMock()), \
                patch.object(router_mod, "refuse_outside_connection", new=AsyncMock()):
            sd.return_value.info = lambda org_id, doc, verify=False: self.info(None, org_id, doc, verify=verify)
            return await router_mod.stream_record(
                self.request(None, "org-1", asks), RECORD_ID, convertTo=None, version=None,
                graph_provider=self.graph(), config_service=MagicMock(), **kwargs,
            )


KEPT = {OCR_LAYER_DOCUMENT_ID: "layer-doc", OCR_LAYER_REV: REV}


@pytest.mark.parametrize("asks", [True, False], ids=["content-open", "plain"])
async def test_the_viewer_gets_the_layered_copy_whose_text_can_be_extracted(asks: bool) -> None:
    world = LayerWorld(layer=KEPT)
    out = await world.open(asks=asks)

    assert out.status_code == 200
    assert out.body == LAYERED
    assert out.media_type == "application/pdf"
    assert "quick brown fox" in _text_of(out.body)
    headers = {k.lower(): v for k, v in out.headers.items()}
    assert "etag" not in headers and headers["accept-ranges"] == "none"
    world.blob.read_binary_from_storage.assert_awaited_once_with("org-1", "layer-doc")
    # The original is still read through its connector, so the source's own refusals apply as for any read.
    world.kb.read.assert_awaited_once()


@pytest.mark.parametrize("text_layer", [None, False], ids=["left-out", "false"])
async def test_a_download_gets_the_original(text_layer: Any) -> None:
    world = LayerWorld(layer=KEPT)
    out = await world.open(text_layer=text_layer, asks=False)

    assert out.body == ORIGINAL
    assert world.record_reads == 0
    world.blob.read_binary_from_storage.assert_not_awaited()


async def test_a_layer_of_an_older_revision_is_never_served() -> None:
    world = LayerWorld(layer={OCR_LAYER_DOCUMENT_ID: "layer-doc", OCR_LAYER_REV: "rev-1"}, content_rev=REV)
    out = await world.open()

    assert out.body == ORIGINAL
    world.blob.read_binary_from_storage.assert_not_awaited()


async def test_a_record_without_a_layer_is_served_as_today() -> None:
    world = LayerWorld(layer=None)
    out = await world.open()

    assert out.body == ORIGINAL
    world.blob.read_binary_from_storage.assert_not_awaited()


@pytest.mark.parametrize("failure", ["gone", "not-a-pdf"])
async def test_a_layer_that_cannot_be_read_falls_back_to_the_original(failure: str) -> None:
    world = LayerWorld(layer=KEPT)
    if failure == "gone":
        world.blob.read_binary_from_storage = AsyncMock(side_effect=RuntimeError("404 from storage"))
    else:
        world.blob.read_binary_from_storage = AsyncMock(return_value=b"<html>")
    out = await world.open()

    assert out.body == ORIGINAL


async def test_a_source_refusal_of_the_original_is_answered_as_today() -> None:
    record = _record(connector_name=Connectors.GOOGLE_DRIVE, origin=OriginTypes.CONNECTOR)
    plain = LayerWorld(layer=None, record=record)
    layered = LayerWorld(layer=KEPT, record=record)
    for world in (plain, layered):
        world.kb.served_version = None
        world.kb.stream_record = AsyncMock(side_effect=HTTPException(403, "The source refused this file"))

    want = await _refusal(plain.open())
    got = await _refusal(layered.open())
    assert (got.status_code, got.detail) == (want.status_code, want.detail) == (403, "The source refused this file")


async def _refusal(coro) -> HTTPException:
    with pytest.raises(HTTPException) as exc:
        await coro
    return exc.value


def _shape(exc: HTTPException) -> tuple[int, Any, list[tuple[str, str]]]:
    return exc.status_code, exc.detail, sorted((exc.headers or {}).items())


@pytest.mark.parametrize("deny", ["no-access", "other-org"])
async def test_a_reader_without_access_gets_todays_refusal_whether_or_not_a_layer_is_kept(deny: str) -> None:
    def world(layer: dict[str, Any] | None) -> LayerWorld:
        w = LayerWorld(layer=layer, record=_record(org_id="org-2") if deny == "other-org" else None)
        if deny == "no-access":
            w.access = None
        return w

    today = world(KEPT)
    with_layer, without_layer = world(KEPT), world(None)
    refusals = [
        await _refusal(today.open(text_layer=None, asks=False)),
        await _refusal(with_layer.open()),
        await _refusal(without_layer.open()),
    ]

    assert [_shape(r) for r in refusals] == [_shape(refusals[0])] * 3
    assert refusals[0].status_code == 404
    for w in (today, with_layer, without_layer):
        # Nothing about the layer is looked at before the refusal: no record read, no storage call.
        assert w.record_reads == 0
        w.blob.read_binary_from_storage.assert_not_awaited()
        w.kb.read.assert_not_awaited()
