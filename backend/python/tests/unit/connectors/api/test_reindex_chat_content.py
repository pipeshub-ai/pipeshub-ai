"""A chat attachment or agent artifact is never indexed, so asking to reindex one is refused with a 400 that says so.

Before, the graph provider answered "Knowledge base context not found for record ...", which named a cause the
caller cannot act on. A caller who may not read the record still gets the provider's answer, so the refusal does
not tell them the record exists.
"""

import logging
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api import router
from app.connectors.api.router import reindex_record_group, reindex_single_record
from tests.support.log_capture import assert_not_logged
from tests.unit.connectors.api.test_router_gaps import _mock_request

_ROUTER = "app.connectors.api.router"

ARTIFACT = {"_key": "art-1", "orgId": "org-1", "recordType": "ARTIFACT", "connectorName": "CODING_SANDBOX",
            "connectorId": "coding_sandbox_org-1", "origin": "UPLOAD"}
ATTACHMENT = {"_key": "att-1", "orgId": "org-1", "recordType": "FILE", "connectorName": "ATTACHMENTS",
              "connectorId": "attachments_org-1", "origin": "UPLOAD"}
NO_KB = {"success": False, "code": 404, "reason": "Knowledge base context not found for record art-1"}


def _graph(doc: dict) -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value=doc)
    gp.reindex_single_record = AsyncMock(return_value=NO_KB)
    return gp


@pytest.mark.asyncio
@pytest.mark.parametrize("doc", [ARTIFACT, ATTACHMENT], ids=["artifact", "attachment"])
async def test_a_readable_chat_file_is_refused_with_a_clear_400(doc: dict) -> None:
    gp, kafka = _graph(doc), AsyncMock()
    with patch(f"{_ROUTER}.can_read_record", new=AsyncMock(return_value=True)), \
         pytest.raises(HTTPException) as raised:
        await reindex_single_record(doc["_key"], _mock_request(), graph_provider=gp, kafka_service=kafka)

    assert raised.value.status_code == 400
    assert "not indexed" in raised.value.detail
    gp.update_indexing_status_for_record_ids.assert_not_awaited()
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refusal_for_another_reason_is_passed_on_without_reading_the_record() -> None:
    gp, kafka = _graph(ARTIFACT), AsyncMock()
    gp.reindex_single_record = AsyncMock(return_value={"success": False, "code": 403, "reason": "no"})
    with pytest.raises(HTTPException) as raised:
        await reindex_single_record("art-1", _mock_request(), graph_provider=gp, kafka_service=kafka)

    assert raised.value.status_code == 403
    gp.get_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_chat_file_the_caller_cannot_read_gets_the_providers_answer() -> None:
    gp, kafka = _graph(ARTIFACT), AsyncMock()
    with patch(f"{_ROUTER}.can_read_record", new=AsyncMock(return_value=False)), \
         pytest.raises(HTTPException) as raised:
        await reindex_single_record("art-1", _mock_request(), graph_provider=gp, kafka_service=kafka)

    assert raised.value.status_code == 404
    gp.reindex_single_record.assert_awaited_once()
    kafka.publish_event.assert_not_awaited()


# A refused or failed reindex is logged once, by the request line (INFO for a 4xx, ERROR for a 5xx: docs/logging.md,
# "An exception is logged once, here"); the route raises and writes no failure line of its own, at any level or wording.
# Its only line is the one it writes before the provider answers. The route's lines are those of the request's logger
# (``_mock_request``'s, "test") and any the router module writes on another one; the capture also holds what the rest
# of the process logs meanwhile, such as asyncio's "Unclosed client session" for a session an earlier test left.
def _route_failure_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for r in caplog.records if r.levelno >= logging.INFO
            and (r.name == "test" or r.pathname == router.__file__)
            and not (m := r.getMessage()).startswith("🔄 Attempting to reindex")]


@pytest.mark.asyncio
async def test_a_refused_chat_file_is_raised_without_an_error_line(caplog) -> None:
    gp, kafka = _graph(ATTACHMENT), AsyncMock()
    caplog.set_level(logging.INFO, logger="test")
    with patch(f"{_ROUTER}.can_read_record", new=AsyncMock(return_value=True)), pytest.raises(HTTPException) as raised:
        await reindex_single_record("att-1", _mock_request(), graph_provider=gp, kafka_service=kafka)

    assert raised.value.status_code == 400 and "not indexed" in raised.value.detail
    assert _route_failure_lines(caplog) == []
    assert_not_logged(caplog.records, "Record not found", "Knowledge base context not found")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [403, 404])
async def test_a_reindex_the_provider_refuses_is_raised_without_an_error_line(caplog, code: int) -> None:
    gp, kafka = _graph(ARTIFACT), AsyncMock()
    gp.reindex_single_record = AsyncMock(return_value={"success": False, "code": code, "reason": "Record not found: art-1"})
    caplog.set_level(logging.INFO, logger="test")
    with patch(f"{_ROUTER}.can_read_record", new=AsyncMock(return_value=False)), pytest.raises(HTTPException) as raised:
        await reindex_single_record("art-1", _mock_request(), graph_provider=gp, kafka_service=kafka)

    assert raised.value.status_code == code
    assert _route_failure_lines(caplog) == []
    assert_not_logged(caplog.records, "Record not found")


@pytest.mark.asyncio
async def test_a_reindex_that_fails_in_the_provider_is_raised_as_a_500_for_the_request_line_to_log(caplog) -> None:
    gp, kafka = _graph(ARTIFACT), AsyncMock()
    gp.reindex_single_record = AsyncMock(return_value={"success": False, "code": 500, "reason": "graph down"})
    caplog.set_level(logging.INFO, logger="test")
    with pytest.raises(HTTPException) as raised:
        await reindex_single_record("art-1", _mock_request(), graph_provider=gp, kafka_service=kafka)

    assert raised.value.status_code == 500
    assert _route_failure_lines(caplog) == []


@pytest.mark.asyncio
async def test_a_record_group_reindex_the_provider_refuses_is_raised_without_an_error_line(caplog) -> None:
    gp, kafka = AsyncMock(), AsyncMock()
    gp.reindex_record_group_records = AsyncMock(return_value={"success": False, "code": 404, "reason": "Record group not found"})
    caplog.set_level(logging.INFO, logger="test")
    with pytest.raises(HTTPException) as raised:
        await reindex_record_group("rg-1", _mock_request(), graph_provider=gp, kafka_service=kafka)

    assert raised.value.status_code == 404
    assert _route_failure_lines(caplog) == []
    assert_not_logged(caplog.records, "Record group not found")
