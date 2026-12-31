"""
Async HTTP Client for ArangoDB REST API

This client provides fully async operations for ArangoDB using REST API,
replacing the synchronous python-arango SDK to avoid blocking the event loop.

ArangoDB REST API Documentation: https://www.arangodb.com/docs/stable/http/
"""

import asyncio
import contextlib
import functools
import inspect
import json
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from logging import Logger
from typing import Any, ClassVar, Dict, List, Optional, TypeVar, Union, cast
from urllib.parse import quote

import aiohttp

from app.config.constants.http_status_code import HttpStatusCode
from app.core.org_context import spawn_detached
from app.exceptions.graph_db_exceptions import (
    GraphQueryError,
    GraphUnavailableError,
    RecordSchemaNarrowError,
)
from app.services.graph_db.arango.record_schema_guard import (
    RecordSchemaGuard,
    is_record_schema_error,
)
from app.services.graph_db.common.utils import (
    merge_same_id_record_docs,
    new_incarnation_id,
    record_incarnation_write,
)
from app.utils import error_class, graph_call_metrics
from app.utils.db_query_log import query_ended, query_logged
from app.utils.error_class import error_text as _error_text
from app.utils.store_deadline import store_timeout
from harness_core.deadline import CONNECT_TIMEOUT_S, bounded_read

# ArangoDB Error Code Constants
ARANGO_ERROR_DOCUMENT_NOT_FOUND = 1202
ARANGO_ERROR_SCHEMA_DUPLICATE = 1207
# A read answered with one of these found no document: not found, or a key or handle no document can have.
# 1203 (collection not found) is not one: ArangoDB also answers it for a missing collection.
_ABSENT_DOCUMENT_ERROR_NUMS = frozenset({ARANGO_ERROR_DOCUMENT_NOT_FOUND, 1205, 1221})
# The characters of a document key (https://docs.arangodb.com/stable/concepts/data-structure/documents/#document-keys).
_KEY_PUNCTUATION = "-:.@()+,=;$!*'"
_DOCUMENT_KEY = re.compile(r"[A-Za-z0-9_%\-:.@()+,=;$!*']{1,254}")
# Starting, recovering, or behind a proxy that lost it.
_UNAVAILABLE_STATUSES = frozenset({502, 503, 504})

# Maximum open connections for each event loop's session (aiohttp's default).
# The client holds one session per loop, so its total is this times the
# number of loops that use it.
DEFAULT_POOL_LIMIT = 100


# ArangoDB errorNum values a caller may treat as "another writer won" rather than as an outage.
ARANGO_CONFLICT = 1200
ARANGO_UNIQUE_CONSTRAINT_VIOLATED = 1210
ARANGO_DATABASE_NOT_FOUND = 1228


class ArangoQueryError(Exception):
    """An AQL request the server rejected, with its HTTP status and ArangoDB errorNum."""

    def __init__(self, operation: str, status: int, body: str) -> None:
        super().__init__(f"{operation} (status={status}): {body}")
        self.status = status
        self.error_num: int | None = None
        try:
            parsed = json.loads(body)
        except ValueError:
            return
        if isinstance(parsed, dict):
            error_num = cast(dict[str, object], parsed).get("errorNum")
            if isinstance(error_num, int):
                self.error_num = error_num


# Every form a 1200 takes in this client's errors: the server's JSON body, and the
# "[1200]" the per-document checks write.
_CONFLICT_RE = re.compile(r'"errorNum"\s*:\s*1200\b|\[1200\]')
_WRITE_CONFLICT_ATTEMPTS = 6
# Open stream transactions whose write set is remembered; far above the concurrent writers of one process.
_TRACKED_TRANSACTIONS = 4096

_W = TypeVar("_W")
_Reply = list[Any] | dict[str, Any]  # per-item answers, or one answer for the whole call


def _names_a_document(key: str) -> bool:
    return _DOCUMENT_KEY.fullmatch(key) is not None and key not in (".", "..")


def is_write_conflict(error: BaseException | str) -> bool:
    """ArangoDB errorNum 1200: a write-write conflict, or a lock timeout on the key."""
    if isinstance(error, ArangoQueryError) and error.error_num is not None:
        return error.error_num == ARANGO_CONFLICT
    return bool(_CONFLICT_RE.search(str(error)))


# The code of a failed call, for its log record only (retry decisions read _CONFLICT_RE): the body's errorNum, else the
# bracketed forms this client writes itself, anchored so that a "[0]" inside an errorMessage is not taken for one.
_ERROR_NUM_FIELD = re.compile(r'"errorNum"\s*:\s*(\d+)')
_OWN_ERROR_NUM = re.compile(r"(?:Item \d+|Document \S+|failed): \[(\d+)\]")
_STATUS_FORMS = (re.compile(r'"code"\s*:\s*(\d+)'), re.compile(r"\(status=(\d+)\)"), re.compile(r"HTTP (\d+)"))
_CLASS_BY_ERROR_NUM = {
    1200: "conflict", 1210: "conflict", 29: "conflict", 1654: "conflict", 1655: "conflict",  # lost to another writer, or the transaction was
    18: "timeout", 1500: "timeout",  # a lock wait or max_runtime ran out
    1202: "not_found",
}
_SKIP = (__name__,)


def _error_nums(error: Exception) -> list[int]:
    if isinstance(error, ArangoQueryError) and error.error_num is not None:
        return [error.error_num]
    text = str(error)
    if found := _ERROR_NUM_FIELD.search(text):
        return [int(found.group(1))]
    return [int(n) for n in _OWN_ERROR_NUM.findall(text)]


def _status(error: Exception) -> int | None:
    if isinstance(error, ArangoQueryError):
        return error.status
    text = str(error)
    for form in _STATUS_FORMS:
        if found := form.search(text):
            return int(found.group(1))
    return None


def _class_by_status(status: int) -> str:
    if status in (401, 403):
        return "misconfigured"  # our database credentials
    if status in (408, 504):
        return "timeout"
    if status == 503:
        return "unavailable"
    return "upstream_5xx" if status >= 500 else "internal"  # a 4xx (or an item error in a 202) is our AQL or our document


def describe_arango_error(error: Exception) -> tuple[int | None, str, dict[str, object], bool]:
    """(errorNum, error_class, {status}, hide_text) of a failed call. The first item's number is the code; the class is the first
    one the table knows, so a batch where one item lost a conflict reads as a conflict."""
    nums, status = _error_nums(error), _status(error)
    known = [_CLASS_BY_ERROR_NUM[n] for n in nums if n in _CLASS_BY_ERROR_NUM]
    if known:
        cls = known[0]
    elif status is None:
        cls = error_class.classify_error(error)
    else:
        cls = _class_by_status(status)
    return (nums[0] if nums else None), cls, ({"status": status} if status is not None else {}), True


# The operations that change data: a call to one of them is no read of the record whose id it mentions (graph_call_metrics).
_WRITE_OPS = frozenset({
    "create_document", "update_document", "delete_document", "batch_insert_documents", "batch_upsert_documents",
    "batch_delete_documents", "create_edge",
})


def _logged(op: str):  # noqa: ANN202
    logged = query_logged("arango", op, describe=describe_arango_error, skip=_SKIP)
    timed = graph_call_metrics.measured("arango", op, skip=_SKIP, writes=True if op in _WRITE_OPS else None)
    return lambda method: logged(timed(method))



def _sends_per_item(write: Callable[..., Awaitable[_W]]) -> Callable[..., Awaitable[_W]]:
    """Marks a batch write whose items land one by one: the guard never sends such a batch again whole (the items that landed would be
    written twice, and a newer write by someone else undone). The write itself sends again only the items the records schema refused."""
    write.sends_per_item = True  # type: ignore[attr-defined]
    return write


def _record_schema_guarded(write: Callable[..., Awaitable[_W]]) -> Callable[..., Awaitable[_W]]:
    """A write that may touch ``records`` or a guarded typed collection (``typed_guards``): a refusal by one of those schemas
    (errorNum 1620) is handled here, by the guard of the schema that refused it.

    Inside a stream transaction the transaction is aborted before any caller code runs (a 1620 does not abort it
    on the server, and a handler that logs and goes on would commit the statements around it), and
    ``RecordSchemaNarrowError`` is raised for the owner of the transaction to run it again. Outside one the
    statement wrote nothing, so the schema is widened and the statement is sent once more.
    """
    signature = inspect.signature(write)
    per_item = bool(getattr(write, "sends_per_item", False))

    @functools.wraps(write)
    async def run(self: "ArangoHTTPClient", *args: object, **kwargs: object) -> _W:
        # The records guard keeps the book of aborted transactions for every guarded schema.
        book = self.record_guard
        if book is None:
            return await write(self, *args, **kwargs)
        txn = signature.bind(self, *args, **kwargs).arguments.get("txn_id")
        book.check_usable(txn)
        try:
            return await write(self, *args, **kwargs)
        except Exception as error:
            guard = self._refusing_guard(error)
            if guard is None:
                raise
            if txn:
                # Aborted first, whatever the schema says now: the server leaves the transaction open on a 1620, and a
                # schema change does not wait for a transaction whose first records write was the refused one, so another
                # process may have widened it between the refusal and the check below.
                await self._abort_record_schema_refused_transaction(txn)
                # Always the rerun error: a wide schema now cannot tell a bad value from a narrow schema widened since.
                # A bad value is refused again on the rerun, whose attempts are bounded, and stays the cause of this error.
                if not await guard.is_wide():
                    guard.note_narrow()
                    self._widen_records_schema_in_background(guard)
                raise RecordSchemaNarrowError(f"the {guard.collection} schema refused a write in transaction {txn}; it was aborted") from error
            # Outside a transaction the statement wrote nothing. Whatever the schema says now (another process may have widened
            # it between the refusal and this check), it is sent once more; a data error fails again and is raised.
            guard.note_narrow()
            mode = signature.bind(self, *args, **kwargs).arguments.get("overwrite_mode", "update")
            await guard.ensure_wide("1620")
            if per_item:
                # The write already sent the refused items again after the widening; a refusal that is left is the data's, or the schema is still narrow.
                if await guard.is_wide():
                    raise
                raise RecordSchemaNarrowError(f"the {guard.collection} schema still refuses items of a batch after it was widened") from error
            if mode not in ("update", "replace"):
                if await guard.is_wide():
                    raise
                raise RecordSchemaNarrowError(f"the {guard.collection} schema refused a write that cannot be sent again") from error
        try:
            return await write(self, *args, **kwargs)
        except Exception as error:
            if self._refusing_guard(error) is guard and not await guard.is_wide():
                raise RecordSchemaNarrowError(f"the {guard.collection} schema still refuses the write after it was widened") from error
            raise

    return run


# An AQL statement that can change data; a failed one of these may still have written.
_MAY_WRITE = re.compile(r"\b(?:INSERT|UPDATE|REPLACE|REMOVE|UPSERT)\b", re.IGNORECASE)


def _observed(*, ddl: bool = False) -> Callable[[Callable[..., Awaitable[_W]]], Callable[..., Awaitable[_W]]]:
    """Tell the write observer (set only while the graph write capture is armed) which collections a call wrote, failed or not."""

    def decorate(write: Callable[..., Awaitable[_W]]) -> Callable[..., Awaitable[_W]]:
        signature = inspect.signature(write)

        @functools.wraps(write)
        async def run(self: "ArangoHTTPClient", *args: object, **kwargs: object) -> _W:
            observer = ArangoHTTPClient.write_observer
            if observer is None:
                return await write(self, *args, **kwargs)
            named = signature.bind(self, *args, **kwargs).arguments
            collections = [str(named[n]) for n in ("collection", "edge_collection", "name", "new_name") if named.get(n)]
            try:
                result = await write(self, *args, **kwargs)
            except BaseException:
                with contextlib.suppress(Exception):  # the write's own error is the answer; the runtime keeps a marker it could not write
                    await observer("arangodb", collections, ddl=ddl, unsure=True)
                raise
            await observer("arangodb", collections, ddl=ddl)
            return result

        return run

    return decorate


def _retries_write_conflicts(write: Callable[..., Awaitable[_W]]) -> Callable[..., Awaitable[_W]]:
    """Run a write outside a transaction again when it fails with errorNum 1200.

    Another writer held the document or its lock, and the failed write did not land.
    Inside a transaction the conflict aborted it, so the transaction's owner reruns
    it and the error is raised at once. Batches use ``_send_until_landed`` instead.
    """
    signature = inspect.signature(write)

    @functools.wraps(write)
    async def run(*args: object, **kwargs: object) -> _W:
        if signature.bind(*args, **kwargs).arguments.get("txn_id"):
            return await write(*args, **kwargs)
        attempt = 0
        while True:
            try:
                return await write(*args, **kwargs)
            except Exception as exc:
                attempt += 1
                if attempt >= _WRITE_CONFLICT_ATTEMPTS or not is_write_conflict(exc):
                    raise
                await asyncio.sleep(random.uniform(0.02, 0.1) * attempt)

    return run


def _lost_a_conflict(answer: object) -> bool:
    return isinstance(answer, dict) and bool(answer.get("error")) and answer.get("errorNum") == ARANGO_CONFLICT


async def _send_until_landed(
    items: list[_W], txn_id: Optional[str], send: Callable[[list[_W]], Awaitable[_Reply]]
) -> _Reply:
    """Send a batch, then send again only the items that lost a write conflict.

    The other items landed, and sending them again could undo a newer write by
    someone else. Inside a transaction the conflict aborted it, so nothing is sent
    again. A per-item reply comes back as one answer per item, in order.
    """
    answers: list[Any] = [None] * len(items)
    pending = list(range(len(items)))
    for attempt in range(1, _WRITE_CONFLICT_ATTEMPTS + 1):
        sent = await send([items[i] for i in pending])
        if not isinstance(sent, list):  # not a per-item reply, nothing to pick out
            return sent
        for i, answer in zip(pending, sent):
            answers[i] = answer
        pending = [i for i in pending if _lost_a_conflict(answers[i])]
        if txn_id or not pending or attempt == _WRITE_CONFLICT_ATTEMPTS:
            break
        await asyncio.sleep(random.uniform(0.02, 0.1) * attempt)
    return answers



def _same_schema(live: dict[str, Any] | None, wanted: dict[str, Any]) -> bool:
    """The live validation schema of a collection holds what ``wanted`` says: the rule, the level (strict when unstated)
    and the message (empty when unstated); the server adds the schema's ``type`` itself."""
    if not live:
        return False
    # Compared as JSON text: Python equality would call True and 1 (or 1.0) the same, and an enum change would be skipped.
    norm = lambda s: json.dumps([s.get("rule"), s.get("level") or "strict", s.get("message") or ""], sort_keys=True, separators=(",", ":"))  # noqa: E731
    return norm(live) == norm(wanted)


def _same_computed_value(live: dict[str, Any] | None, wanted: dict[str, Any]) -> bool:
    """The live computed value says what ``wanted`` says, by the fields ``wanted`` names (the server fills the rest)."""
    if not live:
        return False
    return all(json.dumps(live.get(k), sort_keys=True) == json.dumps(v, sort_keys=True) for k, v in wanted.items())


class ArangoHTTPClient:
    """Fully async HTTP client for ArangoDB REST API

    Uses session-per-event-loop pattern to handle Windows async compatibility.
    Each event loop gets its own session, reused within that loop. A call from
    one loop never closes the session of another.
    """

    #: Awaited as ``observer("arangodb", collections, ddl=...)`` after each call that wrote, while the graph write capture is armed.
    write_observer: ClassVar[Callable[..., Awaitable[None]] | None] = None

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        database: str,
        logger: Logger,
        pool_limit: int = DEFAULT_POOL_LIMIT
    ) -> None:
        """
        Initialize ArangoDB HTTP client.

        Args:
            base_url: ArangoDB server URL (e.g., http://localhost:8529)
            username: Database username
            password: Database password
            database: Database name
            logger: Logger instance
            pool_limit: Maximum open connections per event loop's session
        """
        self.base_url = base_url.rstrip('/')
        self.database = database
        self.username = username
        self.password = password
        self.auth = aiohttp.BasicAuth(username, password)
        # One session per event loop. The indexing service calls this client
        # from the consumer's worker loop and the main loop at the same time,
        # and a session may only be used and closed on its own loop.
        self._sessions: Dict[asyncio.AbstractEventLoop, aiohttp.ClientSession] = {}
        # Those loops run on different threads, so changes to the table are
        # serialised. Nothing awaits while it is held.
        self._sessions_lock = threading.Lock()
        self.pool_limit = pool_limit
        self.logger = logger
        # Set by the provider that knows the records schema; None leaves every write as it was.
        self.record_guard: RecordSchemaGuard | None = None
        # The same for the apps schema, applied at start and by the poll only (an apps write refused meanwhile is not sent again).
        self.apps_guard: RecordSchemaGuard | None = None
        # The same for the record groups schema.
        self.record_group_guard: RecordSchemaGuard | None = None
        self.user_guard: RecordSchemaGuard | None = None
        # Typed record collections whose schema a guard keeps (by collection name): a write they refuse is handled as a records
        # refusal is, so a refused typed write aborts the transaction that also writes its record.
        self.typed_guards: dict[str, RecordSchemaGuard] = {}
        # The collections each open stream transaction may write, so a call can tell
        # whether a write it adds would be refused there (errorNum 1652).
        self._transaction_writes: dict[str, frozenset[str]] = {}

    def transaction_writes(self, txn_id: str) -> frozenset[str] | None:
        """The collections *txn_id* registered for write, or None for a transaction this client did not begin."""
        return self._transaction_writes.get(txn_id)

    async def _get_session(self) -> aiohttp.ClientSession:
        """
        Get or create a session for the current event loop.

        Each event loop gets its own session, so a call from one loop never
        closes a session that requests on another loop are still using.
        Sessions are reused within the same event loop for efficiency.

        Returns:
            aiohttp.ClientSession: Session for the current event loop
        """
        current_loop = asyncio.get_running_loop()
        with self._sessions_lock:
            session = self._sessions.get(current_loop)

            if session is None or session.closed:
                # Forget sessions whose loop has been closed; they can no longer be used.
                for loop in [loop for loop in self._sessions if loop.is_closed()]:
                    self._sessions.pop(loop, None)

                session = aiohttp.ClientSession(
                    auth=self.auth,
                    connector=aiohttp.TCPConnector(limit=self.pool_limit),
                    # aiohttp's default total; a short connect so an unroutable server fails fast (ERR-UX).
                    timeout=aiohttp.ClientTimeout(total=300, sock_connect=CONNECT_TIMEOUT_S),
                )
                self._sessions[current_loop] = session
                self.logger.debug("Created new HTTP session for current event loop")

        return session

    async def connect(self) -> bool:
        """
        Test connection to ArangoDB.

        Returns:
            bool: True if connection successful
        """
        try:
            session = await self._get_session()

            # Asked through the application's database, not _system: a login of its own has no access to _system.
            # 404: the server answered as an administrator and the database is not created yet (the provider creates it).
            async with session.get(f"{self.base_url}/_db/{self.database}/_api/version") as resp:
                if resp.status == HttpStatusCode.OK.value:
                    version_info = await resp.json()
                    self.logger.info(f"Connected to ArangoDB {version_info.get('version')}")
                    return True
                # Only ArangoDB's own "database not found" body counts: a proxy's empty or HTML 404 is no server.
                if resp.status == HttpStatusCode.NOT_FOUND.value and ArangoQueryError(
                    "Connect", resp.status, await resp.text()
                ).error_num == ARANGO_DATABASE_NOT_FOUND:
                    self.logger.info("Connected to ArangoDB; database '%s' does not exist yet", self.database)
                    return True
                else:
                    self.logger.error(f"Connection test failed: {resp.status}")
                    return False

        except Exception as e:
            error_class.log_failure(self.logger, "db.connect.failed", e, backend="arango", include_error_text=False)  # names the host
            return False

    async def disconnect(self) -> None:
        """Close HTTP sessions"""
        with self._sessions_lock:
            sessions, self._sessions = self._sessions, {}
        if sessions:
            current_loop = asyncio.get_running_loop()
            for loop, session in sessions.items():
                try:
                    if loop is current_loop:
                        await session.close()
                    elif loop.is_running():
                        # A session must be closed on the loop that owns it
                        future = asyncio.run_coroutine_threadsafe(session.close(), loop)
                        await asyncio.wait_for(asyncio.wrap_future(future), timeout=5)
                except Exception as error:
                    self.logger.warning("Error closing an ArangoDB HTTP session: %s", _error_text(error))
            self.logger.info("Disconnected from ArangoDB")

    # ==================== Error Checking Helpers ====================

    def _check_response_for_errors(self, result: Union[Dict, List], operation: str = "operation") -> None:
        """
        Check ArangoDB response for error flags and raise exception if found.

        ArangoDB returns HTTP 202 even when operations fail, so we must check
        the response body for error flags.

        Args:
            result: Response JSON (can be dict, list, or other)
            operation: Description of the operation for error messages

        Raises:
            Exception: If error flag is found in response
        """
        # Check if result is a list (batch response)
        if isinstance(result, list):
            errors = []
            for idx, item in enumerate(result):
                if isinstance(item, dict) and item.get('error') is True:
                    error_msg = item.get('errorMessage', 'Unknown error')
                    error_num = item.get('errorNum', 'Unknown')
                    errors.append(f"Item {idx}: [{error_num}] {error_msg}")

            if errors:
                error_details = "; ".join(errors)
                raise Exception(f"{operation} failed with {len(errors)} error(s): {error_details}")

        # Check if result is a dict with error flag
        elif isinstance(result, dict) and result.get('error') is True:
            error_msg = result.get('errorMessage', 'Unknown error')
            error_num = result.get('errorNum', 'Unknown')
            raise Exception(f"{operation} failed: [{error_num}] {error_msg}")

    # ==================== Database Management ====================

    async def database_exists(self, db_name: str) -> bool:
        """Whether the database exists and this login may use it (``GET /_db/{name}/_api/database/current``).

        Listing every database needs access to _system, which the application's own login does not have."""
        url = f"{self.base_url}/_db/{db_name}/_api/database/current"
        session = await self._get_session()

        async with session.get(url) as resp:
            return resp.status == HttpStatusCode.OK.value

    async def create_database(self, db_name: str) -> bool:
        """Create database"""
        url = f"{self.base_url}/_api/database"

        payload = {
            "name": db_name,
            "users": [
                {
                    "username": self.username,
                    "passwd": self.password,
                    "active": True
                }
            ]
        }

        session = await self._get_session()
        async with session.post(url, json=payload) as resp:
            if resp.status in [HttpStatusCode.OK.value, HttpStatusCode.CREATED.value]:
                self.logger.info(f"Database '{db_name}' created")
                return True
            elif resp.status == HttpStatusCode.CONFLICT.value:
                self.logger.info(f"Database '{db_name}' already exists")
                return True
            else:
                error = await resp.text()
                self.logger.error(f"Failed to create database: {error}")
                return False

    # ==================== Transaction Management ====================

    @_logged("begin_transaction")
    async def begin_transaction(
        self,
        read: List[str],
        write: List[str],
        exclusive: list[str] | None = None,
        lock_timeout_seconds: float | None = None,
    ) -> str:
        """
        Begin a database transaction.

        Args:
            read: Collections to read from
            write: Collections to write to
            exclusive: Collections no other transaction may write until this one ends
            lock_timeout_seconds: How long to wait for those locks before failing

        Returns:
            str: Transaction ID
        """
        for guard in (self.record_guard, *self.typed_guards.values()):
            if guard is not None and guard.narrowed:
                # a run of a transaction that was aborted by a schema refusal: give the widening up to 5 s to land
                await guard.wait_wide()
        url = f"{self.base_url}/_db/{self.database}/_api/transaction/begin"

        payload = {
            "collections": {
                "read": read,
                "write": write,
                "exclusive": exclusive or []
            }
        }
        lock_timeout_seconds = store_timeout(lock_timeout_seconds)
        if lock_timeout_seconds is not None:
            payload["lockTimeout"] = lock_timeout_seconds

        session = await self._get_session()
        async with session.post(url, json=payload) as resp:
            if resp.status != HttpStatusCode.CREATED.value:
                error = await resp.text()
                raise Exception(f"Failed to begin transaction: {error}")

            result = await resp.json()
            txn_id = result["result"]["id"]
            if len(self._transaction_writes) >= _TRACKED_TRANSACTIONS:
                # One the caller never ended; the server has expired it long since.
                self._transaction_writes.pop(next(iter(self._transaction_writes)), None)
            self._transaction_writes[txn_id] = frozenset([*write, *(exclusive or [])])
            self.logger.debug(f"Transaction started: {txn_id}")
            return txn_id


    @_logged("commit_transaction")
    async def commit_transaction(self, txn_id: str) -> None:
        """
        Commit a transaction.

        Args:
            txn_id: Transaction ID returned by begin_transaction
        """
        if self.record_guard is not None:
            self.record_guard.check_usable(txn_id)
        url = f"{self.base_url}/_db/{self.database}/_api/transaction/{txn_id}"

        session = await self._get_session()
        async with session.put(url) as resp:
            if resp.status not in [200, 204]:
                error = await resp.text()
                raise Exception(f"Failed to commit transaction: {error}")

            self._transaction_writes.pop(txn_id, None)
            self.logger.debug(f"Transaction committed: {txn_id}")


    @_logged("abort_transaction")
    async def abort_transaction(self, txn_id: str) -> None:
        """
        Abort a transaction.

        Args:
            txn_id: Transaction ID returned by begin_transaction
        """
        if self.record_guard is not None and self.record_guard.is_abort_confirmed(txn_id):
            self._transaction_writes.pop(txn_id, None)
            return  # the server confirmed the abort a schema refusal made; one that did not is sent again here
        url = f"{self.base_url}/_db/{self.database}/_api/transaction/{txn_id}"

        session = await self._get_session()
        async with session.delete(url) as resp:
            if resp.status not in [200, 204, HttpStatusCode.NOT_FOUND.value]:  # 404: already gone
                error = await resp.text()
                raise Exception(f"Failed to abort transaction: {error}")

            if self.record_guard is not None:
                self.record_guard.mark_abort_confirmed(txn_id)
            self._transaction_writes.pop(txn_id, None)
            self.logger.debug(f"Transaction aborted: {txn_id}")


    async def _abort_record_schema_refused_transaction(self, txn_id: str) -> None:
        """Abort ``txn_id`` and remember it, so a caller that catches the error and goes on can neither write nor commit."""
        guard = self.record_guard
        assert guard is not None
        guard.mark_aborted(txn_id)  # first: whatever the server answers, nothing more is written or committed in it
        try:
            url = f"{self.base_url}/_db/{self.database}/_api/transaction/{txn_id}"
            session = await self._get_session()
            async with session.delete(url) as resp:
                if resp.status in [200, 204, HttpStatusCode.NOT_FOUND.value]:
                    guard.mark_abort_confirmed(txn_id)
                else:
                    self.logger.warning("could not abort transaction %s: %s", txn_id, await resp.text())
        except Exception as exc:  # the caller gets RecordSchemaNarrowError; its owner's clean-up sends the abort again
            self.logger.warning("could not abort transaction %s: %s", txn_id, _error_text(exc))

    def _refusing_guard(self, error: BaseException | str) -> RecordSchemaGuard | None:
        """The guard whose schema raised this 1620 (the records schema's or a typed collection's), or None."""
        if self.record_guard is not None and is_record_schema_error(error):
            return self.record_guard
        return next((guard for guard in self.typed_guards.values() if guard.refused_by(error)), None)

    async def _widen_for_refused_items(self, answers: list[Any]) -> list[int]:
        """The positions of the per-item answers a guarded schema refused, after each refusing schema was widened."""
        refused: dict[int, RecordSchemaGuard] = {}
        for i, answer in enumerate(answers):
            if isinstance(answer, dict) and answer.get("error"):
                guard = self._refusing_guard(str(answer))
                if guard is not None:
                    refused[i] = guard
        for guard in dict.fromkeys(refused.values()):
            guard.note_narrow()
            await guard.ensure_wide("1620")
        return list(refused)

    def _widen_records_schema_in_background(self, guard: RecordSchemaGuard | None = None) -> None:
        """Widen the schema in a task of its own, never inside the transaction that was refused."""
        guard = guard or self.record_guard
        assert guard is not None
        task = spawn_detached(guard.ensure_wide("1620"), name=f"{guard.collection}-schema-widen")
        task.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def physical_memory_bytes(self) -> int | None:
        """The server's memory as it reports it (``GET /_db/{database}/_admin/statistics``, ``server.physicalMemory``; it honours
        ``ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY``); None when the server does not say."""
        session = await self._get_session()
        async with session.get(f"{self.base_url}/_db/{self.database}/_admin/statistics", timeout=aiohttp.ClientTimeout(total=5)) as resp:
            if resp.status != HttpStatusCode.OK.value:
                # e.g. 403 for a user that may not read the statistics: the caller falls back to its fixed chunk; say so once per call.
                self.logger.warning("graph.provider.step_failed op=physical_memory_bytes http_status=%s", resp.status)
                return None
            value = ((await resp.json()).get("server") or {}).get("physicalMemory")
            return int(value) if isinstance(value, int) and value > 0 else None

    async def server_mode(self) -> str:
        """``readonly`` or ``default`` (``GET /_db/{db}/_admin/server/mode``: read access to this database is enough); raises when the
        server does not answer it."""
        session = await self._get_session()
        async with session.get(f"{self.base_url}/_db/{self.database}/_admin/server/mode", timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != HttpStatusCode.OK.value:
                raise RuntimeError(f"could not read the server mode (HTTP {resp.status})")
            return str((await resp.json()).get("mode"))

    async def server_uptime(self) -> float:
        """Seconds since the server started: ``arangodb_server_statistics_server_uptime_total`` from ``GET /_db/{db}/_admin/metrics``
        (Prometheus text); raises when the server does not say (the metrics API off, or no monitoring permission)."""
        session = await self._get_session()
        async with session.get(f"{self.base_url}/_db/{self.database}/_admin/metrics", timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != HttpStatusCode.OK.value:
                raise RuntimeError(f"could not read the server metrics (HTTP {resp.status})")
            text = await resp.text()
        for line in text.splitlines():
            name, _, value = line.partition(" ")
            if name.partition("{")[0] == "arangodb_server_statistics_server_uptime_total":
                return float(value.split()[0])
        raise RuntimeError("the server metrics hold no arangodb_server_statistics_server_uptime_total")

    async def list_running_transactions(self) -> list[dict[str, Any]]:
        """The stream transactions running now (``GET /_api/transaction``; per database)."""
        url = f"{self.base_url}/_db/{self.database}/_api/transaction"
        session = await self._get_session()
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
            if resp.status != HttpStatusCode.OK.value:
                raise RuntimeError(f"could not list transactions (HTTP {resp.status})")
            return list((await resp.json()).get("transactions") or [])


    # ==================== Document Operations ====================

    def _document_url(self, collection: str, key: str) -> str:
        """The address of one document. Raises for a key ArangoDB does not store: put into the path as it is, ``../`` or
        ``?`` in one would address another document."""
        if not _names_a_document(key):
            raise ValueError("not a document key")
        return f"{self.base_url}/_db/{self.database}/_api/document/{collection}/{quote(key, safe=_KEY_PUNCTUATION)}"

    # Its failures are answered here (None), not raised, so a failed lookup is a sample without an error class.
    @graph_call_metrics.measured("arango", "get_document", skip=_SKIP)
    async def get_document(
        self,
        collection: str,
        key: str,
        txn_id: Optional[str] = None,
        *,
        raise_on_error: bool = False
    ) -> Optional[Dict]:
        """
        Get a document by key.

        Args:
            collection: Collection name
            key: Document key
            txn_id: Optional transaction ID
            raise_on_error: Propagate anything that is not an absent document
                instead of answering None. An empty key, an answer with an
                errorNum in _ABSENT_DOCUMENT_ERROR_NUMS, or a 404 with an empty
                body is an absent document; a 404 for a missing collection or
                with any other body, a 503 from a restarting server, or a
                connection that never landed is the server failing to answer
                and must not read as a deletion.

        Returns:
            Optional[Dict]: Document data or None if not found
        """
        if not key:
            return None  # names no document; ArangoDB would answer the path `<collection>/` with 1203, as for a missing collection
        if not _names_a_document(key):
            return None  # ArangoDB stores no such key, so no document has it
        url = self._document_url(collection, key)

        headers = {"x-arango-trx-id": txn_id} if txn_id else {}

        started = time.perf_counter()
        try:
            session = await self._get_session()
            async with session.get(url, headers=headers) as resp:
                if resp.status == HttpStatusCode.OK.value:
                    document = await resp.json()
                    query_ended(self.logger, "arango", "get_document", started, describe=describe_arango_error, skip=_SKIP)  # slow only
                    return document
                body = await resp.text()
                failed = ArangoQueryError("Get document", resp.status, body)
                if failed.error_num in _ABSENT_DOCUMENT_ERROR_NUMS or (resp.status == HttpStatusCode.NOT_FOUND.value and not body):
                    # an absent document is an answer: only a slow lookup writes a record
                    query_ended(self.logger, "arango", "get_document", started, describe=describe_arango_error, skip=_SKIP)
                    return None
                # A 404 with 1203 is a missing collection, and one with any other body (a proxy's page) is not ArangoDB's answer.
                query_ended(self.logger, "arango", "get_document", started, failed, describe=describe_arango_error, skip=_SKIP)
                if raise_on_error:
                    # A server that cannot serve now is retried by the indexer; any other answer is our query or deployment.
                    unreadable = (GraphUnavailableError if resp.status in _UNAVAILABLE_STATUSES else GraphQueryError)(
                        f"Could not read {collection}/{key}: "
                        f"ArangoDB answered {resp.status}"
                    )
                    # Not chained (a 410 cause would count as a lost attempt in the KB push retry): the class only.
                    error_class.mark_error(unreadable, error_class.classify_error(failed))
                    raise unreadable
                return None

        except GraphQueryError:
            # Raised just above; the generic handler would log it a second time
            # and, without the flag, swallow the very failure we chose to report.
            raise
        except Exception as e:
            query_ended(self.logger, "arango", "get_document", started, e, describe=describe_arango_error, skip=_SKIP)
            if raise_on_error:
                raise
            return None

    @_observed()
    @_logged("create_document")
    @_retries_write_conflicts
    async def create_document(
        self,
        collection: str,
        document: Dict,
        txn_id: Optional[str] = None
    ) -> Optional[Dict]:
        """
        Create a document.

        Args:
            collection: Collection name
            document: Document data
            txn_id: Optional transaction ID

        Returns:
            Optional[Dict]: Created document metadata

        Raises:
            Exception: If document creation fails
        """
        url = f"{self.base_url}/_db/{self.database}/_api/document/{collection}"

        headers = {"x-arango-trx-id": txn_id} if txn_id else {}

        session = await self._get_session()
        async with session.post(url, json=document, headers=headers) as resp:
            if resp.status in [HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value]:
                result = await resp.json()
                self._check_response_for_errors(result, "Create document")
                return result
            elif resp.status == HttpStatusCode.CONFLICT.value:
                error = await resp.text()
                # 409 is also a write conflict: the document was not written.
                if is_write_conflict(error):
                    raise Exception(f"Failed to create document (status={resp.status}): {error}")
                # Document already exists, treat as success
                return {"_key": document.get("_key")}
            else:
                error = await resp.text()
                raise Exception(f"Failed to create document (status={resp.status}): {error}")


    @_observed()
    @_record_schema_guarded
    @_logged("update_document")
    @_retries_write_conflicts
    async def update_document(
        self,
        collection: str,
        key: str,
        updates: Dict,
        txn_id: Optional[str] = None
    ) -> Optional[Dict]:
        """
        Update a document.

        Args:
            collection: Collection name
            key: Document key
            updates: Fields to update
            txn_id: Optional transaction ID

        Returns:
            Optional[Dict]: Updated document metadata

        Raises:
            Exception: If document update fails
        """
        url = self._document_url(collection, key)

        headers = {"x-arango-trx-id": txn_id} if txn_id else {}

        session = await self._get_session()
        async with session.patch(url, json=updates, headers=headers) as resp:
            if resp.status in [HttpStatusCode.OK.value, HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value]:
                result = await resp.json()
                self._check_response_for_errors(result, "Update document")
                return result
            else:
                error = await resp.text()
                raise Exception(f"Failed to update document (status={resp.status}): {error}")


    @_observed()
    @_record_schema_guarded
    async def patch_document_if_match(
        self,
        collection: str,
        key: str,
        updates: dict[str, Any],
        revision: str,
        txn_id: Optional[str] = None,
    ) -> bool:
        """Update a document with a plain ``PATCH`` that the server applies only while the document is still at ``revision``
        (``If-Match``). False when it has changed since (412); no AQL, so no query to plan. A write conflict is not
        retried here: the caller decides what a changed document means."""
        url = self._document_url(collection, key)
        headers = {"If-Match": revision}
        if txn_id:
            headers["x-arango-trx-id"] = txn_id
        session = await self._get_session()
        async with session.patch(url, json=updates, headers=headers) as resp:
            if resp.status in (HttpStatusCode.OK.value, HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value):
                self._check_response_for_errors(await resp.json(), "Conditional update document")
                return True
            error = await resp.text()
            if resp.status == 412 or is_write_conflict(error):
                return False
            raise Exception(f"Failed to update document (status={resp.status}): {error}")

    @_observed()
    @_logged("delete_document")
    @_retries_write_conflicts
    async def delete_document(
        self,
        collection: str,
        key: str,
        txn_id: Optional[str] = None
    ) -> bool:
        """
        Delete a document.

        Args:
            collection: Collection name
            key: Document key
            txn_id: Optional transaction ID

        Returns:
            bool: True if successful

        Raises:
            Exception: If document deletion fails
        """
        url = self._document_url(collection, key)

        headers = {"x-arango-trx-id": txn_id} if txn_id else {}

        session = await self._get_session()
        async with session.delete(url, headers=headers) as resp:
            if resp.status in [HttpStatusCode.OK.value, HttpStatusCode.ACCEPTED.value, HttpStatusCode.NO_CONTENT.value]:
                # Try to parse response for error checking
                try:
                    result = await resp.json()
                    self._check_response_for_errors(result, "Delete document")
                except (ValueError, TypeError, aiohttp.ContentTypeError):
                    # Response might be empty for successful deletes
                    pass
                return True
            else:
                error = await resp.text()
                raise Exception(f"Failed to delete document (status={resp.status}): {error}")


    # ==================== Query Operations ====================

    @_record_schema_guarded
    @_logged("execute_aql")
    @_retries_write_conflicts
    async def execute_aql(
        self,
        query: str,
        bind_vars: Optional[Dict[str, Any]] = None,
        txn_id: Optional[str] = None,
        batch_size: int = 1000,
        options: dict | None = None,
        max_runtime: float | None = None,
        client_timeout: float | None = None,
    ) -> list[Any]:
        """``_execute_aql``, bounded on a run's tool call by the call's remaining time (ERR-UX)."""
        return await bounded_read(
            "graph",
            self._execute_aql(query, bind_vars, txn_id, batch_size, options, max_runtime, client_timeout),
        )

    async def _execute_aql(
        self,
        query: str,
        bind_vars: Optional[dict] = None,
        txn_id: Optional[str] = None,
        batch_size: int = 1000,
        options: dict | None = None,
        max_runtime: float | None = None,
        client_timeout: float | None = None,
    ) -> List[Any]:
        """
        Execute AQL query.

        Args:
            query: AQL query string
            bind_vars: Query bind variables
            txn_id: Optional transaction ID
            batch_size: Batch size for cursor
            options: Cursor options, e.g. optimizer rules for one query
            max_runtime: Server-side limit in seconds; the server kills the
                query past it
            client_timeout: Seconds this client waits for the query and for
                each further page of its cursor; a server that stops answering
                cannot hold the caller, where ``max_runtime`` cannot fire.

        Returns:
            List[Dict]: Query results

        Raises:
            ArangoQueryError: The server rejected the query or a cursor fetch;
                carries the HTTP status and ArangoDB errorNum.
            Exception: Any other failure (connection, error flag in the body).
        """
        url = f"{self.base_url}/_db/{self.database}/_api/cursor"
        max_runtime = store_timeout(max_runtime)

        payload = {
            "query": query,
            "bindVars": bind_vars or {},
            "count": True,
            "batchSize": batch_size
        }
        if options or max_runtime is not None:
            payload["options"] = {
                **(options or {}),
                **({"maxRuntime": max_runtime} if max_runtime is not None else {}),
            }

        headers = {"x-arango-trx-id": txn_id} if txn_id else {}
        limit = {"timeout": aiohttp.ClientTimeout(total=client_timeout)} if client_timeout is not None else {}

        try:
            session = await self._get_session()
            async with session.post(url, json=payload, headers=headers, **limit) as resp:
                if resp.status not in [200, 201]:
                    error = await resp.text()
                    raise ArangoQueryError("Query failed", resp.status, error)

                result = await resp.json()
                self._check_response_for_errors(result, "Query execution")
                results = result.get("result", [])
                server_s = self._cursor_seconds(result)
                writes = self._cursor_writes(result)

                try:
                    # Handle cursor for large result sets
                    while result.get("hasMore"):
                        cursor_id = result.get("id")
                        cursor_url = f"{self.base_url}/_db/{self.database}/_api/cursor/{cursor_id}"

                        async with session.put(cursor_url, headers=headers, **limit) as cursor_resp:
                            if cursor_resp.status not in [200, 201]:
                                error = await cursor_resp.text()
                                raise ArangoQueryError("Cursor fetch failed", cursor_resp.status, error)

                            result = await cursor_resp.json()
                            self._check_response_for_errors(result, "Cursor fetch")
                            results.extend(result.get("result", []))
                            server_s = max(server_s, self._cursor_seconds(result))
                            writes = max(writes, self._cursor_writes(result))
                finally:
                    self._note_cursor_time(server_s)      # a failed page keeps the time already reported
        except BaseException:
            if ArangoHTTPClient.write_observer is not None and _MAY_WRITE.search(query):
                # a failed or abandoned query may have written (intermediate commits, or the server ran on); the query's error is the answer
                with contextlib.suppress(Exception):
                    await ArangoHTTPClient.write_observer("arangodb", ["*"], ddl=False, unsure=True)
            raise
        if writes and ArangoHTTPClient.write_observer is not None:
            await ArangoHTTPClient.write_observer("arangodb", ["*"], ddl=False)
        return results


    @staticmethod
    def _cursor_seconds(body: dict) -> float:
        """``extra.stats.executionTime`` of one cursor reply, in seconds (0 when it has none). The figure describes the query, not the page:
        a reply repeats it, or carries it only on the last page, so the pages of one cursor are not summed (the largest is the query's)."""
        seconds = ((body.get("extra") or {}).get("stats") or {}).get("executionTime")
        return float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else 0.0

    @staticmethod
    def _cursor_writes(body: dict) -> int:
        """``extra.stats.writesExecuted`` of one cursor reply (a streaming cursor gives it on its last page only)."""
        writes = ((body.get("extra") or {}).get("stats") or {}).get("writesExecuted")
        return writes if isinstance(writes, int) and not isinstance(writes, bool) else 0

    @staticmethod
    def _note_cursor_time(seconds: float) -> None:
        """The server's own time for one cursor, for the call being measured; a retried call adds its attempts up."""
        call = graph_call_metrics.current_call()
        if call is not None and seconds > 0:
            call.note_server(seconds * 1000.0)

    # ==================== Batch Operations ====================

    @_observed()
    @_record_schema_guarded
    @_sends_per_item
    @_logged("batch_insert_documents")
    async def batch_insert_documents(
    self,
    collection: str,
    documents: List[Dict[str, Any]],
    txn_id: Optional[str] = None,
    overwrite: bool = True,
    overwrite_mode: str = "update"  # New parameter: "replace", "update", "ignore", or "conflict"
) -> Dict[str, Any]:
        """
        Batch insert/update documents.

        Args:
            collection: Collection name
            documents: List of documents
            txn_id: Optional transaction ID
            overwrite: Whether to overwrite existing documents (legacy param, use overwrite_mode instead)
            overwrite_mode: How to handle existing documents:
                - "replace": Replace entire document (old behavior, destructive)
                - "update": Merge/partial update, preserves fields not in input (recommended)
                - "ignore": Keep existing document, ignore new one
                - "conflict": Return error if document exists

        Returns:
            Dict: Result with created/updated counts

        Raises:
            Exception: If any document operation fails
        """
        if not documents:
            return {"created": 0, "updated": 0, "errors": 0}

        url = f"{self.base_url}/_db/{self.database}/_api/document/{collection}"

        # Build params - overwriteMode takes precedence over legacy overwrite param
        params = {}
        if overwrite:
            params["overwriteMode"] = overwrite_mode
        else:
            params["overwrite"] = "false"

        headers = {"x-arango-trx-id": txn_id} if txn_id else {}

        async def send(batch: list[dict[str, Any]]) -> _Reply:
            session = await self._get_session()
            async with session.post(
                url,
                json=batch,
                params=params,
                headers=headers
            ) as resp:
                if resp.status in [HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value]:
                    return await resp.json()
                error = await resp.text()
                raise Exception(f"Batch insert failed (status={resp.status}): {error}")

        result = await _send_until_landed(documents, txn_id, send)
        if self.record_guard is not None and not txn_id and isinstance(result, list):
            # Items land one by one: the ones a guarded schema refused did not, the others did. Widen, then send only the refused ones.
            refused = await self._widen_for_refused_items(result)
            if refused:
                again = await _send_until_landed([documents[i] for i in refused], txn_id, send)
                if isinstance(again, list) and len(again) == len(refused):
                    for i, answer in zip(refused, again):
                        result[i] = answer

        # Check for errors in response
        self._check_response_for_errors(result, "Batch insert")

        # Count created vs updated based on response
        created_count = 0
        updated_count = 0
        error_count = 0

        if isinstance(result, list):
            for item in result:
                if isinstance(item, dict):
                    if item.get("error"):
                        error_count += 1
                    elif item.get("_oldRev"):
                        # Document had a previous revision = updated
                        updated_count += 1
                    else:
                        # New document = created
                        created_count += 1
        else:
            # Single document response
            created_count = 1

        return {
            "created": created_count,
            "updated": updated_count,
            "errors": error_count,
            "result": result
        }


    @_observed()
    @_record_schema_guarded
    @_sends_per_item
    @_logged("batch_upsert_documents")
    async def batch_upsert_documents(
        self,
        collection: str,
        rows: list[dict[str, Any]],
        txn_id: Optional[str] = None,
        drop: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Upsert documents whose update must not carry some keys (a record's insert-only fields).

        Each row is ``{"key", "insert", "new"}`` and optionally ``"patch"``: ``insert`` is the whole document, written when the key does
        not exist; the patch is what an existing document may be changed by, ``insert`` without the ``drop`` keys unless the row gives
        one (built only for a row that is patched, so a first ingest does not copy every document); ``new`` says the caller knows the
        key is not stored.

        The order of calls follows what the caller knows. A row that is known to be new is inserted first
        (``overwriteMode=conflict``) and is patched only when the insert finds the key stored. Any other row is patched first
        (``PATCH``, update only, one bulk call) and is inserted only when the patch answers 1202 (not found). So a re-sync is one
        call and a first ingest is one call. AQL ``UPSERT`` is not used: it ran a re-sync at 0.39 of this shape.

        Only the answers each call is meant to give are acted on: 1202 from a patch, and 1210 from an insert. Everything else
        raises (``_check_response_for_errors``), a write conflict (1200) inside a stream transaction included: the winner's
        uncommitted insert is invisible to the loser, so sending it through the patch would return 1202 and the insert 1200 again,
        and the write would loop or be lost while the transaction commits. The owner of the transaction runs it again. Outside a
        transaction 1200 is sent again by ``_send_until_landed``, a bounded number of times.
        """
        if not rows:
            return {"created": 0, "updated": 0, "errors": 0}
        base = f"{self.base_url}/_db/{self.database}/_api/document/{collection}"
        headers = {"x-arango-trx-id": txn_id} if txn_id else {}

        def sender(method: str, params: dict[str, str]) -> Callable[[list[dict[str, Any]]], Awaitable[_Reply]]:
            async def send(batch: list[dict[str, Any]]) -> _Reply:
                session = await self._get_session()
                async with session.request(method, base, json=batch, params=params, headers=headers) as resp:
                    if resp.status in [HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value]:
                        return await resp.json()
                    error = await resp.text()
                    raise Exception(f"Batch {method} failed (status={resp.status}): {error}")
            return send

        send_insert = sender("POST", {"overwriteMode": "conflict"})
        send_patch = sender("PATCH", {"keepNull": "false", "mergeObjects": "true", "ignoreRevs": "true"})

        async def run(docs: list[dict[str, Any]], send: Callable[[list[dict[str, Any]]], Awaitable[_Reply]]) -> list[Any]:
            answers = await _send_until_landed(docs, txn_id, send)
            if not isinstance(answers, list):
                raise Exception(f"Batch upsert: an unexpected reply: {answers}")
            if self.record_guard is not None and not txn_id:
                refused = await self._widen_for_refused_items(answers)
                if refused:
                    again = await _send_until_landed([docs[i] for i in refused], txn_id, send)
                    if isinstance(again, list) and len(again) == len(refused):
                        for i, a in zip(refused, again):
                            answers[i] = a
            return answers

        def unexpected(answers: list[Any], expected: int | None) -> list[Any]:
            return [a for a in answers if not (isinstance(a, dict) and a.get("error") and a.get("errorNum") == expected)]

        def patch_of(row: dict[str, Any]) -> dict[str, Any]:
            if "patch" in row:
                return row["patch"]
            return {k: v for k, v in row["insert"].items() if k not in drop and k != "_key"}

        def insert_of(row: dict[str, Any], *, after_miss: bool) -> dict[str, Any]:
            # A document inserted because its patch found nothing was deleted since the record was read: it is a new life of the
            # key, so it must not carry the id its earlier life held.
            if after_miss and "incarnationId" in drop and record_incarnation_write():
                return {**row["insert"], "incarnationId": new_incarnation_id()}
            return row["insert"]

        refound: set[str] = set()
        by_key: dict[str, dict[str, Any]] = {}
        for row in rows:
            # A key given more than once is written once: the later row wins for what it sets, the earlier rows' other fields stay,
            # and the key is patched first unless every row says it is new.
            earlier = by_key.get(row["key"])
            merged = row
            if earlier is not None:
                merged = {**earlier, **row, "insert": merge_same_id_record_docs(earlier["insert"], row["insert"]), "new": bool(earlier.get("new") and row.get("new"))}
                if "patch" in earlier or "patch" in row:
                    merged["patch"] = {**patch_of(earlier), **patch_of(row)}
            by_key[row["key"]] = merged
        rows = list(by_key.values())
        insert_keys = [r["key"] for r in rows if r.get("new")]
        patch_keys = [r["key"] for r in rows if not r.get("new")]
        created = updated = 0
        for _round in range(3):
            lost: list[str] = []          # inserts that found the key stored
            missed: list[str] = []        # patches that found nothing
            if insert_keys:
                answers = await run([insert_of(by_key[k], after_miss=k in refound) for k in insert_keys], send_insert)
                self._check_response_for_errors(unexpected(answers, ARANGO_UNIQUE_CONSTRAINT_VIOLATED), "Batch upsert")
                for k, a in zip(insert_keys, answers):
                    if isinstance(a, dict) and a.get("error"):
                        lost.append(k)
                    else:
                        created += 1
            to_patch = patch_keys + lost
            if to_patch:
                answers = await run([{"_key": k, **patch_of(by_key[k])} for k in to_patch], send_patch)
                self._check_response_for_errors(unexpected(answers, ARANGO_ERROR_DOCUMENT_NOT_FOUND), "Batch upsert")
                for k, a in zip(to_patch, answers):
                    if isinstance(a, dict) and a.get("error"):
                        missed.append(k)
                    else:
                        updated += 1
            if not missed:
                return {"created": created, "updated": updated, "errors": 0}
            insert_keys, patch_keys = missed, []
            refound.update(missed)
        raise Exception(f"Batch upsert did not settle after 3 rounds for keys {insert_keys[:5]}")

    @_observed()
    @_logged("batch_delete_documents")
    async def batch_delete_documents(
        self,
        collection: str,
        keys: List[str],
        txn_id: Optional[str] = None
    ) -> int:
        """
        Batch delete documents using ArangoDB's batch deletion endpoint.

        Args:
            collection: Collection name
            keys: List of document keys
            txn_id: Optional transaction ID

        Returns:
            int: Number of documents successfully deleted

        Raises:
            Exception: If batch deletion fails with errors
        """
        if not keys:
            return 0

        headers = {"x-arango-trx-id": txn_id} if txn_id else {}

        # ArangoDB batch delete endpoint
        url = f"{self.base_url}/_db/{self.database}/_api/document/{collection}"

        # Construct full document IDs
        document_ids = [f"{collection}/{key}" for key in keys]

        async def send(batch: list[str]) -> _Reply:
            session = await self._get_session()
            async with session.delete(
                url,
                headers=headers,
                json=batch  # Send array of document IDs in request body
            ) as resp:
                if resp.status in [HttpStatusCode.OK.value, HttpStatusCode.ACCEPTED.value]:
                    return await resp.json()
                error_text = await resp.text()
                raise Exception(f"Batch delete failed: HTTP {resp.status} - {error_text}")

        # A delete of an array always answers with one result per document.
        results = cast(list[dict[str, Any]], await _send_until_landed(document_ids, txn_id, send))

        # Results is an array of deletion results
        deleted_count = 0
        errors = []

        for idx, result in enumerate(results):
            # Check if this deletion was successful
            if result.get("error"):
                # Handle 404 as success (document already deleted)
                error_num = result.get("errorNum")
                if error_num == ARANGO_ERROR_DOCUMENT_NOT_FOUND:  # Document not found
                    deleted_count += 1
                    self.logger.debug(f"Document {document_ids[idx]} already deleted (404)")
                else:
                    error_msg = result.get("errorMessage", "Unknown error")
                    errors.append(f"Document {document_ids[idx]}: [{error_num}] {error_msg}")
            else:
                deleted_count += 1

        if errors:
            error_details = "; ".join(errors)
            raise Exception(f"Batch delete failed with {len(errors)} error(s): {error_details}")

        self.logger.debug(f"Batch deleted {deleted_count} documents from {collection}")
        return deleted_count


    # ==================== Edge Operations ====================

    @_observed()
    @_logged("create_edge")
    @_retries_write_conflicts
    async def create_edge(
        self,
        edge_collection: str,
        from_id: str,
        to_id: str,
        edge_data: Optional[Dict] = None,
        txn_id: Optional[str] = None
    ) -> Optional[Dict]:
        """
        Create an edge.

        Args:
            edge_collection: Edge collection name
            from_id: Source document ID (e.g., "users/123")
            to_id: Target document ID (e.g., "records/456")
            edge_data: Additional edge properties
            txn_id: Optional transaction ID

        Returns:
            Optional[Dict]: Created edge metadata

        Raises:
            Exception: If edge creation fails
        """
        url = f"{self.base_url}/_db/{self.database}/_api/document/{edge_collection}"

        edge_doc = edge_data.copy() if edge_data else {}
        edge_doc["_from"] = from_id
        edge_doc["_to"] = to_id

        headers = {"x-arango-trx-id": txn_id} if txn_id else {}

        session = await self._get_session()
        async with session.post(url, json=edge_doc, headers=headers) as resp:
            if resp.status in [HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value]:
                result = await resp.json()
                self._check_response_for_errors(result, "Create edge")
                return result
            elif resp.status == HttpStatusCode.CONFLICT.value:
                error = await resp.text()
                # 409 is also a write conflict: the edge was not written.
                if is_write_conflict(error):
                    raise Exception(f"Failed to create edge (status={resp.status}): {error}")
                # Edge already exists
                return {"_key": edge_doc.get("_key")}
            else:
                error = await resp.text()
                raise Exception(f"Failed to create edge (status={resp.status}): {error}")


    @_observed()
    async def delete_edge(
        self,
        edge_collection: str,
        from_id: str,
        to_id: str,
        txn_id: Optional[str] = None
    ) -> bool:
        """
        Delete an edge between two nodes.

        Args:
            edge_collection: Edge collection name
            from_id: Source document ID
            to_id: Target document ID
            txn_id: Optional transaction ID

        Returns:
            bool: True if successful
        """
        # First find the edge
        query = f"""
        FOR edge IN {edge_collection}
            FILTER edge._from == @from_id AND edge._to == @to_id
            RETURN edge._key
        """

        try:
            edge_keys = await self.execute_aql(query, {"from_id": from_id, "to_id": to_id}, txn_id)

            if edge_keys:
                url = f"{self.base_url}/_db/{self.database}/_api/document/{edge_collection}/{edge_keys[0]}"
                headers = {"x-arango-trx-id": txn_id} if txn_id else {}

                session = await self._get_session()
                async with session.delete(url, headers=headers) as resp:
                    return resp.status in [HttpStatusCode.OK.value, HttpStatusCode.ACCEPTED.value, HttpStatusCode.NO_CONTENT.value]

            return False

        except Exception as e:
            error_class.log_failure(self.logger, "db.edge.failed", e, backend="arango", op="delete_edge")
            return False

    # ==================== Collection Operations ====================

    async def collection_exists(self, collection_name: str, *, raise_on_error: bool = False) -> bool:
        """Check if collection exists. With ``raise_on_error``, only a 404 answers False: any other status or a
        transport error raises, so a failed check is never read as an absent collection."""
        url = f"{self.base_url}/_db/{self.database}/_api/collection/{collection_name}"

        try:
            session = await self._get_session()
            async with session.get(url) as resp:
                if raise_on_error and resp.status not in (HttpStatusCode.OK.value, HttpStatusCode.NOT_FOUND.value):
                    raise RuntimeError(f"Could not check collection '{collection_name}' (HTTP {resp.status})")
                return resp.status == HttpStatusCode.OK.value
        except Exception:
            if raise_on_error:
                raise
            return False

    async def create_collection(
        self,
        name: str,
        edge: bool = False,
        wait_for_sync: bool = False,
        schema: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Create a collection.

        Args:
            name: Collection name
            edge: Whether this is an edge collection
            wait_for_sync: Wait for data to be synced to disk
            schema: Optional JSON schema for document validation

        Returns:
            bool: True if successful
        """
        url = f"{self.base_url}/_db/{self.database}/_api/collection"

        payload: Dict[str, Any] = {
            "name": name,
            "type": 3 if edge else 2,  # 3 = edge, 2 = document
            "waitForSync": wait_for_sync,
        }
        if schema:
            payload["schema"] = schema

        try:
            session = await self._get_session()
            async with session.post(url, json=payload) as resp:
                if resp.status in [HttpStatusCode.OK.value, HttpStatusCode.CREATED.value]:
                    self.logger.info(f"Collection '{name}' created")
                    return True
                elif resp.status == HttpStatusCode.CONFLICT.value:
                    self.logger.debug(f"Collection '{name}' already exists")
                    return True
                else:
                    error = await resp.text()
                    self.logger.error(f"Failed to create collection: {error}")
                    return False

        except Exception as e:
            error_class.log_failure(self.logger, "db.schema.failed", e, backend="arango", op="create_collection")
            return False

    async def get_indexes(self, collection_name: str) -> list[dict]:
        """The indexes on a collection, as ArangoDB describes them. Raises when they cannot be read."""
        url = f"{self.base_url}/_db/{self.database}/_api/index?collection={collection_name}"
        session = await self._get_session()
        async with session.get(url) as resp:
            if resp.status != HttpStatusCode.OK.value:
                raise Exception(f"Could not list the indexes of {collection_name}: {await resp.text()}")
            body = await resp.json()
        return list(body.get("indexes", []))

    async def drop_index(self, index_id: str) -> None:
        """Drop the index ``index_id`` ("<collection>/<id>"). Raises when it cannot."""
        url = f"{self.base_url}/_db/{self.database}/_api/index/{index_id}"
        session = await self._get_session()
        async with session.delete(url) as resp:
            if resp.status not in (HttpStatusCode.OK.value, HttpStatusCode.NOT_FOUND.value):
                raise Exception(f"Could not drop index {index_id}: {await resp.text()}")

    async def ensure_ttl_index(self, collection_name: str, field: str, expire_after_s: int, *, name: str) -> None:
        """Create the TTL index on ``field`` (idempotent): the server removes a document once ``field``, a Unix time in seconds,
        is ``expire_after_s`` old; a document without a number there is never removed. Raises when it cannot be ensured."""
        url = f"{self.base_url}/_db/{self.database}/_api/index?collection={collection_name}"
        payload = {"type": "ttl", "fields": [field], "expireAfter": int(expire_after_s), "name": name}
        session = await self._get_session()
        async with session.post(url, json=payload) as resp:
            if resp.status not in (HttpStatusCode.OK.value, HttpStatusCode.CREATED.value):
                raise Exception(f"Could not ensure the TTL index of {collection_name}: {await resp.text()}")

    async def ensure_persistent_index(
        self,
        collection_name: str,
        fields: List[str],
        unique: bool = False,  # noqa: FBT001, FBT002 - positional, as callers have always passed it
        *,
        sparse: bool = False,
        name: str | None = None,
        in_background: bool = False,
    ) -> bool:
        """
        Create a persistent index on a collection (idempotent).

        Args:
            collection_name: Collection to index
            fields: List of field names for the compound index
            sparse: Leave out documents where any indexed field is null or
                missing, so an index over a rarely-set field stays small
            unique: Enforce uniqueness. Creation fails outright if the collection
                already holds duplicates, so callers must tolerate a False return.
            name: Index name, for queries that hint it. An index that already
                exists on the same fields keeps the name it has.
            in_background: Build without the collection's exclusive lock, so writes go
                on during the build; queries use the index once it is built
                (``get_indexes`` says ``isBuilding`` until then).

        Returns:
            bool: True if index exists or was created
        """
        url = f"{self.base_url}/_db/{self.database}/_api/index?collection={collection_name}"
        payload: dict[str, Any] = {
            "type": "persistent",
            "fields": fields,
            "unique": unique,
        }
        if sparse:
            payload["sparse"] = True
        if name:
            payload["name"] = name
        if in_background:
            payload["inBackground"] = True
        try:
            session = await self._get_session()
            async with session.post(url, json=payload) as resp:
                if resp.status in [HttpStatusCode.OK.value, HttpStatusCode.CREATED.value]:
                    self.logger.info(
                        f"Persistent index on {fields} in '{collection_name}' ensured"
                    )
                    return True
                else:
                    error = await resp.text()
                    self.logger.error(f"Failed to create index: {error}")
                    return False
        except Exception as e:
            error_class.log_failure(self.logger, "db.schema.failed", e, backend="arango", op="ensure_persistent_index")
            return False

    async def update_collection_schema(
        self,
        name: str,
        schema: Optional[Dict[str, Any]] = None,
        timeout: float | None = None,
    ) -> bool:
        """
        Update the schema validation for an existing collection. ``timeout`` (seconds) bounds the client's wait; the
        server may still apply the change later.

        Args:
            name: Collection name
            schema: JSON schema for validation (optional)

        Returns:
            bool: True if successful
        """
        if not schema:
            return True  # Nothing to update

        url = f"{self.base_url}/_db/{self.database}/_api/collection/{name}/properties"

        payload = {
            "schema": schema
        }

        # A properties change takes the collection's exclusive lock, which queues every new transaction that declares the
        # collection until the open ones end. A start that finds the rule already in place must not send it again.
        # ``timeout`` bounds the read and the write together: a caller may hold a lease only that long, so a write that
        # would start after it is not sent.
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        try:
            if _same_schema(await asyncio.wait_for(self.get_collection_schema(name), timeout), schema):
                self.logger.info(f"Schema for '{name}' is already in place, not rewritten")
                return True
        except TimeoutError:
            if deadline is not None:
                self.logger.warning("db.schema.read_timed_out", extra={"collection": name, "timeout_s": timeout})
                return False
            # no caller deadline: a read the session timed out is unreadable now, as below
        except Exception:
            pass  # unreadable now: write it, as before

        request_timeout = aiohttp.helpers.sentinel
        if deadline is not None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                self.logger.warning("db.schema.no_time_left", extra={"collection": name, "timeout_s": timeout})
                return False
            request_timeout = aiohttp.ClientTimeout(total=remaining)
        try:
            session = await self._get_session()
            async with session.put(url, json=payload, timeout=request_timeout) as resp:
                if resp.status == HttpStatusCode.OK.value:
                    self.logger.info(f"Schema updated for collection '{name}'")
                    return True
                else:
                    error_data = await resp.json()
                    error_msg = error_data.get("errorMessage", await resp.text())

                    # Check if schema is already configured (error code ARANGO_ERROR_SCHEMA_DUPLICATE or duplicate message)
                    error_num = error_data.get("errorNum", 0)
                    if error_num == ARANGO_ERROR_SCHEMA_DUPLICATE or "duplicate" in error_msg.lower():
                        self.logger.info(f"Schema for '{name}' already configured, skipping")
                        return True

                    self.logger.warning(f"Failed to update schema for '{name}': {error_msg}")
                    return False

        except Exception as e:
            error_msg = str(e)
            if str(ARANGO_ERROR_SCHEMA_DUPLICATE) in error_msg or "duplicate" in error_msg.lower():
                self.logger.info(f"Schema for '{name}' already configured, skipping")
                return True
            error_class.log_failure(self.logger, "db.schema.failed", e, backend="arango", op="update_collection_schema")
            return False

    async def ensure_computed_values(self, name: str, wanted: list[dict[str, Any]]) -> None:
        """Make the collection's computed values include ``wanted`` (by name), leaving any others as they are.

        Read first: a properties change takes the collection's exclusive lock (see ``update_collection_schema``), so one
        already in place is not sent again. Raises when the collection cannot be read or changed.
        """
        url = f"{self.base_url}/_db/{self.database}/_api/collection/{name}/properties"
        session = await self._get_session()
        async with session.get(url) as resp:
            if resp.status != HttpStatusCode.OK.value:
                raise RuntimeError(f"collection properties of {name} not read (HTTP {resp.status})")
            have = list((await resp.json()).get("computedValues") or [])
        by_name = {cv.get("name"): cv for cv in have}
        if all(_same_computed_value(by_name.get(cv["name"]), cv) for cv in wanted):
            return
        names = {cv["name"] for cv in wanted}
        payload = {"computedValues": [cv for cv in have if cv.get("name") not in names] + wanted}
        async with session.put(url, json=payload) as resp:
            if resp.status != HttpStatusCode.OK.value:
                raise RuntimeError(f"computed values of {name} not set (HTTP {resp.status})")

    @_observed(ddl=True)
    async def rename_collection(self, name: str, new_name: str) -> bool:
        """Rename a collection.

        Safe for a collection inside a named graph: ArangoDB updates the graph's
        edge definitions to the new name itself (verified on 3.12.4), so no
        gharial repair is needed afterwards.
        """
        url = f"{self.base_url}/_db/{self.database}/_api/collection/{name}/rename"

        try:
            session = await self._get_session()
            async with session.put(url, json={"name": new_name}) as resp:
                if resp.status == HttpStatusCode.OK.value:
                    self.logger.info(f"Renamed collection '{name}' -> '{new_name}'")
                    return True

                self.logger.warning(
                    f"Failed to rename collection '{name}' -> '{new_name}': "
                    f"{resp.status} {await resp.text()}"
                )
                return False

        except Exception as e:
            error_class.log_failure(self.logger, "db.schema.failed", e, backend="arango", op="rename_collection")
            return False

    @_observed(ddl=True)
    async def delete_collection(self, name: str) -> bool:
        """Drop a collection and everything in it."""
        url = f"{self.base_url}/_db/{self.database}/_api/collection/{name}"

        try:
            session = await self._get_session()
            async with session.delete(url) as resp:
                if resp.status == HttpStatusCode.OK.value:
                    self.logger.info(f"Dropped collection '{name}'")
                    return True

                self.logger.warning(
                    f"Failed to drop collection '{name}': "
                    f"{resp.status} {await resp.text()}"
                )
                return False

        except Exception as e:
            error_class.log_failure(self.logger, "db.schema.failed", e, backend="arango", op="delete_collection")
            return False

    @_observed(ddl=True)
    async def remove_edge_definition(self, graph_name: str, edge_collection: str) -> bool:
        """Take an edge collection out of a named graph, keeping the collection.
        True when the graph no longer names it (including when it never did)."""
        url = f"{self.base_url}/_db/{self.database}/_api/gharial/{graph_name}/edge/{edge_collection}"

        try:
            session = await self._get_session()
            async with session.delete(url) as resp:
                if resp.status in [
                    HttpStatusCode.OK.value, HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value,
                    HttpStatusCode.NOT_FOUND.value,
                ]:
                    return True

                self.logger.warning(
                    f"Failed to remove edge definition '{edge_collection}' from graph '{graph_name}': "
                    f"{resp.status} {await resp.text()}"
                )
                return False

        except Exception as e:
            error_class.log_failure(self.logger, "db.schema.failed", e, backend="arango", op="remove_edge_definition")
            return False

    # ==================== Graph Operations ====================

    async def get_collection_schema(self, name: str) -> dict | None:
        """The validation schema a collection holds now, or None when it has none."""
        url = f"{self.base_url}/_db/{self.database}/_api/collection/{name}/properties"
        session = await self._get_session()
        async with session.get(url) as resp:
            if resp.status != HttpStatusCode.OK.value:
                raise RuntimeError(
                    f"Could not read the properties of collection '{name}' (HTTP {resp.status})"
                )
            return (await resp.json()).get("schema") or None

    async def has_collection(self, name: str, *, raise_on_error: bool = False) -> bool:
        """
        Check if a collection exists.

        Args:
            name: Collection name
            raise_on_error: Raise on anything but a found or a missing collection (``collection_exists``)

        Returns:
            bool: True if collection exists, False otherwise
        """
        return await self.collection_exists(name, raise_on_error=raise_on_error)

    async def has_graph(self, graph_name: str) -> bool:
        """
        Check if a graph exists.

        Args:
            graph_name: Graph name

        Returns:
            bool: True if graph exists, False otherwise
        """
        return (await self.get_graph(graph_name)) is not None

    async def create_graph(
        self,
        graph_name: str,
        edge_definitions: List[Dict[str, Any]],
    ) -> bool:
        """
        Create a named graph with the given edge definitions.

        Args:
            graph_name: Graph name
            edge_definitions: List of edge definitions. Each dict must have:
                - "collection": edge collection name
                - "from": list of vertex collection names
                - "to": list of vertex collection names

        Returns:
            bool: True if successful
        """
        url = f"{self.base_url}/_db/{self.database}/_api/gharial"

        # Map to ArangoDB REST format: collection, from, to
        # Support both schema keys (edge_collection, from_vertex_collections, to_vertex_collections) and REST keys
        payload_definitions = [
            {
                "collection": ed.get("edge_collection", ed.get("collection", "")),
                "from": ed.get("from_vertex_collections", ed.get("from", [])),
                "to": ed.get("to_vertex_collections", ed.get("to", [])),
            }
            for ed in edge_definitions
        ]

        payload = {"name": graph_name, "edgeDefinitions": payload_definitions}

        try:
            session = await self._get_session()
            async with session.post(url, json=payload) as resp:
                if resp.status in [HttpStatusCode.OK.value, HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value]:
                    self.logger.info(f"Graph '{graph_name}' created")
                    return True
                elif resp.status == HttpStatusCode.CONFLICT.value:
                    self.logger.debug(f"Graph '{graph_name}' already exists")
                    return True
                else:
                    error = await resp.text()
                    self.logger.error(f"Failed to create graph: {error}")
                    return False
        except Exception as e:
            error_class.log_failure(self.logger, "db.schema.failed", e, backend="arango", op="create_graph")
            return False

    async def get_graph(self, graph_name: str) -> Optional[Dict]:
        """
        Get graph definition including edge definitions.

        Args:
            graph_name: Graph name

        Returns:
            Optional[Dict]: Graph definition with edgeDefinitions, or None if not found
        """
        url = f"{self.base_url}/_db/{self.database}/_api/gharial/{graph_name}"

        try:
            session = await self._get_session()
            async with session.get(url) as resp:
                if resp.status == HttpStatusCode.OK.value:
                    return await resp.json()
                elif resp.status == HttpStatusCode.NOT_FOUND.value:
                    self.logger.debug(f"Graph '{graph_name}' not found")
                    return None
                else:
                    error = await resp.text()
                    self.logger.error(f"Failed to get graph: {error}")
                    return None
        except Exception as e:
            error_class.log_failure(self.logger, "db.schema.failed", e, backend="arango", op="get_graph")
            return None

    # ==================== Helper Methods ====================

    async def _handle_response(self, resp: aiohttp.ClientResponse, operation: str) -> Optional[Dict]:
        """Helper to handle HTTP responses"""
        if resp.status in [HttpStatusCode.OK.value, HttpStatusCode.CREATED.value, HttpStatusCode.ACCEPTED.value]:
            return await resp.json()
        elif resp.status == HttpStatusCode.NOT_FOUND.value:
            return None
        else:
            error = await resp.text()
            self.logger.error(f"{operation} failed ({resp.status}): {error}")
            return None

