"""Run one chat-attachment upload through the real route in a fresh process, and report what it loaded.

``python -m tests.support.chat_upload_probe <file> <mime>`` prints one JSON line: the parse mode the route answered,
the heavy parsing libraries now in this process's ``sys.modules``, this process's id and the ids of the parse worker
processes the upload started. Only the stores are stand-ins; the parse pool, its workers and every parser are real.

A fresh process because ``sys.modules`` only ever grows: in a test process something else may already have imported
the library being checked for.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

HEAVY = ("docling", "docling_core", "torch", "transformers", "pptx", "docx")


async def _upload(content: bytes, name: str, mime: str) -> str:
    from app.api.routes.chatbot import upload_chat_attachments

    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": name, "mimeType": mime, "size": len(content),
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    with patch("app.api.routes.chatbot.BlobStorage", return_value=AsyncMock(
        save_binary_to_storage=AsyncMock(return_value=("doc-1", None)),
    )), patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()), patch(
        "app.api.routes.chatbot.SinkOrchestrator", return_value=AsyncMock(),
    ), patch("app.api.routes.chatbot.convert_record_dict_to_record", return_value=MagicMock()), patch(
        "app.api.routes.chatbot.TransformContext", MagicMock(),
    ), patch("app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock):
        out = await upload_chat_attachments(req, graph, AsyncMock())
    return out["attachments"][0]["parseMode"]


def main(path: str, mime: str) -> None:
    from app.modules.parsers import parse_pool

    started: list[int] = []
    spawn = parse_pool._Worker.__init__

    def recording(self: object, *args: object, **kwargs: object) -> None:
        spawn(self, *args, **kwargs)  # type: ignore[arg-type]
        started.append(self.process.pid)  # type: ignore[attr-defined]

    parse_pool._Worker.__init__ = recording  # type: ignore[method-assign]
    parse_pool.set_resource_governor(MagicMock(ceilings=SimpleNamespace(heavy=2)))
    try:
        mode = asyncio.run(_upload(Path(path).read_bytes(), Path(path).name, mime))
    finally:
        parse_pool.shutdown_parse_pool()
    print(json.dumps({
        "parse_mode": mode,
        "loaded": sorted(name for name in HEAVY if name in sys.modules),
        "pid": os.getpid(),
        "workers": started,
    }))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
