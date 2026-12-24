"""The record's paid calls, ambient for the parse that runs under it (like the paid run and the orphan guard)."""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.services.paid_calls.interface import PaidCalls, RunRef


@dataclass
class RemoteRecord:
    """A record whose paid calls run in core. Absent (``None``) means today's route: this process makes them."""

    paid: PaidCalls
    run: RunRef
    #: The handle ``table_model`` gave, once per record (see ``accessors.indexing_table_model``).
    table_handle: object | None = field(default=None, compare=False)


_remote: ContextVar[RemoteRecord | None] = ContextVar("paid_calls_remote_record", default=None)


def current_remote_record() -> RemoteRecord | None:
    return _remote.get()


@contextlib.contextmanager
def bound_remote_record(record: RemoteRecord) -> Iterator[None]:
    token = _remote.set(record)
    try:
        yield
    finally:
        _remote.reset(token)
