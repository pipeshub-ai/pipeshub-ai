"""PostgreSQL's owed-copy due page is a vetted read of at most 1,000 rows: a larger page is refused, never silently cut short."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import for_org
from app.modules.pipeline.followers import SWEEP_PAGE
from app.services.graph_db.postgres.sync_state import OWED_DUE_PAGE_MAX, SyncStateMixin


def _provider() -> MagicMock:
    provider = MagicMock()
    provider._owed = SyncStateMixin._owed
    provider._q = AsyncMock(return_value=[])
    return provider


@pytest.mark.asyncio
async def test_a_page_over_the_functions_limit_is_refused() -> None:
    provider = _provider()
    with for_org("org-1", job="t"), pytest.raises(ValueError, match="1000"):
        await SyncStateMixin.owed_copies_due(provider, "org-1", "classify", 5, None, OWED_DUE_PAGE_MAX + 1)
    provider._q.assert_not_awaited()
    with for_org("org-1", job="t"):
        assert await SyncStateMixin.owed_copies_due(provider, "org-1", "classify", 5, None, OWED_DUE_PAGE_MAX) == []
    provider._q.assert_awaited_once()


def test_the_sweep_page_fits_the_function() -> None:
    assert SWEEP_PAGE <= OWED_DUE_PAGE_MAX
