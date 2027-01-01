"""What limits a chat or agent run, over a reference world: the run's own filters, and what of the world lies inside them. The
reference is then asked of the records inside alone."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest import mock

from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

COLLECTION, CONNECTOR = w.RECORD_LEVEL_APP, w.APP_LEVEL_APP
KINDS = ("nothing chosen", "an app", "a collection", "both", "an app that is gone", "a strict scope with nothing in it", "a folder", "a file", "one file alone")


@dataclass(frozen=True)
class Limit:
    filters: dict[str, Any]
    # For an asker: which records lie inside, and whether they may be shown a container.
    inside: Callable[[str], list[w.Record]]
    reaches: Callable[[str, str], bool]

    @contextlib.contextmanager
    def _held(self) -> Iterator[None]:
        """The reference, which knows no run, shows no container outside the limit either."""
        shown = t.reaches_container
        with mock.patch.object(t, "reaches_container", lambda c, request: shown(c, request) and self.reaches(c, request.asker)):
            yield

    def expected(self, case: t.Case, asker: str) -> t.Shown:
        with self._held():
            return t.expected(self.inside(asker), case.tile, t.Request(asker))


def _under(record: w.Record, chosen: str, by_id: dict[str, w.Record]) -> bool:
    at: w.Record | None = record
    while at is not None and at.id != chosen:
        at = by_id.get(at.parent or "")
    return at is not None


def limit(kind: str, records: list[w.Record], n: int) -> Limit:
    """``n`` draws which folders and files. What an asker may not open limits nothing, and is not inside either."""
    by_id = {r.id: r for r in records}
    if kind == "nothing chosen":
        return Limit({}, lambda _: records, lambda _c, _a: True)
    if kind == "a folder":
        chosen = [list(w.CONTAINERS)[k % len(w.CONTAINERS)] for k in (n, n * 7 + 3)]

        def folders(asker: str) -> list[str]:
            return [c for c in chosen if w.reaches_container(c, asker)]

        return Limit(
            {"recordGroups": chosen}, lambda a: [r for r in records if any(w.in_container(r.container, c) for c in folders(a))],
            lambda c, a: c in w.CONTAINERS and any(w.in_container(c, f) for f in folders(a)))
    if kind in ("a file", "one file alone"):
        chosen = [records[k % len(records)].id for k in (n * 5, n * 11 + 4)]

        def files(asker: str) -> list[str]:
            return [i for i in chosen if w.readable(by_id[i], asker)]

        if kind == "a file":
            return Limit({"records": chosen}, lambda a: [r for r in records if any(_under(r, i, by_id) for i in files(a))], lambda _c, _a: False)
        return Limit({"recordsExact": chosen}, lambda a: [r for r in records if r.id in files(a)], lambda _c, _a: False)
    filters, apps = {
        "an app": ({"apps": [CONNECTOR]}, {CONNECTOR}), "a collection": ({"kb": [COLLECTION]}, {COLLECTION}),
        "both": ({"apps": [CONNECTOR], "kb": [COLLECTION]}, {CONNECTOR, COLLECTION}),
        "an app that is gone": ({"apps": ["app-gone"], "strictScope": True}, set()),
        "a strict scope with nothing in it": ({"apps": [], "kb": [], "strictScope": True}, set()),
    }[kind]
    return Limit(filters, lambda _: [r for r in records if r.app in apps],
                 lambda c, _a: w.CONTAINER_APPS.get(c, COLLECTION) in apps)


def differs(got: dict[str, Any], want: t.Shown, tile: t.Tile) -> bool:
    """Whether a counted tile says anything the reference does not. Two reasons for having no number are the same answer."""
    shown = (got["status"], got.get("value"), got.get("total", got.get("value")))
    said = (want.status, want.value, want.value if tile.counts else want.total)
    return shown != said or (got.get("reason") != want.reason and not (want.status == "partial" and want.value is None))


__all__ = ["COLLECTION", "CONNECTOR", "KINDS", "Limit", "differs", "limit"]
