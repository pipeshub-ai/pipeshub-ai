"""Shared plumbing of the PostgreSQL graph provider: row helpers, the transaction worker, the base class every mixin builds on."""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import TYPE_CHECKING, Any

import msgspec

from app.config.constants.arangodb import UNSEARCHABLE_STATUSES, CollectionNames
from app.core.db.errors import DbTimeout, FailedTransaction, LockTimeout
from app.core.db.uow import QUERY_LOG_SKIP
from app.core.org_context import current_or_system, current_org_id, spawn_in_request
from app.exceptions.graph_db_exceptions import TaxonomyNodeGoneError
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError
from app.services.graph_db.common.containment import CONTAINMENT_RELATIONS
from app.services.graph_db.common.grant_locks import lock_targets
from app.utils.db_query_log import CALLER_FRAME, caller_origin

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from logging import Logger

    from app.core.db import KernelDB, Tx
    from app.core.org_context import OrgContext

_HIER = CONTAINMENT_RELATIONS
_IN_FAILED_TRANSACTION = "25P02"      # a statement sent after an earlier one aborted the transaction
_VALIDATOR = NodeSchemaValidator()
# The bound of the vetted lookups of graph_0007 and graph_0008 (value mentions: one more): a read that returns that many rows may be partial, and the caller reads with its own statement.
VETTED_BOUND = 100_000
_RECORDS_BY_MD5_PAGE = 10_000      # the function's largest LIMIT
_RECORDS_BY_MD5 = "/* pipeshub:graph.records_by_md5 */ SELECT node_id FROM graph.records_by_md5($1, $2)"
MENTIONS_BOUND = 100_001


class NotImplementedInPostgres(NotImplementedError):
    pass


def _j(v: Any) -> str:  # noqa: ANN401
    return json.dumps(v, default=str)


_DOC = msgspec.json.Decoder(dict)


def _doc(raw: Any) -> dict:  # noqa: ANN401
    if not isinstance(raw, str):
        return dict(raw)
    return _DOC.decode(raw)      # several times json's speed on the documents a chat's access checks read, and an integer wider than 64 bits stays whole


def _node(doc: dict, coll: str) -> dict:
    """The stored form: ``id`` instead of ``_key``, no ``_id``, a key when none was given."""
    d = dict(doc)
    if "_key" in d:
        d["id"] = d.pop("_key")
    d.pop("_id", None)
    d.setdefault("id", str(uuid.uuid4()))
    return d


def _arango(doc: dict, coll: str) -> dict:
    d = dict(doc)
    d["_key"] = d["id"]
    d["_id"] = f"{coll}/{d['id']}"
    return d


def _check_type_edge(collection: str, from_coll: str) -> None:
    """An ``isOfType`` edge starts at a record. The record listings probe these edges by (org, collection, record key, ``from_coll = 'records'``) so that
    the primary key bounds the probe on a store with no statistics; an edge from another collection would not be found by them. The schema pins it too (graph_0028: a
    CHECK, NOT VALID, so it judges the rows written from now on); the writers refuse first, with a message that names the cause."""
    if collection == "isOfType" and from_coll != "records":
        raise ValueError(f"an isOfType edge starts at a record, not at a {from_coll!r}")


def _edge(e: dict) -> tuple[str, str, str, str, dict]:
    """(from_coll, from_id, to_coll, to_id, props) of an edge in either shape."""
    if "_from" in e and "_to" in e:
        fc, fi = e["_from"].split("/", 1)
        tc, ti = e["_to"].split("/", 1)
    else:
        fc, fi, tc, ti = e.get("from_collection", ""), e.get("from_id", ""), e.get("to_collection", ""), e.get("to_id", "")
    if not (fc and fi and tc and ti):
        raise ValueError(f"edge without both ends: {e}")
    props = {k: v for k, v in e.items() if k not in ("_from", "_to", "from_id", "to_id", "from_collection", "to_collection")}
    return fc, fi, tc, ti, props


def _target_columns(grants: Sequence[tuple[str, str, str, str]]) -> list[list[str]]:
    """The collections and keys of the nodes whose app locks a write of ``grants`` takes (``common.grant_locks.lock_targets``), as the two
    arrays the lock binds: arrays the primary key takes as index conditions (a join to unnest() can be planned as a scan of the org's nodes)."""
    targets = lock_targets(grants)
    return [[c for c, _ in targets], [k for _, k in targets]]      # parallel: the statement takes the exact pairs


async def _hold_taxonomy_nodes(tx: Tx, org: str, nodes: set[tuple[str, str]]) -> None:
    """Lock the ``(collection, id)`` taxonomy nodes a transaction is about to link, until it ends, as a foreign key would: writers that link one node do not wait
    for each other, and a delete of the node (which checks for links under its own lock) sees the link or has taken the node before it was written."""
    held = await tx.fetch("""/* pipeshub:graph.hold_taxonomy_nodes */ SELECT coll, id FROM graph.nodes WHERE org_id = $1 AND coll = ANY($2::text[]) AND id = ANY($3::text[])
        ORDER BY coll, id FOR KEY SHARE""", org, sorted({c for c, _ in nodes}), sorted({i for _, i in nodes}))
    if gone := nodes - {(r["coll"], r["id"]) for r in held}:
        raise TaxonomyNodeGoneError(f"{len(gone)} of the {len(nodes)} taxonomy nodes to link are gone", frozenset(gone))


async def _lock_people(tx: Tx, org: str, people: list[str]) -> None:
    """Before people nothing links are removed: each one's email lock (``upsert_person_by_email``'s, which a writer of a grant from the person holds to its commit). A
    grant committed by then is seen by the next statement and keeps the person; a writer that comes later finds it gone and creates it."""
    await tx.execute("""/* pipeshub:graph.reap_lock_persons */ SELECT pg_advisory_xact_lock(hashtextextended('person:' || $1 || ':' || e.email, 0))
        FROM (SELECT DISTINCT p.doc->>'email' AS email FROM graph.nodes p WHERE p.org_id = $1 AND p.coll = 'person' AND p.id = ANY($2::text[])
          AND p.doc->>'email' IS NOT NULL ORDER BY 1) e""", org, people)


def _timeout_ms(timeout: float | None) -> int | None:
    """A per-statement limit in seconds (``check_access``, a gauge's count), in the milliseconds a unit of work takes."""
    return max(1, int(timeout * 1000)) if timeout is not None else None


# Edge collection -> the fields that make an edge a row of its own beside the pair's plain edge: an edge that sets one (not null or false) is
# keyed by the first such field (``_ekey``), so a write of the pair's plain edge (a sync rewriting a user's link to an app) never replaces it, and
# the pair's single-row readers read the plain row (``ekey = ''``). One module-level registry for the process, none here: a module that keeps
# such edges names its collection's fields when it is imported (``PARALLEL_EDGE_FIELDS[coll] = (...)``), before its provider writes one.
PARALLEL_EDGE_FIELDS: dict[str, tuple[str, ...]] = {}
# Collections whose edges have keys of their own (a hierarchy edge is its pair's ``ekey = ''`` row): ``_ekey`` refuses fields named for one.
_KEYED_COLLECTIONS = frozenset({"permission", CollectionNames.AUTHENTICATED_AS.value, CollectionNames.ENTITY_RELATIONS.value,
                                CollectionNames.NODE_RELATIONS.value, CollectionNames.LINK_REFS.value})


def _ekey(coll: str, props: dict) -> str:
    """What tells parallel edges of one pair apart: a link's relation type, a grant's type (a user's own grant and the organization's grant to
    the same record are two edges), an authenticated-as link's connector (one link per connector, as on the other stores), an entity relation's type (a record
    created by and assigned to one user holds two edges, as ``batch_create_entity_relations`` merges on Neo4j), the field of ``PARALLEL_EDGE_FIELDS`` an
    edge sets (an edge of its own beside the pair's plain one), a link reference's relation and part or ``at`` for a record's place at a link key (a soft
    delete changes that edge's kind in place); empty for the rest, one edge per pair."""
    if coll in PARALLEL_EDGE_FIELDS and coll in _KEYED_COLLECTIONS:      # checked here, however the registry was filled
        raise ValueError(f"{coll} edges have keys of their own; no field can key a parallel edge there")
    if coll == "permission":
        return str(props.get("type") or "")
    if coll == CollectionNames.AUTHENTICATED_AS.value:      # a directory link and an authenticator link of one pair are two edges
        return str(props.get("connectorId") or "") + (f"\x1f{props['via']}" if props.get("via") else "")
    if coll == CollectionNames.ENTITY_RELATIONS.value:
        return str(props.get("edgeType") or "")
    if coll == CollectionNames.LINK_REFS.value:
        if props.get("kind") in ("LIVES_AT", "LIVED_AT"):
            return "at"
        if props.get("kind") != "REFERS_TO" or props.get("relation") is None or props.get("part") is None:      # no key the link statements would find it by
            raise ValueError(f"a {coll} edge of kind {props.get('kind')!r} without a key: relation {props.get('relation')!r}, part {props.get('part')!r}")
        return f"REFERS_TO\x1f{props['relation']}\x1f{props['part']}"
    rt = props.get("relationshipType")
    if coll == CollectionNames.NODE_RELATIONS.value and rt not in (None, *_HIER):
        return f"{rt}\x1f{props['constraintName']}" if props.get("constraintName") else rt     # two foreign keys of one type between one pair are two edges
    return next((f for f in PARALLEL_EDGE_FIELDS.get(coll, ()) if props.get(f) is not None and props.get(f) is not False), "")    # 0 is a value


class TransactionClosed(RuntimeError):
    """A call on an explicit transaction that has already failed, been cancelled or been rolled back."""


class TransactionOrgMismatch(RuntimeError):
    """A call on an explicit transaction ran under another org than the one that began it."""


class _Txn:
    """One explicit transaction: a task that owns a unit of work and runs what it is handed, so the transaction and the callers'
    other (non-transaction) calls never nest.

    Whatever ends the task (the unit failing to open, a lost connection, a cancel, a rollback) resolves every call waiting on it with that
    error, and later calls fail at once; a caller is never left awaiting a task that is gone. Cancelling the calling task rolls the unit back and
    gives the connection up."""

    def __init__(self, db: KernelDB, ctx: OrgContext, *, snapshot: bool = False) -> None:
        self._db = db
        # a read-only repeatable-read unit: every call reads one snapshot (custom plans, as the listing's own reads)
        self.snapshot = snapshot
        # A write transaction (a sync slice) runs many short keyed statements: planned once per server connection, not on every call
        # (custom plans re-prune the 16 graph partitions each time, which costs more than running them). fetch_custom_plan still plans per call.
        self._opts: dict[str, Any] = {"isolation": "repeatable_read", "custom_plan": True} if snapshot else {"write": True, "generic_plan": True}
        self._who = (ctx.kind, ctx.org_id)       # the org the transaction began under; every call must run under it
        self._q: asyncio.Queue | None = None
        self._task: asyncio.Task | None = None
        self._ended: BaseException | None = None
        self._commit_origin = None  # the frame that asked for the commit, for its db.query record
        self._last_failure: Exception | None = None

    async def _main(self) -> None:
        try:
            async with (self._db.jobs_uow(**self._opts) if current_or_system().kind == "system" else self._db.uow(**self._opts)) as tx:
                while True:
                    item = await self._q.get()
                    if item in ("commit", "rollback"):
                        if item == "rollback":
                            raise _Rollback
                        CALLER_FRAME.set(self._commit_origin)  # this task's own context: the COMMIT below names its caller
                        break
                    fn, fut = item
                    try:
                        result = await fn(tx)
                    except Exception as e:      # the caller decides; the unit is the caller's to roll back
                        if getattr(e, "sqlstate", None) == _IN_FAILED_TRANSACTION and self._last_failure is not None:
                            # A caller went on after the failure that aborted the unit: raised from it, the later one is classified by it
                            # (a timeout is retried), as the Neo4j driver raises "Transaction failed" from what ended its transaction.
                            e.__cause__ = self._last_failure
                        else:
                            self._last_failure = e
                        if not fut.done():
                            fut.set_exception(e)
                    else:
                        self._last_failure = None       # an aborted unit fails every later statement, so a call that answered followed no failure
                        if not fut.done():
                            fut.set_result(result)
        except _Rollback:
            self._ended = TransactionClosed("the transaction was rolled back")
        except BaseException as e:   # the unit did not open, the connection was lost, the commit failed, or the task was cancelled
            if isinstance(e, FailedTransaction) and self._last_failure is not None:
                # The COMMIT of a unit a swallowed failure aborted: raised from that failure (not from the 25P02 its probe
                # met, which says nothing of why), as a later statement is above.
                e.__cause__ = self._last_failure
            self._ended = e
            if isinstance(e, asyncio.CancelledError):
                raise
        else:
            self._ended = TransactionClosed("the transaction was committed")
        finally:
            while self._q is not None and not self._q.empty():     # nobody is left waiting on a task that ended
                item = self._q.get_nowait()
                if isinstance(item, tuple) and not item[1].done():
                    item[1].set_exception(self._ended_error())

    def _ended_error(self) -> BaseException:
        e = self._ended
        return e if isinstance(e, Exception) else TransactionClosed("the transaction was cancelled")

    async def run(self, fn: Callable[[Tx], Awaitable[Any]]) -> Any:  # noqa: ANN401
        now = current_or_system()
        if (now.kind, now.org_id) != self._who:
            raise TransactionOrgMismatch(f"a transaction begun under org {self._who[1]} was used under org {now.org_id}")
        if self._ended is not None:
            raise self._ended_error()
        if self._task is None:
            self._q = asyncio.Queue()
            self._task = spawn_in_request(self._main())
        fut = asyncio.get_running_loop().create_future()
        from app.services.graph_db.postgres.kg.guard import current_writer
        writers = current_writer.get()      # the task keeps the context of the call that opened it: each call brings its own writer along
        # A task that fn spawns inherits the origin, keeping that frame and its locals alive while it runs.
        origin = caller_origin(QUERY_LOG_SKIP)

        async def as_this_caller(tx: Tx) -> Any:  # noqa: ANN401
            token = current_writer.set(writers)
            caller = CALLER_FRAME.set(origin)
            try:
                return await fn(tx)
            finally:
                CALLER_FRAME.reset(caller)
                current_writer.reset(token)
        await self._q.put((as_this_caller, fut))
        try:
            await asyncio.wait({fut, self._task}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            self._abandon()
            raise
        if fut.done():
            return fut.result()
        raise self._ended_error()      # the task ended without answering this call

    def _abandon(self) -> None:
        """The caller was cancelled: roll the unit back and release its connection (the task's unit exits on the cancel)."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            self._task.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def finish(self, how: str) -> None:
        if self._task is None:
            return
        if self._task.done():
            if how == "commit" and self._ended is not None and not isinstance(self._ended, TransactionClosed):
                raise self._ended      # a commit on a transaction that was lost is not a commit
            return
        if how == "commit":
            self._commit_origin = caller_origin(QUERY_LOG_SKIP)
        await self._q.put(how)
        await asyncio.wait({self._task})
        if how == "commit" and self._ended is not None and not isinstance(self._ended, TransactionClosed):
            raise self._ended


class _Rollback(Exception):
    pass


class PgBase:
    # Every graph write is checked with this. A provider whose build adds node fields (an App's access settings) names the
    # validator of its own registry here, as the Neo4j provider's ``validator``; the shared check would refuse those fields.
    _validator: NodeSchemaValidator = _VALIDATOR

    def __init__(self, logger: Logger, db: KernelDB, config_service: Any = None) -> None:  # noqa: ANN401
        self.logger, self._db = logger, db
        from app.services.graph_db.postgres.kg.flush import install as install_kg
        install_kg(db)        # the projection into kg: the guard before a graph write, the flush before COMMIT of the connectors service's unit
        self.config_service = config_service  # read by callers that build blob storage from the provider, as on Neo4j/Arango
        self._txns: dict[str, _Txn] = {}

    # ---- plumbing ----------------------------------------------------------------------------------------------
    async def _q(self, fn: Callable[[Tx], Awaitable[Any]], transaction: str | None, *, write: bool = False,
                 isolation: str = "read_committed", timeout_ms: int | None = None, generic_plan: bool = False, custom_plan: bool = False,
                 settings: Mapping[str, str] | None = None) -> Any:  # noqa: ANN401
        """``fn`` in the caller's transaction, or in a unit of its own (``isolation`` applies to that unit only);
        ``timeout_ms`` lowers that unit's statement limit (an open transaction keeps its own); ``generic_plan``: the unit's statements keep one
        plan per server connection (``KernelDB.run``), set with the unit's prologue; ``custom_plan``: each is planned for its own values;
        ``settings``: the planner settings of its first read (the same)."""
        if transaction:
            return await self._txn(transaction).run(fn)
        limit = {"timeout_ms": timeout_ms} if timeout_ms else {}
        if generic_plan:
            limit["generic_plan"] = True
        if custom_plan:
            limit["custom_plan"] = True
        if settings:
            limit["settings"] = settings
        # Fails closed: no ambient org raises MissingOrgContext. A system context (org enumeration at start-up) reads through the jobs role.
        return await self._db.run(fn, write=write, isolation=isolation, jobs=current_or_system().kind == "system", **limit)

    async def _validate_upserts(self, collection: str, docs: list[dict], transaction: str | None = None) -> None:
        """Check every document before the first write. A payload lacking required fields is legal only for a node that exists: one read per batch
        for those ids, and an absent one is a create without them."""
        merged: dict[Any, dict] = {}      # a repeated id is written as one merged document (last wins per field): that is what is checked
        for d in docs:
            key = d.get("id", d.get("_key"))        # as the validator reads it
            merged[key] = {**merged.get(key, {}), **d}
        lacking = {}
        for key, d in merged.items():
            if missing := self._validator.validate_node_upsert(collection, d):
                if not isinstance(key, str):
                    raise SchemaValidationError(collection, f"a document without an id lacks required fields {missing}")
                lacking[key] = missing
        if not lacking:
            return
        rows = await self._q(lambda tx: tx.fetch("/* pipeshub:graph.existing_keys_for_upsert */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[])",
                                                 current_org_id(), collection, list(lacking)), transaction)
        present = {r["id"] for r in rows}
        for key, missing in lacking.items():
            if key not in present:
                raise SchemaValidationError(collection, f"node '{key}' does not exist and the write lacks required fields {missing}")

    async def _system_read(self, fn: Callable[[Tx], Awaitable[Any]]) -> Any:  # noqa: ANN401
        """A cross-org read that goes through the vetted ``graph.system_*`` functions: the service's own role, no org bound, no jobs login."""
        async with self._db.runtime_uow() as tx:
            return await fn(tx)

    async def ping(self) -> None:
        """Raises unless the store answers: one constant select through the service's own role (what the health probe calls)."""
        await self._system_read(lambda tx: tx.fetchval("/* pipeshub:graph.ping */ SELECT 1"))

    async def connect(self) -> bool:
        return True  # the caller starts the KernelDB

    async def disconnect(self) -> bool:
        return True

    async def ensure_schema(self) -> bool:
        return True  # the migration branch `graph` owns the schema

    def _txn(self, transaction: str) -> _Txn:
        try:
            return self._txns[transaction]
        except KeyError:
            raise TransactionClosed(f"no open transaction {transaction}: it was never begun here, or it has ended") from None

    async def begin_transaction(self, read: list[str], write: list[str], explicit: bool | None = None) -> str:
        tid = str(uuid.uuid4())
        self._txns[tid] = _Txn(self._db, current_or_system())     # the org is fixed here
        return tid

    async def begin_snapshot(self) -> str:
        """A read-only transaction whose calls all read one snapshot; ended by :meth:`rollback_transaction`."""
        tid = str(uuid.uuid4())
        self._txns[tid] = _Txn(self._db, current_or_system(), snapshot=True)
        return tid

    async def run_in_transaction(self, transaction: str, fn: Callable[[Tx], Awaitable[Any]]) -> Any:  # noqa: ANN401
        """``fn`` on the open unit of an explicit transaction: what it writes commits or rolls back with the graph writes."""
        return await self._txn(transaction).run(fn)

    async def commit_transaction(self, transaction: str) -> None:
        self._txn(transaction)
        await self._txns.pop(transaction).finish("commit")

    async def rollback_transaction(self, transaction: str) -> None:
        t = self._txns.pop(transaction, None)
        if t:
            await t.finish("rollback")

    def is_write_conflict(self, error: BaseException) -> bool:
        return type(error).__name__ in ("SerializationConflict", "DeadlockDetected", "LockTimeout")

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return self.is_write_conflict(error)

    def is_transaction_timeout(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        """A statement that ran past its ``statement_timeout`` (which also bounds a lock wait when it is the shorter one), or no pooled
        connection in time: the unit rolled back whole, or never began. Also a failure raised from one (a statement or the COMMIT sent
        after a caller went on past the timeout, see ``_Txn``). A lock timeout is a transient conflict already. Like
        ``is_transient_error`` here it does not read ``explicit``: every PostgreSQL graph transaction is a real one, and a
        decorated method that runs statements outside one re-runs them as it does after a lock timeout."""
        seen: set[int] = set()
        cause: BaseException | None = error
        while cause is not None and id(cause) not in seen:
            if isinstance(cause, DbTimeout) and not isinstance(cause, LockTimeout):
                return True
            seen.add(id(cause))
            cause = cause.__cause__ or cause.__context__
        return False

    async def _one(self, sql: str, *args: Any, transaction: str | None = None) -> dict | None:  # noqa: ANN401
        r = await self._q(lambda tx: tx.fetchrow(sql, *args), transaction)
        return _doc(r["doc"]) if r else None

    async def _md5_candidates(self, md5: object, transaction: str | None = None) -> list[str] | None:
        """The ids of the org's records with this checksum, by the vetted read of graph_0043; the caller narrows its own statement to them by primary key.
        None when the read cannot answer whole (a checksum it refuses, or a full page): the caller then runs its statement unnarrowed."""
        if not isinstance(md5, str) or not 0 < len(md5) <= 200:
            return None
        rows = await self._q(lambda tx: tx.fetch(_RECORDS_BY_MD5, md5, _RECORDS_BY_MD5_PAGE), transaction)
        return None if len(rows) >= _RECORDS_BY_MD5_PAGE else [r["node_id"] for r in rows]

    @staticmethod
    def _shape(doc: dict, collection: str, fields: list[str] | None) -> dict:
        """``return_fields=["_key"]`` names the stored ``id`` (callers resolve records and paths that way)."""
        return {f: doc.get("id" if f == "_key" else f) for f in fields} if fields else _arango(doc, collection)


_PG_TRUE = frozenset({"t", "tr", "tru", "true", "y", "ye", "yes", "on", "1"})
_PG_FALSE = frozenset({"f", "fa", "fal", "fals", "false", "n", "no", "of", "off", "0"})


def _pgbool(v: object) -> bool:
    """``coalesce((doc->>key)::boolean, false)`` for a stored value, including its refusal: JSON null or absent is false, a boolean is itself, a string or an
    integer reads as PostgreSQL reads its text (case-insensitive, prefixes of true/false/yes/no/on/off, 1 and 0, trimmed of ASCII blanks only), and anything
    else (another text, a float, an array, an object) raises as the cast does, so an unreadable flag never reads as "live"."""
    if v is None or isinstance(v, bool):
        return bool(v)
    if isinstance(v, (str, int)):
        t = str(v).strip(" \t\n\r\v\f").lower()
        if t in _PG_TRUE:
            return True
        if t in _PG_FALSE:
            return False
    raise ValueError("a document flag is not a boolean")


def _field(name: str) -> str:
    return "id" if name == "_key" else name


def _expected(expected: dict) -> dict:
    """What a conditional write compares, by its stored field names."""
    return {_field(name): value for name, value in expected.items()}


def _match(filters: dict | None, in_filters: dict | None, first: int, n: str = "n") -> tuple[str, list]:
    """Equality and membership predicates on ``{n}.doc`` as SQL using parameters ``$first``... and their values."""
    sql, args = "", []
    if filters:
        sql += f""" AND NOT EXISTS (SELECT 1 FROM unnest(${first}::text[], ${first + 1}::text[]) f(k, v)
            WHERE {n}.doc->f.k IS DISTINCT FROM f.v::jsonb)"""
        args += [[_field(k) for k in filters], [_j(v) for v in filters.values()]]
        first += 2
    if in_filters:
        sql += f""" AND NOT EXISTS (SELECT 1 FROM jsonb_each(${first}::jsonb) f WHERE NOT EXISTS
            (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = {n}.doc->f.key))"""
        args.append(_j({_field(k): list(v) for k, v in in_filters.items()}))
    return sql, args


# A code file carries its record's connector and record group (the scoped path lookup reads them). A write that sets either on a record
# copies them onto its code file in the same transaction, after the write: the copy reads the record as this transaction left it (its row
# is locked until the commit, so a concurrent writer waits and copies after it), and writes only a code file that differs.
SCOPE_FIELDS = ("connectorId", "recordGroupId")
CODE_FILE = "CODE_FILE"
_SYNC_CODE_FILE_SCOPE = """/* pipeshub:graph.sync_code_file_scope */ UPDATE graph.nodes c
    SET doc = c.doc || jsonb_build_object('connectorId', r.doc->'connectorId', 'recordGroupId', r.doc->'recordGroupId')
    FROM graph.nodes r WHERE c.org_id = $1 AND c.coll = 'codeFiles' AND c.id = ANY($2::text[]) AND r.org_id = $1 AND r.coll = 'records' AND r.id = c.id
      AND r.doc->>'recordType' = 'CODE_FILE'
      AND (c.doc->'connectorId' IS DISTINCT FROM r.doc->'connectorId' OR c.doc->'recordGroupId' IS DISTINCT FROM r.doc->'recordGroupId')"""


# One statement for the groups the code records name and their parents (a repo is found by its parent's key, and a child can be keyed under an
# unkeyed parent, so the parents are read whatever the child holds): each statement costs its planning on the partitioned table.
_CODE_RECORD_GROUPS = """/* pipeshub:graph.code_record_groups */ WITH g AS (SELECT g.id, g.doc->>'groupName' AS name, g.doc->>'repoKey' AS key, g.doc->>'connectorId' AS conn,
        g.doc->>'parentExternalGroupId' AS ext, false AS is_parent
    FROM graph.nodes g WHERE g.org_id = $1 AND g.coll = 'recordGroups' AND g.doc->>'groupName' IS NOT NULL
      AND g.id = ANY(ARRAY(SELECT DISTINCT r.doc->>'recordGroupId' FROM graph.nodes r
                           WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[]) AND r.doc->>'recordType' = 'CODE_FILE'))),
    p AS (SELECT p.id, p.doc->>'groupName' AS name, p.doc->>'repoKey' AS key, p.doc->>'connectorId' AS conn, p.doc->>'externalGroupId' AS ext, true AS is_parent
    FROM graph.nodes p WHERE p.org_id = $1 AND p.coll = 'recordGroups' AND p.doc->>'groupName' IS NOT NULL
      AND p.doc->>'externalGroupId' = ANY(ARRAY(SELECT DISTINCT ext FROM g WHERE ext IS NOT NULL)))
    SELECT * FROM g UNION ALL SELECT * FROM p"""
# The distinct group ids and parent external ids are collected first (an init plan, run once) and each row is then a probe by id or by external group id, so the
# plan does not depend on the partition's statistics (a join over the org's groups read every group per record). A parent of another connector with the same
# external id comes back too and is dropped by the caller, which keeps only a parent whose (connector, external id) a named group has.
_STAMP_REPO_KEYS = """/* pipeshub:graph.stamp_repo_keys */ UPDATE graph.nodes g SET doc = g.doc || jsonb_build_object('repoKey', k.key)
    FROM unnest($2::text[], $3::text[], $4::text[]) k(id, name, key)
    WHERE g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = k.id AND g.doc->>'groupName' = k.name AND g.doc->>'repoKey' IS DISTINCT FROM k.key"""


async def _sync_code_file_scope(tx: Tx, org: str, record_ids: list[str]) -> None:
    """Copy the scope of these records, as this transaction left them, onto the code files of the code records among them, and give the record groups
    they name, and those groups' parents, the ``repoKey`` their name derives where it is missing or differs (a group written or renamed by an older build)."""
    if not record_ids:
        return
    ids = sorted(set(record_ids))
    await tx.execute(_SYNC_CODE_FILE_SCOPE, org, ids)
    from app.models.entities import repo_key
    rows = list(await tx.fetch(_CODE_RECORD_GROUPS, org, ids))
    wanted = {(r["conn"], r["ext"]) for r in rows if not r["is_parent"] and r["conn"] and r["ext"]}
    named = {r["id"]: (r["name"], r["key"]) for r in rows if not r["is_parent"] or (r["conn"], r["ext"]) in wanted}
    stale = {i: n for i, (n, k) in named.items() if k != repo_key(n)}
    if stale:
        await tx.execute(_STAMP_REPO_KEYS, org, list(stale), list(stale.values()), [repo_key(n) for n in stale.values()])
        from app.migrations.code_path_scope_migration import skipped_key
        # A skipped org's wait is over (it stays skipped, on the per-org path): its rows are being repaired.
        await tx.execute("""/* pipeshub:graph.mark_skipped_org_due */ UPDATE graph.nodes SET doc = doc || '{"retryAt": 0}'::jsonb
                            WHERE org_id = $1 AND coll = 'syncPoints' AND doc->>'syncPointKey' = $2""", org, skipped_key(org))


def _hot(collection: str, filters: dict | None) -> tuple[str, tuple[str, ...]] | None:
    """The vetted read (graph_0003) that serves a lookup by an indexed key of the document, as ``(function, its leading arguments)``, or None when the
    filters name none of them (or exceed what the function accepts). Row-level security hides the expression indexes (graph_0001) from a plain statement."""
    f = filters or {}
    if not 0 < len(f) <= 32 or not all(0 < len(k) <= 200 for k in f):
        return None
    rec, conn, name, path, group, key, parent, thread = (f.get(k) if isinstance(f.get(k), str) else "" for k in (
        "recordId", "connectorId", "nameFolded", "filePath", "recordGroupId", "repoKey", "parentExternalGroupId", "threadId"))
    status = f.get("indexingStatus")
    if collection == "records" and 0 < len(conn) <= 200 and status in UNSEARCHABLE_STATUSES:     # graph_0056
        return "records_by_status_page", (conn, status)
    if collection == "blocks" and 0 < len(rec) <= 200:
        return "blocks_by_record", (rec,)
    if collection == "blocks" and 0 < len(conn) <= 200 and 0 < len(name) <= 1000:
        return "blocks_by_name", (conn, name)
    if collection == "codeFiles" and 0 < len(path) <= 4096 and 0 < len(conn) <= 200:     # graph_0025: within the connector, and the repo
        return ("code_files_by_repo", (conn, group, path)) if 0 < len(group) <= 200 else ("code_files_by_scope", (conn, path))
    if collection == "codeFiles" and 0 < len(path) <= 4096:
        return "code_files_by_path", (path,)
    if collection == "recordGroups" and "repoKey" in f and isinstance(f["repoKey"], str) and len(key) <= 1000:
        return "record_groups_by_repo_key", (key,)
    if collection == "recordGroups" and 0 < len(conn) <= 200 and 0 < len(parent) <= 1000:
        return "record_groups_by_parent", (conn, parent)
    if collection == "mails" and 0 < len(thread) <= 1000:       # graph_0052
        return "mails_by_thread", (thread,)
    return None


_LINK_COLLS = ["nodeRelations", "recordLinks"]  # a link is a nodeRelations row with a link type, or a recordLinks row


def _edge_scope(collection: str, *, pair: bool = False) -> tuple[list[str], int]:
    """The physical collections and the kind of row a logical edge collection stands for, one rule for every reader and deleter (as ``Neo4jProvider``'s
    relationship types): ``recordLinks`` is the links, whichever collection holds them (kind 2); ``nodeRelations`` is the hierarchy edge for one pair
    (kind 1, also for ``delete_all_edges_for_node``) and the hierarchy and the links for the node-wide reads and ``delete_edges_from`` / ``_to`` (kind 0);
    any other collection is itself (kind 0)."""
    if collection == "recordLinks":
        return _LINK_COLLS, 2
    if collection == "nodeRelations":
        return (["nodeRelations"], 1) if pair else (_LINK_COLLS, 0)
    return [collection], 0
