"""Agent tools log a query's length, never its text: the agent writes it from what a person asked."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from tests.support.log_capture import assert_not_logged
from tests.unit.agents.actions.test_salesforce_toolset import (
    _build_salesforce,
    _success_response,
)

if TYPE_CHECKING:
    import pytest

_WORD = "zqxpayrolldispute"


async def test_salesforce_logs_neither_a_soql_query_nor_a_search_filter(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    sf = _build_salesforce()
    sf.client.soql_query = AsyncMock(return_value=_success_response({"totalSize": 0, "records": []}))

    await sf.soql_query(query=f"SELECT Id FROM Account WHERE Name = '{_WORD}'")
    await sf.search_accounts(name=_WORD)

    assert sf.client.soql_query.await_count == 2  # the query still goes to Salesforce
    assert_not_logged(caplog.records, _WORD)
