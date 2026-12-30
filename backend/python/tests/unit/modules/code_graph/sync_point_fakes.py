"""In-memory sync points for build-state tests."""
import json

from app.config.constants.arangodb import CollectionNames


def stored_sample(entries: list) -> list[str]:
    """A gap sample as the build state stores it: one JSON string per entry."""
    return [json.dumps(e) for e in entries]


def read_sample(point: dict) -> list[dict]:
    return [json.loads(e) for e in point.get("edgeBuildGapSample") or []]


class CypherTypeError(Exception):
    """Like ``neo4j.exceptions.CypherTypeError``: not a builtin ``TypeError`` (its bases are Neo4jError, Exception)."""


def reject_maps(data: dict) -> None:
    """What Neo4j does with a map property, or a list holding one (``CypherTypeError``): every store must take what it takes."""
    for field, value in data.items():
        if isinstance(value, dict) or (isinstance(value, (list, tuple)) and any(isinstance(v, dict) for v in value)):
            raise CypherTypeError(f"Property values can only be of primitive types or arrays thereof ({field})")


class FakeSyncPoints:
    """Sync points held in memory, with the provider's read, upsert and
    compare-and-set semantics (None matches a missing field)."""

    def __init__(self) -> None:
        self.points: dict[str, dict] = {}
        # Keys of records that exist, for the reads that ask whether one is gone.
        self.records: set[str] = set()
        # Called after a settle reads state and before it writes: lets a test
        # land a request in exactly that window.
        self.before_cas = None
        # The highest ``buildGeneration`` on the repo's edges (what ``max_edge_generation`` answers).
        self.edge_generation = 0
        # The status of the repos' connectors, by id: None for one that is gone; any other id is a live one.
        self.connectors: dict[str, str | None] = {}
        # Whether the repo has files still indexing (what ``group_has_unfinished_records`` asks).
        self.unfinished = False
        # Record group documents by key (what the build reads ``lastSyncedCommit`` from); any other key is a live group
        # with no fields, unless it is in ``gone_groups``.
        self.record_groups: dict[str, dict] = {}
        self.gone_groups: set[str] = set()

    async def has_nodes_by_filters(self, collection, filters=None, in_filters=None, transaction=None) -> bool:
        assert collection == CollectionNames.RECORDS.value
        return self.unfinished

    async def count_nodes_by_filters(self, collection, filters=None, in_filters=None, transaction=None) -> int:
        """The unfinished count is 1 while ``unfinished``; no record is FAILED."""
        assert collection == CollectionNames.RECORDS.value
        return int(self.unfinished and "QUEUED" in (in_filters or {}).get("indexingStatus", []))

    async def get_document(self, document_key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        if collection == CollectionNames.RECORD_GROUPS.value:
            if document_key in self.gone_groups:
                return None
            return self.record_groups.get(document_key, {"_key": document_key})
        assert collection == CollectionNames.APPS.value
        status = self.connectors.get(document_key, "IDLE")
        return None if status is None else {"_key": document_key, "status": status}

    async def max_edge_generation(self, edge_collection, filters, transaction=None) -> int:
        return self.edge_generation

    async def get_all_orgs(self, **_) -> list[dict]:
        return [{"_key": o} for o in sorted({p["orgId"] for p in self.points.values() if p.get("orgId")})]

    async def get_nodes_by_filters(self, collection, filters, return_fields=None,
                                   transaction=None, *, raise_on_error=False) -> list[dict]:
        assert collection == CollectionNames.SYNC_POINTS.value
        return [dict(p) for p in self.points.values()
                if all(p.get(f) == v for f, v in filters.items())]

    async def upsert_sync_point(self, sync_point_key, sync_point_data, collection,
                                transaction=None) -> bool:
        reject_maps(sync_point_data)
        self.points.setdefault(sync_point_key, {"syncPointKey": sync_point_key}).update(
            sync_point_data
        )
        return True

    async def get_nodes_by_field_in(self, collection, field_name, field_values,
                                    return_fields=None, transaction=None, *,
                                    raise_on_error=False) -> list[dict]:
        assert (collection, field_name) == (CollectionNames.RECORDS.value, "_key")
        return [{"_key": key} for key in field_values if key in self.records]

    async def delete_sync_points_by_connector_id(self, connector_id, transaction=None) -> tuple[int, bool]:
        """A full sync's preparation: every point of the connector but those stored with ``keepOnFullSync``."""
        gone = [k for k, p in self.points.items() if p.get("connectorId") == connector_id and p.get("keepOnFullSync") is not True]
        for key in gone:
            del self.points[key]
        return len(gone), True

    async def remove_sync_point(self, key, collection, transaction=None) -> None:
        self.points.pop(key, None)

    async def update_sync_point_if(self, sync_point_key, expected, sync_point_data,
                                   collection) -> bool:
        if self.before_cas is not None:
            hook, self.before_cas = self.before_cas, None
            await hook()
        reject_maps(sync_point_data)
        point = self.points.get(sync_point_key)
        if point is None or any(point.get(f) != v for f, v in expected.items()):
            return False
        point.update(sync_point_data)
        return True

    async def get_sync_point(self, key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        point = self.points.get(key)
        return dict(point) if point is not None else None

    async def create_sync_point_if_absent(self, sync_point_key, sync_point_data, collection) -> bool:
        if sync_point_key in self.points:
            return False
        self.points[sync_point_key] = {**sync_point_data, "syncPointKey": sync_point_key}
        return True
