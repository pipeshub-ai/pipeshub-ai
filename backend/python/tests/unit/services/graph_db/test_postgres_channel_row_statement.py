"""The PostgreSQL record query row reads the kind and sharing of the record's channel, its root record group, by key and in
its own org: a statement-shape check the mocked provider tests cannot make."""
from __future__ import annotations

from tests.unit.services.graph_db.record_query_statements import sent_statements


def _rows_statements() -> list[str]:
    found = [" ".join(sql.split()) for sql, tag in sent_statements().items() if tag == "graph.get_record_query_rows"]
    assert found
    return found


def test_every_row_read_takes_the_channel_of_the_record_by_its_root_group_key() -> None:
    for sql in _rows_statements():
        assert "(SELECT r.doc->>'rootRecordGroupId' AS id OFFSET 0) k" in sql, sql
        assert "sn.org_id = $1 AND sn.coll = (SELECT 'recordGroups'::text) AND sn.id = k.id" in sql, sql
        assert "'channelType', g.doc->'channelType'" in sql and "'channelSharing', g.doc->'channelSharing'" in sql
        assert "'pinnedMessages', g.doc->'pinnedMessages'" in sql and "'pinsReadAt', g.doc->'pinsReadAt'" in sql
        assert ") AS channel" in sql
