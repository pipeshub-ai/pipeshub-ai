"""A model outage under the processor's catch-all is retried: the record goes back in line, and only after its last attempt
is it FAILED, with its queued duplicates tried rather than failed with it (they have the same bytes, not a bad file)."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.services.llm_gateway.gateway import ProviderUnavailableError
from tests.support.raised import raised_from
from tests.unit.services.messaging.test_record_handler import _make_handler
from tests.unit.services.messaging.test_record_handler_docling_outage import (
    _record_meeting,
)
from tests.unit.services.messaging.test_record_handler_password import _run


def _wrapped_outage() -> DocumentProcessingError:
    outage = ProviderUnavailableError("p could not serve the call: TimeoutError", provider="p")
    return raised_from(DocumentProcessingError("Failed to process document"), outage)


@pytest.mark.parametrize("final", [False, True])
@pytest.mark.asyncio
async def test_a_wrapped_model_outage_is_retried_and_does_not_fail_the_duplicates(final: bool) -> None:
    handler = _make_handler()
    record = _record_meeting(handler, _wrapped_outage())

    with patch.object(handler, "_propagate_primary_failure_to_queued_duplicates", new_callable=AsyncMock) as fail_all, \
            patch.object(handler, "_trigger_next_queued_duplicate", new_callable=AsyncMock) as try_next:
        await _run(handler, final=final)

    fail_all.assert_not_awaited()
    if final:
        assert record["indexingStatus"] == ProgressStatus.FAILED.value
        try_next.assert_awaited_once()
    else:
        assert record["indexingStatus"] == ProgressStatus.QUEUED.value
        try_next.assert_not_awaited()
