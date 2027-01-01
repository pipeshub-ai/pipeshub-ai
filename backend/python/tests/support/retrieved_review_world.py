"""A small searchable world for tests of the review of retrieved results.

``World`` stands in for the retrieval service as the knowledge tools call it: records with copies, an app, a
source date and a score; a search that applies the call's filters, date bounds and narrowing the way the real
search does (an empty narrowing list names no record, so it finds nothing); and a ``SearchAdmission`` look-alike
that answers ``admit`` by the same rules, given by a search whose scope admits a record (whether or not its query matched
one), so a reference model can be written over hits and non-hits alike.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.modules.retrieval.search_admission import Admitted

BUILDER = "app.modules.retrieval.context.builder"
SEARCH = "app.agents.actions.knowledge_graph.ops.search"


def ms(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)


@dataclass
class Rec:
    vrid: str
    copies: tuple[str, ...]
    app: str = "app-1"
    created: str = "2026-01-05"
    score: float = 0.5
    readable: bool = True


@dataclass
class World:
    records: dict[str, Rec]
    calls: list[dict[str, Any]] = field(default_factory=list)
    #: Most hits one search returns (the call's own limit when None).
    cap: int | None = None
    #: Records no search returns unless it is narrowed to them (they never rank into a page of hits).
    hidden: frozenset[str] = frozenset()

    def doc(self, vrid: str, record_id: str | None = None) -> dict[str, Any]:
        rec = self.records[vrid]
        key = record_id or min(rec.copies)
        return {
            "_key": key, "id": key, "_id": f"records/{key}", "virtualRecordId": vrid,
            "recordName": f"Doc {vrid} ({key})", "record_name": f"Doc {vrid} ({key})",
            "sourceCreatedAtTimestamp": ms(rec.created), "sourceLastModifiedTimestamp": ms(rec.created),
        }

    def record_of_copy(self, record_id: str) -> str | None:
        return next((v for v, rec in self.records.items() if record_id in rec.copies), None)

    # What a search with these arguments admits, record by record: the reference for every property test.
    def admits(self, vrid: str, kwargs: dict[str, Any]) -> bool:
        rec = self.records.get(vrid)
        if rec is None or not rec.readable:
            return False
        apps = (kwargs.get("filter_groups") or {}).get("apps")
        if apps is not None and rec.app not in apps:
            return False
        bounds = kwargs.get("time_range") or {}
        created = ms(rec.created)
        for key, value in bounds.items():
            if key.endswith("after_ms") and created < value:
                return False
            if key.endswith("before_ms") and created > value:
                return False
        narrowing = kwargs.get("virtual_record_ids_from_tool")
        return narrowing is None or vrid in narrowing

    async def search_with_filters(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        self.calls.append(kwargs)
        narrowing = kwargs.get("virtual_record_ids_from_tool")
        found = sorted(
            (v for v in self.records if self.admits(v, kwargs) and (v not in self.hidden or narrowing)), key=lambda v: -self.records[v].score,
        )[: min(kwargs.get("limit") or 50, self.cap or 50)]
        sink = kwargs.get("admission_sink")
        # As the retrieval service: a scope that admits a record hands its admission over even when the query matched
        # nothing (a review may name that record); a scope that admits nothing gives none.
        if sink is not None and any(self.admits(v, kwargs) for v in self.records):
            sink.append(_Admission(self, kwargs))
        if not found:
            return {"status_code": 404, "searchResults": [], "message": "none"}
        return {
            "status_code": 200,
            "searchResults": [
                {"virtual_record_id": v, "metadata": {"virtualRecordId": v}, "score": self.records[v].score}
                for v in found
            ],
            "virtual_to_record_map": {v: self.doc(v) for v in found},
        }

    async def get_records_by_record_ids(self, record_ids: list[str], org_id: str, *_a: Any, **_k: Any) -> list[dict]:  # noqa: ANN401
        out = []
        for record_id in record_ids:
            vrid = self.record_of_copy(record_id)
            if vrid is not None:
                out.append(self.doc(vrid, record_id))
        return out


class _Admission:
    """``SearchAdmission.admit`` over the world: a record is admitted when the search would have admitted it,
    with every copy of it."""

    def __init__(self, world: World, kwargs: dict[str, Any]) -> None:
        self.world, self.kwargs = world, kwargs

    async def admit(self, vrids: Any) -> Admitted:  # noqa: ANN401
        # The caller's own narrowing admits only what it names; an empty one admits nothing.
        ok = [v for v in dict.fromkeys(vrids) if self.world.admits(v, self.kwargs)]
        return Admitted(
            records={v: min(self.world.records[v].copies) for v in ok},
            copies={v: tuple(sorted(self.world.records[v].copies)) for v in ok},
        )


def search_state(world: World, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    retrieval = MagicMock()
    retrieval.search_with_filters = world.search_with_filters
    graph = AsyncMock()
    graph.get_records_by_record_ids = world.get_records_by_record_ids
    return {
        "logger": MagicMock(),
        "retrieval_service": retrieval,
        "graph_provider": graph,
        "config_service": None,
        "org_id": "o1",
        "user_id": "u1",
        "filters": {"apps": ["app-1"], "kb": []},
        "final_results": [],
        **extra,
    }


async def flatten_world(
    search_results: list[dict[str, Any]], _blob: object, _org: str, _mm: bool, vr_map: dict[str, Any],
    virtual_to_record_map: dict[str, Any] | None = None, *_a: object, **_k: object,
) -> list[dict[str, Any]]:
    """A ``get_flattened_results`` stand-in: one unit per hit, its record read from the search's own map."""
    units: list[dict[str, Any]] = []
    for hit in search_results:
        vrid = hit.get("virtual_record_id") or hit["metadata"]["virtualRecordId"]
        doc = dict((virtual_to_record_map or {})[vrid])
        vr_map[vrid] = {
            **doc, "virtual_record_id": vrid,
            "context_metadata": f"Record ID: {doc['_key']}\nName: {doc['recordName']}",
        }
        units.append({
            "virtual_record_id": vrid, "block_index": 0, "block_type": "text",
            "content": f"content of {vrid}", "metadata": {}, "score": hit.get("score", 0.5),
        })
    return units


class Rendering:
    """The context pipeline with only retrieval, blob loading and graph enrichment stood in for."""

    def __enter__(self) -> Rendering:
        self.patches = [
            patch(f"{BUILDER}.get_flattened_results", side_effect=flatten_world),
            patch(f"{BUILDER}.enrich_records_with_graph_context", new_callable=AsyncMock),
            patch(f"{BUILDER}.enrich_records_with_address_links", new_callable=AsyncMock),
            patch(f"{SEARCH}.BlobStorage"),
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in reversed(self.patches):
            p.stop()


def shown_vrids(state: dict[str, Any]) -> set[str]:
    return {r.get("virtualRecordId") or r.get("virtual_record_id") for r in state.get("tool_records", [])}

