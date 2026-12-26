"""While one person's deck is being read, everyone else's uploads and requests still finish.

Real parse workers, the shared pool one lane wide as on a small host. The deck is held in its worker until the test
lets it go; in that time a PDF upload through the same route, and a request that only needs the event loop, both
finish.
"""
from __future__ import annotations

import asyncio
import base64
import time
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.parsers import parse_pool
from tests.support import presentation_decks as decks
from tests.support.pdf_samples import text_pdf
from tests.support.presentation_worker_jobs import RELEASE_ENV, held_deck

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.timeout(180)

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


@pytest.fixture
def small_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    release = tmp_path / f"release-{uuid.uuid4().hex}"
    monkeypatch.setenv(RELEASE_ENV, str(release))
    monkeypatch.setenv(parse_pool.WORKERS_ENV, "1")
    monkeypatch.delenv("PARSE_LANES", raising=False)
    monkeypatch.delenv("PARSE_ADMISSION", raising=False)
    parse_pool.set_resource_governor(MagicMock(ceilings=SimpleNamespace(heavy=2)))
    try:
        yield release
    finally:
        release.touch()
        parse_pool.shutdown_parse_pool()
        parse_pool.set_resource_governor(None)


def _request(name: str, mime: str, content: bytes, user: str) -> MagicMock:
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": name, "mimeType": mime, "size": len(content),
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": user, "isServiceAccount": False}
    req.app.container = MagicMock()
    return req


async def _upload(req: MagicMock) -> dict[str, Any]:
    from app.api.routes.chatbot import upload_chat_attachments

    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    return await upload_chat_attachments(req, graph, AsyncMock())


@pytest.mark.asyncio
async def test_a_pdf_upload_and_the_event_loop_are_not_held_up_while_a_deck_is_read(small_host: Path) -> None:
    with patch("app.api.routes.chatbot.BlobStorage", return_value=AsyncMock(
        save_binary_to_storage=AsyncMock(return_value=("doc", None)),
    )), patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()), patch(
        "app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock(),
    ), patch("app.api.routes.chatbot.convert_record_dict_to_record", return_value=MagicMock()), patch(
        "app.api.routes.chatbot.TransformContext", MagicMock(),
    ), patch("app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock), patch(
        "app.services.chat_attachments.presentations.presentation_to_blocks", held_deck,
    ):
        deck = asyncio.create_task(_upload(_request("deck.pptx", PPTX, decks.text_deck(3), "user-1")))
        await asyncio.sleep(1.0)  # the deck is in its worker by now, held

        ticks = 0
        started = time.monotonic()

        async def stub_route() -> float:
            nonlocal ticks
            for _ in range(20):
                await asyncio.sleep(0.01)
                ticks += 1
            return time.monotonic() - started

        pdf = await asyncio.wait_for(_upload(_request("report.pdf", "application/pdf", text_pdf(2), "user-2")), 120)
        stub_seconds = await asyncio.wait_for(stub_route(), 10)

        assert not deck.done()
        assert pdf["attachments"][0]["parseMode"] == "pdfplumber"
        assert ticks == 20
        assert stub_seconds < 60

        small_host.touch()
        out = await asyncio.wait_for(deck, 60)

    assert out["attachments"][0]["parseMode"] == "presentation"
