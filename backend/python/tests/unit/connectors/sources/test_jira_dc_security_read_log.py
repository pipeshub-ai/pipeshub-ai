"""An issue security read that keeps getting 429 or 5xx says so once, with what it read and the status, and no body:
the shared retry's give-up is only DEBUG now."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.ee.permission_sync import jira_data_center
from tests.support.log_capture import assert_text_free, logged_line

SENTINEL = "Restricted-Level-Payroll-Only"


@pytest.mark.asyncio
async def test_a_security_read_that_gives_up_is_one_warning_with_the_status(caplog) -> None:
    logger = logging.getLogger("test.jira_dc.security_read")
    caplog.set_level(logging.DEBUG, logger=logger.name)
    request = httpx.Request("GET", "https://jira.example/rest/api/2/project/P/issuesecuritylevelscheme")
    gave_up = httpx.HTTPStatusError(
        f"HTTP 503 after 3 attempts - {SENTINEL}", request=request,
        response=httpx.Response(503, request=request, text=SENTINEL),
    )
    me = SimpleNamespace(logger=logger, _get_fresh_datasource=AsyncMock())

    with patch.object(jira_data_center, "call_with_retry", AsyncMock(side_effect=gave_up)):
        status, body = await jira_data_center.JiraDataCenterPermissionsMixin._security_read(
            me, AsyncMock(), "the issue security scheme of P",
        )

    assert (status, body) == (503, None)
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
    logged_line(caplog.records, logging.WARNING, "the issue security scheme of P", "503")
    assert_text_free(caplog.records, SENTINEL)
