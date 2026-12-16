"""A fake PostgreSQL for the boot resume claim's own statements (``pipeshub:resume.*``), for the model tests.

The real ``PgResumeClaimStore`` runs over it unchanged: it implements the store's ``_PgDb`` interface (``tx``) and answers each
tagged statement with the semantics the real one has on ``platform.kv_entries``. What it models:

* one clock (``World.store_now``), moved by a skew and steps, the only time any statement reads (``clock_timestamp()``);
* a round trip per statement, per BEGIN and per COMMIT, in loop time (virtual or real);
* transactions that roll back: a transaction that ends in an error or a cancel undoes its writes; a cancel that lands during the
  reply to a COMMIT leaves the writes (committed, reply lost);
* the connector's advisory lock (one holder at a time, waiters queue);
* an outage: every call fails at once (a refused connection) or hangs (a blackhole) while the store is down for this pod.
"""
from __future__ import annotations

import asyncio
import contextlib
import re
from typing import Any

EPOCH = 1_000_000.0  # virtual epoch offset, so stamps in ms are positive

_TAG = re.compile(r"pipeshub:resume\.(\w+)")


class StoreDown(ConnectionError):
    """What the runtime maps a refused or reset connection to."""


class FakeRows(list):
    pass


class FakePg:
    """The server: rows of ``kv_entries`` (key -> [value, expires_at, updated_at], in store seconds)."""

    def __init__(self, reply: float = 0.05) -> None:
        self.reply = reply
        self.rows: dict[str, list] = {}
        self.skew = 0.0
        self.down = False
        self.blackhole = False
        self.down_for: set[int] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self.statements = 0
        self.lose_redeem_replies = 0  # the next N successful redeems commit and their reply is lost

    def now(self) -> float:
        return asyncio.get_running_loop().time() + self.skew

    def now_ms(self) -> int:
        return int((EPOCH + self.now()) * 1000)

    def lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    def live(self, key: str) -> list | None:
        r = self.rows.get(key)
        return r if r is not None and r[1] > self.now() else None

    def client(self, pod: int = 0) -> FakePgClient:
        return FakePgClient(self, pod)


class FakePgClient:
    """One pod's connection to the server (what ``_PgDb`` is to the store)."""

    def __init__(self, server: FakePg, pod: int) -> None:
        self.server, self.pod = server, pod
        self.rt = None
        self.gate = None  # a coroutine function: holds every call of a pod that is paused
        self.dead = False  # the pod crashed: its connection is gone, nothing it still runs can reach the server

    async def close(self) -> None:
        return None

    async def _refuse_if_down(self) -> None:
        s = self.server
        if self.gate is not None:
            await self.gate()
        if self.dead:
            raise StoreDown("the pod is gone")
        if s.down or self.pod in s.down_for:
            if s.blackhole:
                await asyncio.sleep(3600)
            await asyncio.sleep(0.01)
            raise StoreDown("connection refused")

    @contextlib.asynccontextmanager
    async def tx(self, lock: str | None = None, lock_timeout_ms: int | None = None) -> Any:  # noqa: ANN401
        s = self.server
        await self._refuse_if_down()
        await asyncio.sleep(s.reply)  # BEGIN
        mutex = None
        if lock is not None:
            await asyncio.sleep(2 * s.reply)  # set lock_timeout, advisory lock
            mutex = s.lock(lock)
            try:
                await asyncio.wait_for(mutex.acquire(), (lock_timeout_ms or 3_600_000) / 1000)
            except TimeoutError:
                from app.core.db.errors import LockTimeout

                mutex = None
                raise LockTimeout("lock_timeout") from None
        tx = FakeTx(self)
        self.last_tx = tx
        try:
            await self._refuse_if_down()
            yield tx
            await self._refuse_if_down()
        except BaseException:
            tx.rollback()
            raise
        finally:
            if mutex is not None:
                mutex.release()
        await asyncio.sleep(s.reply)  # COMMIT and its reply: a cancel here leaves the writes (committed, reply lost)
        if tx.lose_reply:
            raise StoreDown("the reply was lost")


class FakeTx:
    def __init__(self, client: FakePgClient) -> None:
        self.c = client
        self.s = client.server
        self._undo: list[tuple[str, list | None]] = []
        self.lose_reply = False

    def rollback(self) -> None:
        for key, old in reversed(self._undo):
            if old is None:
                self.s.rows.pop(key, None)
            else:
                self.s.rows[key] = old
        self._undo.clear()

    def _set(self, key: str, value: str, secs: float, touch_only: bool = False) -> None:
        old = self.s.rows.get(key)
        self._undo.append((key, list(old) if old is not None else None))
        now = self.s.now()
        if touch_only and old is not None:
            self.s.rows[key] = [old[0], old[1], now]
        else:
            self.s.rows[key] = [value, now + secs, now]

    def _drop(self, key: str) -> None:
        old = self.s.rows.get(key)
        if old is not None:
            self._undo.append((key, list(old)))
            del self.s.rows[key]

    async def _stmt(self, sql: str) -> str:
        await self.c._refuse_if_down()
        await asyncio.sleep(self.s.reply)
        self.s.statements += 1
        m = _TAG.search(sql)
        assert m is not None, f"untagged statement: {sql[:60]}"
        return m.group(1)

    async def fetchrow(self, sql: str, *a: Any) -> dict | None:  # noqa: ANN401
        op = await self._stmt(sql)
        s = self.s
        if op == "spent":
            row = s.live(a[0])
            return {"at": int(row[0]), "now_ms": s.now_ms()} if row is not None else None
        assert op == "read", op
        done_k, pend_k, lease_k = a
        done, pend, lease = s.live(done_k), s.live(pend_k), s.live(lease_k)
        return {
            "done": done[0] if done else None,
            "pending": pend[0] if pend else None,
            "pending_age_ms": int((s.now() - pend[2]) * 1000) if pend else None,
            "lease": lease[0] if lease else None,
            "now_ms": s.now_ms(),
        }

    async def fetchval(self, sql: str, *a: Any) -> Any:  # noqa: ANN401
        op = await self._stmt(sql)
        s = self.s
        if op == "acquire":
            key, value, secs = a
            cur = s.live(key)
            if cur is not None and cur[0] != value:
                return None
            self._set(key, value, secs)
            return True
        if op == "take":
            if s.live(a[0]) is None:
                return None
            self._drop(a[0])
            if s.lose_redeem_replies > 0:
                s.lose_redeem_replies -= 1
                self.lose_reply = True
            return True
        if op == "live":
            return True if s.live(a[0]) is not None else None
        if op == "clock":
            return s.now_ms()
        raise AssertionError(op)

    async def fetch(self, sql: str, *a: Any) -> list[dict]:  # noqa: ANN401
        op = await self._stmt(sql)
        assert op == "renew", op
        keys, toks, secs = a
        out = []
        for k, tok in zip(keys, toks, strict=True):
            cur = self.s.live(k)
            if cur is not None and cur[0] == tok:
                self._set(k, tok, secs)
                out.append({"key": k})
        return out

    async def execute(self, sql: str, *a: Any) -> None:  # noqa: ANN401
        op = await self._stmt(sql)
        s = self.s
        if op == "put":
            keys, values, secs = a
            for k, v, sec in zip(keys, values, secs, strict=True):
                self._set(k, v, sec)
        elif op == "drop":
            for k in a[0]:
                self._drop(k)
        elif op == "dropif":
            cur = s.rows.get(a[0])
            if cur is not None and cur[0] == a[1]:
                self._drop(a[0])
        elif op == "touch":
            for k, prefix in zip(*a, strict=True):
                cur = s.live(k)
                if cur is not None and cur[0].startswith(prefix):
                    self._set(k, cur[0], 0, touch_only=True)
        else:
            raise AssertionError(op)
