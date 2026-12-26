"""The real record handler wired to a spool: its download answers a spool handle of ``BODY``, and ``on_event`` stands for
the pipeline. Shared by the spool lifecycle, parity and shape tests."""
from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

from app.events.events import DedupDecision, EventProcessor
from tests.unit.modules.parsers.real_files.new_type_harness import (
    LOGGER,
    _record,
    _Store,
    processor,
)
from tests.unit.services.messaging.test_record_handler import _make_handler

if TYPE_CHECKING:
    from app.utils import spool as sp

BODY = b"q" * (300 * 1024)


def build(spool_: sp.RecordSpool, on_event: object) -> tuple:
    """The real handler with a download that answers a spool handle, and ``on_event`` standing for the pipeline."""
    store = _Store(_record("pdf", "application/pdf", "Sample.pdf"))
    ep = EventProcessor(LOGGER, processor(store, [], []), store.provider, MagicMock())
    ep.sink_orchestrator = None
    ep.stage_ingress = None
    handler = _make_handler(logger=LOGGER, event_processor=ep)
    handler.event_processor.graph_provider = store.provider
    handles: list[sp.SpoolHandle] = []

    async def download(**_kwargs: object) -> sp.SpoolHandle:
        handle = spool_.open_handle(len(BODY))
        handle.write(BODY)
        handle.close_writer()
        handles.append(handle)
        return handle

    payload = {
        "recordId": "r1", "orgId": "org-1", "virtualRecordId": "vr1", "connectorId": "conn-1",
        "recordName": "Sample.pdf", "extension": "pdf", "mimeType": "application/pdf", "version": 1,
        "signedUrl": "https://example.invalid/f", "is_final_failure": False,
    }
    patches = [
        patch.object(handler, "_download_from_signed_url", side_effect=download),
        patch.object(ep, "on_event", side_effect=on_event),
        patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                     return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)),
    ]
    return handler, payload, handles, patches
