"""Tx.savepoint(discard=True): in a read-only unit the rollback of a block that ended well is owed to the next statement, never sent
when the unit ends first; anywhere else, and after an error, it is sent at once."""
from __future__ import annotations

import contextlib
import re

import asyncpg
import pytest

from app.core.db import DbConfig, DbTimeout, KernelDB, UowUsageError
from app.core.db.uow import Tx


class _Con:
    def __init__(self, fail_on: str | None = None) -> None:
        self.sent: list[str] = []
        self.fail_on = fail_on

    async def _do(self, sql: str) -> str:
        self.sent.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise asyncpg.QueryCanceledError("statement timeout")
        return "OK"

    async def execute(self, sql: str, *args: object) -> str:
        return await self._do(sql)

    async def fetch(self, sql: str, *args: object) -> list:
        await self._do(sql)
        return []

    def is_in_transaction(self) -> bool:
        return True


def _tx(*, read_only: bool, fail_on: str | None = None) -> tuple[Tx, _Con]:
    con = _Con(fail_on)
    tx = Tx(con, KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db")), klass="read", idempotent=True, request_id="r")  # type: ignore[arg-type]
    tx.read_only = read_only
    return tx, con


def _plain(sent: list[str]) -> list[str]:
    return [re.sub(r"/\*.*?\*/ ", "", s) for s in sent]


@pytest.mark.asyncio
async def test_read_only_block_owes_its_rollback_and_the_unit_end_drops_it() -> None:
    tx, con = _tx(read_only=True)
    async with tx.savepoint("kg_read", discard=True):
        await tx.fetch("SELECT 1")
    assert _plain(con.sent) == ["SAVEPOINT kg_read", "SELECT 1"]
    assert tx.owed is not None and tx.owed[0].endswith("ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read")


@pytest.mark.asyncio
async def test_owed_rollback_goes_before_the_next_statement_or_in_the_next_savepoint() -> None:
    tx, con = _tx(read_only=True)
    async with tx.savepoint("kg_read", discard=True):
        await tx.fetch("SELECT 1")
    async with tx.savepoint("kg_read", discard=True):
        await tx.fetch("SELECT 2")
    await tx.fetch("SELECT 3")
    assert _plain(con.sent) == [
        "SAVEPOINT kg_read", "SELECT 1",
        "ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read; SAVEPOINT kg_read", "SELECT 2",
        "ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read", "SELECT 3",
    ]
    assert tx.owed is None


@pytest.mark.asyncio
async def test_a_write_unit_rolls_back_at_once() -> None:
    tx, con = _tx(read_only=False)
    async with tx.savepoint("kg_read", discard=True):
        await tx.fetch("SELECT 1")
    assert _plain(con.sent)[-1] == "ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read"
    assert tx.owed is None


@pytest.mark.asyncio
async def test_nested_blocks_roll_back_innermost_first() -> None:
    tx, con = _tx(read_only=True)
    async with tx.savepoint("kg_read", discard=True):
        async with tx.savepoint("kg_read", discard=True):
            await tx.fetch("SELECT 1")
    assert tx.owed is not None
    assert _plain([tx.owed[0]])[0] == ("ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read; "
                                             "ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read")


@pytest.mark.asyncio
async def test_an_error_after_a_nested_block_sends_its_rollback_first() -> None:
    tx, con = _tx(read_only=True)
    with pytest.raises(ValueError, match="body"):
        async with tx.savepoint("kg_read", discard=True):
            async with tx.savepoint("kg_read", discard=True):
                await tx.fetch("SELECT 1")
            raise ValueError("the body's own failure")
    assert _plain(con.sent)[-1] == ("ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read; "
                                    "ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read")
    assert tx.owed is None and not tx.failed


@pytest.mark.asyncio
async def test_settings_owed_at_an_error_are_not_sent_into_the_aborted_transaction() -> None:
    tx, con = _tx(read_only=True)
    with pytest.raises(ValueError, match="body"):
        async with tx.savepoint("kg_read", discard=True):
            tx.owed = ("SELECT set_config('enable_seqscan', 'on', true)", ())
            raise ValueError("the body's own failure")
    assert _plain(con.sent)[-1] == "ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read"
    assert tx.owed is None


@pytest.mark.asyncio
async def test_a_swallowed_error_in_a_discarded_block_is_rolled_back_and_recovers_the_unit() -> None:
    tx, con = _tx(read_only=True, fail_on="SELECT boom")
    async with tx.savepoint("kg_read", discard=True):
        with contextlib.suppress(Exception):     # the body's own fallback
            await tx.fetch("SELECT boom")
    assert _plain(con.sent)[-1] == "ROLLBACK TO SAVEPOINT kg_read; RELEASE SAVEPOINT kg_read"
    assert not tx.failed and tx.owed is None


@pytest.mark.asyncio
@pytest.mark.parametrize("owed", ["a rollback", "settings"])
async def test_a_refused_prelude_leaves_what_is_owed_for_the_next_statement(owed: str) -> None:
    tx, con = _tx(read_only=True)
    if owed == "settings":
        tx.owed = ("SET LOCAL enable_seqscan TO DEFAULT", ())
    else:
        async with tx.savepoint("kg_read", discard=True):
            await tx.fetch("SELECT 1")
    before = tx.owed
    with pytest.raises(UowUsageError):
        async with tx.savepoint("kg_read", prelude="COMMIT", discard=True):
            pytest.fail("the block must not start")
    assert tx.owed == before and not tx.failed
    await tx.fetch("SELECT 2")
    assert con.sent[-2:] == [before[0], "SELECT 2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sent_with", ["a statement", "a savepoint", "a savepoint and its prelude"])
async def test_a_rollback_that_failed_puts_no_limit_back(sent_with: str) -> None:
    tx, con = _tx(read_only=True, fail_on="ROLLBACK TO")
    tx.statement_limit_ms = 5_000
    async with tx.savepoint("s1", discard=True):
        await tx.fetch("SELECT set_config('statement_timeout', '20s', true)")
    with pytest.raises(DbTimeout):
        if sent_with == "a statement":
            await tx.fetch("SELECT 2")
        else:
            async with tx.savepoint("s2", prelude="SELECT 2" if "prelude" in sent_with else None, discard=True):
                pytest.fail("the block must not start")
    assert tx.failed and tx.statement_limit_ms is None
