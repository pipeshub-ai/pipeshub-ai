"""A stand-in for the Neo4j client under the connector enumeration, which reads in several statements: the seeds, the seeds
themselves (each a leaf: a result carrying ``records``'s columns), and a level of children at a time (``common/inheritance_walk.py``)."""

from __future__ import annotations

from typing import Any


class WalkClient:
    """``execute_query`` answers the seed statement with one seed, the read of the seeds with ``records`` (each
    ``[virtualId, recordId, *dates]``, all matching), and every read of children with nothing."""

    def __init__(self, records: list[list[Any]] | None = None) -> None:
        self.records = records or []
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @property
    def queries(self) -> list[str]:
        return [c[0] for c in self.calls]

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, **kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.calls.append((query, parameters or {}, kwargs))
        if "AS seeds" in query:
            return [{"seeds": ["seed-0"]}]
        if "UNWIND $ids AS nid" in query:
            return [{"inner": [], "leaves": [list(rec) for rec in self.records]}]
        return [{"inner": [], "leaves": [], "last": "", "count": 0}]
