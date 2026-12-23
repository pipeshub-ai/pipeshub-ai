"""When every attempt to read a project's versions fails, the one line keeps the source's answer: the shared retry's
give-up is only DEBUG now."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.connectors.sources.atlassian.jira_data_center import connector as jira_dc
from app.utils.logger import log_record_fields
from tests.support.log_capture import logged_line


@pytest.mark.asyncio
async def test_a_failed_versions_read_logs_the_status_and_detail_once(caplog) -> None:
    logger = logging.getLogger("test.jira_dc.versions")
    caplog.set_level(logging.DEBUG, logger=logger.name)
    request = httpx.Request("GET", "https://jira.example/rest/api/2/project/P/versions")
    gave_up = httpx.HTTPStatusError(
        "[versions of P] HTTP 500 after 3 attempts - Internal error in the version service",
        request=request, response=httpx.Response(500, request=request),
    )
    me = SimpleNamespace(logger=logger, _get_fresh_datasource=AsyncMock())
    project = MagicMock(short_name="P", external_group_id="10000")

    with patch.object(jira_dc, "call_with_retry", AsyncMock(side_effect=gave_up)):
        assert await jira_dc.JiraDataCenterConnector._read_project_versions(me, project) is None

    assert [r.getMessage() for r in caplog.records].count("jira.project_versions_failed") == 1
    fields = log_record_fields(logged_line(caplog.records, logging.WARNING, "jira.project_versions_failed"))
    assert "HTTP 500" in fields["error_message"] and "version service" in fields["error_message"]
    assert fields["project"] == "P"
