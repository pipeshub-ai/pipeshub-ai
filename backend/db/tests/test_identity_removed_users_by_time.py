"""identity_0013: removed members are found by organisation and change time through a partial index that holds removed rows only."""
from .test_integration import connect


def test_the_partial_index_exists_and_covers_removed_rows_only(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        row = c.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = 'identity' AND indexname = 'users_removed_by_time'").fetchone()
        assert row is not None
        definition = row[0]
        assert "(org_id, updated_at)" in definition
        assert "WHERE is_deleted" in definition
