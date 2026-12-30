"""A record kept through full syncs without a licence is read by its connector's creator alone, on PostgreSQL.
(Neo4j and ArangoDB: ``graph_db/test_full_sync_unlink_real_backends.py``.)"""
from __future__ import annotations

import pytest

from tests.integration.graph_db.test_full_sync_unlink_real_backends import (
    _cleanup,
    _seed,
    check_a_record_kept_while_unlicensed_is_its_creators_alone,
)

from .pg_support import copy_kg_of_org
from .test_access import _org

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_a_record_kept_while_unlicensed_is_its_creators_alone(pg_provider, pg_db, org_ctx) -> None:
    org = _org()
    with org_ctx(org):
        sync = await _seed(pg_provider, org)
        try:
            await check_a_record_kept_while_unlicensed_is_its_creators_alone(sync, lambda: copy_kg_of_org(pg_db, org))
        finally:
            await _cleanup(sync)
