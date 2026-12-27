"""A PowerPoint deck attached to a chat message, through the upload route.

The deck is checked before its bytes are stored, read in a worker of the deck pool under the upload's deadline, and
every way that can fail ends in a message the user can act on, with nothing left stored.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.parsers.parse_pool import ParseWorkerError
from app.modules.parsers.pptx.chat_presentation import (
    PresentationRefused,
    presentation_to_blocks,
)
from app.services.chat_attachments import presentations
from tests.support import presentation_decks as decks
from tests.support.log_capture import assert_text_free

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_ENCRYPTED_PPTX = Path(__file__).resolve().parents[3] / "support" / "encrypted_office" / "encrypted.pptx"


def _item(name: str, content: bytes, mime: str = PPTX, size: int | None = None) -> dict[str, Any]:
    return {
        "fileName": name,
        "mimeType": mime,
        "size": len(content) if size is None else size,
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }


def _request(*items: dict[str, Any]) -> MagicMock:
    req = MagicMock()
    req.json = AsyncMock(return_value={"conversationId": "conv-1", "attachments": list(items)})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    return req


class _Upload:
    """The route with its stores mocked: what it stored, wrote and sank."""

    def __init__(self) -> None:
        self.graph = AsyncMock()
        self.graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
        self.blob = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("doc-1", None)))
        self.sink = AsyncMock()
        self.sunk: list[Any] = []

    async def __call__(self, req: MagicMock, **patches: Any) -> dict[str, Any]:  # noqa: ANN401
        [out] = await self.many([req], **patches)
        return out

    async def many(self, reqs: list[MagicMock], **patches: Any) -> list[Any]:  # noqa: ANN401
        """Every request at once, under one set of patches (patches started per call would undo each other)."""
        from app.api.routes.chatbot import upload_chat_attachments

        def record(doc: dict[str, Any]) -> MagicMock:
            record = MagicMock()
            self.sunk.append(record)
            return record

        with patch("app.api.routes.chatbot.BlobStorage", return_value=self.blob), patch(
            "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
        ), patch("app.api.routes.chatbot.SinkOrchestrator", return_value=self.sink), patch(
            "app.api.routes.chatbot.convert_record_dict_to_record", side_effect=record,
        ), patch("app.api.routes.chatbot.TransformContext", MagicMock()), patch(
            "app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock,
        ) as write:
            self.write = write
            ctx = [patch(target, value) for target, value in patches.items()]
            for each in ctx:
                each.start()
            try:
                results = await asyncio.gather(
                    *(upload_chat_attachments(req, self.graph, AsyncMock()) for req in reqs), return_exceptions=True,
                )
            finally:
                for each in ctx:
                    each.stop()
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results


def _admission_timeout() -> BaseException:
    from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout

    return ParseAdmissionTimeout("parsing", 50.0)


def _blocks() -> BlocksContainer:
    return BlocksContainer(blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Slide 1")])


@pytest.mark.asyncio
async def test_a_deck_is_read_in_the_deck_pool_and_stored_with_its_real_size() -> None:
    calls: list[tuple[Any, ...]] = []

    async def submit(spec: Any, fn: Any, *args: Any, **kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        calls.append((spec, fn, args, kwargs))
        return _blocks()

    deck = decks.text_deck(2)
    upload = _Upload()
    out = await upload(
        _request(_item("deck.pptx", deck, size=1)),
        **{"app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit},
    )

    [(spec, fn, args, kwargs)] = calls
    assert spec == presentations._POOL
    assert fn is presentation_to_blocks
    assert args == (deck, presentations.CAPS)
    assert kwargs["kind"] is presentations._PARSE_KIND
    assert 0 < kwargs["timeout"] <= 50
    assert out["attachments"][0]["parseMode"] == "presentation"
    assert out["attachments"][0]["extension"] == "pptx"
    upload.blob.save_binary_to_storage.assert_awaited_once()
    record_docs = upload.write.await_args.args[2]
    assert record_docs[0]["sizeInBytes"] == len(deck)
    assert upload.sunk[0].block_containers.blocks[0].data == "Slide 1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "status", "message"),
    [
        (decks.OLE2_MAGIC + b"\x00" * 600, 400, "It may be damaged"),
        (_ENCRYPTED_PPTX.read_bytes(), 400, "is password-protected"),
        (decks.ole2("PowerPoint Document", "EncryptedSummary"), 400, "is password-protected"),
        (decks.ole2("WordDocument", "1Table"), 400, "isn't a PowerPoint file"),
        (b"%PDF-1.7 not a deck", 400, "isn't a PowerPoint file"),
        (decks.with_slide_count(decks.text_deck(1), 201), 400, "has 201 slides, more than the 200 slides"),
        (decks.with_encrypted_entry(decks.text_deck(1)), 400, "is password-protected"),
    ],
    ids=["damaged-ole2", "encrypted", "encrypted-ppt", "word-ole2", "not-a-deck", "too-many-slides", "zip-encrypted"],
)
async def test_a_deck_that_will_never_be_read_is_refused_before_anything_is_stored(
    content: bytes, status: int, message: str,
) -> None:
    submit = AsyncMock()
    upload = _Upload()

    with pytest.raises(HTTPException) as exc:
        await upload(
            _request(_item("deck.pptx", content)),
            **{"app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit},
        )

    assert exc.value.status_code == status
    assert "deck.pptx" in exc.value.detail
    assert message in exc.value.detail
    upload.blob.save_binary_to_storage.assert_not_called()
    submit.assert_not_called()


@pytest.mark.asyncio
async def test_a_deck_over_the_cap_is_refused_by_its_bytes_whatever_size_it_declares() -> None:
    content = b"PK\x03\x04" + b"\x00" * (presentations.CHAT_PRESENTATION_MAX_BYTES - 3)
    upload = _Upload()

    with pytest.raises(HTTPException) as exc:
        await upload(_request(_item("big.pptx", content, size=10)))

    assert exc.value.status_code == 413
    assert exc.value.detail == (
        "big.pptx is larger than the 25 MB a file attached to a message can be. "
        "Attach a smaller file, or add it to a knowledge base."
    )
    upload.blob.save_binary_to_storage.assert_not_called()


@pytest.mark.asyncio
async def test_a_deck_of_exactly_the_cap_is_read() -> None:
    content = b"PK\x03\x04" + b"\x00" * (presentations.CHAT_PRESENTATION_MAX_BYTES - 4)

    async def submit(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return _blocks()

    out = await _Upload()(
        _request(_item("big.pptx", content)),
        **{
            "app.services.chat_attachments.presentations.preflight": MagicMock(return_value=1),
            "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit,
        },
    )

    assert out["attachments"][0]["parseMode"] == "presentation"


@pytest.mark.asyncio
async def test_a_file_that_is_not_a_deck_keeps_the_five_megabyte_cap() -> None:
    content = b"a" * (5 * 1024 * 1024 + 1)
    upload = _Upload()

    with pytest.raises(HTTPException) as exc:
        await upload(_request(_item("notes.txt", content, mime="text/plain", size=1)))

    assert exc.value.status_code == 413
    assert "larger than the 5 MB" in exc.value.detail
    upload.blob.save_binary_to_storage.assert_not_called()


@pytest.mark.asyncio
async def test_an_oversized_file_is_refused_before_its_base64_is_decoded() -> None:
    item = _item("notes.txt", b"x")
    item["contentBase64"] = "A" * (5 * 1024 * 1024 * 4 // 3 + 8)
    upload = _Upload()

    with patch("app.api.routes.chatbot.base64.b64decode") as decode, pytest.raises(HTTPException) as exc:
        await upload(_request({**item, "mimeType": "text/plain"}))

    assert exc.value.status_code == 413
    decode.assert_not_called()


@pytest.mark.asyncio
async def test_an_upload_of_more_than_ten_files_is_refused() -> None:
    upload = _Upload()

    with pytest.raises(HTTPException) as exc:
        await upload(_request(*[_item(f"n{i}.txt", b"x", mime="text/plain") for i in range(11)]))

    assert exc.value.status_code == 400
    assert "at most 10 attachments" in exc.value.detail
    upload.blob.save_binary_to_storage.assert_not_called()


@pytest.mark.asyncio
async def test_an_upload_past_the_total_is_refused_before_the_file_that_crosses_it_is_stored() -> None:
    deck = b"PK\x03\x04" + b"\x00" * (20 * 1024 * 1024)
    upload = _Upload()
    preflight = MagicMock(return_value=1)

    async def submit(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return _blocks()

    with pytest.raises(HTTPException) as exc:
        await upload(
            _request(*[_item(f"d{i}.pptx", deck) for i in range(3)]),
            **{
                "app.services.chat_attachments.presentations.preflight": preflight,
                "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit,
            },
        )

    assert exc.value.status_code == 413
    assert upload.blob.save_binary_to_storage.await_count == 2
    assert upload.blob.purge_document.await_count == 2


@pytest.mark.asyncio
async def test_a_body_larger_than_an_upload_can_be_is_refused_before_it_is_read() -> None:
    from starlette.requests import Request

    from app.api.routes.chatbot import (
        _CHAT_ATTACHMENT_MAX_BODY_BYTES,
        upload_chat_attachments,
    )

    received: list[str] = []

    async def receive() -> dict[str, Any]:
        received.append("chunk")
        return {"type": "http.request", "body": b"{}", "more_body": False}

    request = Request({
        "type": "http", "method": "POST", "path": "/", "query_string": b"",
        "headers": [(b"content-length", str(_CHAT_ATTACHMENT_MAX_BODY_BYTES + 1).encode())],
    }, receive)

    with pytest.raises(HTTPException) as exc:
        await upload_chat_attachments(request, AsyncMock(), AsyncMock())

    assert exc.value.status_code == 413
    assert received == []


@pytest.mark.asyncio
async def test_a_chunked_body_is_refused_once_it_passes_the_limit() -> None:
    from starlette.requests import Request

    from app.api.routes.chatbot import upload_chat_attachments

    sent = 0

    async def receive() -> dict[str, Any]:
        nonlocal sent
        sent += 1
        return {"type": "http.request", "body": b"x" * (1024 * 1024), "more_body": True}

    request = Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "headers": []}, receive)

    with patch("app.api.routes.chatbot._CHAT_ATTACHMENT_MAX_BODY_BYTES", 3 * 1024 * 1024), pytest.raises(
        HTTPException
    ) as exc:
        await upload_chat_attachments(request, AsyncMock(), AsyncMock())

    assert exc.value.status_code == 413
    assert sent == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status", "message"),
    [
        (ParseWorkerError("internal", "crashed"), 422, "is too large or complex to read right now"),
        (ParseWorkerError("internal", "at_memory_limit"), 422, "is too large or complex to read right now"),
        (ParseWorkerError("internal", "timed_out"), 422, "took too long to read"),
        (ParseWorkerError("internal", "no_worker"), 503, "presentations can't be read on this server right now"),
        (MemoryError(), 422, "is too large or complex to read right now"),
        (PresentationRefused("malformed", cause="KeyError"), 400, "Couldn't read deck.pptx. It may be damaged."),
        (PresentationRefused("too_heavy"), 422, "is too large or complex to read right now"),
        (_admission_timeout(), 503, "other presentations are being read right now"),
        (RuntimeError("bug"), 400, "Couldn't read deck.pptx. It may be damaged."),
    ],
)
async def test_a_deck_the_worker_could_not_read_says_why_and_leaves_nothing_stored(
    error: BaseException, status: int, message: str,
) -> None:
    upload = _Upload()

    with pytest.raises(HTTPException) as exc:
        await upload(
            _request(_item("deck.pptx", decks.text_deck(1))),
            **{"app.services.chat_attachments.presentations.parse_pool.submit_dedicated": AsyncMock(side_effect=error)},
        )

    assert exc.value.status_code == status
    assert message in exc.value.detail
    upload.blob.purge_document.assert_awaited_once_with("org-1", "doc-1")
    upload.write.assert_not_called()


@pytest.mark.asyncio
async def test_a_deck_still_being_read_at_the_deadline_is_stopped_and_explained() -> None:
    stopped = asyncio.Event()

    async def never_finishes(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise

    upload = _Upload()
    with pytest.raises(HTTPException) as exc:
        await upload(
            _request(_item("deck.pptx", decks.text_deck(1))),
            **{
                "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": never_finishes,
                "app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 0.3,
                "app.services.chat_attachments.presentations._PARSE_RESERVE_S": 0.0,
            },
        )

    assert stopped.is_set()
    assert exc.value.status_code == 422
    assert exc.value.detail == (
        "deck.pptx took too long to read, so it wasn't attached. "
        "Try again, attach fewer slides, or add it to a knowledge base."
    )


@pytest.mark.asyncio
async def test_a_deck_that_cannot_get_a_worker_in_time_is_told_the_service_is_busy() -> None:
    gate = presentations._gate()
    for _ in range(presentations._POOL.workers):
        await gate.acquire()
    submit = AsyncMock()
    upload = _Upload()
    try:
        with pytest.raises(HTTPException) as exc:
            await upload(
                _request(_item("deck.pptx", decks.text_deck(1))),
                **{
                    "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit,
                    "app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 10.3,
                },
            )
    finally:
        for _ in range(presentations._POOL.workers):
            gate.release()

    assert exc.value.status_code == 503
    assert exc.value.detail == (
        "deck.pptx wasn't attached because other presentations are being read right now. Try again in a minute."
    )
    submit.assert_not_called()
    upload.blob.purge_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_deck_waits_for_a_worker_while_the_deadline_leaves_room_to_read_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = presentations._gate()
    for _ in range(presentations._POOL.workers):
        await gate.acquire()
    attempted = asyncio.Event()
    acquire = gate.acquire

    async def watched_acquire() -> bool:
        attempted.set()
        return await acquire()

    monkeypatch.setattr(gate, "acquire", watched_acquire)

    async def submit(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return _blocks()

    upload = _Upload()
    try:
        task = asyncio.create_task(upload(
            _request(_item("deck.pptx", decks.text_deck(1))),
            **{"app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit},
        ))
        await asyncio.wait_for(attempted.wait(), 5)
        await _pump()
        assert not task.done()
    finally:
        for _ in range(presentations._POOL.workers):
            gate.release()

    out = await asyncio.wait_for(task, 5)

    assert out["attachments"][0]["parseMode"] == "presentation"


@pytest.mark.asyncio
async def test_a_failed_read_logs_its_phase_and_record_but_not_the_file(caplog: pytest.LogCaptureFixture) -> None:
    upload = _Upload()
    caplog.set_level(logging.DEBUG, logger="app.services.chat_attachments.presentations")

    with pytest.raises(HTTPException):
        await upload(
            _request(_item("secret-plans.pptx", decks.text_deck(1))),
            **{"app.services.chat_attachments.presentations.parse_pool.submit_dedicated": AsyncMock(
                side_effect=ParseWorkerError("internal", "crashed"))},
        )

    from app.utils.logger import log_record_fields

    records = [r for r in caplog.records if r.name == "app.services.chat_attachments.presentations"]
    phases = [(r.getMessage(), log_record_fields(r), r.levelno) for r in records]
    preflight = [fields for message, fields, _ in phases if fields.get("phase") == "preflight"]
    assert preflight and preflight[0]["outcome"] == "ok" and preflight[0]["slides"] == 1
    assert preflight[0]["record_id"] and isinstance(preflight[0]["size_bytes"], int)
    [(message, failed, level)] = [each for each in phases if each[1].get("phase") == "parse"]
    assert message == "chat_attachment.presentation"
    assert (failed["outcome"], level) == ("crashed", logging.INFO)
    assert failed["record_id"] == preflight[0]["record_id"]
    assert isinstance(failed["duration_ms"], int)
    assert_text_free(records, "secret-plans")


def test_a_deck_is_a_document_both_attachment_readers_render() -> None:
    from app.agents.chat_modes.attachments import _is_doc
    from app.utils.attachment_mime_types import (
        DOC_ATTACHMENT_MIME_TYPES,
        is_doc_attachment_mime,
    )

    assert PPTX in DOC_ATTACHMENT_MIME_TYPES
    assert is_doc_attachment_mime(PPTX.upper())
    assert _is_doc(PPTX)


def test_the_chat_limits_are_decisions() -> None:
    assert presentations.CHAT_PRESENTATION_MAX_BYTES == 25 * 1024 * 1024
    assert presentations.CHAT_PRESENTATION_SLIDE_CAP == 200
    assert presentations.CHAT_PRESENTATION_PICTURE_CAP == 60
    assert presentations._POOL.workers == 2


PPT = "application/vnd.ms-powerpoint"
_PPT_LIKE = decks.ole2("PowerPoint Document", "Current User")


class TestLegacyPpt:
    """A .ppt is converted by LibreOffice (in a subprocess the deadline kills), then read like a .pptx."""

    @staticmethod
    async def _upload(content: bytes, convert: Any, *, name: str = "old.ppt", mime: str = PPT,  # noqa: ANN401
                      **patches: Any) -> dict[str, Any]:  # noqa: ANN401
        async def submit(_spec: Any, _fn: Any, content: bytes, *_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
            seen.append(content)
            return _blocks()

        seen: list[bytes] = []
        out = await _Upload()(
            _request(_item(name, content, mime=mime)),
            **{
                "app.services.chat_attachments.presentations.convert_with_libreoffice": convert,
                "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit,
                **patches,
            },
        )
        out["read"] = seen
        return out

    @pytest.mark.asyncio
    async def test_a_ppt_is_converted_without_the_probe_in_a_kept_profile_then_read(self) -> None:
        pptx = decks.text_deck(2)
        convert = AsyncMock(return_value=pptx)

        out = await self._upload(_PPT_LIKE, convert)

        convert.assert_awaited_once()
        assert convert.await_args.args == (_PPT_LIKE, "ppt", "pptx")
        assert convert.await_args.kwargs["probe"] is False
        assert convert.await_args.kwargs["profile_dir"] == presentations._Profile.current()
        assert out["read"] == [pptx]
        assert out["attachments"][0]["parseMode"] == "presentation"
        assert out["attachments"][0]["extension"] == "ppt"

    @pytest.mark.asyncio
    async def test_the_bytes_choose_the_reader_not_the_name(self) -> None:
        pptx = decks.text_deck(1)
        convert = AsyncMock(return_value=pptx)

        zip_named_ppt = await self._upload(pptx, convert, name="really-a-pptx.ppt")
        ole_named_pptx = await self._upload(_PPT_LIKE, convert, name="really-a-ppt.pptx", mime=PPTX)

        assert zip_named_ppt["read"] == [pptx]
        assert convert.await_count == 1
        assert convert.await_args.args[0] == _PPT_LIKE
        assert ole_named_pptx["read"] == [pptx]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "status", "message"),
        [
            ("not_installed", 400, "old.ppt is an older PowerPoint (.ppt) file, which this server can't read. "
                                   "Save it as .pptx in PowerPoint and attach that."),
            ("unreadable", 400, "Couldn't read old.ppt. It may be damaged or password-protected. "
                                "Open it in PowerPoint, save it as .pptx, and attach that."),
            ("not_loaded", 400, "Couldn't read old.ppt. It may be damaged or password-protected. "
                                "Open it in PowerPoint, save it as .pptx, and attach that."),
            ("not_loaded_nor_known_good", 503, "old.ppt wasn't attached because presentations can't be read on "
                                               "this server right now. Try again later, or attach it as a PDF."),
            ("crashed", 503, "old.ppt wasn't attached because presentations can't be read on this server right now. "
                             "Try again later, or attach it as a PDF."),
            ("no_profile", 503, "old.ppt wasn't attached because presentations can't be read on this server right now."),
        ],
    )
    async def test_a_ppt_libreoffice_cannot_convert_says_what_to_do(
        self, error: str, status: int, message: str,
    ) -> None:
        from app.exceptions.indexing_exceptions import DocumentProcessingError
        from app.utils.libreoffice_convert import (
            LibreOfficeCouldNotReadFileError,
            LibreOfficeLoadUnconfirmedError,
            LibreOfficeNotInstalledError,
        )

        raised = {
            "not_installed": LibreOfficeNotInstalledError("LibreOffice is not installed"),
            "unreadable": LibreOfficeCouldNotReadFileError("could not be loaded"),
            "not_loaded": LibreOfficeLoadUnconfirmedError("could not be loaded"),
            "not_loaded_nor_known_good": LibreOfficeLoadUnconfirmedError("could not be loaded"),
            "crashed": DocumentProcessingError("LibreOffice was stopped by signal 9"),
            "no_profile": None,
        }[error]
        patches: dict[str, Any] = {
            "app.services.chat_attachments.presentations.convert_with_libreoffice": AsyncMock(side_effect=raised),
        }
        if error.startswith("not_loaded"):
            patches["app.services.chat_attachments.presentations.known_good_file_converts"] = AsyncMock(
                return_value=error == "not_loaded")
        if error == "no_profile":
            patches["app.services.chat_attachments.presentations._Profile.get"] = MagicMock(
                side_effect=OSError(28, "No space left on device"))
        upload = _Upload()

        with pytest.raises(HTTPException) as exc:
            await upload(_request(_item("old.ppt", _PPT_LIKE, mime=PPT)), **patches)

        assert exc.value.status_code == status
        assert exc.value.detail.startswith(message)
        upload.blob.purge_document.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_conversion_past_the_deadline_is_stopped_and_explained(self) -> None:
        stopped = asyncio.Event()

        async def never_finishes(*_args: Any, **_kwargs: Any) -> bytes:  # noqa: ANN401
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise
            return b""

        with pytest.raises(HTTPException) as exc:
            await _Upload()(
                _request(_item("old.ppt", _PPT_LIKE, mime=PPT)),
                **{
                    "app.services.chat_attachments.presentations.convert_with_libreoffice": never_finishes,
                    "app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 0.3,
                    "app.services.chat_attachments.presentations._CONVERT_RESERVE_S": 0.0,
                    "app.services.chat_attachments.presentations._CONVERT_MIN_S": 0.0,
                },
            )

        assert stopped.is_set()
        assert exc.value.status_code == 422
        assert "took too long to read" in exc.value.detail

    @pytest.mark.asyncio
    async def test_a_second_ppt_waits_for_the_conversion_ahead_of_it_while_the_deadline_leaves_room(self) -> None:
        uploads = 3
        running = 0
        most = 0
        arrived = 0
        started = asyncio.Event()
        all_waiting = asyncio.Event()
        release = asyncio.Event()
        gate = presentations._gate("convert")
        real_acquire = gate.acquire

        async def acquire() -> bool:
            nonlocal arrived
            arrived += 1
            if arrived == uploads:
                all_waiting.set()
            return await real_acquire()

        async def convert(*_args: Any, **_kwargs: Any) -> bytes:  # noqa: ANN401
            nonlocal running, most
            running += 1
            most = max(most, running)
            started.set()
            await release.wait()
            await asyncio.sleep(0)  # let a conversion that should still be waiting run, if the gate let it in
            running -= 1
            return decks.text_deck(1)

        async def submit(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
            return _blocks()

        with patch.object(gate, "acquire", acquire):
            uploading = asyncio.create_task(_Upload().many(
                [_request(_item(f"old{i}.ppt", _PPT_LIKE, mime=PPT)) for i in range(uploads)],
                **{
                    "app.services.chat_attachments.presentations.convert_with_libreoffice": convert,
                    "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit,
                },
            ))
            await started.wait()
            await all_waiting.wait()
            assert running == 1
            release.set()
            outs = await uploading

        assert most == 1
        assert len(outs) == uploads
        assert all(out["attachments"][0]["parseMode"] == "presentation" for out in outs)

    @pytest.mark.asyncio
    async def test_a_ppt_that_cannot_start_converting_in_time_is_told_the_service_is_busy(self) -> None:
        gate = presentations._gate("convert")
        await gate.acquire()
        convert = AsyncMock()
        try:
            with pytest.raises(HTTPException) as exc:
                await _Upload()(
                    _request(_item("old.ppt", _PPT_LIKE, mime=PPT)),
                    **{
                        "app.services.chat_attachments.presentations.convert_with_libreoffice": convert,
                        "app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 10.3,
                    },
                )
        finally:
            gate.release()

        assert exc.value.status_code == 503
        convert.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_ppt_with_too_little_time_left_is_told_the_service_is_busy_even_when_no_one_is_converting(
        self,
    ) -> None:
        """A free gate admits without suspending, so the admission timeout alone never fires: with eight seconds
        of budget, three are left to convert, under the least a conversion is given."""
        convert = AsyncMock(return_value=decks.text_deck(1))

        with pytest.raises(HTTPException) as exc:
            await _Upload()(
                _request(_item("old.ppt", _PPT_LIKE, mime=PPT)),
                **{
                    "app.services.chat_attachments.presentations.convert_with_libreoffice": convert,
                    "app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 8.0,
                },
            )

        assert exc.value.status_code == 503
        convert.assert_not_called()
        assert not presentations._gate("convert").locked()

    @pytest.mark.asyncio
    async def test_a_ppt_admitted_with_too_little_time_left_gives_its_turn_back_and_is_told_the_service_is_busy(
        self,
    ) -> None:
        import time

        loop = asyncio.get_running_loop()
        gate = presentations._gate("convert")
        real_acquire = gate.acquire

        async def slow_admission() -> bool:
            # Time passes inside an admission that never suspends, so no timeout can see it.
            time.sleep(0.2)
            return await real_acquire()

        convert = AsyncMock(return_value=decks.text_deck(1))
        deadline = loop.time() + presentations._CONVERT_RESERVE_S + presentations._CONVERT_MIN_S + 0.1
        with (
            patch.object(gate, "acquire", slow_admission),
            patch("app.services.chat_attachments.presentations.convert_with_libreoffice", convert),
            pytest.raises(presentations.PresentationAttachmentError) as exc,
        ):
            await presentations._convert_legacy(_PPT_LIKE, "old.ppt", deadline=deadline, record_id="r1")

        assert exc.value.status == 503
        assert exc.value.message == presentations.busy("old.ppt")
        convert.assert_not_called()
        assert not gate.locked()

    @pytest.mark.asyncio
    async def test_the_kept_profile_is_dropped_after_a_conversion_that_did_not_end_cleanly(self) -> None:
        from app.exceptions.indexing_exceptions import DocumentProcessingError

        await self._upload(_PPT_LIKE, AsyncMock(return_value=decks.text_deck(1)))
        kept = presentations._Profile.current()
        assert kept is not None and kept.exists()

        with pytest.raises(HTTPException):
            await self._upload(_PPT_LIKE, AsyncMock(side_effect=DocumentProcessingError("killed")))

        assert presentations._Profile.current() is None
        assert not kept.exists()

    @pytest.mark.asyncio
    async def test_a_converted_deck_over_the_slide_cap_is_refused(self) -> None:
        with pytest.raises(HTTPException) as exc:
            await self._upload(
                _PPT_LIKE, AsyncMock(return_value=decks.with_slide_count(decks.text_deck(1), 201)),
            )

        assert exc.value.status_code == 400
        assert "has 201 slides" in exc.value.detail

    @pytest.mark.asyncio
    async def test_a_converted_deck_over_the_byte_cap_is_too_heavy(self) -> None:
        big = b"PK\x03\x04" + b"\x00" * presentations.CHAT_PRESENTATION_MAX_BYTES

        with pytest.raises(HTTPException) as exc:
            await self._upload(_PPT_LIKE, AsyncMock(return_value=big))

        assert exc.value.status_code == 422
        assert "too large or complex" in exc.value.detail


@pytest.mark.asyncio
async def test_a_deck_still_waiting_for_capacity_near_the_deadline_is_told_the_service_is_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait for capacity ends while the deadline still leaves room to read the deck, as the wait for a worker
    does: the deck never started, so the service is busy, not the deck too slow."""
    from app.capacity.member_budget import AdmissionTimeout
    from app.modules.parsers import parse_pool

    waits: list[float | None] = []

    async def reserve(_permit: object, _demand: object, *, deadline_s: float | None = None, **_k: object) -> None:
        waits.append(deadline_s)
        await asyncio.sleep(deadline_s or 0)
        raise AdmissionTimeout

    monkeypatch.setattr(parse_pool, "reserve_or_adopt", reserve)
    monkeypatch.setattr(parse_pool, "parse_pool_workers", lambda: 1)
    monkeypatch.setattr(presentations, "_PARSE_RESERVE_S", 0.5)
    upload = _Upload()

    with pytest.raises(HTTPException) as exc:
        await upload(
            _request(_item("deck.pptx", decks.text_deck(1))),
            **{"app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 1.5},
        )

    assert exc.value.status_code == 503
    assert "other presentations are being read right now" in exc.value.detail
    [wait] = waits
    assert wait is not None and wait <= 1.0


async def _pump() -> None:
    """Let every ready callback run, so a cancel just sent has reached whatever it reaches."""
    for _ in range(10):
        await asyncio.sleep(0)


def _watch_settling() -> tuple[asyncio.Event, dict[str, Any]]:
    """An event set when the upload starts waiting for a write a cancel interrupted, and the patch that sets it."""
    from app.api.routes import chatbot

    settling = asyncio.Event()
    settled = chatbot._settled

    async def watched(task: asyncio.Task[Any], *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        settling.set()
        return await settled(task, *args, **kwargs)

    return settling, {"app.api.routes.chatbot._settled": watched}


@pytest.mark.asyncio
async def test_a_cancelled_upload_undoes_its_graph_writes_only_after_they_land() -> None:
    """A write the store already received commits whether or not its caller is still waiting: the undo must come
    after it, or it deletes nothing and the write lands afterwards."""
    order: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()
    in_store: list[asyncio.Task[None]] = []

    async def write(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        async def statement_in_the_store() -> None:
            await release.wait()
            order.append("written")

        in_store.append(asyncio.get_running_loop().create_task(statement_in_the_store()))
        started.set()
        await asyncio.wait(in_store)

    async def rollback(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        order.append("rolled back")

    async def submit(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return _blocks()

    settling, watch = _watch_settling()
    upload = _Upload()
    task = asyncio.create_task(upload(
        _request(_item("deck.pptx", decks.text_deck(1))),
        **{
            "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit,
            "app.api.routes.chatbot.write_attachment_graph": write,
            "app.api.routes.chatbot._rollback_attachment_records": rollback,
            **watch,
        },
    ))
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.wait_for(settling.wait(), 5)
        assert order == [] and not task.done()
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        await asyncio.wait_for(asyncio.gather(*in_store), 5)
    finally:
        release.set()

    assert order == ["written", "rolled back"]
    upload.blob.purge_document.assert_awaited_once()


async def _cancel_twice(task: asyncio.Task[Any], started: asyncio.Event, settling: asyncio.Event,
                        release: asyncio.Event) -> None:
    """A cancel during the write, then another once the upload waits for it (a shutdown after a disconnect)."""
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.wait_for(settling.wait(), 5)
        task.cancel()
        await _pump()
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    finally:
        release.set()


@pytest.mark.asyncio
async def test_a_second_cancel_does_not_lose_a_stored_file_from_the_purge() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def save(**_kwargs: Any) -> tuple[str, None]:  # noqa: ANN401
        started.set()
        await release.wait()
        return "doc-1", None

    settling, watch = _watch_settling()
    upload = _Upload()
    upload.blob.save_binary_to_storage = AsyncMock(side_effect=save)
    task = asyncio.create_task(upload(
        _request(_item("deck.pptx", decks.text_deck(1))),
        **{"app.services.chat_attachments.presentations.parse_pool.submit_dedicated": AsyncMock(), **watch},
    ))

    await _cancel_twice(task, started, settling, release)

    upload.blob.purge_document.assert_awaited_once()
    assert "doc-1" in str(upload.blob.purge_document.await_args)


@pytest.mark.asyncio
async def test_a_save_that_never_answers_does_not_hold_a_cancelled_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    """A storage peer that stops reading holds the save with no total timeout: the cancelled upload ends within its
    bound, even when cancelled again, and the file the save lands later is named in the marker and purged."""
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "_SAVE_CANCEL_WAIT_S", 0.2, raising=False)
    started = asyncio.Event()
    release = asyncio.Event()

    async def save(**_kwargs: Any) -> tuple[str, None]:  # noqa: ANN401
        started.set()
        await release.wait()
        return "doc-late", None

    upload = _Upload()
    upload.blob.save_binary_to_storage = AsyncMock(side_effect=save)
    named: list[tuple[str, str]] = []

    async def stored(self: Any, record_id: str, document_id: str) -> None:  # noqa: ANN401
        named.append((record_id, document_id))

    monkeypatch.setattr(chatbot.UploadMarker, "stored", stored)
    task = asyncio.create_task(upload(
        _request(_item("deck.pptx", decks.text_deck(1))),
        **{"app.services.chat_attachments.presentations.parse_pool.submit_dedicated": AsyncMock()},
    ))
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await _pump()
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done and task.cancelled()
        assert not release.is_set()
        upload.blob.purge_document.assert_not_awaited()

        release.set()
        await asyncio.wait_for(asyncio.gather(*list(chatbot._late_undos)), 5)
    finally:
        release.set()
        if not task.done():
            await asyncio.wait({task}, timeout=5)

    assert [document for _, document in named] == ["doc-late"]
    upload.blob.purge_document.assert_awaited_once()
    assert "doc-late" in str(upload.blob.purge_document.await_args)


@pytest.mark.asyncio
async def test_a_second_cancel_still_undoes_the_graph_writes_after_they_land() -> None:
    order: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def write(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        started.set()
        await release.wait()
        order.append("written")

    async def rollback(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        order.append("rolled back")

    async def submit(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return _blocks()

    settling, watch = _watch_settling()
    upload = _Upload()
    task = asyncio.create_task(upload(
        _request(_item("deck.pptx", decks.text_deck(1))),
        **{
            "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": submit,
            "app.api.routes.chatbot.write_attachment_graph": write,
            "app.api.routes.chatbot._rollback_attachment_records": rollback,
            **watch,
        },
    ))

    await _cancel_twice(task, started, settling, release)

    assert order == ["written", "rolled back"]


def _real_sink(upload: _Upload) -> dict[str, Any]:
    """Patches that run the upload through the real sink, over the upload's mocked stores."""
    from types import SimpleNamespace

    from app.modules.transformers.sink_orchestrator import SinkOrchestrator

    upload.graph.get_document = AsyncMock(return_value={"_key": "rec-1"})
    return {
        "app.api.routes.chatbot.SinkOrchestrator": SinkOrchestrator,
        "app.api.routes.chatbot.TransformContext": lambda record, settings: SimpleNamespace(
            record=record, settings=settings,
        ),
        "app.services.chat_attachments.presentations.parse_pool.submit_dedicated": AsyncMock(
            return_value=_blocks(),
        ),
    }


@pytest.mark.asyncio
async def test_a_cancelled_upload_undoes_a_sink_write_only_after_it_lands() -> None:
    """The sink's blob write, once the store holds it, commits after a cancel too: the graph undo and the purge
    of the parsed-block documents must follow it, or the write lands after them and nothing removes it."""
    order: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()
    in_store: list[asyncio.Task[None]] = []

    async def blob_write(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        async def write_in_the_store() -> None:
            await release.wait()
            order.append("written")

        in_store.append(asyncio.get_running_loop().create_task(write_in_the_store()))
        started.set()
        await asyncio.wait(in_store)

    async def rollback(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        order.append("rolled back")

    async def purge(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        order.append("purged")

    upload = _Upload()
    upload.blob.apply = AsyncMock(side_effect=blob_write)
    upload.blob.purge_virtual_record_documents = AsyncMock(side_effect=purge)
    task = asyncio.create_task(upload(
        _request(_item("deck.pptx", decks.text_deck(1))),
        **_real_sink(upload),
        **{"app.api.routes.chatbot._rollback_attachment_records": rollback},
    ))
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await _pump()
        assert order == [] and not task.done()
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        await asyncio.wait_for(asyncio.gather(*in_store), 5)
    finally:
        release.set()

    assert order == ["written", "rolled back", "purged"]
    upload.blob.purge_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_cancel_during_an_image_description_stops_it_at_once() -> None:
    """Descriptions are model calls: nobody reads one for a cancelled upload, so the cancel ends the call instead
    of waiting for it, and nothing is stored after it."""
    describing = asyncio.Event()
    ended: list[str] = []

    async def describe(_self: object, _ctx: Any) -> None:  # noqa: ANN401
        describing.set()
        try:
            await asyncio.Event().wait()  # a vision call that has not answered
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise

    upload = _Upload()
    task = asyncio.create_task(upload(
        _request(_item("deck.pptx", decks.text_deck(1))),
        **_real_sink(upload),
        **{"app.modules.transformers.sink_orchestrator.SinkOrchestrator._describe_images": describe},
    ))
    await asyncio.wait_for(describing.wait(), 5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)

    assert ended == ["cancelled"]
    upload.blob.apply.assert_not_awaited()
    upload.blob.purge_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_attachment_refusal_keeps_the_file_name_off_the_request_log() -> None:
    """The answer names the file for the person who sent it; the request's log line takes no text from it."""
    from app.utils import error_class

    gate = presentations._gate()
    for _ in range(presentations._POOL.workers):
        await gate.acquire()
    upload = _Upload()
    try:
        with pytest.raises(HTTPException) as exc:
            await upload(
                _request(_item("roadmap.pptx", decks.text_deck(1))),
                **{"app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 10.3},
            )
    finally:
        for _ in range(presentations._POOL.workers):
            gate.release()

    assert exc.value.status_code == 503 and "roadmap.pptx" in exc.value.detail
    assert error_class._hides_text(exc.value)


@pytest.mark.asyncio
async def test_a_busy_refusal_names_the_file_in_the_answer_and_nowhere_in_the_request_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Through the request middleware: the person reads which file was refused; http.request.end does not say."""
    import httpx
    from fastapi import FastAPI, Request

    from app.api.middlewares.request_log import EVENT, install_request_logging
    from app.utils.logger import log_record_fields

    upload = _Upload()
    app = FastAPI()
    app.container = MagicMock()  # type: ignore[attr-defined]
    install_request_logging(app)

    async def attachments(request: Request) -> dict[str, Any]:
        request.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
        return await upload(request, **{"app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 10.3})

    attachments.__annotations__ = {"request": Request, "return": dict}  # this module's annotations are strings
    app.add_api_route("/attachments", attachments, methods=["POST"])

    caplog.set_level(logging.DEBUG)
    gate = presentations._gate()
    for _ in range(presentations._POOL.workers):
        await gate.acquire()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/attachments", json={"conversationId": "conv-1", "attachments": [_item("roadmap.pptx", decks.text_deck(1))]},
            )
    finally:
        for _ in range(presentations._POOL.workers):
            gate.release()

    assert response.status_code == 503
    assert "roadmap.pptx" in response.json()["detail"]
    [end] = [r for r in caplog.records if r.getMessage() == EVENT]
    assert log_record_fields(end)["outcome"] == "failure"
    assert_text_free(caplog.records, "roadmap")
