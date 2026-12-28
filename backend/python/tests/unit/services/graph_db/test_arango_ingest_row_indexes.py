"""The provider's start builds the indexes the rows of a custom source are listed with, and says so when one fails."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.arango.ingest_rows import INDEXES

NAMES = {name for *_, name in INDEXES}


@pytest.mark.asyncio
async def test_an_ingest_row_index_that_was_not_built_is_reported() -> None:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = AsyncMock()
    provider.http_client.ensure_persistent_index = AsyncMock(side_effect=lambda *_a, **kw: kw.get("name") not in NAMES)

    await provider._ensure_indexes()

    errors = [str(c) for c in provider.logger.error.call_args_list if "was not created" in str(c)]
    assert len(errors) == len(NAMES), errors
    assert all(any(f" {name} " in e or f"'{name}'" in e for e in errors) for name in NAMES)
