"""A small stored-records tree and a graph at its interface, for keyword grep run for real: real record files under a
temporary storage root (``<home>/.local/<mount>/<org>/PipesHub/records/<connector>/<group>/<doc>/record_<vrid>.json``,
the layout the indexer writes), the real ``StoragePatternMatch`` scans and the real merge.

The graph answers access by ``readable[user] = {vrid: record id}`` and holds one record per record id.
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

ORG, READER, CALLER = "org-1", "user-reader", "user-caller"
MOUNT = "PipesHub"


def hex_vrid(name: str) -> str:
    """Stored file names carry hex virtual record ids (``record_<vrid>.json``); tests name records by word."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


@dataclass
class Rec:
    name_key: str
    vrid: str
    connector: str
    text: str
    record_id: str = ""
    name: str = ""
    created: Any = 2000


@dataclass
class GrepWorld:
    home: str
    records: list[Rec] = field(default_factory=list)
    readable: dict[str, set[str]] = field(default_factory=dict)  # user -> vrids
    # vrid -> the record id the reader's access check names (a shared vrid may resolve to another copy)
    resolves_to: dict[str, str] = field(default_factory=dict)
    _index: dict[str, Rec] = field(default_factory=dict)
    _folders: dict[str, str] = field(default_factory=dict)
    _by_record_id: dict[str, Rec] = field(default_factory=dict)
    _readable_vrids: dict[str, tuple[int, set[str]]] = field(default_factory=dict)
    # The document store (Node) at its interface: where each record's file is, by document id (the record id).
    # ``unmapped``: records with no vrid -> document mapping; ``moved``: record id -> the folder it was moved to.
    unmapped: set[str] = field(default_factory=set)
    moved: dict[str, str] = field(default_factory=dict)
    path_calls: list[int] = field(default_factory=list)

    def add(self, vrid: str, connector: str, text: str, *, record_id: str | None = None, created: Any = 2000) -> Rec:  # noqa: ANN401
        rec = Rec(vrid, hex_vrid(vrid), connector, text, record_id or f"rec-{vrid}", f"doc {vrid}", created)
        self.records.append(rec)
        self._index[rec.name_key] = self._index[rec.vrid] = rec
        self._by_record_id[rec.record_id] = rec
        folder = os.path.join(self.records_dir, connector, "group", rec.record_id)
        self._folders[rec.record_id] = f"{ORG}/PipesHub/records/{connector}/group"
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"record_{rec.vrid}.json"), "w", encoding="utf-8") as fh:
            json.dump({"block_containers": {"blocks": [{"data": text}]}, "recordName": rec.name}, fh)
        return rec

    @property
    def records_dir(self) -> str:
        return os.path.join(self.home, ".local", MOUNT, ORG, "PipesHub", "records")

    @property
    def views_root(self) -> str:
        return os.path.join(self.home, ".local", MOUNT, ORG, "PipesHub", ".pattern_match_views")

    def move(self, name: str, folder: str) -> None:
        """Move a record's document folder after indexing, as the document store does (``folder`` under the org's
        PipesHub root, e.g. ``records/c1/elsewhere``)."""
        rec = self.record(name)
        src = os.path.join(self.home, ".local", MOUNT, self._folders[rec.record_id], rec.record_id)
        dst_parent = os.path.join(self.home, ".local", MOUNT, ORG, "PipesHub", folder)
        os.makedirs(dst_parent, exist_ok=True)
        os.rename(src, os.path.join(dst_parent, rec.record_id))
        self._folders[rec.record_id] = f"{ORG}/PipesHub/{folder}"

    async def document_paths(self, org_id: str, document_ids: list[str]) -> dict[str, dict]:
        """``BlobStorage.get_document_paths`` against this world's document store: this org's documents only."""
        self.path_calls.append(len(document_ids))
        if org_id != ORG:
            return {}
        out = {}
        for doc_id in document_ids:
            rec = self._by_record_id.get(doc_id)
            if rec is None:
                continue
            out[doc_id] = {"documentPath": self._folders[doc_id], "documentName": f"record_{rec.vrid}",
                           "extension": "json", "isVersionedFile": False}
        return out

    def grant(self, user: str, *vrids: str) -> None:
        self.readable.setdefault(user, set()).update(vrids)

    def record(self, name: str) -> Rec:
        """By test name or by stored vrid."""
        return self._index[name]

    def name(self, vrid: str) -> str:
        return self.record(vrid).name_key

    def vrids_of(self, user: str) -> set[str]:
        names = self.readable.get(user, set())
        cached = self._readable_vrids.get(user)
        if cached is None or cached[0] != len(names):
            cached = (len(names), {self.record(n).vrid for n in names})
            self._readable_vrids[user] = cached
        return cached[1]

    def graph(self) -> MagicMock:
        world = self
        graph = MagicMock()
        graph.get_accessible_containers = AsyncMock(return_value=None)

        async def filter_accessible(vrids: list[str], user_id: str, org_id: str, **_kw: Any) -> dict[str, str]:  # noqa: ANN401
            mine = world.vrids_of(user_id)
            return {v: world.resolves_to.get(world.name(v), world.record(v).record_id) for v in vrids if v in mine and org_id == ORG}

        graph.filter_accessible_virtual_record_ids = AsyncMock(side_effect=filter_accessible)

        async def records_by_ids(record_ids: list[str], org_id: str, **_kw: Any) -> list[dict]:  # noqa: ANN401
            out = []
            moved = {copy: world.record(name) for name, copy in world.resolves_to.items()}
            for rid in record_ids:
                for rec in filter(None, [world._by_record_id.get(rid) or moved.get(rid)]):
                        out.append({
                            "_key": rid, "id": rid, "recordName": rec.name, "virtualRecordId": rec.vrid, "orgId": ORG,
                            "connectorId": rec.connector, "indexingStatus": "COMPLETED", "recordType": "FILE",
                            "sourceCreatedAtTimestamp": rec.created, "sourceLastModifiedTimestamp": rec.created,
                        })
                        break
            return out

        graph.get_records_by_record_ids = AsyncMock(side_effect=records_by_ids)
        graph.get_org_apps = AsyncMock(return_value=[{"_key": c} for c in sorted({r.connector for r in world.records})])
        graph.get_virtual_record_holders = AsyncMock(return_value={})
        graph.get_user_by_user_id = AsyncMock(side_effect=lambda user_id, **_kw: {"_key": f"key-{user_id}", "userId": user_id})

        async def check_access(user_key: str, org_id: str, node_ids: list[str] | None = None, **_kw: Any) -> SimpleNamespace:  # noqa: ANN401
            user = user_key.removeprefix("key-")
            mine = {world.record(v).record_id for v in world.vrids_of(user)}
            return SimpleNamespace(node_ids=[n for n in node_ids or () if n in mine], undecided=frozenset())

        graph.check_access = AsyncMock(side_effect=check_access)

        async def nodes_by_field_in(collection: str, field_name: str, values: list[str], *_a: Any, **_kw: Any) -> list[dict]:  # noqa: ANN401
            if collection != "virtualRecordToDocIdMapping":
                return []
            return [{"id": v, "_key": v, "documentId": world.record(v).record_id}
                    for v in values if v in world._index and world.record(v).name_key not in world.unmapped]

        graph.get_nodes_by_field_in = AsyncMock(side_effect=nodes_by_field_in)
        graph.get_document = AsyncMock(return_value=None)  # no mapping by id either
        return graph


def config_service() -> MagicMock:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"storageType": "local", "mountName": MOUNT})
    return config


class NoPublications:
    async def enabled(self) -> bool:
        return False

    async def read_grants(self, *_a: Any, **_kw: Any) -> dict:  # noqa: ANN401
        return {}


class OwnOnlyPublications:
    """Publications on, nothing published: each principal reads only its own records."""

    async def enabled(self) -> bool:
        return True

    async def read_grants(self, user_id: str | None, org_id: str, record_ids: list[str], *, own: Any) -> dict:  # noqa: ANN401
        from harness_core.knowledge.publications import ReadGrant

        return {rid: ReadGrant("own" if rid in own else "denied") for rid in record_ids}


__all__ = ["CALLER", "ORG", "READER", "GrepWorld", "NoPublications", "OwnOnlyPublications", "Rec", "config_service"]
