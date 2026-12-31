class GraphDBError(Exception):
    """Base exception for graph database failures."""


class GraphQueryError(GraphDBError):
    """Raised when a graph read could not be completed.

    Exists so callers can tell "the query ran and matched nothing" from "the
    query never ran". Returning an empty list for both makes a database that is
    down, a malformed query, or an expired transaction indistinguishable from a
    normal, expected empty result, and callers act on it: safety gates report
    "nothing in flight", paging loops stop as if complete, and resets report a
    finished cleanup.

    Raise it ``from`` the failure with a message of our own (ids, never the
    cause's text): a driver's text can quote bound values, and every line that
    formats this error prints its message.
    """


class GraphIndexNotReady(GraphQueryError):
    """Raised by a background scan whose index is missing or still populating: the scan is skipped for this pass.

    A hint the server cannot use is a notification, not an error, and the statement then runs on the planner's own plan, which on the scans that
    name an index is a scan of the whole label. A background job gains nothing from that answer and costs the store a great deal, so it asks first
    and skips (said once per index); a read that must answer keeps the unhinted twin (``_execute_hinted``)."""


class GraphUnavailableError(GraphQueryError):
    """The graph server answered that it cannot serve now (502/503/504: starting, recovering, or behind a proxy that
    lost it). The read never ran, so it says nothing about the data asked for: the indexer retries the record."""


class Neo4jUnavailableError(RuntimeError):
    """The Neo4j client could not reach the server: no driver, or a rebuilt driver that still cannot connect.

    A ``RuntimeError``, as these failures were before it existed, so every caller that catches one still does; not a
    ``GraphDBError``, so no handler of those starts catching it. The indexer retries the record.
    """


class GraphWriteError(GraphDBError):
    """A provider reported a write as failed (returned False) rather than raising.

    Raised inside a transaction block so the block rolls back: a reported
    failure would otherwise commit the writes around it.
    """


class PermissionVerificationUnavailableError(Exception):
    """The graph could not adjudicate which retrieved records a user may read.

    Raised rather than returning an empty map, because an empty map is also the
    honest answer when every candidate is denied — and the two need opposite
    responses: retry later versus "nothing you can read matched".

    Raise it ``from`` the failure with the default message, never ``str(exc)``:
    a driver's text (host, query, values) would travel in it to every log line
    and tool result that prints this error. The cause keeps type and text, and
    its chain is logged without messages (``log_failure`` and any ``exc_info``
    record), whether or not the graph client stamped the cause.
    """

    log_hide_text = True

    def __init__(self, message: str = "The graph could not verify access.") -> None:
        super().__init__(message)


class GraphLockUnavailableError(GraphDBError):
    """A write could not take the locks it needs, so nothing was attempted.

    Says nothing about the records involved: a caller that counts failures per
    record must not count this one.
    """


# The server-wide transaction memory pool ran out, or one transaction hit its own
# limit. Neither clears by sending the same statement again.
MEMORY_LIMIT_CODES = frozenset({
    "Neo.TransientError.General.MemoryPoolOutOfMemoryError",
    "Neo.TransientError.General.TransactionMemoryLimit",
})


class GraphMemoryLimitError(GraphDBError):
    """A bulk write was larger than the graph server's transaction memory pool.

    Sending it again fails the same way, so it is not a transient error and no
    retry loop runs it twice. Not a ``TransientError`` subclass on purpose, and
    raised outside the handler of the driver's error so that nothing in its
    ``__cause__`` / ``__context__`` chain looks transient either. The statement
    rolled back whole: whatever it was rewriting is as it was.

    ``groups`` names the groups an aggregated error left unwritten.
    """

    def __init__(
        self,
        message: str,
        *,
        operation: str | None = None,
        size: int | None = None,
        groups: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.size = size
        self.groups = groups or []


class KnowledgeHubListingTooLarge(GraphDBError):
    """The database gave up on a listing for want of memory.

    Raised for the whole-connector walk, so the caller can ask the user to open
    a folder or search instead. No partial page is ever returned for it: a cut-off
    candidate set would drop rows without saying so.
    """

    def __init__(self) -> None:
        super().__init__(
            "This view has too many records to list at once. Open a folder, or narrow by search."
        )


class KnowledgeHubListingBusy(GraphDBError):
    """The listing could not get what it needs right now: a walk waited too long for a turn, the database ran
    out of transaction memory because other requests held it, or the request's deadline passed (``timed_out``).
    Nothing is wrong with the request; retry."""

    # On the class, not stamped on the instance: a stamp says a client already logged it (``error_class.chain_stamped``).
    log_error_class = "unavailable"

    def __init__(self, *, out_of_memory: bool = False, ran_s: float | None = None, timed_out: bool = False) -> None:
        self.out_of_memory = out_of_memory
        # How long the statement itself ran before the database gave up, when that excludes a wait for its plan.
        self.ran_s = ran_s
        self.timed_out = timed_out
        super().__init__(
            "The listing took too long. Please try again in a moment." if timed_out
            else "The listing is busy right now. Please try again in a few seconds.")


class KnowledgeHubListingNotReady(GraphDBError):
    """A source whose copy in the typed graph has not been made yet (just connected, or right after an upgrade): its structure would be missing or partial,
    so it is not listed from. The knowledge hub answers it as an empty page marked ``preparing``; nothing is wrong with the request; ask again."""

    def __init__(self) -> None:
        super().__init__("This source is still being prepared. Try again in a moment.")


def is_out_of_memory(error: BaseException) -> bool:
    """Whether the database gave up on a statement for want of memory, however it was wrapped on the way up
    (an ``ExceptionGroup``, or another error raised ``from`` it)."""
    if isinstance(error, BaseExceptionGroup):
        return any(is_out_of_memory(e) for e in error.exceptions)
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if "OutOfMemoryError" in str(getattr(error, "code", "")) or getattr(error, "out_of_memory", False):
            return True
        error = getattr(error, "__cause__", None)
    return False


def listing_busy(error: BaseException) -> KnowledgeHubListingBusy | None:
    """The listing's own busy refusal behind ``error``, however it was wrapped on the way up (``check_access`` wraps whatever stopped it,
    a passed deadline too, in ``PermissionVerificationUnavailableError``), or None."""
    seen: set[int] = set()

    def find(error: BaseException | None) -> KnowledgeHubListingBusy | None:
        # A group can sit anywhere along the chain (a check that ran several tasks), so its members are searched at every link.
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            if isinstance(error, KnowledgeHubListingBusy):
                return error
            if isinstance(error, BaseExceptionGroup):
                for member in error.exceptions:
                    if (busy := find(member)) is not None:
                        return busy
            error = getattr(error, "__cause__", None)
        return None

    return find(error)


def is_graph_memory_refusal(exc: BaseException) -> bool:
    """The graph server's memory pool refused a write: a ``GraphMemoryLimitError``, or a driver
    error that carries one of the pool's status codes (a statement not marked as bulk keeps the
    driver's error)."""
    return isinstance(exc, GraphMemoryLimitError) or getattr(exc, "code", None) in MEMORY_LIMIT_CODES


class RecordSchemaNarrowError(GraphDBError):
    """A write to ``records`` was refused because the live collection schema is narrower than this process's.

    Transient: the schema is widened outside any transaction, and the owner of the transaction that was aborted
    runs it again. Nothing the transaction wrote was kept. A handler that logs a failure and goes on must let this
    one through (``_must_propagate``).
    """

    # Retried like a lost write conflict: nothing the aborted transaction wrote was kept.
    log_error_class = "conflict"


class TaxonomyNodeGoneError(GraphDBError):
    """The category, topic or language a record was to be linked to has been deleted meanwhile. The link was not written:
    write the node again and repeat the whole step. ``nodes``: the missing ones as (collection, id), where the store names them."""

    log_error_class = "conflict"

    def __init__(self, message: str = "", nodes: frozenset[tuple[str, str]] = frozenset()) -> None:
        super().__init__(message)
        self.nodes = nodes
