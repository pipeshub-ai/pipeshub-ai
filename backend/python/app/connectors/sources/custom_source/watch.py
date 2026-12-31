"""What is watched about custom sources: counters, gauges and one log line per push, job and sweep.

Metric labels are a route or a refusal code, each from a closed set. Log lines name a source and a credential by their ids
and carry counts, bytes and time. Neither ever holds a name, an e-mail address, an organisation id or a client's own id.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from fastapi.routing import APIRoute

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

    from fastapi import Request, Response

ROUTES = (
    "groups", "containers", "items", "items_access", "delete", "access_changes", "uploads", "uploads_complete",
    "source", "status", "problems", "other",
)
#: The refusal codes of the push contract, of a whole request and of one entry. Anything else counts as ``other``.
CODES = frozenset({
    "invalid_request", "not_authenticated", "wrong_credential", "not_found", "not_offered", "body_timeout",
    "source_paused", "source_deleting", "not_supported_yet", "settings_changed", "body_too_large",
    "unsupported_media_type", "if_match_required", "too_many_requests", "server_busy",
    "invalid_entry", "duplicate_id", "version_out_of_range", "item_deleted", "stale_version", "stale_access_version",
    "version_conflict", "access_conflict", "base_version_mismatch", "kind_conflict", "has_children", "too_many_grants",
    "too_many_items", "groups_not_supported", "group_id_retired", "org_grants_not_supported", "access_required", "restore_incomplete",
    "nothing_to_remove", "attribute_invalid", "content_ref_invalid", "content_missing", "upload_not_found",
    "size_mismatch", "type_not_allowed", "file_too_large", "not_uploaded", "text_too_large", "container_not_found",
    "parent_in_other_container", "parent_cycle", "too_deep", "not_processed", "access_applying", "entity_deleting",
    "too_many_uploads", "other",
})

_PREFIX = "pipeshub_custom_source_"
REQUESTS = _PREFIX + "requests_total"
REQUEST_SECONDS = _PREFIX + "request_seconds_total"
IN_WORK = _PREFIX + "requests_in_work"
PLACE_WAIT_SECONDS = _PREFIX + "place_wait_seconds_total"
COMMIT_SECONDS = _PREFIX + "commit_seconds_total"
COMMITS = _PREFIX + "commits_total"
RETRIES = _PREFIX + "write_retries_total"
REFUSALS = _PREFIX + "refusals_total"
REMOVED = {k: f"{_PREFIX}{k}_removed_total" for k in ("uploads", "rows")}
UNSENT = _PREFIX + "unsent_events"
NOT_INDEXED_AGE = _PREFIX + "oldest_not_indexed_seconds"
EXPIRED_AGE = _PREFIX + "oldest_expired_row_seconds"
CLOSED_WITHOUT_REASON = _PREFIX + "closed_without_reason"
CLOSE_FAILED = _PREFIX + "close_failed_total"
CHANGE_HEAD_AGE = "pipeshub_change_log_head_age_seconds"
FILTER_REFUSED = "pipeshub_search_filter_refused_total"

# Totals since this process started. Seeded with zero where an alert or a rate reads the series from its first rise.
_SEEDS: dict[tuple[str, tuple[str, ...]], float] = {
    **{(name, (route,)): 0 for name in (REQUESTS, REQUEST_SECONDS, PLACE_WAIT_SECONDS) for route in ROUTES},
    **{(name, ()): 0 for name in (COMMIT_SECONDS, COMMITS, RETRIES, CLOSE_FAILED, FILTER_REFUSED, *REMOVED.values())},
}
_counts: Counter[tuple[str, tuple[str, ...]]] = Counter(_SEEDS)
_in_work: Counter[str] = Counter()
_gauges: dict[str, tuple[float, float]] = {}  # name: (value, monotonic time after which it is no longer served)


class _NoIdentity(logging.Filter):
    """The platform stamps the bound organisation and user on every line; these lines say which source, nothing more."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key in ("org_id", "user_id"):
            getattr(record, "_log_ctx", {}).pop(key, None)
        record.__dict__.pop("organization_id_hash", None)
        return True


logger = logging.getLogger("app.custom_source.watch")
logger.addFilter(_NoIdentity())

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _id(value: object) -> str:
    """A source or credential id as it may be logged; anything that could be a name or an address is not one."""
    return value if isinstance(value, str) and _ID.fullmatch(value) else "invalid"


def _route(route: str) -> str:
    return route if route in ROUTES else "other"


def refused(code: object) -> None:
    _counts[REFUSALS, (code if code in CODES else "other",)] += 1


def place_waited(route: str, seconds: float) -> None:
    _counts[PLACE_WAIT_SECONDS, (_route(route),)] += seconds


@contextlib.contextmanager
def timed_commit() -> Iterator[None]:
    started = time.monotonic()
    try:
        yield
    finally:
        _counts[COMMIT_SECONDS, ()] += time.monotonic() - started
        _counts[COMMITS, ()] += 1


def retried() -> None:
    """One writing transaction is tried again after a conflict."""
    _counts[RETRIES, ()] += 1


def close_failed(source_id: str) -> None:
    """A source that has to be closed could not be, or not together with the reason that lets it be opened again."""
    _counts[CLOSE_FAILED, ()] += 1
    logger.error("custom_source.close_failed source=%s the source or the reason it is closed for could not be stored",
                 _id(source_id))


def search_filter_refused() -> None:
    _counts[FILTER_REFUSED, ()] += 1


def set_gauge(name: str, value: float, fresh_seconds: float) -> None:
    """``name`` is served as ``value`` for ``fresh_seconds``: a process that stops measuring stops saying."""
    _gauges[name] = (float(value), time.monotonic() + fresh_seconds)


@contextlib.contextmanager
def request(route: str) -> Iterator[None]:
    """One request in work: counted, timed, and its refusal counted by code."""
    route = _route(route)
    started = time.monotonic()
    _in_work[route] += 1
    try:
        yield
    except HTTPException as error:
        detail = error.detail
        refused(detail.get("reasonCode") if isinstance(detail, dict) else "other")
        raise
    finally:
        _in_work[route] -= 1
        _counts[REQUESTS, (route,)] += 1
        _counts[REQUEST_SECONDS, (route,)] += time.monotonic() - started


def route_of(path: str) -> str:
    """The label of a push route's path template: what follows ``/ingest``."""
    tail = path.rpartition("/ingest")[2].strip("/").replace("/", "_")
    return _route(tail or "source")


class WatchedRoute(APIRoute):
    """An API route whose requests are watched. A route class of the push router is built on this."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()
        route = route_of(self.path)

        async def watched(req: Request) -> Response:
            with request(route):
                return await handler(req)

        return watched


def log_write(source_id: str, credential_id: str, route: str, results: Iterable[Mapping[str, Any]], size: object,
              seconds: float) -> None:
    """One push: how many entries, how many refused and why, the bytes of its body and its time. It runs after the commit,
    so it never raises: a line that cannot be written must not turn a finished push into an error."""
    digits = str(size)[:13]
    with contextlib.suppress(Exception):
        entries, codes = 0, Counter()
        for result in results:
            entries += 1
            error = result.get("error")
            if error:
                code = error.get("code")
                codes[code if code in CODES else "other"] += 1
                refused(code)
        logger.info(
            "custom_source.write source=%s cred=%s route=%s items=%d refused=%d codes=%s bytes=%d ms=%d",
            _id(source_id), _id(credential_id), _route(route), entries, sum(codes.values()),
            ",".join(f"{code}:{n}" for code, n in sorted(codes.items())) or "-",
            int(digits) if digits.isdecimal() and len(digits) <= 12 else 0, int(seconds * 1000),
        )


def log_sweep(source_id: str, kind: str, deleted: int, failed: int, seconds: float) -> None:
    if kind in REMOVED:
        _counts[REMOVED[kind], ()] += deleted
    logger.info(
        "custom_source.sweep source=%s kind=%s deleted=%d failed=%d ms=%d",
        _id(source_id), kind if kind in ("uploads", "rows") else "other", deleted, failed, int(seconds * 1000),
    )


def log_files_left(source_id: str, count: int, upload_ids: list[str]) -> None:
    logger.warning(
        "custom_source.files_left source=%s count=%d reason=storage_changed uploads=%s",
        _id(source_id), count, ",".join(map(_id, upload_ids)),
    )


def log_backlog(source_id: str, not_indexed: int, oldest_seconds: float) -> None:
    logger.info(
        "custom_source.backlog source=%s not_indexed=%d oldest_s=%d", _id(source_id), not_indexed, int(oldest_seconds))


def log_closed_without_reason(source_id: str) -> None:
    logger.error("custom_source.closed_without_reason source=%s", _id(source_id))


def metrics_snapshot() -> dict[str, list[list[Any]]]:
    """This process's series as the operators' exporter takes them: ``{name: [[labels], value], ...}``."""
    out: dict[str, list[list[Any]]] = {}
    for (name, labels), value in list(_counts.items()):     # copied: read from the exporter's thread
        out.setdefault(name, []).append([list(labels), float(value)])
    for route, value in list(_in_work.items()):
        out.setdefault(IN_WORK, []).append([[route], float(value)])
    now = time.monotonic()
    for name, (value, until) in list(_gauges.items()):
        if now <= until:
            out[name] = [[[], value]]
    return out


def reset() -> None:
    """For tests."""
    _counts.clear()
    _counts.update(_SEEDS)
    _in_work.clear()
    _gauges.clear()
