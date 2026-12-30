"""``get_records_by_record_ids(fields=...)`` on PostgreSQL: the whole read restricted to the asked fields and the key, the
same records (another org's and trashed ones left out either way); the same contract as Neo4j and ArangoDB
(``test_record_fields_projection_real_backends.py``). Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

import pytest

from tests.integration.graph_db.record_projection_contract import (
    assert_projection_matches_the_whole_read,
)

from .test_records import bound, code, plain

pytestmark = pytest.mark.integration


async def test_a_projection_is_the_whole_record_cut_to_the_asked_fields(pg_db) -> None:
    p, other = bound(pg_db), bound(pg_db)
    await p.batch_upsert_records([code(p.org, "a"), plain(p.org, "b"), code(p.org, "gone")])  # "b" has no mimeType
    await p.batch_update_nodes([{"id": "gone", "isDeleted": True}], "records")
    await other.batch_upsert_records([code(other.org, "theirs")])
    await assert_projection_matches_the_whole_read(p, ["a", "b", "gone", "theirs"], p.org, expect=2)
