"""Runs one matrix sample through the real record handler with the org in cpu mode.

The handler is ``new_type_harness.handler_run`` (real gate, dispatch, parsers and status writes; storage, the
model and the sink stubbed) with the parsers the indexing container builds. ``run`` returns the stored status,
the reason a person sees, the rows or text the sink received, and the wall time.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.config.constants.arangodb import ExtensionTypes
from app.containers.utils.utils import ContainerUtils
from app.core.org_context import for_org
from app.models.blocks import BlocksContainer, GroupType
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

from . import new_type_harness
from .new_type_harness import LOGGER, handler_run
from .samples import all_text, table_rows

TERMINAL = {
    "COMPLETED", "FAILED", "EMPTY", "PASSWORD_PROTECTED", "FILE_TYPE_NOT_SUPPORTED",
    "MANUAL_SYNC", "AUTO_INDEX_OFF", "ENABLE_MULTIMODAL_MODELS", "CONNECTOR_DISABLED", "PARTIAL",
}


async def _full_parsers() -> dict[str, Any]:
    return await ContainerUtils().create_parsers(LOGGER, MagicMock())


async def run(
    ext: str, mime: str | None, content: bytes, *, name: str | None = None, mode: str = "cpu",
    record_fields: dict[str, Any] | None = None, overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = FakeAiConfig(mode, overrides=overrides)
    use_gate(config)
    parsers = await _full_parsers()
    real_processor = new_type_harness.processor

    def processor(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        p = real_processor(*args, **kwargs)
        # the harness's own Excel and Markdown parsers stay; every other type gets the container's
        p.parsers = {**parsers, **{k: v for k, v in p.parsers.items() if k in (ExtensionTypes.XLSX.value, "md")}}
        # a cpu install: AI settings readable, the indexing model a local text-only one, no OCR provider saved
        p.config_service = config
        p._get_llm_for_role = AsyncMock(return_value=(None, {"isMultimodal": False}))
        return p

    real_record = new_type_harness._record

    def record(*args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {**real_record(*args, **kwargs), **(record_fields or {})}

    captured: list[BlocksContainer] = []
    started = time.perf_counter()
    # the org bound as the consumer binds it for each message, so every AI-mode check reads cpu
    with patch.object(new_type_harness, "processor", processor), patch.object(new_type_harness, "_record", record), \
            for_org("org-1", job="file-matrix"):
        record_after, downloaded = await handler_run(ext, mime, content, name=name, captured=captured)
    record = record_after
    seconds = time.perf_counter() - started
    rows = [r for c in captured for r in table_rows(c)]
    tables = [g.data for c in captured for g in c.block_groups if g.type == GroupType.TABLE and isinstance(g.data, dict)]
    return {
        "status": record.get("indexingStatus"),
        "reason": record.get("reason") or "",
        "downloaded": downloaded,
        "rows": rows,
        "headers": [t.get("column_headers") for t in tables],
        "text": "\n".join(all_text(c) for c in captured),
        "blocks": sum(len(c.blocks) for c in captured),
        "seconds": round(seconds, 2),
        "record": record_after,
    }
