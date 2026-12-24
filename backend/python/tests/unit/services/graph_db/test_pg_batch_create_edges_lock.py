"""PostgreSQL ``batch_create_edges``: the grant-lock part is sent only when there are grants to lock.

With empty lock arrays the locking statement prunes no partition of ``graph.nodes``, and it took 5-7 ms to plan per call (0.1 ms for the
plain insert) for a lock part that locks nothing; in a 15k-record sync that was 212 s of planning.
"""
import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.postgres import core
from app.services.graph_db.postgres.core import CoreMixin


class _Tx:
    def __init__(self) -> None:
        self.sql: list[str] = []
        self.args: list[tuple] = []

    async def execute(self, sql: str, *args: object) -> str:
        self.sql.append(sql)
        self.args.append(args)
        return "INSERT 0 1"

    async def fetch(self, sql: str, *args: object) -> list:
        self.sql.append(sql)
        return []


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> tuple[CoreMixin, _Tx]:
    tx = _Tx()
    s = CoreMixin.__new__(CoreMixin)

    async def run(fn, transaction, **_: object):  # noqa: ANN202
        return await fn(tx)

    s._q = run
    monkeypatch.setattr(core, "current_org_id", lambda: "org-1")
    return s, tx


def _grant() -> dict:
    return {"from_id": "u1", "from_collection": CollectionNames.USERS.value, "to_id": "r1",
            "to_collection": CollectionNames.RECORDS.value, "type": "USER", "role": "READER", "createdAtTimestamp": 1}


async def test_no_lock_grants_writes_the_plain_insert(store) -> None:
    s, tx = store
    await s.batch_create_edges([_grant()], CollectionNames.PERMISSION.value)
    insert = tx.sql[-1]
    assert "pipeshub:graph.batch_create_edges_unlocked" in insert and "pg_advisory" not in insert
    assert tx.args[-1][:2] == ("org-1", CollectionNames.PERMISSION.value) and len(tx.args[-1]) == 3


async def test_lock_grants_still_take_the_app_locks(store) -> None:
    s, tx = store
    await s.batch_create_edges([_grant()], CollectionNames.PERMISSION.value, lock_grants=[("users", "u1", "records", "r1")])
    insert = tx.sql[-1]
    assert "pipeshub:graph.batch_create_edges */" in insert and "pg_advisory_xact_lock_shared" in insert
    assert tx.args[-1][3:] == (["records"], ["r1"])
