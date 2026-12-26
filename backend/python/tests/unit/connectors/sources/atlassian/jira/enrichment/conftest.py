"""Each test starts with nothing known of any connector: no list, no read in progress, no wait before the next."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.atlassian.jira.enrichment import (
    field_discovery,
    field_lists,
    service,
    site_fields,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _nothing_known() -> Iterator[None]:
    kept = (
        field_discovery._discovery_cache, field_discovery._confirmed_at, field_discovery._sign_ins, field_lists._reads, field_lists._next_try,
        field_lists._first_wait, field_lists._replaced, site_fields._site_fields, service._data_sources, service._is_cloud,
    )
    for state in kept:
        state.clear()
    yield
    for state in kept:
        state.clear()
