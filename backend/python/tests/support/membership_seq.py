"""In-memory stand-ins for the membership token store and the graph that holds the refused mark.

``InMemoryMembershipSeq`` is a ``MembershipSeqStore`` with the same contract as the Redis and ``pg_state`` ones, plus switches to make
it refuse, raise or hang, so a test can drive every failure the product code must treat as "unknown"."""

from __future__ import annotations

import asyncio
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence


class InMemoryMembershipSeq:
    def __init__(self) -> None:
        self.keys: dict[str, str] = {}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fail_open = self.fail_bump = self.fail_confirm = False
        self.hang_confirm = False

    async def open_token(self, vrid: str) -> str | None:
        self.calls.append(("open", (vrid,)))
        if self.fail_open:
            raise ConnectionError("store down")
        if vrid in self.keys:
            return None
        self.keys[vrid] = token = "b:" + uuid.uuid4().hex
        return token

    async def confirm_token(self, vrid: str, token: str) -> bool:
        self.calls.append(("confirm", (vrid, token)))
        if self.hang_confirm:
            await asyncio.sleep(30)
        if self.fail_confirm:
            raise ConnectionError("store refuses writes")
        if self.keys.get(vrid) == token:
            return True
        return False

    async def bump(self, vrids: Sequence[str]) -> None:
        self.calls.append(("bump", tuple(vrids)))
        if self.fail_bump:
            raise ConnectionError("store refuses writes")
        for v in vrids:
            if v in self.keys:
                self.keys[v] = "s:" + uuid.uuid4().hex

    def bumps(self) -> list[tuple[str, ...]]:
        return [args for name, args in self.calls if name == "bump"]


class InMemoryMarkGraph:
    """The two graph calls the refused mark uses, over a dict."""

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.fail_read = self.fail_write = False
        self.reads = 0
        self.writes: list[dict[str, Any]] = []

    async def get_document(self, key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict[str, Any] | None:
        self.reads += 1
        if self.fail_read:
            raise ConnectionError("graph unreadable")
        return self.docs.get((collection, key))

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> bool:
        if self.fail_write:
            return False
        for n in nodes:
            self.writes.append(dict(n))
            self.docs[(collection, n["id"])] = {**self.docs.get((collection, n["id"]), {}), **n}
        return True


class RecordingCounter:
    """A counter handle that remembers each ``inc`` (its labels), for tests of what the product code counts."""

    def __init__(self) -> None:
        self.incs: list[tuple[str, ...]] = []

    def inc(self, *labels: str, value: float = 1.0) -> None:
        self.incs.append(labels)

    def count(self, *labels: str) -> int:
        return self.incs.count(labels)
