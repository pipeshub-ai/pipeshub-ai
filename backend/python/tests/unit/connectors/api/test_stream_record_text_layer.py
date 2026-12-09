# ruff: noqa: ANN201, ANN202, ANN401
"""The stream route's ``textLayer`` variant: a scanned PDF's OCR'd copy for the viewer, after every access check.

The route, the dispatch and the localKB connector are real (the harness of ``test_stream_record_conditional``); the
storage service is faked at ``BlobStorage`` and the org's mode at ``viewing._serves_layers``. A layered copy is served
only to a caller who would get the original, only after the source answered with the original, only when the bytes
the source holds now are the revision the copy was made from, and never to a request that leaves the parameter out.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import random
import tracemalloc
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pypdfium2 as pdfium
import pytest
from fastapi import HTTPException
from starlette.responses import Response, StreamingResponse

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.api import router as router_mod
from app.modules.ocr import viewing
from app.modules.ocr.viewing import OCR_LAYER_DOCUMENT_ID, OCR_LAYER_REV
from app.modules.pipeline.fingerprint import content_revision
from tests.support.pdf_samples import text_pdf
from tests.unit.connectors.api.test_stream_record_conditional import (
    RECORD_ID,
    World,
    _record,
)

ORIGINAL = b"%PDF-1.7 the scanned original, revision A"
CHANGED = b"%PDF-1.7 the source's new bytes, revision B (redacted)"
LAYERED = text_pdf(pages=1)
REV = content_revision(ORIGINAL)
KEPT = {OCR_LAYER_DOCUMENT_ID: "layer-doc", OCR_LAYER_REV: REV}


@pytest.fixture(autouse=True)
def fresh_layered_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with every layered-open permit free: a response a test leaves unsent keeps its permit."""
    monkeypatch.setattr(viewing, "LAYERED_OPENS", asyncio.Semaphore(viewing.MAX_LAYERED_OPENS))


def _text_of(pdf: bytes) -> str:
    doc = pdfium.PdfDocument(io.BytesIO(pdf))
    try:
        return "".join(doc[i].get_textpage().get_text_range() for i in range(len(doc)))
    finally:
        doc.close()


async def _body(response: Any) -> bytes:
    if isinstance(response, StreamingResponse):
        return b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator])
    return bytes(response.body)


class LayerWorld(World):
    def __init__(
        self, *, layer: dict[str, Any] | None, source: bytes = ORIGINAL, record=None, serves: bool = True,
        streamed: bool = False,
    ) -> None:
        super().__init__(record)
        self.source, self.streamed, self.serves = source, streamed, serves
        self.chunk = 7
        self.order: list[str] = []
        self.kb.read = AsyncMock(side_effect=self._source_read)
        self.record_doc = {"_key": RECORD_ID, "contentRev": REV, **(layer or {})}
        self.blob = MagicMock()
        self.blob.read_binary_from_storage = AsyncMock(side_effect=self._storage_read)
        self.layer_bytes: bytes | BaseException = LAYERED
        self.record_reads = 0

    async def _source_read(self, _record: Any) -> Response:
        self.order.append("source")
        if not self.streamed:
            return Response(self.source, media_type="application/pdf")

        async def chunks():
            for i in range(0, len(self.source), self.chunk):
                yield self.source[i:i + self.chunk]

        return StreamingResponse(chunks(), media_type="application/pdf")

    async def _storage_read(self, _org: str, _doc: str, **_kwargs: Any) -> bytes:
        self.order.append("storage")
        if isinstance(self.layer_bytes, BaseException):
            raise self.layer_bytes
        return self.layer_bytes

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

    @contextlib.contextmanager
    def patched(self):
        with patch("app.connectors.sources.localKB.connector.StorageDocuments") as sd, \
                patch("app.modules.transformers.blob_storage.BlobStorage", return_value=self.blob), \
                patch.object(viewing, "_serves_layers", AsyncMock(return_value=self.serves)), \
                patch.object(router_mod, "preview_pdf_pipeline", return_value="lo:test|conv:1"), \
                patch.object(router_mod, "refuse_hidden_demo_record", new=AsyncMock()), \
                patch.object(router_mod, "refuse_outside_connection", new=AsyncMock()):
            sd.return_value.info = lambda org_id, doc, verify=False: self.info(None, org_id, doc, verify=verify)
            yield

    async def open(self, *, text_layer: Any = True, asks: bool = True) -> Any:
        kwargs = {} if text_layer is None else {"textLayer": text_layer}
        with self.patched():
            return await router_mod.stream_record(
                self.request(None, "org-1", asks), RECORD_ID, convertTo=None, version=None,
                graph_provider=self.graph(), config_service=MagicMock(), **kwargs,
            )


@pytest.mark.parametrize("streamed", [False, True], ids=["response", "streamed"])
@pytest.mark.parametrize("asks", [True, False], ids=["content-open", "plain"])
async def test_the_viewer_gets_the_layered_copy_whose_text_can_be_extracted(asks: bool, streamed: bool) -> None:
    world = LayerWorld(layer=KEPT, streamed=streamed)
    out = await world.open(asks=asks)

    assert out.status_code == 200
    assert out.body == LAYERED
    assert out.media_type == "application/pdf"
    assert "quick brown fox" in _text_of(out.body)
    headers = {k.lower(): v for k, v in out.headers.items()}
    assert "etag" not in headers and headers["accept-ranges"] == "none"
    world.blob.read_binary_from_storage.assert_awaited_once_with(
        "org-1", "layer-doc", max_bytes=viewing.max_layer_bytes(),
    )


async def test_the_source_answers_before_storage_is_read() -> None:
    world = LayerWorld(layer=KEPT)
    await world.open()

    # The source's own refusal (or slowness) comes first; nothing of the layer is read before it.
    assert world.order == ["source", "storage"]


@pytest.mark.parametrize("streamed", [False, True], ids=["response", "streamed"])
async def test_a_source_that_holds_new_bytes_gets_the_original_not_the_older_layer(streamed: bool) -> None:
    """The record still says revision A (no index has run: auto-index off, a disabled connector, a queued or failed
    run) while the source already holds B. The viewer must see B."""
    world = LayerWorld(layer=KEPT, source=CHANGED, streamed=streamed)
    out = await world.open()

    assert await _body(out) == CHANGED
    world.blob.read_binary_from_storage.assert_not_awaited()


@pytest.mark.parametrize("text_layer", [None, False], ids=["left-out", "false"])
async def test_a_download_gets_the_original(text_layer: Any) -> None:
    world = LayerWorld(layer=KEPT)
    out = await world.open(text_layer=text_layer, asks=False)

    assert out.body == ORIGINAL
    assert world.record_reads == 0
    world.blob.read_binary_from_storage.assert_not_awaited()


async def _download(world: LayerWorld) -> Any:
    """The signed-URL download route, for the record the world's user may read."""
    handler = MagicMock()
    handler.validate_token.return_value = SimpleNamespace(
        user_id="u1", record_id=RECORD_ID, additional_claims={"org_id": "org-1"},
    )
    with world.patched():
        return await router_mod.download_file(
            world.request(None, "org-1", False), "org-1", RECORD_ID, "KB", "token",
            signed_url_handler=handler, graph_provider=world.graph(),
        )


async def _agent_content(world: LayerWorld) -> Any:
    """The agent-facing internal content route, with a user-bound service token."""
    with world.patched():
        return await router_mod.get_record_content_internal(
            world.request(None, "org-1", False), RECORD_ID, version=None, graph_provider=world.graph(),
            config_service=MagicMock(), claims={"orgId": "org-1", "userId": "u1"},
        )


@pytest.mark.parametrize("route", [_download, _agent_content], ids=["download", "agent-content"])
async def test_the_download_and_agent_content_routes_never_serve_the_layer(route: Any) -> None:
    """Only the viewer's stream route asks for the layered copy; every other caller of the shared dispatch gets the
    original, with the mode on and a layer kept for this very revision."""
    world = LayerWorld(layer=KEPT)
    out = await route(world)

    assert await _body(out) == ORIGINAL
    assert world.record_reads == 0
    world.blob.read_binary_from_storage.assert_not_awaited()


async def test_a_reader_admitted_only_by_a_full_publication_gets_the_layered_copy() -> None:
    """A live ``full`` publication lets the reader read the original raw; the layer is OCR of those same bytes, so it
    is served to them as to any reader of the original."""
    world = LayerWorld(layer=KEPT)
    world.access = None
    admitted = AsyncMock(return_value=None)
    with patch.object(router_mod, "_publication_raw_read", admitted):
        out = await world.open()

    admitted.assert_awaited_once()
    assert out.body == LAYERED


async def test_with_the_mode_or_the_switch_off_the_original_is_served_without_reading_the_record() -> None:
    world = LayerWorld(layer=KEPT, serves=False)
    out = await world.open()

    assert out.body == ORIGINAL
    assert world.record_reads == 0
    world.blob.read_binary_from_storage.assert_not_awaited()


async def test_a_record_without_a_layer_is_served_as_today() -> None:
    world = LayerWorld(layer=None)
    out = await world.open()

    assert out.body == ORIGINAL
    world.blob.read_binary_from_storage.assert_not_awaited()


@pytest.mark.parametrize("failure", ["gone", "not-a-pdf"])
async def test_a_layer_that_cannot_be_read_falls_back_to_the_original(failure: str) -> None:
    world = LayerWorld(layer=KEPT)
    world.layer_bytes = RuntimeError("404 from storage") if failure == "gone" else b"<html>"
    out = await world.open()

    assert out.body == ORIGINAL


@pytest.mark.parametrize("streamed", [False, True], ids=["response", "streamed"])
async def test_an_original_over_the_size_cap_is_sent_whole_and_no_layer_is_read(streamed: bool) -> None:
    world = LayerWorld(layer=KEPT, streamed=streamed)
    with patch.object(viewing, "max_layer_bytes", return_value=len(ORIGINAL) - 1):
        out = await world.open()

    assert await _body(out) == ORIGINAL
    world.blob.read_binary_from_storage.assert_not_awaited()


MIB = 1024 * 1024
BIG = b"%PDF-1.7 " + bytes(8 * MIB)


def _big_world(*, layer_matches: bool) -> LayerWorld:
    world = LayerWorld(
        layer={OCR_LAYER_DOCUMENT_ID: "layer-doc", OCR_LAYER_REV: content_revision(BIG) if layer_matches else REV},
        source=BIG, streamed=True,
    )
    world.chunk = MIB
    return world


def test_the_layered_path_is_capped_at_the_viewers_range_threshold() -> None:
    # The web client reads a PDF above 32 MiB by byte ranges (RECORD_RANGE_THRESHOLD_BYTES); a layered copy is
    # sent whole, so above it the original streams as it always did.
    assert viewing.max_layer_bytes() == 32 * MIB


@pytest.mark.parametrize("streamed", [False, True], ids=["response", "streamed"])
async def test_hashing_the_original_never_runs_on_the_event_loop(streamed: bool) -> None:
    world = _big_world(layer_matches=True)
    world.streamed = streamed
    real = asyncio.to_thread
    hashed: list[str] = []

    async def spy(fn, *args, **kwargs):
        hashed.append(getattr(fn, "__name__", ""))
        return await real(fn, *args, **kwargs)

    with patch.object(router_mod.asyncio, "to_thread", spy):
        out = await world.open()

    assert out.body == LAYERED
    assert {"update", "content_revision"} & set(hashed), hashed


async def test_an_open_holds_one_original_and_the_layer_at_most() -> None:
    """No joined copy of the original next to its chunks: peak is the chunks held for the hash, plus the layer."""
    world = _big_world(layer_matches=True)
    tracemalloc.start()
    try:
        out = await world.open()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert out.body == LAYERED
    assert peak < 1.5 * len(BIG) + len(LAYERED), peak


async def test_a_replayed_original_lets_go_of_each_chunk_once_sent() -> None:
    world = _big_world(layer_matches=False)
    tracemalloc.start()
    try:
        out = await world.open()
        holding = tracemalloc.get_traced_memory()[0]
        sent, released = 0, 0
        async for chunk in out.body_iterator:
            sent += len(chunk)
            del chunk
            if sent >= len(BIG) - 2 * MIB and not released:
                # Mid-stream, the replay still running: what was sent must already be let go.
                released = holding - tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()

    assert sent == len(BIG)
    assert released > len(BIG) - 4 * MIB, (holding, released)


async def test_busy_layered_opens_get_the_original_without_waiting() -> None:
    world = LayerWorld(layer=KEPT)
    held = [await viewing.LAYERED_OPENS.acquire() for _ in range(viewing.MAX_LAYERED_OPENS)]
    try:
        out = await asyncio.wait_for(world.open(), timeout=10)
    finally:
        for _ in held:
            viewing.LAYERED_OPENS.release()

    assert out.body == ORIGINAL
    assert world.order == ["source"]
    world.blob.read_binary_from_storage.assert_not_awaited()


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
    layered.blob.read_binary_from_storage.assert_not_awaited()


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
        assert w.order == []


SEEDS = range(40)


@pytest.mark.parametrize("seed", SEEDS)
async def test_random_worlds_keep_refusal_parity_and_serve_an_ineligible_layer_as_the_original(seed: int) -> None:
    """Reviewer-style probe: access, layer, source bytes, mode, storage and transport drawn at random.

    A refusal is the refusal the same world gives with the parameter left out; a served layer is the layer only when
    every condition holds; anything else is byte for byte what ``textLayer=false`` sends.
    """
    rng = random.Random(seed)
    knobs = {
        "access": rng.choice(["granted", "none", "other-org"]),
        "layer": rng.choice([None, KEPT, {OCR_LAYER_DOCUMENT_ID: "layer-doc", OCR_LAYER_REV: "0" * 16}]),
        "source": rng.choice([ORIGINAL, CHANGED]),
        "serves": rng.random() < 0.7,
        "storage": rng.choice(["ok", "gone", "html"]),
        "streamed": rng.random() < 0.5,
        "asks": rng.random() < 0.5,
    }

    def world() -> LayerWorld:
        w = LayerWorld(
            layer=knobs["layer"], source=knobs["source"], serves=knobs["serves"], streamed=knobs["streamed"],
            record=_record(org_id="org-2") if knobs["access"] == "other-org" else None,
        )
        if knobs["access"] == "none":
            w.access = None
        w.layer_bytes = {"ok": LAYERED, "gone": RuntimeError("404"), "html": b"<html>"}[knobs["storage"]]
        return w

    viewer, download = world(), world()
    if knobs["access"] != "granted":
        got = await _refusal(viewer.open(asks=knobs["asks"]))
        want = await _refusal(download.open(text_layer=None, asks=knobs["asks"]))
        assert _shape(got) == _shape(want), knobs
        assert viewer.order == [] and viewer.record_reads == 0, knobs
        return

    served = await _body(await viewer.open(asks=knobs["asks"]))
    original = await _body(await download.open(text_layer=False, asks=knobs["asks"]))
    eligible = (
        knobs["layer"] is KEPT and knobs["source"] == ORIGINAL and knobs["serves"] and knobs["storage"] == "ok"
    )
    assert served == (LAYERED if eligible else original), knobs
    assert original == knobs["source"], knobs
    if "storage" in viewer.order:
        assert viewer.order.index("source") < viewer.order.index("storage"), knobs


@pytest.mark.parametrize(("source", "streamed"), [(None, False), (None, True), ("changed", True)],
                         ids=["layer", "layer-from-streamed-source", "replayed-original"])
async def test_a_layered_open_keeps_its_permit_until_the_response_is_sent(source: str | None, streamed: bool) -> None:
    """The layer, or the original replayed from what was held to hash it, stays in memory until sent: the open keeps
    its permit until then, so slow readers cannot hold more than MAX_LAYERED_OPENS of them."""
    world = LayerWorld(layer=KEPT, streamed=streamed, **({"source": CHANGED} if source else {}))
    free = viewing.LAYERED_OPENS._value

    out = await world.open()
    assert viewing.LAYERED_OPENS._value == free - 1

    if isinstance(out, StreamingResponse):
        await _body(out)
    await out.background()
    assert viewing.LAYERED_OPENS._value == free


async def test_a_streamed_open_whose_client_went_away_gives_its_permit_back() -> None:
    world = LayerWorld(layer=KEPT, source=CHANGED, streamed=True)
    free = viewing.LAYERED_OPENS._value

    out = await world.open()
    await out.body_iterator.__anext__()
    await out.body_iterator.aclose()

    assert viewing.LAYERED_OPENS._value == free


async def test_a_record_over_the_layer_cap_never_reads_its_original_to_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its size on the record is past the cap: the layer is not even looked up, so the original takes its own path
    (a viewer's byte ranges included) instead of being read whole first."""
    world = LayerWorld(layer=KEPT, streamed=True)
    lookups: list[object] = []
    monkeypatch.setattr(viewing, "layer_name", lambda *a, **k: lookups.append(a) or None)
    monkeypatch.setattr(viewing, "max_layer_bytes", lambda: 10)
    world.record.size_in_bytes = 11

    out = await world.open()

    assert await _body(out) == ORIGINAL and lookups == []


async def test_a_client_that_closes_a_replayed_original_closes_the_source_stream() -> None:
    closed: list[bool] = []

    async def source() -> Any:
        try:
            yield b"%PDF-1.7 " + bytes(64)
            yield b"rest"
        finally:
            closed.append(True)

    streamed = router_mod.StreamingResponse(source(), media_type="application/pdf")
    _revision, out = await router_mod._revision_of(streamed, 8)  # over the cap after the first chunk
    await out.body_iterator.__anext__()
    await out.body_iterator.aclose()

    assert closed == [True]


async def test_a_request_without_the_layer_never_reads_the_record_size() -> None:
    """The layer cap is a question for layer requests only: a plain open, of any record, is served as before."""
    world = LayerWorld(layer=KEPT)
    seen: list[str] = []
    real = router_mod._over_layer_cap
    router_mod._over_layer_cap = lambda record: seen.append("asked") or real(record)  # type: ignore[assignment]
    try:
        out = await world.open(text_layer=None)
    finally:
        router_mod._over_layer_cap = real  # type: ignore[assignment]

    assert await _body(out) == ORIGINAL and seen == []
    assert router_mod._over_layer_cap(object()) is False  # a record with no size is never over it



async def test_a_hash_that_fails_closes_the_source_stream_and_runs_its_cleanup() -> None:
    """The original is read to hash it; if that is cut short (cancelled, a failed read), the source's stream and its
    background cleanup end there, as they would after a send."""
    closed: list[str] = []

    async def source() -> Any:
        try:
            yield b"%PDF-1.7 "
            raise OSError("read failed")
        finally:
            closed.append("stream")

    async def cleanup() -> None:
        closed.append("cleanup")

    from starlette.background import BackgroundTask

    streamed = router_mod.StreamingResponse(source(), media_type="application/pdf", background=BackgroundTask(cleanup))
    with pytest.raises(OSError, match="read failed"):
        await router_mod._revision_of(streamed, 1 << 20)

    assert closed == ["stream", "cleanup"]
