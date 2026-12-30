"""Image chat attachments: the stored file is the upload as it came, and only
the copy in the parsed record, which the model reads, is shrunk."""

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from PIL import Image

from app.api.routes import chatbot
from app.modules.transformers.blob_storage import BlobStorage


def _png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (40, 120, 200)).save(buffer, format="PNG")
    return buffer.getvalue()


def _record_uri(png: bytes) -> str:
    return chatbot._build_image_blocks(png, "image/png").blocks[0].data["uri"]


class TestRecordCopy:
    def test_an_image_over_the_limits_is_shrunk_for_the_record(self) -> None:
        uri = _record_uri(_png(3000, 20))
        assert uri.startswith("data:image/jpeg;base64,")
        record_copy = Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1])))
        assert max(record_copy.size) == 2048

    def test_an_image_within_the_limits_is_kept_byte_for_byte(self) -> None:
        png = _png(100, 80)
        assert _record_uri(png) == "data:image/png;base64," + base64.b64encode(png).decode()


@pytest.mark.asyncio
async def test_an_uploaded_image_is_stored_with_its_own_bytes_name_and_type() -> None:
    png = _png(3000, 20)
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": "wide.png", "mimeType": "image/png", "size": len(png),
        "contentBase64": base64.b64encode(png).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    records = []
    build = chatbot._build_image_blocks

    def _keep_record_copy(content: bytes, mime: str) -> object:
        records.append(build(content, mime))
        return records[-1]

    with patch("app.api.routes.chatbot.BlobStorage") as blob_storage_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock(),
    ), patch("app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock()), patch(
        "app.api.routes.chatbot.convert_record_dict_to_record", side_effect=lambda _doc: MagicMock(),
    ), patch(
        "app.api.routes.chatbot.TransformContext", MagicMock(side_effect=lambda **_: MagicMock()),
    ), patch("app.api.routes.chatbot._build_image_blocks", side_effect=_keep_record_copy):
        blob_storage = AsyncMock()
        blob_storage.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        blob_storage_cls.return_value = blob_storage
        out = await chatbot.upload_chat_attachments(req, gp, AsyncMock())

    saved = blob_storage.save_binary_to_storage.await_args.kwargs
    assert saved["binary_data"] == png
    assert (saved["file_name"], saved["content_type"]) == ("wide.png", "image/png")
    attachment = out["attachments"][0]
    assert (attachment["recordName"], attachment["mimeType"]) == ("wide.png", "image/png")
    assert records[0].blocks[0].data["uri"].startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_a_file_over_the_admins_upload_limit_is_a_413_that_names_the_limit() -> None:
    png = _png(3000, 20)
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": "wide.png", "mimeType": "image/png", "size": len(png),
        "contentBase64": base64.b64encode(png).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"fileUploadMaxSizeBytes": len(png) - 1})

    with patch("app.api.routes.chatbot.BlobStorage") as blob_storage_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock(),
    ):
        blob_storage_cls.return_value = AsyncMock()
        with pytest.raises(HTTPException) as refused:
            await chatbot.upload_chat_attachments(req, gp, config)

    assert refused.value.status_code == 413
    assert refused.value.detail.startswith("wide.png is larger than the ")
    assert "MB upload limit. Make it smaller" in refused.value.detail
    blob_storage_cls.return_value.save_binary_to_storage.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_same_file_uploaded_twice_is_stored_twice_and_looks_for_no_duplicate() -> None:
    png = _png(100, 80)
    gp, stored = AsyncMock(), {}
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    blobs = object.__new__(BlobStorage)
    blobs.logger = MagicMock()
    blobs._build_hierarchical_storage_path = AsyncMock(return_value="path")

    async def store(_org: str, _record: str, vrid: str, record: dict, **_: object) -> str:
        stored[vrid] = record
        return "path"

    blobs._store_record_dict = store

    async def index(ctx: object) -> None:
        await blobs.apply(ctx)

    refs = []
    with patch("app.api.routes.chatbot.BlobStorage") as blob_storage_cls, patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock(),
    ), patch("app.api.routes.chatbot.SinkOrchestrator", return_value=SimpleNamespace(index=index)), patch(
        "app.services.paid_cache.orphan.ensure_record_alive", AsyncMock(),
    ):
        blob_storage_cls.return_value.save_binary_to_storage = AsyncMock(return_value=("ext", None))
        for _ in range(2):
            req = MagicMock()
            req.json = AsyncMock(return_value={"attachments": [{
                "fileName": "same.png", "mimeType": "image/png", "size": len(png), "contentBase64": base64.b64encode(png).decode("ascii"),
            }]})
            req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
            req.app.container = MagicMock()
            refs += (await chatbot.upload_chat_attachments(req, gp, AsyncMock()))["attachments"]

    assert len({r["recordId"] for r in refs}) == 2
    assert sorted(stored) == sorted(r["virtualRecordId"] for r in refs) and len(stored) == 2
    for copy in stored.values():
        assert copy["block_containers"]["blocks"][0]["data"]["uri"] == "data:image/png;base64," + base64.b64encode(png).decode()
        assert "md5_hash" not in copy
    gp.find_duplicate_records.assert_not_awaited()
