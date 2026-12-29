"""The provider's start builds the indexes the rows of a custom source are listed with, and says so when one fails."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.arango.ingest_rows import INDEXES
from tests.support.log_capture import logged_line

NAMES = {name for *_, name in INDEXES}


@pytest.mark.asyncio
async def test_an_ingest_row_index_that_was_not_built_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    provider = ArangoHTTPProvider(logging.getLogger("tests.arango_ingest_row_indexes"), MagicMock())
    provider.http_client = AsyncMock()
    provider.http_client.ensure_persistent_index = AsyncMock(side_effect=lambda *_a, **kw: kw.get("name") not in NAMES)

    await provider._ensure_indexes()

    errors = [r for r in caplog.records if r.levelno == logging.ERROR and "was not created" in r.getMessage()]
    assert len(errors) == len(NAMES), [r.getMessage() for r in errors]
    for name in NAMES:
        logged_line(errors, logging.ERROR, f"{name} ")
