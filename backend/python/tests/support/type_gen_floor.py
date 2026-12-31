"""In-memory sync points for the attribute catalog's type generation floor (``type_gen_floor.SyncPointTypeGenFloor``).

``unit/conftest.py`` gives every unit test a fresh set, so a connector whose data store is a test double keeps its floor
in memory; ``unit/modules/attributes/test_type_gen_floor.py`` tests this class. Real-store runs use the real
``SyncPoint`` (``integration/graph_db/type_gen_floor_contract.py``).
"""

from __future__ import annotations

from typing import Any


class InMemorySyncPoints:
    """``SyncPoint``'s three calls over one dict. ``before_swap``: callables run, one per call, before a compare-and-set
    reads the point, to stand for a writer that got in between."""

    def __init__(self, store: dict[str, dict[str, Any]] | None = None, prefix: str = "") -> None:
        self.store = store if store is not None else {}
        self.prefix = prefix
        self.before_swap: list[Any] = []

    async def read_sync_point(self, key: str) -> dict[str, Any]:
        return dict(self.store.get(self.prefix + key, {}))

    async def create_sync_point_if_absent(self, key: str, data: dict[str, Any]) -> bool:
        if self.prefix + key in self.store:
            return False
        self.store[self.prefix + key] = dict(data)
        return True

    async def update_sync_point_if(self, key: str, expected: dict[str, Any], data: dict[str, Any]) -> bool:
        if self.before_swap:
            self.before_swap.pop(0)()
        point = self.store.get(self.prefix + key)
        if point is None or any(point.get(k) != v for k, v in expected.items()):
            return False
        point.update(data)
        return True


def in_memory_sync_points(store: dict[str, dict[str, Any]]) -> Any:  # noqa: ANN401
    """A stand-in for the ``SyncPoint`` constructor: each (org, connector) gets its own keys in ``store``."""

    def make(connector_id: str, org_id: str, _kind: object, _provider: object) -> InMemorySyncPoints:
        return InMemorySyncPoints(store, f"{org_id}/{connector_id}/")

    return make
