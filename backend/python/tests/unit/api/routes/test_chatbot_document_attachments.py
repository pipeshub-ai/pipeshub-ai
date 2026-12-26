"""Unit tests for DOCX / XLSX / CSV chat attachment upload support."""

import asyncio
import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat


def test_supported_mime_types_include_office_formats():
    from app.api.routes.chatbot import (
        _attachment_extension,
        _is_supported_attachment_mime,
    )
    from app.utils.attachment_mime_types import (
        DELIMITED_MIME_TYPES as _DELIMITED_MIME_TYPES,
    )
    from app.utils.attachment_mime_types import (
        DOCX_MIME_TYPES as _DOCX_MIME_TYPES,
    )
    from app.utils.attachment_mime_types import (
        SPREADSHEET_MIME_TYPES as _SPREADSHEET_MIME_TYPES,
    )

    assert _is_supported_attachment_mime(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert _is_supported_attachment_mime(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert _is_supported_attachment_mime("text/csv")
    assert _is_supported_attachment_mime("text/tab-separated-values")

    assert _is_supported_attachment_mime(
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    )

    # Legacy formats remain unsupported in phase 1.
    assert not _is_supported_attachment_mime("application/msword")
    assert not _is_supported_attachment_mime("application/vnd.ms-excel")
    assert _is_supported_attachment_mime("application/vnd.ms-powerpoint")

    assert _attachment_extension(
        "x.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ) == "docx"
    assert _attachment_extension(
        "x.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ) == "xlsx"
    assert _attachment_extension("x.csv", "text/csv") == "csv"
    # No filename suffix → fall back to MIME mapping.
    assert _attachment_extension("upload", "text/tab-separated-values") == "tsv"
    assert _DOCX_MIME_TYPES
    assert _SPREADSHEET_MIME_TYPES
    assert _DELIMITED_MIME_TYPES


def test_doc_attachment_mime_types_in_resolver():
    from app.agents.chat_modes.attachments import _is_doc
    from app.utils.attachment_mime_types import (
        DOC_ATTACHMENT_MIME_TYPES as _DOC_ATTACHMENT_MIME_TYPES,
    )

    assert _is_doc("application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    assert _is_doc("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert _is_doc("text/csv")
    assert _is_doc("text/tab-separated-values")
    assert "application/pdf" in _DOC_ATTACHMENT_MIME_TYPES


@pytest.mark.asyncio
async def test_upload_rejects_unsupported_xls():
    from app.api.routes.chatbot import upload_chat_attachments

    payload = {
        "attachments": [
            {
                "fileName": "legacy.xls",
                "mimeType": "application/vnd.ms-excel",
                "size": 10,
                "contentBase64": base64.b64encode(b"1234567890").decode("ascii"),
            }
        ]
    }
    req = MagicMock()
    req.json = AsyncMock(return_value=payload)
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    req.app.container.logger.return_value = MagicMock()

    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})

    with patch("app.api.routes.chatbot.BlobStorage"), patch(
        "app.api.routes.chatbot.PDFPlumberOpenCVProcessor"
    ), pytest.raises(HTTPException) as exc:
        await upload_chat_attachments(req, gp, AsyncMock())
    assert exc.value.status_code == 400
    assert "legacy.xls can't be attached" in str(exc.value.detail)
    assert "XLSX" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_upload_csv_dispatches_to_lightweight_parser():
    from app.api.routes.chatbot import upload_chat_attachments

    csv_bytes = b"name,amount\nAlice,10\n"
    payload = {
        "conversationId": "conv-1",
        "attachments": [
            {
                "fileName": "sales.csv",
                "mimeType": "text/csv",
                "size": len(csv_bytes),
                "contentBase64": base64.b64encode(csv_bytes).decode("ascii"),
            }
        ],
    }
    req = MagicMock()
    req.json = AsyncMock(return_value=payload)
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    cont = MagicMock()
    cont.logger.return_value = MagicMock()
    req.app.container = cont

    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    gp.batch_upsert_nodes = AsyncMock()
    gp.batch_create_edges = AsyncMock()

    fake_blocks = BlocksContainer(
        blocks=[
            Block(
                index=0,
                type=BlockType.TABLE_ROW,
                format=DataFormat.JSON,
                data={"row_natural_language_text": "Alice amount 10"},
            )
        ],
        block_groups=[],
    )

    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator") as mock_sink_cls, patch(
        "app.api.routes.chatbot.convert_record_dict_to_record",
        return_value=MagicMock(block_containers=fake_blocks),
    ), patch(
        "app.api.routes.chatbot.TransformContext",
        MagicMock(side_effect=lambda **_: MagicMock()),
    ), patch(
        "app.api.routes.chatbot._build_csv_blocks",
        new_callable=AsyncMock,
        return_value=fake_blocks,
    ) as mock_csv:
        bs = AsyncMock()
        bs.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        mock_bs_cls.return_value = bs
        orch = AsyncMock()
        mock_sink_cls.return_value = orch

        out = await upload_chat_attachments(req, gp, AsyncMock())

    mock_csv.assert_awaited_once()
    assert len(out["attachments"]) == 1
    assert out["attachments"][0]["extension"] == "csv"
    assert out["attachments"][0]["parseMode"] == "csv_lightweight"
    assert out["attachments"][0]["ocrMode"] == "csv_lightweight"
    orch.index.assert_awaited()


@pytest.mark.asyncio
async def test_every_parse_of_an_upload_runs_as_interactive() -> None:
    """The parsers reach the parse pool deep inside (CSV, XLSX, text PDF, large
    text), also from threads; the whole upload must run as interactive so each
    of those lands on the chat attachment pool."""
    import asyncio

    from app.api.routes.chatbot import upload_chat_attachments
    from app.modules.parsers import parse_pool_lanes

    csv_bytes = b"name,amount\nAlice,10\n"
    req = MagicMock()
    req.json = AsyncMock(return_value={"conversationId": "conv-1", "attachments": [_csv_attachment("sales.csv", csv_bytes)]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    fake_blocks = BlocksContainer(blocks=[], block_groups=[])
    seen: list[bool] = []

    async def parse_csv(*_args: object, **_kwargs: object) -> BlocksContainer:
        seen.append(parse_pool_lanes._interactive.get())
        seen.append(await asyncio.to_thread(parse_pool_lanes._interactive.get))
        return fake_blocks

    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock()), patch(
        "app.api.routes.chatbot.convert_record_dict_to_record",
        return_value=MagicMock(block_containers=fake_blocks),
    ), patch(
        "app.api.routes.chatbot.TransformContext",
        MagicMock(side_effect=lambda **_: MagicMock()),
    ), patch("app.api.routes.chatbot._build_csv_blocks", side_effect=parse_csv):
        mock_bs_cls.return_value.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        await upload_chat_attachments(req, gp, AsyncMock())

    assert seen == [True, True]
    assert parse_pool_lanes._interactive.get() is False


def _csv_attachment(name: str, content: bytes) -> dict:
    return {
        "fileName": name,
        "mimeType": "text/csv",
        "size": len(content),
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }


@pytest.mark.asyncio
async def test_files_in_one_upload_share_one_description_budget() -> None:
    """The Slack bot and the API send several files in one request, and the route
    indexes them one after another. Each record gets what is left of one budget,
    not a fresh one, or three slow files would spend three budgets."""
    from app.api.routes.chatbot import upload_chat_attachments
    from app.modules.transformers.transformer import IMAGE_DESCRIPTION_BUDGET_S

    csv_bytes = b"name,amount\nAlice,10\n"
    payload = {"attachments": [_csv_attachment("a.csv", csv_bytes), _csv_attachment("b.csv", csv_bytes)]}
    req = MagicMock()
    req.json = AsyncMock(return_value=payload)
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()

    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})

    fake_blocks = BlocksContainer(blocks=[], block_groups=[])
    contexts: list[dict] = []

    async def slow_index(_ctx: object) -> None:
        await asyncio.sleep(0.3)

    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator") as mock_sink_cls, patch(
        "app.api.routes.chatbot.convert_record_dict_to_record",
        side_effect=lambda _doc: MagicMock(block_containers=fake_blocks),
    ), patch(
        "app.api.routes.chatbot.TransformContext",
        MagicMock(side_effect=lambda **kwargs: contexts.append(kwargs) or MagicMock()),
    ), patch(
        "app.api.routes.chatbot._build_csv_blocks", new_callable=AsyncMock, return_value=fake_blocks,
    ), patch("app.api.routes.chatbot._CHAT_ATTACHMENT_IMAGE_DESCRIPTION_BUDGET_S", 1.0):
        bs = AsyncMock()
        bs.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        mock_bs_cls.return_value = bs
        mock_sink_cls.return_value = AsyncMock(index=AsyncMock(side_effect=slow_index))

        await upload_chat_attachments(req, gp, AsyncMock())

    first, second = (ctx["settings"][IMAGE_DESCRIPTION_BUDGET_S] for ctx in contexts)
    assert 0.9 <= first <= 1.0
    assert second <= first - 0.25


@pytest.mark.asyncio
async def test_upload_xlsx_dispatches_to_lightweight_parser():
    from app.api.routes.chatbot import upload_chat_attachments

    xlsx_bytes = b"PK\x03\x04fake"
    payload = {
        "attachments": [
            {
                "fileName": "budget.xlsx",
                "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "size": len(xlsx_bytes),
                "contentBase64": base64.b64encode(xlsx_bytes).decode("ascii"),
            }
        ],
    }
    req = MagicMock()
    req.json = AsyncMock(return_value=payload)
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    cont = MagicMock()
    cont.logger.return_value = MagicMock()
    req.app.container = cont

    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    gp.batch_upsert_nodes = AsyncMock()
    gp.batch_create_edges = AsyncMock()

    fake_blocks = BlocksContainer(blocks=[], block_groups=[])

    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator") as mock_sink_cls, patch(
        "app.api.routes.chatbot.convert_record_dict_to_record",
        return_value=MagicMock(block_containers=fake_blocks),
    ), patch(
        "app.api.routes.chatbot.TransformContext",
        MagicMock(side_effect=lambda **_: MagicMock()),
    ), patch(
        "app.api.routes.chatbot._build_excel_blocks",
        new_callable=AsyncMock,
        return_value=fake_blocks,
    ) as mock_xlsx:
        bs = AsyncMock()
        bs.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        mock_bs_cls.return_value = bs
        orch = AsyncMock()
        mock_sink_cls.return_value = orch

        out = await upload_chat_attachments(req, gp, AsyncMock())

    mock_xlsx.assert_awaited_once()
    # a mode that cannot be read (this mock config) reads the attachment as the cloud does
    assert mock_xlsx.await_args.kwargs == {"private": False}
    assert out["attachments"][0]["extension"] == "xlsx"
    assert out["attachments"][0]["parseMode"] == "excel_lightweight"
    assert out["attachments"][0]["ocrMode"] == "excel_lightweight"


@pytest.mark.asyncio
async def test_a_too_large_xlsx_attachment_says_it_is_too_large() -> None:
    from fastapi import HTTPException

    from app.api.routes.chatbot import upload_chat_attachments
    from app.services.parsing.interface import ParseError, ParseErrorCode
    from app.utils.user_errors import EXCEL_TOO_LARGE

    xlsx_bytes = b"PK\x03\x04fake"
    payload = {
        "attachments": [
            {
                "fileName": "huge.xlsx",
                "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "size": len(xlsx_bytes),
                "contentBase64": base64.b64encode(xlsx_bytes).decode("ascii"),
            }
        ],
    }
    req = MagicMock()
    req.json = AsyncMock(return_value=payload)
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    cont = MagicMock()
    cont.logger.return_value = MagicMock()
    req.app.container = cont
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})

    gp.batch_upsert_nodes = AsyncMock()
    gp.batch_create_edges = AsyncMock()
    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock()), patch(
        "app.api.routes.chatbot._build_excel_blocks",
        new_callable=AsyncMock,
        side_effect=ParseError(ParseErrorCode.INVALID_INPUT, EXCEL_TOO_LARGE),
    ), pytest.raises(HTTPException) as raised:
        blob = AsyncMock()
        blob.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        mock_bs_cls.return_value = blob
        await upload_chat_attachments(req, gp, AsyncMock())

    assert raised.value.status_code == 400
    assert raised.value.detail == EXCEL_TOO_LARGE


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["timed_out", "crashed", "memory"])
async def test_an_xlsx_parse_worker_that_overran_or_died_is_too_heavy_not_unreadable(cause: str) -> None:
    from fastapi import HTTPException

    from app.api.routes.chatbot import upload_chat_attachments
    from app.modules.parsers.parse_pool import ParseWorkerError

    xlsx_bytes = b"PK\x03\x04fake"
    payload = {
        "attachments": [
            {
                "fileName": "big.xlsx",
                "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "size": len(xlsx_bytes),
                "contentBase64": base64.b64encode(xlsx_bytes).decode("ascii"),
            }
        ],
    }
    req = MagicMock()
    req.json = AsyncMock(return_value=payload)
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    cont = MagicMock()
    cont.logger.return_value = MagicMock()
    req.app.container = cont
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    gp.batch_upsert_nodes = AsyncMock()
    gp.batch_create_edges = AsyncMock()
    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock()), patch(
        "app.api.routes.chatbot._build_excel_blocks",
        new_callable=AsyncMock,
        side_effect=ParseWorkerError("internal", cause),
    ), pytest.raises(HTTPException) as raised:
        blob = AsyncMock()
        blob.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        mock_bs_cls.return_value = blob
        await upload_chat_attachments(req, gp, AsyncMock())

    assert raised.value.status_code == 422
    assert "big.xlsx is too large or complex to read right now" in raised.value.detail


@pytest.mark.asyncio
async def test_upload_docx_dispatches_to_docling():
    from app.api.routes.chatbot import upload_chat_attachments
    from app.modules.parsers.chat_docling import docx_to_blocks
    from app.services.chat_attachments import documents
    from tests.unit.modules.parsers.real_files.samples import make_docx

    docx_bytes = make_docx("Brief", ["A paragraph"])
    payload = {
        "attachments": [
            {
                "fileName": "brief.docx",
                "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "size": len(docx_bytes),
                "contentBase64": base64.b64encode(docx_bytes).decode("ascii"),
            }
        ],
    }
    req = MagicMock()
    req.json = AsyncMock(return_value=payload)
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    cont = MagicMock()
    cont.logger.return_value = MagicMock()
    req.app.container = cont

    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    gp.batch_upsert_nodes = AsyncMock()
    gp.batch_create_edges = AsyncMock()

    fake_blocks = BlocksContainer(blocks=[], block_groups=[])

    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator") as mock_sink_cls, patch(
        "app.api.routes.chatbot.convert_record_dict_to_record",
        return_value=MagicMock(block_containers=fake_blocks),
    ), patch(
        "app.api.routes.chatbot.TransformContext",
        MagicMock(side_effect=lambda **_: MagicMock()),
    ), patch(
        "app.services.chat_attachments.documents.parse_pool.submit_dedicated",
        new_callable=AsyncMock,
        return_value=fake_blocks,
    ) as mock_docx, patch(
        "app.services.chat_attachments.documents.parse_pool.parse_pool_workers", return_value=1,
    ):
        bs = AsyncMock()
        bs.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        mock_bs_cls.return_value = bs
        orch = AsyncMock()
        mock_sink_cls.return_value = orch

        out = await upload_chat_attachments(req, gp, AsyncMock())

    mock_docx.assert_awaited_once()
    spec, fn, content, caps = mock_docx.await_args.args
    assert (spec, fn, content, caps) == (documents._POOL, docx_to_blocks, docx_bytes, documents.CAPS)
    assert 0 < mock_docx.await_args.kwargs["timeout"] <= 50
    assert out["attachments"][0]["extension"] == "docx"
    assert out["attachments"][0]["parseMode"] == "docling"
    assert out["attachments"][0]["ocrMode"] == "docling"


def test_sink_orchestrator_accepts_the_attachment_noop_vector_store():
    """The upload path builds a real SinkOrchestrator around a stub vector store.

    Every other test here patches SinkOrchestrator out, so nothing else exercises
    its constructor against that stub — which is how a constructor that reached
    into `vector_store.config_service` shipped and 500'd every upload.
    """
    import logging

    from app.api.routes.chatbot import _AttachmentSinkNoopVectorStore
    from app.modules.transformers.sink_orchestrator import SinkOrchestrator

    orchestrator = SinkOrchestrator(
        graphdb=AsyncMock(),
        blob_storage=AsyncMock(),
        vector_store=_AttachmentSinkNoopVectorStore(),
        graph_provider=AsyncMock(),
        logger=logging.getLogger("test-attachment-sink"),
        config_service=MagicMock(),
    )

    assert orchestrator.vector_store is not None


@pytest.mark.asyncio
async def test_failed_sink_rolls_back_the_records_it_already_wrote():
    """Records, files and edges land before the sink runs, with no shared transaction.

    Without the rollback a sink failure strands a record the user can neither see
    in chat nor delete — the upload response that carries its recordId never
    arrives.
    """
    from app.api.routes.chatbot import upload_chat_attachments

    csv_bytes = b"name,amount\nAlice,10\n"
    payload = {
        "attachments": [
            {
                "fileName": "sales.csv",
                "mimeType": "text/csv",
                "size": len(csv_bytes),
                "contentBase64": base64.b64encode(csv_bytes).decode("ascii"),
            }
        ],
    }
    req = MagicMock()
    req.json = AsyncMock(return_value=payload)
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    cont = MagicMock()
    cont.logger.return_value = MagicMock()
    req.app.container = cont

    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    gp.batch_upsert_nodes = AsyncMock()
    gp.batch_create_edges = AsyncMock()
    gp.delete_nodes_and_edges = AsyncMock()
    gp.delete_nodes = AsyncMock()

    fake_blocks = BlocksContainer(blocks=[], block_groups=[])

    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator") as mock_sink_cls, patch(
        "app.api.routes.chatbot.convert_record_dict_to_record",
        return_value=MagicMock(block_containers=fake_blocks),
    ), patch(
        "app.api.routes.chatbot.TransformContext",
        MagicMock(side_effect=lambda **_: MagicMock()),
    ), patch(
        "app.api.routes.chatbot._build_csv_blocks",
        new_callable=AsyncMock,
        return_value=fake_blocks,
    ):
        bs = AsyncMock()
        bs.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        mock_bs_cls.return_value = bs
        orch = AsyncMock()
        orch.index = AsyncMock(side_effect=RuntimeError("sink exploded"))
        mock_sink_cls.return_value = orch

        with pytest.raises(HTTPException) as raised:
            await upload_chat_attachments(req, gp, AsyncMock())
    assert raised.value.status_code == 500 and str(raised.value.__cause__) == "sink exploded"

    # Both collections cleaned, each with the same single record key. FILES goes
    # through delete_nodes_and_edges too, so Arango drops the isOfType edge.
    calls = [(c.args[1], tuple(c.args[0])) for c in gp.delete_nodes_and_edges.await_args_list]
    assert [collection for collection, _ in calls] == ["records", "files", "virtualRecordToDocIdMapping"]
    record_keys = {keys for collection, keys in calls if collection != "virtualRecordToDocIdMapping"}
    assert len(record_keys) == 1 and len(next(iter(record_keys))) == 1
    gp.delete_nodes.assert_not_awaited()
    # CLEANUP-G5: the file it stored and its parsed blocks' documents are purged too, and the mapping node last.
    bs.purge_document.assert_awaited_once_with("org-1", "ext")
    [(org, virtual_record_id)] = [c.args for c in bs.purge_virtual_record_documents.await_args_list]
    assert org == "org-1" and virtual_record_id
    assert calls[-1] == ("virtualRecordToDocIdMapping", (virtual_record_id,))


@pytest.mark.asyncio
async def test_files_cleanup_still_runs_when_records_cleanup_fails():
    """A raise on the RECORDS delete must not skip the FILES delete.

    Each collection gets its own attempt, so half a rollback is still better
    than none, and the original upload error is what reaches the caller.
    """
    from app.api.routes.chatbot import _rollback_attachment_records

    gp = AsyncMock()
    gp.delete_nodes_and_edges = AsyncMock(
        side_effect=[RuntimeError("records delete failed"), None]
    )

    await _rollback_attachment_records(gp, ["rec-1"])

    collections = [c.args[1] for c in gp.delete_nodes_and_edges.await_args_list]
    assert collections == ["records", "files"]


@pytest.mark.asyncio
async def test_rollback_never_raises_over_the_original_error():
    """Both cleanups failing must still return, so `raise` re-surfaces the upload error."""
    from app.api.routes.chatbot import _rollback_attachment_records

    gp = AsyncMock()
    gp.delete_nodes_and_edges = AsyncMock(side_effect=RuntimeError("graph is down"))

    await _rollback_attachment_records(gp, ["rec-1"])

    assert gp.delete_nodes_and_edges.await_count == 2


def _config_with_harness(*, labs: bool) -> AsyncMock:
    """The request's configuration service: the org's Labs ``ENABLE_AGENT_HARNESS`` (ADR-OPS-08); any other read
    answers what an unset key does."""
    from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

    async def get_config(key: str, default: object = None, **_kwargs: object) -> object:
        return {"featureFlags": {"ENABLE_AGENT_HARNESS": labs}} if key == PLATFORM_SETTINGS_KEY else default

    config = AsyncMock()
    config.get_config.side_effect = get_config
    return config


async def _upload_text_as(
    user: dict, graph: object, conversation_id: str | None = None, *, labs: bool = True,
) -> list[str]:
    from app.api.routes.chatbot import upload_chat_attachments

    text = b"meeting notes"
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [
        {"fileName": "notes.txt", "mimeType": "text/plain", "size": len(text),
         "contentBase64": base64.b64encode(text).decode("ascii")},
    ] * 2, **({"conversationId": conversation_id} if conversation_id else {})})
    req.state.user = user
    req.app.container.logger.return_value = MagicMock()
    with patch("app.api.routes.chatbot.BlobStorage") as blob_storage, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock()):
        blob_storage.return_value.save_binary_to_storage = AsyncMock(return_value=("doc-1", None))
        out = await upload_chat_attachments(req, graph, _config_with_harness(labs=labs))
    return [attachment["recordId"] for attachment in out["attachments"]]


@pytest.mark.asyncio
async def test_qa15g_2_a_members_upload_names_them_and_is_granted_to_their_user_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.services.artifact_registry.fakes import FakeGraphProvider

    monkeypatch.setenv("AGENT_HARNESS_WORKER_ENABLED", "true")

    graph = FakeGraphProvider()
    graph.add_user("user-1", key="ukey-1")
    record_ids = await _upload_text_as(
        {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}, graph, conversation_id="conv-1"
    )

    for record_id in record_ids:
        record = graph.nodes["records"][record_id]
        assert (record["uploaderUserId"], record["uploaderKind"]) == ("user-1", "person")
        assert (record["awaitingSend"], record["uploadConversationId"]) == (True, "conv-1")
        assert "uploaderAgentKey" not in record
    assert [(e["from_id"], e["to_id"], e["role"]) for e in graph.edges["permission"]] == [
        ("ukey-1", record_id, "OWNER") for record_id in record_ids
    ]


@pytest.mark.asyncio
async def test_qa15g_2_a_service_accounts_upload_names_the_person_and_agent_and_is_granted_to_the_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.services.artifact_registry.fakes import FakeGraphProvider

    monkeypatch.setenv("AGENT_HARNESS_WORKER_ENABLED", "true")

    graph = FakeGraphProvider()
    record_ids = await _upload_text_as(
        {"orgId": "org-1", "userId": "slack-person", "isServiceAccount": True, "agentKey": "agent-7",
         "token_type": "scoped", "scopes": ["conversation:create"]},
        graph,
    )

    for record_id in record_ids:
        record = graph.nodes["records"][record_id]
        assert (record["uploaderUserId"], record["uploaderKind"], record["uploaderAgentKey"]) == (
            "slack-person", "service_account", "agent-7",
        )
    assert [(e["from_id"], e["from_collection"], e["to_id"]) for e in graph.edges["permission"]] == [
        ("org-1", "organizations", record_id) for record_id in record_ids
    ]


@pytest.mark.asyncio
# The switch off, or the switch on with the org's Labs off (ADR-OPS-08): the same record.
@pytest.mark.parametrize(("switch", "labs"), [("false", True), ("off", True), ("true", False), (None, False)])
@pytest.mark.parametrize("service_account", [False, True])
async def test_with_the_harness_off_an_uploads_record_is_written_as_before_the_upload_fields(
    monkeypatch: pytest.MonkeyPatch, switch: str | None, labs: bool, service_account: bool,
) -> None:
    from app.schema.arango.documents import record_schema
    from tests.unit.services.artifact_registry.fakes import FakeGraphProvider

    if switch is None:
        monkeypatch.delenv("AGENT_HARNESS_WORKER_ENABLED", raising=False)
    else:
        monkeypatch.setenv("AGENT_HARNESS_WORKER_ENABLED", switch)
    graph = FakeGraphProvider()
    graph.add_user("user-1", key="ukey-1")
    user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": service_account, "agentKey": "agent-7"}
    record_ids = await _upload_text_as(
        {**user, "token_type": "scoped", "scopes": ["conversation:create"]} if service_account else user,
        graph,
        conversation_id="conv-1",
        labs=labs,
    )

    new_fields = {"awaitingSend", "uploadConversationId", "uploaderAgentKey", "uploaderKind", "uploaderUserId"}
    assert record_ids
    for record_id in record_ids:
        record = graph.nodes["records"][record_id]
        assert not new_fields & set(record)
        assert set(record) - {"_key", "id"} <= set(record_schema["rule"]["properties"]) - new_fields
def _pdf_upload_request(name: str = "deck.pdf") -> MagicMock:
    content = b"%PDF-1.7 fake"
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": name,
        "mimeType": "application/pdf",
        "size": len(content),
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    return req


class TestPdfAttachmentFailsOnItsOwn:
    """A 2.8 MB text PDF parsed in the query service's own thread grew it by
    gigabytes until it was OOM-killed, and the upload ran past the proxy's 100s.
    The parse now runs in a parse worker under a deadline, and the user is told."""

    @staticmethod
    async def _upload(pdf_processor: MagicMock, timeout_s: float = 50, page_count: int = 40) -> HTTPException:
        from app.api.routes.chatbot import upload_chat_attachments

        gp = AsyncMock()
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
        with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
            "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
        ), patch(
            "app.api.routes.chatbot.PDFPlumberOpenCVProcessor", return_value=pdf_processor
        ), patch(
            "app.api.routes.chatbot.needs_ocr_and_page_count", return_value=(False, page_count)
        ), patch("app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S", timeout_s), pytest.raises(HTTPException) as exc:
            mock_bs_cls.return_value = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("ext", None)))
            await upload_chat_attachments(_pdf_upload_request(), gp, AsyncMock())
        gp.batch_upsert_nodes.assert_not_called()
        return exc.value

    @pytest.mark.asyncio
    async def test_a_parse_past_the_deadline_is_stopped_and_explained(self) -> None:
        stopped = asyncio.Event()

        async def never_finishes(*_: object) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise

        processor = MagicMock(parse_document=AsyncMock(side_effect=never_finishes))

        error = await self._upload(processor, timeout_s=0.2)

        assert stopped.is_set()
        assert error.status_code == 422
        assert error.detail == (
            "deck.pdf took too long to read, so it wasn't attached. "
            "Try again, attach fewer pages, or add it to a knowledge base."
        )

    @pytest.mark.asyncio
    async def test_a_pdf_of_the_cap_that_overruns_the_deadline_is_told_it_took_too_long(self) -> None:
        """The cap bounds memory, not time: the largest allowed file can still hit the
        deadline on a busy host, and then the user gets the actionable message."""
        from app.api.routes.chatbot import CHAT_PDF_PAGE_CAP

        async def never_finishes(*_: object) -> None:
            await asyncio.sleep(30)

        processor = MagicMock(parse_document=AsyncMock(side_effect=never_finishes))

        error = await self._upload(processor, timeout_s=0.2, page_count=CHAT_PDF_PAGE_CAP)

        assert error.status_code == 422
        assert "took too long to read" in error.detail
        assert "pages a PDF can have" not in error.detail

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cause", ["timed_out", "crashed", "renderer died", "memory"])
    async def test_a_parse_worker_that_overran_or_died_fails_only_this_upload(self, cause: str) -> None:
        from concurrent.futures.process import BrokenProcessPool

        from app.modules.parsers.parse_pool import ParseWorkerError

        error = {
            "renderer died": BrokenProcessPool("a process in the process pool was terminated abruptly"),
            "memory": MemoryError(),
        }.get(cause) or ParseWorkerError("internal", cause)
        processor = MagicMock(parse_document=AsyncMock(side_effect=error))

        error = await self._upload(processor)

        assert error.status_code == 422
        assert "deck.pdf is too large or complex to read right now" in error.detail

    @pytest.mark.asyncio
    async def test_the_ocr_check_runs_in_a_parse_worker(self) -> None:
        """pdfplumber walks every page for the OCR decision; in a thread that is
        the query service's GIL and memory, with no way to stop it."""
        from app.api.routes.chatbot import upload_chat_attachments
        from app.modules.parsers.pdf.pdf_inspection import needs_ocr_and_page_count

        submitted: list[object] = []

        async def fake_submit(fn: object, *_args: object, **_kwargs: object) -> tuple[bool, int]:
            submitted.append(fn)
            raise RuntimeError("stop here")

        gp = AsyncMock()
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
        with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
            "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
        ), patch("app.api.routes.chatbot.PDFPlumberOpenCVProcessor"), patch(
            "app.api.routes.chatbot.parse_pool.submit", side_effect=fake_submit), pytest.raises(
            HTTPException
        ) as exc:
            mock_bs_cls.return_value = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("ext", None)))
            await upload_chat_attachments(_pdf_upload_request(), gp, AsyncMock())

        assert submitted == [needs_ocr_and_page_count]
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_the_ocr_check_is_given_the_page_cap(self) -> None:
        """So a PDF far past the cap is refused from its page count, not timed out
        while every page's text is counted."""
        from app.api.routes.chatbot import CHAT_PDF_PAGE_CAP, upload_chat_attachments

        submitted: list[tuple[object, ...]] = []

        async def fake_submit(_fn: object, *args: object, **_kwargs: object) -> tuple[bool, int]:
            submitted.append(args)
            raise RuntimeError("stop here")

        gp = AsyncMock()
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
        with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
            "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
        ), patch("app.api.routes.chatbot.PDFPlumberOpenCVProcessor"), patch(
            "app.api.routes.chatbot.parse_pool.submit", side_effect=fake_submit), pytest.raises(HTTPException):
            mock_bs_cls.return_value = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("ext", None)))
            await upload_chat_attachments(_pdf_upload_request(), gp, AsyncMock())

        # parse_pool.submit passes positional arguments only: (content, max_pages).
        assert submitted[0][1] == CHAT_PDF_PAGE_CAP


class TestLongPdfAttachment:
    """A PDF past the page cap is refused after the quick inspection, with what to do,
    rather than read for the whole upload budget and then killed."""

    @staticmethod
    async def _upload(needs_ocr: bool, page_count: int) -> tuple[HTTPException | None, MagicMock, AsyncMock]:
        from app.api.routes.chatbot import upload_chat_attachments

        processor = MagicMock(
            parse_document=AsyncMock(side_effect=RuntimeError("stop here")),
        )
        render = AsyncMock(side_effect=RuntimeError("stop here"))
        gp = AsyncMock()
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})

        async def submit(fn: object, *_args: object, **_kwargs: object) -> object:
            if getattr(fn, "__name__", "") == "render_all_pages_as_png":
                return await render()
            return needs_ocr, page_count

        with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
            "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
        ), patch("app.api.routes.chatbot.PDFPlumberOpenCVProcessor", return_value=processor), patch(
            "app.api.routes.chatbot.parse_pool.submit", side_effect=submit
        ), pytest.raises(HTTPException) as exc:
            mock_bs_cls.return_value = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("ext", None)))
            await upload_chat_attachments(_pdf_upload_request("report.pdf"), gp, AsyncMock())
        return exc.value, processor, render

    @pytest.mark.asyncio
    @pytest.mark.parametrize("needs_ocr", [False, True], ids=["text", "scanned"])
    async def test_a_pdf_past_the_cap_is_refused_and_never_parsed(self, needs_ocr: bool) -> None:
        from app.api.routes.chatbot import CHAT_PDF_PAGE_CAP

        error, processor, render = await self._upload(needs_ocr, CHAT_PDF_PAGE_CAP + 1)

        assert error.status_code == 400
        assert error.detail == (
            f"report.pdf has {CHAT_PDF_PAGE_CAP + 1} pages, more than the {CHAT_PDF_PAGE_CAP} pages "
            "a PDF can have when attached to a message. Attach a part of it, or split it into smaller files."
        )
        processor.parse_document.assert_not_called()
        render.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_pdf_of_exactly_the_cap_is_still_parsed(self) -> None:
        from app.api.routes.chatbot import CHAT_PDF_PAGE_CAP

        error, processor, _ = await self._upload(False, CHAT_PDF_PAGE_CAP)

        processor.parse_document.assert_awaited_once()
        assert "pages a PDF can have" not in str(error.detail)


@pytest.mark.asyncio
async def test_describing_images_never_runs_past_the_upload_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy drops an upload that stays silent past 60s, so reading the files
    and describing their images share one budget."""
    from app.api.routes.chatbot import upload_chat_attachments
    from app.modules.transformers.transformer import IMAGE_DESCRIPTION_BUDGET_S

    # The route's clock is the loop's: reading the file takes 0.5s of it and nothing else does, so the budget left
    # for describing is exact however fast the runner is.
    loop = asyncio.get_running_loop()
    now = [loop.time()]
    monkeypatch.setattr(loop, "time", lambda: now[0])
    fake_blocks = BlocksContainer(blocks=[], block_groups=[])

    async def read_csv(*_args: object, **_kwargs: object) -> BlocksContainer:
        now[0] += 0.5
        return fake_blocks

    csv_bytes = b"name,amount\nAlice,10\n"
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [_csv_attachment("a.csv", csv_bytes)]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    contexts: list[dict] = []

    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot.SinkOrchestrator") as mock_sink_cls, patch(
        "app.api.routes.chatbot.convert_record_dict_to_record",
        side_effect=lambda _doc: MagicMock(block_containers=fake_blocks),
    ), patch(
        "app.api.routes.chatbot.TransformContext",
        MagicMock(side_effect=lambda **kwargs: contexts.append(kwargs) or MagicMock()),
    ), patch("app.api.routes.chatbot._build_csv_blocks", side_effect=read_csv), patch(
        "app.api.routes.chatbot._CHAT_ATTACHMENT_UPLOAD_BUDGET_S", 2.0
    ):
        mock_bs_cls.return_value = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("ext", None)))
        mock_sink_cls.return_value = AsyncMock()

        await upload_chat_attachments(req, gp, AsyncMock())

    # What is left of the upload's 2s, not the 40s a description may take on its own.
    assert contexts[0]["settings"][IMAGE_DESCRIPTION_BUDGET_S] == pytest.approx(1.5)


def test_the_chat_pdf_page_cap_is_fifty_pages() -> None:
    """The cap bounds a chat upload's parse memory; changing it is a decision."""
    from app.api.routes.chatbot import CHAT_PDF_PAGE_CAP

    assert CHAT_PDF_PAGE_CAP == 50


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "private"), [("cpu", True), ("gpu_small", True), ("cloud", False), (None, False)])
async def test_a_spreadsheet_attachment_is_read_as_its_org_s_ai_mode_reads_it(mode: str | None, private: bool) -> None:
    from app.ai_mode import runtime
    from app.api.routes.chatbot import _private_ai_mode
    from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig

    config = FakeAiConfig(mode)
    runtime._resolvers.pop(id(config), None)
    try:
        assert await _private_ai_mode(config, "org-1") is private  # type: ignore[arg-type]
    finally:
        runtime._resolvers.pop(id(config), None)


@pytest.mark.asyncio
async def test_the_private_flag_reaches_both_spreadsheet_readers() -> None:
    from app.api.routes.chatbot import _build_csv_blocks, _build_excel_blocks
    from app.modules.parsers.csv.csv_parser import CSVParser
    from app.modules.parsers.excel.excel_parser import ExcelParser

    with patch.object(ExcelParser, "load_workbook_from_binary"), \
         patch.object(ExcelParser, "create_blocks_lightweight", new_callable=AsyncMock) as excel, \
         patch.object(CSVParser, "parse_to_blocks_lightweight", new_callable=AsyncMock) as csv:
        await _build_excel_blocks(b"x", "a.xlsx", MagicMock(), private=True)
        await _build_csv_blocks(b"a,b", "a.csv", MagicMock(), "text/csv", private=True)

    assert excel.await_args.kwargs["private"] is True
    assert csv.await_args.kwargs["private"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize(
    ("file_name", "mime", "builder"),
    [("sales.csv", "text/csv", "_build_csv_blocks"),
     ("budget.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "_build_excel_blocks")],
)
async def test_an_uploaded_table_is_read_in_its_org_s_ai_mode(file_name: str, mime: str, builder: str, private: bool) -> None:
    from app.api.routes.chatbot import upload_chat_attachments

    content = b"name,amount\nAlice,10\n"
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": file_name, "mimeType": mime, "size": len(content),
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    fake_blocks = BlocksContainer(blocks=[], block_groups=[])

    with patch("app.api.routes.chatbot.BlobStorage") as mock_bs_cls, \
         patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()), \
         patch("app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock()), \
         patch("app.api.routes.chatbot.convert_record_dict_to_record", return_value=MagicMock(block_containers=fake_blocks)), \
         patch("app.api.routes.chatbot.TransformContext", MagicMock(side_effect=lambda **_: MagicMock())), \
         patch("app.api.routes.chatbot._private_ai_mode", AsyncMock(return_value=private)) as mode, \
         patch(f"app.api.routes.chatbot.{builder}", new_callable=AsyncMock, return_value=fake_blocks) as build:
        mock_bs_cls.return_value = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("ext", None)))
        await upload_chat_attachments(req, gp, AsyncMock())

    assert mode.await_args.args[1] == "org-1"
    assert build.await_args.kwargs == {"private": private}
