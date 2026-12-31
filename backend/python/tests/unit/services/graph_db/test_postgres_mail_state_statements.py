"""The statements the PostgreSQL graph provider issues for a mail of generation 2 of the mails rule.

No database: the recorder of ``test_postgres_schema_enforcement`` hands the real statement builders a fake transaction. A mail
is one JSON document on ``graph.nodes``, so the state needs no migration; what is pinned is that its values reach that
document with their JSON types, that nothing is cleared for an absent one, and that a value outside the bounds issues nothing.
"""
from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("app.services.graph_db.postgres.provider")

from app.models.mail_state import MAIL_ATTACHMENT_NAMES_STORED_MAX
from app.schema.node_validator import SchemaValidationError
from tests.unit.services.graph_db.test_postgres_schema_enforcement import (
    Harness,
    assert_nothing_issued,
)

MAILS = "mails"
GEN1 = {"id": "m1", "threadId": "t1", "isParent": False, "fromAddress": "ada@example.com", "toAddresses": ["bo@example.org"]}
STATE = {"isRead": False, "flagStatus": "NONE", "importance": "LOW", "attachmentNames": [], "listId": "announce.example.com",
         "recipientsPartial": False}


@pytest.fixture(autouse=True)
def _strict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GRAPH_SCHEMA_ENFORCEMENT", raising=False)


def _doc_of(stmt: Any) -> dict[str, Any]:  # noqa: ANN401
    (rows,) = [a for a in stmt.json_args() if isinstance(a, list)]
    (row,) = rows
    return row["doc"]


async def test_an_upsert_writes_the_state_with_its_json_types_in_one_insert_and_clears_nothing() -> None:
    h = Harness()
    assert await h.call("batch_upsert_nodes", [{**GEN1, **STATE}], MAILS) is True

    (write,) = h.writes
    assert "pipeshub:graph.batch_upsert_nodes */ INSERT INTO graph.nodes" in write.sql
    assert "batch_upsert_nodes_clear" not in " ".join(s.sql for s in h.stmts), "no state is null, so nothing is cleared"
    assert write.args[:2] == ("org-1", MAILS)
    doc = _doc_of(write)
    assert {k: doc[k] for k in STATE} == STATE
    assert doc["isRead"] is False and doc["recipientsPartial"] is False and doc["attachmentNames"] == [], "known answers are stored as JSON false and [], not as absent"


async def test_a_generation_1_update_merges_into_the_stored_document() -> None:
    h = Harness(existing=("m1",))
    await h.call("update_node", "m1", MAILS, {"subject": "Q3 plan (v2)"})

    (write,) = h.writes
    assert "doc || $4::jsonb" in write.sql, "a merge, so the state another writer stored is kept"
    assert write.args[:3] == ("org-1", MAILS, "m1")


@pytest.mark.parametrize(
    "state",
    [
        {"attachmentNames": [f"f{i}.pdf" for i in range(MAIL_ATTACHMENT_NAMES_STORED_MAX + 1)]},
        {"importance": "URGENT"},
        {"isRead": None},
    ],
    ids=["101st-name", "unknown-importance", "null"],
)
async def test_a_value_outside_the_rule_issues_nothing(state: dict[str, Any]) -> None:
    h = Harness()
    with pytest.raises(SchemaValidationError):
        await h.call("batch_upsert_nodes", [{**GEN1, **state}], MAILS)
    assert_nothing_issued(h)
