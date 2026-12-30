"""PostgreSQL implementation of the key-value store (``KV_STORE_TYPE=postgres``): one table, ``platform.kv_entries``.

Same semantics as the Redis store: bytes in, bytes out through the caller's serializer; a TTL makes the key dead at
``expires_at`` (readers filter on it, a writer replaces it); ``overwrite=False`` is SET NX; ``update_value`` is SET XX
(and, as in Redis, drops the TTL when none is given). Change notification across processes is LISTEN/NOTIFY on one channel.
"""

import asyncio
import json
import time
import uuid
from collections.abc import Callable, Collection
from typing import Any, Generic, TypeVar

import asyncpg

from app import edition
from app.config.key_value_store import (
    KeyValueStore,
    RawBytes,
    StoredValueUnreadable,
    WriteGuard,
)
from app.core.db import notify
from app.services.pg_runtime import KV_CHANNEL, PgListener, RuntimeDb, listen_dsn
from app.utils.error_class import error_text
from app.utils.logger import create_logger

logger = create_logger("postgres_store")

T = TypeVar("T")

CLEAR_ALL = "__CLEAR_ALL__"
_MAX_NOTIFY_PAYLOAD = 7000  # NOTIFY payloads are limited to 8000 bytes
_PURGE_EVERY_S = 60.0

_UPSERT = """/* pipeshub:kv.set */
INSERT INTO platform.kv_entries (key, value, expires_at, updated_at)
VALUES ($1, $2, CASE WHEN $3::double precision IS NULL THEN NULL ELSE now() + make_interval(secs => $3::double precision) END, now())
ON CONFLICT (key) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at, updated_at = excluded.updated_at
RETURNING true"""
# SET NX: an expired row counts as absent, so only a dead row may be overwritten
_INSERT_ABSENT = """/* pipeshub:kv.setnx */
INSERT INTO platform.kv_entries (key, value, expires_at, updated_at)
VALUES ($1, $2, CASE WHEN $3::double precision IS NULL THEN NULL ELSE now() + make_interval(secs => $3::double precision) END, now())
ON CONFLICT (key) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at, updated_at = excluded.updated_at
WHERE platform.kv_entries.expires_at <= now()
RETURNING true"""
_UPDATE_PRESENT = """/* pipeshub:kv.update */
UPDATE platform.kv_entries SET value = $2, updated_at = now(),
  expires_at = CASE WHEN $3::double precision IS NULL THEN NULL ELSE now() + make_interval(secs => $3::double precision) END
WHERE key = $1 AND (expires_at IS NULL OR expires_at > now()) RETURNING true"""
_GET = """/* pipeshub:kv.get */
SELECT value FROM platform.kv_entries WHERE key = $1 AND (expires_at IS NULL OR expires_at > now())"""
_GET_MANY = """/* pipeshub:kv.get_many */
SELECT key, value FROM platform.kv_entries WHERE key = ANY($1::text[]) AND (expires_at IS NULL OR expires_at > now())"""
_GET_RAW = """/* pipeshub:kv.getraw */
SELECT value FROM platform.kv_entries WHERE key = $1 AND (expires_at IS NULL OR expires_at > now())"""
# Swap only while the stored bytes still equal $2. expires_at is left alone, as Redis KEEPTTL does.
_CAS = """/* pipeshub:kv.cas */
UPDATE platform.kv_entries SET value = $3, updated_at = now()
WHERE key = $1 AND value = $2 AND (expires_at IS NULL OR expires_at > now()) RETURNING true"""
_CAS_DELETE = """/* pipeshub:kv.casdelete */
DELETE FROM platform.kv_entries WHERE key = $1 AND value = $2 AND (expires_at IS NULL OR expires_at > now()) RETURNING true"""
# The guarded forms: the write also needs the guard key ($g) to hold exactly the guard bytes, in the same statement. The
# statement reads the guard and writes the key under one snapshot, so a guard change committed meanwhile orders after it.
_GUARD = """EXISTS (SELECT 1 FROM platform.kv_entries g WHERE g.key = {k} AND g.value = {v} AND (g.expires_at IS NULL OR g.expires_at > now()))"""
_INSERT_ABSENT_GUARDED = """/* pipeshub:kv.setnx_guarded */
INSERT INTO platform.kv_entries (key, value, expires_at, updated_at)
SELECT $1, $2, NULL, now() WHERE """ + _GUARD.format(k="$3", v="$4") + """
ON CONFLICT (key) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at, updated_at = excluded.updated_at
WHERE platform.kv_entries.expires_at <= now()
RETURNING true"""
_CAS_GUARDED = """/* pipeshub:kv.cas_guarded */
UPDATE platform.kv_entries SET value = $3, updated_at = now()
WHERE key = $1 AND value = $2 AND (expires_at IS NULL OR expires_at > now()) AND """ + _GUARD.format(k="$4", v="$5") + """ RETURNING true"""
_CAS_DELETE_GUARDED = """/* pipeshub:kv.casdelete_guarded */
DELETE FROM platform.kv_entries WHERE key = $1 AND value = $2 AND (expires_at IS NULL OR expires_at > now())
AND """ + _GUARD.format(k="$3", v="$4") + """ RETURNING true"""
_DELETE = """/* pipeshub:kv.delete */
DELETE FROM platform.kv_entries WHERE key = $1 RETURNING (expires_at IS NULL OR expires_at > now()) AS live"""
_RANGE = """/* pipeshub:kv.range */
SELECT key FROM platform.kv_entries WHERE key >= $1 AND ($2::text IS NULL OR key < $2) AND (expires_at IS NULL OR expires_at > now())
ORDER BY key"""
# The expiry test on the outer scan too: it is leakproof, so it runs before the row policies, and a live row the purge passes over is
# never judged by them (in PG_KV_ACCESS=shadow each one would be logged as an access outside the role's prefixes).
_PURGE = """/* pipeshub:kv.purge */
DELETE FROM platform.kv_entries WHERE expires_at <= now()
AND key IN (SELECT key FROM platform.kv_entries WHERE expires_at <= now() LIMIT 1000 FOR UPDATE SKIP LOCKED)"""


class _RolledBack(Exception):
    """Ends the unit of :meth:`PostgresKeyValueStore.may_write` so its write is never committed."""


def _prefix_end(prefix: str) -> str | None:
    """Smallest string above every string that starts with ``prefix`` (byte order, as the "C" collation sorts)."""
    for i in range(len(prefix) - 1, -1, -1):
        if ord(prefix[i]) < 0x10FFFF:
            return prefix[:i] + chr(ord(prefix[i]) + 1)
    return None


class PostgresKeyValueStore(KeyValueStore[T], Generic[T]):
    def __init__(
        self,
        serializer: Callable[[T], bytes],
        deserializer: Callable[[bytes], T],
        runtime: RuntimeDb | None = None,
    ) -> None:
        self.serializer = serializer
        self.deserializer = deserializer
        self._rt = runtime or RuntimeDb()
        self._watchers: dict[str, list[tuple[Callable[[T | None], None], str]]] = {}
        self._listeners: dict[int, PgListener] = {}
        self._last_purge = 0.0

    @property
    def client(self) -> object | None:
        return None

    async def health_check(self) -> bool:
        try:
            db = await self._rt.db()
            async with db.runtime_uow() as tx:
                return (
                    await tx.fetchval(
                        "/* pipeshub:kv.health */ SELECT count(*) >= 0 FROM platform.kv_entries WHERE false"
                    )
                    is True
                )
        except Exception as e:
            logger.error("PostgreSQL KV health check failed: %s", error_text(e))
            return False

    async def wait_for_connection(self, timeout: float = 60.0) -> bool:
        deadline = time.monotonic() + timeout
        delay = 0.5
        while time.monotonic() < deadline:
            if await self.health_check():
                return True
            await asyncio.sleep(min(delay, max(deadline - time.monotonic(), 0)))
            delay = min(delay * 2, 10)
        return False

    async def _write(self, sql: str, key: str, *args: Any) -> Any:  # noqa: ANN401
        db = await self._rt.db()
        async with db.runtime_uow(write=True, org=edition.kv_key_binds_org(key)) as tx:
            res = await tx.fetchval(sql, key, *args)
        if time.monotonic() - self._last_purge > _PURGE_EVERY_S:
            self._last_purge = time.monotonic()
            try:  # housekeeping after the write has committed: a failure here must not fail the caller's write
                async with db.runtime_uow(write=True) as tx:
                    await tx.execute(_PURGE)
            except Exception as e:
                logger.warning("PostgreSQL KV expired-row purge failed: %s", error_text(e))
        return res

    async def create_key(
        self,
        key: str,
        value: T,
        overwrite: bool = True,  # noqa: FBT001, FBT002
        ttl: int | None = None,
    ) -> bool:
        try:
            data = self.serializer(value)
            if overwrite:
                await self._write(_UPSERT, key, data, ttl)
            else:
                # inserts when absent; a live row blocks it, a dead (expired) row is replaced
                if not await self._write(_INSERT_ABSENT, key, data, ttl):
                    return False
        except Exception as e:
            raise ConnectionError(f"Failed to create key: {e}") from e
        await self._notify_watchers(key, value)
        return True

    async def update_value(self, key: str, value: T, ttl: int | None = None) -> None:
        try:
            ok = await self._write(_UPDATE_PRESENT, key, self.serializer(value), ttl)
        except Exception as e:
            raise ConnectionError(f"Failed to update key: {e}") from e
        if not ok:
            raise KeyError(f'Key "{key}" does not exist.')
        await self._notify_watchers(key, value)

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> T | None:
        try:
            db = await self._rt.db()
            async with db.runtime_uow(org=edition.kv_key_binds_org(key)) as tx:
                data = await tx.fetchval(_GET, key)
        except Exception as e:
            raise ConnectionError(f"Failed to get key: {e}") from e
        if data is None:
            return None
        try:
            out = self.deserializer(bytes(data))
            if out is None and data and raise_on_error:
                raise StoredValueUnreadable("Failed to get key: stored value could not be decoded")
            return out
        except json.JSONDecodeError as e:
            if raise_on_error:
                raise StoredValueUnreadable("Failed to get key: stored value could not be decoded") from e
            return None

    async def get_keys(self, keys: list[str]) -> dict[str, T | None]:
        """One read per org binding (``kv_key_binds_org``) for all of ``keys``."""
        found: dict[str, T | None] = dict.fromkeys(keys)
        by_binding: dict[bool, list[str]] = {}
        for key in found:
            by_binding.setdefault(edition.kv_key_binds_org(key), []).append(key)
        rows = []
        try:
            db = await self._rt.db()
            for group in by_binding.values():
                rows += await self._get_many(db, group[0], group)
        except Exception as e:
            raise ConnectionError(f"Failed to get keys: {e}") from e
        for row in rows:
            try:
                found[row["key"]] = self.deserializer(bytes(row["value"]))
            except json.JSONDecodeError:
                found[row["key"]] = None
        return found

    @staticmethod
    async def _get_many(db: Any, key: str, group: list[str]) -> list[Any]:  # noqa: ANN401
        """The rows of ``group``, read on the org binding of ``key``, which every key of the group shares."""
        async with db.runtime_uow(org=edition.kv_key_binds_org(key)) as tx:
            return await tx.fetch(_GET_MANY, group)

    async def get_raw(self, key: str) -> bytes | None:
        try:
            db = await self._rt.db()
            async with db.runtime_uow(org=edition.kv_key_binds_org(key)) as tx:
                data = await tx.fetchval(_GET_RAW, key)
        except Exception as e:
            raise ConnectionError(f"Failed to get key: {e}") from e
        return None if data is None else bytes(data)

    async def compare_and_set(
        self, key: str, expected_raw: bytes | None, new_value: T, *, guard: WriteGuard | None = None
    ) -> bool:
        try:
            data = bytes(new_value) if isinstance(new_value, RawBytes) else self.serializer(new_value)
            if guard is not None:
                if expected_raw is None:
                    swapped = await self._write(_INSERT_ABSENT_GUARDED, key, data, guard[0], guard[1])
                else:
                    swapped = await self._write(_CAS_GUARDED, key, expected_raw, data, guard[0], guard[1])
            elif expected_raw is None:
                swapped = await self._write(_INSERT_ABSENT, key, data, None)
            else:
                swapped = await self._write(_CAS, key, expected_raw, data)
        except Exception as e:
            raise ConnectionError(f"Failed to compare-and-set key: {e}") from e
        if not swapped:
            return False
        await self._notify_watchers(key, new_value)
        return True

    async def compare_and_delete(self, key: str, expected_raw: bytes, *, guard: WriteGuard | None = None) -> bool:
        try:
            if guard is not None:
                deleted = await self._write(_CAS_DELETE_GUARDED, key, expected_raw, guard[0], guard[1])
            else:
                deleted = await self._write(_CAS_DELETE, key, expected_raw)
        except Exception as e:
            raise ConnectionError(f"Failed to compare-and-delete key: {e}") from e
        if not deleted:
            return False
        await self._notify_watchers(key, None)
        return True

    async def delete_key(self, key: str) -> bool:
        try:
            live = await self._write(_DELETE, key)
        except Exception as e:
            raise ConnectionError(f"Failed to delete key: {e}") from e
        if live:
            await self._notify_watchers(key, None)
        return bool(live)

    async def may_write(self, key: str, value: bytes | None = None) -> bool:
        """Whether this login may write ``value`` to ``key``: asked by a write of it that is always rolled back. With no value the
        entry's stored value is written back (empty when there is none), so a check on the value refuses no key that is kept as it is."""
        db = await self._rt.db()
        try:
            async with db.runtime_uow(write=True, org=edition.kv_key_binds_org(key)) as tx:
                if value is None:
                    value = await tx.fetchval(_GET, key) or b""
                await tx.fetchval(_UPSERT, key, value, None)
                raise _RolledBack
        except _RolledBack:
            return True
        except asyncpg.InsufficientPrivilegeError:
            return False

    async def _keys(self, prefix: str) -> list[str]:
        try:
            db = await self._rt.db()
            async with db.runtime_uow(org=edition.kv_key_binds_org(prefix)) as tx:
                return [
                    r["key"]
                    for r in await tx.fetch(_RANGE, prefix, _prefix_end(prefix))
                ]
        except Exception as e:
            raise ConnectionError(f"Failed to list keys: {e}") from e

    async def get_all_keys(self) -> list[str]:
        return await self._keys("")

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return await self._keys(
            directory if directory.endswith("/") else f"{directory}/"
        )

    # Watches fire for writes made through this instance, as in the Redis store; other processes use subscribe_changes.
    async def _notify_watchers(self, key: str, value: T | None) -> None:
        for callback, _wid in list(self._watchers.get(key, [])):
            try:
                callback(value)
            except Exception as e:
                logger.error("Error in watcher callback: %s", error_text(e))

    async def watch_key(
        self,
        key: str,
        callback: Callable[[T | None], None],
        error_callback: Callable[[Exception], None] | None = None,
        watch_id: str | None = None,
    ) -> str:
        wid = watch_id if watch_id is not None else uuid.uuid4().hex
        self._watchers.setdefault(key, []).append((callback, wid))
        return wid

    async def cancel_watch(self, key: str, watch_id: str) -> None:
        left = [(cb, w) for cb, w in self._watchers.get(key, []) if w != watch_id]
        if left:
            self._watchers[key] = left
        else:
            self._watchers.pop(key, None)

    async def subscribe_changes(
        self, callback: Callable[[str], None], *, keys: Collection[str] | None = None
    ) -> Any | None:  # noqa: ANN401
        dsn = listen_dsn(self._rt.cfg)
        if dsn is None:
            logger.warning(
                "No direct PostgreSQL address for LISTEN (set PG_LISTEN_URL or PG_POOLER=none): "
                "config changes made by other processes are seen when the configuration cache entry expires "
                "(CONFIG_CACHE_TTL_SECONDS, 60 s by default)"
            )
            return None

        def on_reconnect() -> None:
            callback(
                CLEAR_ALL
            )  # notifications sent while disconnected are lost: drop every cached value

        lst = PgListener(dsn, KV_CHANNEL, callback, on_reconnect=on_reconnect)
        task = lst.start()
        self._listeners[id(task)] = lst
        return task

    async def publish_change(self, key: str) -> None:
        payload = key if len(key.encode()) <= _MAX_NOTIFY_PAYLOAD else CLEAR_ALL
        try:
            db = await self._rt.db()
            async with db.runtime_uow(write=True) as tx:
                await notify(tx, KV_CHANNEL, payload)
        except Exception as e:
            logger.error("Failed to publish change for %s: %s", key, error_text(e))

    async def unsubscribe_changes(self, handle: Any) -> None:  # noqa: ANN401
        lst = self._listeners.pop(id(handle), None)
        if lst is not None:
            await lst.stop()

    async def close(self) -> None:
        for lst in list(self._listeners.values()):
            await lst.stop()
        self._listeners.clear()
        self._watchers.clear()
