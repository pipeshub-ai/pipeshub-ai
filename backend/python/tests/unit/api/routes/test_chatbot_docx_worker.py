"""A Word document attached to a chat message is read by Docling in a worker of its own pool, under the upload's
deadline, never in the query service. Before, it ran in a thread of the service with no deadline, and every table in
it was summarised by an LLM while the upload waited."""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.parsers.chat_docling import DocumentRefused
from app.modules.parsers.parse_pool import ParseWorkerError
from app.services.chat_attachments import documents
from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout
from tests.support.presentation_decks import text_deck
from tests.unit.modules.parsers.real_files.samples import make_docx

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_ENCRYPTED_DOCX = Path(__file__).resolve().parents[3] / "support" / "encrypted_office" / "encrypted.docx"


def _request(content: bytes, name: str = "brief.docx") -> MagicMock:
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": name, "mimeType": DOCX, "size": len(content),
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    return req


async def _upload(content: bytes, submit: Any, **patches: Any) -> tuple[Any, AsyncMock]:  # noqa: ANN401
    from app.api.routes.chatbot import upload_chat_attachments

    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    blob = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("doc-1", None)))
    patches.setdefault(
        "app.services.chat_attachments.documents.parse_pool.parse_pool_workers", MagicMock(return_value=1),
    )
    started = [patch(target, value) for target, value in patches.items()]
    for each in started:
        each.start()
    try:
        with patch("app.api.routes.chatbot.BlobStorage", return_value=blob), patch(
            "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
        ), patch("app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock()), patch(
            "app.api.routes.chatbot.convert_record_dict_to_record", return_value=MagicMock(),
        ), patch("app.api.routes.chatbot.TransformContext", MagicMock()), patch(
            "app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock,
        ), patch("app.services.chat_attachments.documents.parse_pool.submit_dedicated", submit):
            try:
                return await upload_chat_attachments(_request(content), graph, AsyncMock()), blob
            except HTTPException as exc:
                return exc, blob
    finally:
        for each in started:
            each.stop()


def _blocks() -> BlocksContainer:
    return BlocksContainer(blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="text")])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "message"),
    [
        (_ENCRYPTED_DOCX.read_bytes(), "is password-protected"),
        (b"not a zip at all", "isn't a Word (.docx) file"),
        (text_deck(1), "isn't a Word (.docx) file"),
    ],
    ids=["encrypted", "not-a-zip", "a-deck"],
)
async def test_a_document_that_will_never_be_read_is_refused_before_anything_is_stored(
    content: bytes, message: str,
) -> None:
    submit = AsyncMock()

    error, blob = await _upload(content, submit)

    assert isinstance(error, HTTPException) and error.status_code == 400
    assert message in error.detail
    blob.save_binary_to_storage.assert_not_called()
    submit.assert_not_called()


@pytest.mark.asyncio
async def test_a_document_still_being_read_at_the_deadline_is_stopped_and_explained() -> None:
    stopped = asyncio.Event()

    async def never_finishes(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise

    error, blob = await _upload(
        make_docx("H", ["p"]), never_finishes,
        **{"app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 0.3,
           "app.services.chat_attachments.documents._PARSE_RESERVE_S": 0.0},
    )

    assert stopped.is_set()
    assert error.status_code == 422 and "took too long to read" in error.detail
    blob.purge_document.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "status", "message"),
    [
        (ParseWorkerError("internal", "crashed"), 422, "too large or complex"),
        (ParseWorkerError("internal", "no_worker"), 503, "documents can't be read on this server right now"),
        (MemoryError(), 422, "too large or complex"),
        (DocumentRefused("malformed", cause="ConversionError"), 400, "It may be damaged or password-protected"),
        (ParseAdmissionTimeout("parsing", 50.0), 503, "other documents are being read right now"),
    ],
)
async def test_a_document_the_worker_could_not_read_says_why(raised: BaseException, status: int, message: str) -> None:
    error, blob = await _upload(make_docx("H", ["p"]), AsyncMock(side_effect=raised))

    assert error.status_code == status and message in error.detail
    blob.purge_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_document_that_cannot_get_the_worker_in_time_is_told_the_service_is_busy() -> None:
    gate = documents._gate()
    await gate.acquire()
    submit = AsyncMock()
    try:
        error, _ = await _upload(
            make_docx("H", ["p"]), submit, **{"app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 10.3},
        )
    finally:
        gate.release()

    assert error.status_code == 503 and "other documents are being read" in error.detail
    submit.assert_not_called()


@pytest.mark.asyncio
async def test_a_document_is_read_in_the_docling_pool_at_docling_s_charge() -> None:
    from app.services.resource_governor.kinds import ParseKind

    submit = AsyncMock(return_value=_blocks())

    out, _ = await _upload(
        make_docx("H", ["p"]), submit,
        **{"app.services.chat_attachments.documents.parse_pool.parse_pool_workers": MagicMock(return_value=1)},
    )

    assert out["attachments"][0]["parseMode"] == "docling"
    assert submit.await_args.args[0] == documents._POOL
    assert documents._POOL.workers == 1
    assert submit.await_args.kwargs["kind"] is ParseKind.DOCLING_DOCX


@pytest.mark.parametrize("admission", ["legacy", "classes"])
def test_a_document_s_lane_reserves_the_converter_plus_the_worker_s_growth_limit(
    monkeypatch: pytest.MonkeyPatch, admission: str,
) -> None:
    """The bytes member-budget admission holds for one document: the converter is built before the worker's limit
    (about 1 GiB), then the read may grow by the limit, so the reservation is both, not the 1.25 GiB fallback."""
    from app.modules.parse_engine import wiring
    from app.modules.parsers import parse_pool

    monkeypatch.setenv("PARSE_ADMISSION", admission)
    monkeypatch.delenv("GOVERNOR_LANE_WORKING_SET_GB", raising=False)
    wiring.reset_for_tests()
    try:
        demand = parse_pool._lane_demand(documents._PARSE_KIND, 300 * 1024)
    finally:
        wiring.reset_for_tests()
    assert demand.mem_bytes == 2**30 + documents.CAPS.memory_limit_bytes == 3 * 2**30


@pytest.mark.asyncio
async def test_with_the_workers_turned_off_a_document_is_still_read_in_a_thread() -> None:
    read = MagicMock(return_value=_blocks())
    submit = AsyncMock()

    out, _ = await _upload(
        make_docx("H", ["p"]), submit,
        **{"app.services.chat_attachments.documents.parse_pool.parse_pool_workers": MagicMock(return_value=0),
           "app.services.chat_attachments.documents.docx_to_blocks": read},
    )

    assert out["attachments"][0]["parseMode"] == "docling"
    submit.assert_not_called()
    assert read.call_args.args[1].memory_limit_bytes == 0


@pytest.mark.asyncio
async def test_with_the_workers_turned_off_a_thread_past_its_deadline_keeps_the_gate_until_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first upload is answered at its deadline, but its thread cannot be stopped: a second upload must not
    start converting beside it, only once it ends."""
    import threading

    first_may_end = threading.Event()
    order: list[str] = []

    def read(_content: bytes, _caps: object) -> BlocksContainer:
        if not order:
            order.append("first-started")
            first_may_end.wait(10)
            order.append("first-ended")
        else:
            order.append("second-started")
        return _blocks()

    monkeypatch.setattr(documents, "_PARSE_RESERVE_S", 0.2)
    threads_off = {
        "app.services.chat_attachments.documents.parse_pool.parse_pool_workers": MagicMock(return_value=0),
        "app.services.chat_attachments.documents.docx_to_blocks": read,
    }
    try:
        first, _ = await _upload(
            make_docx("H", ["p"]), AsyncMock(),
            **threads_off, **{"app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 0.5},
        )
        assert first.status_code == 422 and "took too long to read" in first.detail

        gate = documents._gate()
        acquire = gate.acquire
        second_at_gate, second_admitted = asyncio.Event(), asyncio.Event()

        async def acquire_seen() -> bool:
            second_at_gate.set()
            got = await acquire()
            second_admitted.set()
            return got

        monkeypatch.setattr(gate, "acquire", acquire_seen)
        second = asyncio.create_task(_upload(
            make_docx("H", ["p"]), AsyncMock(),
            **threads_off, **{"app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 5.0},
        ))
        await asyncio.wait_for(second_at_gate.wait(), 5)
        # A free gate admits without suspending, so a gate given back early would already have admitted it here.
        await asyncio.sleep(0)
        assert not second_admitted.is_set() and gate.locked()
        assert order == ["first-started"]
    finally:
        first_may_end.set()

    out, _ = await second
    assert out["attachments"][0]["parseMode"] == "docling"
    assert order == ["first-started", "first-ended", "second-started"]
    assert not documents._gate().locked()


@pytest.mark.asyncio
async def test_a_document_still_waiting_for_capacity_near_the_deadline_is_told_the_service_is_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait for capacity ends while the deadline still leaves room to read the document, as the wait for the
    worker does: a document that never started is told the service is busy, not that it took too long."""
    from app.capacity.member_budget import AdmissionTimeout
    from app.modules.parsers import parse_pool

    waits: list[float | None] = []

    async def reserve(_permit: object, _demand: object, *, deadline_s: float | None = None, **_k: object) -> None:
        waits.append(deadline_s)
        await asyncio.sleep(deadline_s or 0)
        raise AdmissionTimeout

    monkeypatch.setattr(parse_pool, "reserve_or_adopt", reserve)
    monkeypatch.setattr(documents, "_PARSE_RESERVE_S", 0.5)

    error, _ = await _upload(
        make_docx("H", ["p"]), parse_pool.submit_dedicated,
        **{"app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S": 1.5},
    )

    assert error.status_code == 503 and "other documents are being read right now" in error.detail
    [wait] = waits
    assert wait is not None and wait <= 1.0


@pytest.mark.asyncio
async def test_a_document_s_phases_are_logged_as_fields_without_the_file_name(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from app.utils.logger import log_record_fields

    caplog.set_level(logging.DEBUG, logger="app.services.chat_attachments.documents")
    await _upload(make_docx("H", ["p"]), AsyncMock(side_effect=ParseWorkerError("internal", "crashed")))

    records = [r for r in caplog.records if r.name == "app.services.chat_attachments.documents"]
    phases = {log_record_fields(r).get("phase"): (r.getMessage(), log_record_fields(r), r.levelno) for r in records}
    message, failed, level = phases["parse"]
    assert message == "chat_attachment.document"
    assert (failed["outcome"], level) == ("crashed", logging.INFO)
    assert failed["record_id"] == phases["preflight"][1]["record_id"]
    assert isinstance(failed["size_bytes"], int) and isinstance(failed["duration_ms"], int)
    assert all("brief" not in r.getMessage() and "brief" not in str(log_record_fields(r)) for r in records)
