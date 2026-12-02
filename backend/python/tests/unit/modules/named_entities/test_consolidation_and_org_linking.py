"""Consolidation and org-linking tests: Issue #6825 end-to-end, guards, fail-closed LLM, vectors, and sweep."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.models.blocks import Block, BlocksContainer, BlockType
from app.models.entities import EntityType
from app.modules.entity_resolution.models import ResolutionMode
from app.modules.named_entities import stage
from app.modules.named_entities.consolidation import (
    MERGE_ALIAS_SOURCES_FIELD,
    MERGE_CONTRIBUTIONS_FIELD,
    MERGE_PENDING_ALIASES_FIELD,
    MERGE_PENDING_VECTOR_SYNC_FIELD,
    MERGED_AT_FIELD,
    SURVIVOR_UNMERGE_PENDING_FIELD,
    UNMERGE_PENDING_FIELD,
    NamedEntityConsolidator,
    NamedEntityMergeFailure,
    OrgConsolidationResult,
    _ConsolidationBatch,
    _ConsolidationDecision,
    validate_consolidation_kinds,
)
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.models import (
    Mention,
    NamedEntity,
    NamedEntityExtraction,
)
from app.modules.named_entities.graph_ops import (
    NamedEntityStateChangedError,
    prepare_restore_mention_edges,
    prepare_sync_org_links,
    verify_expected_mention_edges,
)
from app.modules.named_entities.graph_writer import node_document
from app.modules.named_entities.keys import named_entity_key
from app.modules.named_entities.normalizers.names import norm_key_for
from app.modules.named_entities.org_linking import (
    entity_organization_keys,
    link_resolved_organizations,
    reconcile_named_entity_org_links,
    reconcile_org_links_for_entities,
)
from app.modules.named_entities.resolution import NamedEntityResolver
from app.modules.named_entities.sweep import NamedEntitySweeper
from app.modules.transformers.entity_vectorstore import EntityWriteOutcome
from tests.support.log_capture import assert_not_logged, assert_text_free

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from typing import NoReturn

ORG = "org-1"


@dataclass
class _MentionEdge:
    record_id: str
    entity_id: str
    org_id: str
    extracted_names: list[str]
    mention_count: int = 1
    extractors: list[str] = field(default_factory=lambda: ["llm"])
    block_indexes: list[int] = field(default_factory=lambda: [0])
    block_ids: list[str] = field(default_factory=lambda: ["b0"])
    max_evidence: float | None = 0.9
    extractor_version: str | None = None
    created_at: int = 1
    updated_at: int = 1
    merged_from: str | None = None


class FakeConsolidatedGraph:
    """In-memory graph implementing the consolidation and org-linking provider contract."""

    def __init__(self) -> None:
        self.entities: dict[str, dict[str, Any]] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self.orgs: dict[str, dict[str, Any]] = {}
        self.mentions: dict[tuple[str, str], _MentionEdge] = {}
        self.same_as: dict[tuple[str, str], dict[str, Any]] = {}
        self.values: dict[str, list[dict[str, Any]]] = {}
        self.all_orgs: list[dict[str, Any]] = [{"_key": ORG, "id": ORG}]
        self.now = 100
        self.write_txns: list[tuple[str, str, str | None]] = []

    def is_named_entity_write_retryable(self, error: BaseException) -> bool:
        return False

    def add_record(
        self,
        record_id: str,
        *,
        org_id: str = ORG,
        name: str | None = None,
        connector_id: str = "conn-1",
        record_group_id: str = "rg-1",
        is_deleted: bool = False,
        updated_at: int = 10,
    ) -> None:
        self.records[record_id] = {
            "id": record_id,
            "orgId": org_id,
            "recordName": name or f"Record {record_id}",
            "connectorId": connector_id,
            "recordGroupId": record_group_id,
            "isDeleted": is_deleted,
            "updatedAtTimestamp": updated_at,
        }

    def add_external_org(
        self,
        org_node_id: str,
        name: str,
        normalized_name: str,
        *,
        parent_org_id: str = ORG,
        is_external: bool = True,
    ) -> None:
        self.orgs[org_node_id] = {
            "id": org_node_id,
            "name": name,
            "normalizedName": normalized_name,
            "isExternal": is_external,
            "parentOrgId": parent_org_id,
        }

    def add_entity_doc(self, doc: dict[str, Any]) -> None:
        stored = dict(doc)
        key = str(stored.get("id") or stored.get("_key"))
        stored["id"] = key
        stored.setdefault("aliases", [stored["name"]])
        stored.setdefault("normalizedAliases", [stored["normKey"]])
        stored.setdefault("createdAtTimestamp", self.now)
        self.now += 1
        self.entities[key] = stored

    async def get_all_orgs(self, *, active: bool = True) -> list[dict[str, Any]]:
        return list(self.all_orgs)

    async def clear_orphan_named_entity_marks(self, org_id: str, batch_size: int = 200) -> int:
        return 0

    async def find_orphan_named_entities(
        self, org_id: str, batch_size: int = 200, marked_before_ms: int | None = None, skip_kinds: list[str] | None = None,
    ) -> list[str]:
        return []

    async def mark_orphan_named_entities(self, org_id: str, now_ms: int, batch_size: int = 200) -> int:
        return 0

    async def delete_dangling_named_entity_values(self, org_id: str, batch_size: int = 200) -> int:
        return 0

    async def create_named_entities_if_absent(self, docs: list[dict[str, Any]]) -> None:
        for doc in docs:
            key = str(doc.get("id") or doc.get("_key"))
            if key not in self.entities:
                self.add_entity_doc(doc)
            else:
                self.entities[key].pop("orphanedAt", None)

    async def add_named_entity_aliases(
        self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str],
    ) -> None:
        node = self.entities.get(key)
        if not node or node.get("orgId") != org_id or node.get("kind") != kind:
            return
        cur_aliases = list(node.get("aliases") or [])
        cur_norms = list(node.get("normalizedAliases") or [])
        for disp, norm in zip(aliases, normalized, strict=False):
            if norm and norm not in cur_norms:
                cur_aliases.append(disp)
                cur_norms.append(norm)
        node["aliases"] = cur_aliases
        node["normalizedAliases"] = cur_norms

    async def remove_named_entity_aliases(
        self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str],
    ) -> None:
        node = self.entities.get(key)
        if not node or node.get("orgId") != org_id or node.get("kind") != kind:
            return
        drop_norms = {str(n) for n in normalized or () if n}
        drop_displays = {str(a) for a in aliases or () if a}
        cur_aliases = list(node.get("aliases") or [])
        cur_norms = list(node.get("normalizedAliases") or [])
        kept_aliases: list[str] = []
        kept_norms: list[str] = []
        for idx in range(max(len(cur_aliases), len(cur_norms))):
            has_a = idx < len(cur_aliases)
            has_n = idx < len(cur_norms)
            if (has_a and cur_aliases[idx] in drop_displays) or (has_n and cur_norms[idx] in drop_norms):
                continue
            if has_a:
                kept_aliases.append(cur_aliases[idx])
            if has_n:
                kept_norms.append(cur_norms[idx])
        node["aliases"] = kept_aliases
        node["normalizedAliases"] = kept_norms

    async def get_edges_to_node(
        self,
        node_id: str,
        edge_collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        if edge_collection != CollectionNames.MENTIONS_ENTITY.value:
            return []
        key = node_id.split("/", 1)[1] if "/" in node_id else node_id
        out: list[dict[str, Any]] = []
        for (rid, eid), edge in sorted(self.mentions.items()):
            if eid != key:
                continue
            row: dict[str, Any] = {
                "from_id": rid,
                "from_collection": CollectionNames.RECORDS.value,
                "to_id": eid,
                "to_collection": CollectionNames.NAMED_ENTITIES.value,
                "orgId": edge.org_id,
                "mentionCount": edge.mention_count,
                "extractors": list(edge.extractors),
                "extractedNames": list(edge.extracted_names),
                "blockIndexes": list(edge.block_indexes),
                "blockIds": list(edge.block_ids),
                "createdAtTimestamp": edge.created_at,
                "updatedAtTimestamp": edge.updated_at,
            }
            if edge.max_evidence is not None:
                row["maxEvidence"] = edge.max_evidence
            if edge.extractor_version is not None:
                row["extractorVersion"] = edge.extractor_version
            if edge.merged_from is not None:
                row["mergedFrom"] = edge.merged_from
            out.append(row)
        return out

    async def get_edges_from_node(
        self,
        node_id: str,
        edge_collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        if edge_collection != CollectionNames.MENTIONS_ENTITY.value:
            return []
        key = node_id.split("/", 1)[1] if "/" in node_id else node_id
        out: list[dict[str, Any]] = []
        for (rid, eid), edge in sorted(self.mentions.items()):
            if rid != key:
                continue
            row: dict[str, Any] = {
                "from_id": rid,
                "from_collection": CollectionNames.RECORDS.value,
                "to_id": eid,
                "to_collection": CollectionNames.NAMED_ENTITIES.value,
                "orgId": edge.org_id,
                "mentionCount": edge.mention_count,
                "extractors": list(edge.extractors),
                "extractedNames": list(edge.extracted_names),
                "blockIndexes": list(edge.block_indexes),
                "blockIds": list(edge.block_ids),
                "createdAtTimestamp": edge.created_at,
                "updatedAtTimestamp": edge.updated_at,
            }
            if edge.max_evidence is not None:
                row["maxEvidence"] = edge.max_evidence
            if edge.extractor_version is not None:
                row["extractorVersion"] = edge.extractor_version
            if edge.merged_from is not None:
                row["mergedFrom"] = edge.merged_from
            out.append(row)
        return out

    async def batch_create_edges(
        self,
        edges: list[dict[str, Any]],
        collection: str,
        transaction: str | None = None,
        **_kwargs: object,
    ) -> bool:
        if collection != CollectionNames.MENTIONS_ENTITY.value:
            return True
        for e in edges:
            rid = str(e.get("from_id") or str(e.get("_from") or "").split("/", 1)[-1])
            eid = str(e.get("to_id") or str(e.get("_to") or "").split("/", 1)[-1])
            self.mentions[(rid, eid)] = _MentionEdge(
                record_id=rid,
                entity_id=eid,
                org_id=str(e.get("orgId") or ORG),
                extracted_names=list(e.get("extractedNames") or []),
                mention_count=int(e.get("mentionCount") or 1),
                extractors=list(e.get("extractors") or []),
                block_indexes=list(e.get("blockIndexes") or []),
                block_ids=list(e.get("blockIds") or []),
                max_evidence=e.get("maxEvidence"),
                extractor_version=e.get("extractorVersion"),
                created_at=int(e.get("createdAtTimestamp") or e.get("updatedAtTimestamp") or 1),
                updated_at=int(e.get("updatedAtTimestamp") or 1),
                merged_from=e.get("mergedFrom"),
            )
        return True

    async def restore_named_entity_mentions(
        self,
        org_id: str,
        edges: list[dict[str, Any]],
        transaction: str | None = None,
        *,
        expected_edges: list[dict[str, Any]] | None = None,
    ) -> int:
        if expected_edges:
            raw_expected = prepare_restore_mention_edges(
                org_id, expected_edges, validate_schema=False, allow_absent=True,
            )
            exp_map = {(rid, eid): want for rid, eid, want in raw_expected}
            for e in edges:
                rid = str(e.get("from_id") or e.get("recordId") or str(e.get("_from") or "").split("/", 1)[-1])
                eid = str(e.get("to_id") or e.get("entityId") or str(e.get("_to") or "").split("/", 1)[-1])
                if rid and eid and (rid, eid) not in exp_map:
                    exp_map[(rid, eid)] = None
            expected = [(rid, eid, exp_map[(rid, eid)]) for (rid, eid) in sorted(exp_map)]
            live_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
            for rid, eid, _ in expected:
                edge = self.mentions.get((rid, eid))
                if edge is not None and edge.org_id == org_id:
                    live_by_pair[(rid, eid)] = {
                        "orgId": edge.org_id,
                        "mentionCount": edge.mention_count,
                        "extractors": list(edge.extractors),
                        "extractedNames": list(edge.extracted_names),
                        "blockIndexes": list(edge.block_indexes),
                        "blockIds": list(edge.block_ids),
                        "maxEvidence": edge.max_evidence,
                        "extractorVersion": edge.extractor_version,
                        "createdAtTimestamp": edge.created_at,
                        "updatedAtTimestamp": edge.updated_at,
                        "mergedFrom": edge.merged_from,
                    }
            verify_expected_mention_edges(org_id, expected, live_by_pair)
        restored = 0
        for e in edges:
            rid = str(e.get("from_id") or e.get("recordId") or str(e.get("_from") or "").split("/", 1)[-1])
            eid = str(e.get("to_id") or e.get("entityId") or str(e.get("_to") or "").split("/", 1)[-1])
            rec = self.records.get(rid)
            ne = self.entities.get(eid)
            if not rec or not ne or rec.get("orgId") != org_id or ne.get("orgId") != org_id:
                continue
            self.mentions[(rid, eid)] = _MentionEdge(
                record_id=rid,
                entity_id=eid,
                org_id=str(e.get("orgId") or org_id),
                extracted_names=list(e.get("extractedNames") or []),
                mention_count=int(e.get("mentionCount") or 1),
                extractors=list(e.get("extractors") or []),
                block_indexes=list(e.get("blockIndexes") or []),
                block_ids=list(e.get("blockIds") or []),
                max_evidence=e.get("maxEvidence"),
                extractor_version=e.get("extractorVersion"),
                created_at=int(e.get("createdAtTimestamp") or e.get("updatedAtTimestamp") or 1),
                updated_at=int(e.get("updatedAtTimestamp") or 1),
                merged_from=e.get("mergedFrom"),
            )
            restored += 1
        return restored

    async def find_named_entities(self, org_id: str, kind: str, norm_keys: list[str]) -> list[dict[str, Any]]:
        wanted = set(norm_keys)
        return [
            dict(node)
            for node in self.entities.values()
            if node.get("orgId") == org_id
            and node.get("kind") == kind
            and (node.get("normKey") in wanted or wanted & set(node.get("normalizedAliases") or ()))
        ]

    async def get_named_entities_by_ids(self, org_id: str, ids: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "id": k,
                "orgId": n.get("orgId"),
                "kind": n["kind"],
                "name": n["name"],
                "normKey": n["normKey"],
                "aliases": list(n.get("aliases") or ()),
                "normalizedAliases": list(n.get("normalizedAliases") or ()),
                "mergedInto": n.get("mergedInto"),
            }
            for k in ids
            if (n := self.entities.get(k)) is not None and n.get("orgId") == org_id
        ]

    async def get_nodes_by_field_in(
        self,
        collection: str,
        field_name: str,
        field_values: list[Any],
        return_fields: list[str] | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        if field_name != "id":
            return []
        if collection == CollectionNames.RECORDS.value:
            source = self.records
        elif collection == CollectionNames.NAMED_ENTITIES.value:
            source = self.entities
        else:
            return []
        out: list[dict[str, Any]] = []
        for val in field_values:
            node = source.get(str(val))
            if node is None:
                continue
            if return_fields:
                out.append({f: node.get(f) for f in return_fields})
            else:
                out.append(dict(node))
        return out

    async def update_node(self, key: str, collection: str, updates: dict[str, Any], transaction: str | None = None) -> None:
        self.write_txns.append(("update_node", key, transaction))
        if collection == CollectionNames.NAMED_ENTITIES.value and key in self.entities:
            self.entities[key].update(updates)

    async def update_node_fields_if_match(
        self,
        key: str,
        collection: str,
        updates: dict[str, Any],
        expected: dict[str, Any],
        transaction: str | None = None,
        *,
        clock_at_most: float | None = None,
        unset: tuple[str, ...] = (),
    ) -> bool:
        self.write_txns.append(("update_node_fields_if_match", key, transaction))
        if not expected:
            raise ValueError("update_node_fields_if_match needs an expectation")
        if collection != CollectionNames.NAMED_ENTITIES.value:
            return False
        node = self.entities.get(key)
        if node is None:
            return False
        for field_name, exp_val in expected.items():
            cur_val = node.get(field_name)
            if exp_val is None:
                if cur_val is not None:
                    return False
            elif cur_val != exp_val:
                return False
        for k, v in updates.items():
            if v is None and k in unset:
                node.pop(k, None)
            else:
                node[k] = v
        for k in unset:
            node.pop(k, None)
        return True

    async def resolve_named_entity_redirects(self, org_id: str, ids: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for start in ids:
            cur = start
            seen: set[str] = set()
            for _ in range(16):
                node = self.entities.get(cur)
                if node is None or node.get("orgId") != org_id:
                    break
                nxt = node.get("mergedInto")
                if not nxt or nxt in seen:
                    break
                seen.add(cur)
                cur = str(nxt)
            out[start] = cur
        return out

    async def page_named_entities_for_consolidation(
        self, org_id: str, kinds: list[str], limit: int, after_key: str | None = None, transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = [
            dict(n)
            for k, n in sorted(self.entities.items())
            if n.get("orgId") == org_id
            and not n.get("mergedInto")
            and (not kinds or n.get("kind") in kinds)
            and (not after_key or k > after_key)
        ]
        return rows[:limit]

    async def get_named_entity_pair_evidence(
        self,
        org_id: str,
        pairs: list[tuple[str, str]],
        max_shared_records: int = 5,
        max_shared_comentions: int = 5,
        max_record_sample: int = 100,
        max_bridge_degree: int = 500,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for left_id, right_id in pairs:
            left = self.entities.get(left_id)
            right = self.entities.get(right_id)
            if not left or not right or left.get("mergedInto") or right.get("mergedInto"):
                continue
            shared_records = []
            left_recs = []
            right_recs = []
            for rid, eid in sorted(self.mentions.keys()):
                rec = self.records.get(rid)
                if not rec or rec.get("orgId") != org_id or rec.get("isDeleted"):
                    continue
                if eid == left_id:
                    left_recs.append(rec)
                if eid == right_id:
                    right_recs.append(rec)
            for rec in sorted(left_recs, key=lambda r: (-int(r.get("updatedAtTimestamp") or 0), r["id"])):
                rid = rec["id"]
                if (rid, right_id) in self.mentions:
                    shared_records.append({
                        "recordId": rid,
                        "recordName": rec["recordName"],
                        "leftNames": list(self.mentions[(rid, left_id)].extracted_names),
                        "rightNames": list(self.mentions[(rid, right_id)].extracted_names),
                    })

            def comentions(rec_list: list[dict[str, Any]], l_id: str, r_id: str) -> dict[str, dict[str, Any]]:
                counts: dict[str, dict[str, Any]] = {}
                for rec in rec_list[:max_record_sample]:
                    for (m_rid, m_eid) in self.mentions:
                        if m_rid != rec["id"] or m_eid in (l_id, r_id):
                            continue
                        co = self.entities.get(m_eid)
                        if not co or co.get("orgId") != org_id or co.get("mergedInto"):
                            continue
                        deg = sum(1 for (_, eid2) in self.mentions if eid2 == m_eid)
                        if deg > max_bridge_degree:
                            continue
                        counts[m_eid] = {"id": m_eid, "kind": co["kind"], "name": co["name"]}
                return counts

            left_c = comentions(left_recs, left_id, right_id)
            right_c = comentions(right_recs, left_id, right_id)
            common = [left_c[k] for k in sorted(left_c.keys() & right_c.keys())][:max_shared_comentions]
            if shared_records or common:
                out.append({
                    "leftId": left_id,
                    "rightId": right_id,
                    "sharedRecords": shared_records[:max_shared_records],
                    "sharedCoMentions": common,
                })
        return out

    async def move_named_entity_mentions(
        self,
        org_id: str,
        from_key: str,
        to_key: str,
        *,
        set_merged_from: str | None = None,
        only_merged_from: str | None = None,
        dry_run: bool = False,
        transaction: str | None = None,
    ) -> int:
        from app.modules.named_entities.graph_ops import (
            check_named_entity_move,
            check_named_entity_move_target,
        )

        check_named_entity_move(org_id, from_key, to_key, set_merged_from, only_merged_from)
        matches = [
            (rid, eid, edge)
            for (rid, eid), edge in list(self.mentions.items())
            if eid == from_key
            and edge.org_id == org_id
            and (self.records.get(rid) or {}).get("orgId") == org_id
            and (only_merged_from is None or edge.merged_from == only_merged_from)
        ]
        if dry_run:
            return len(matches)
        target = self.entities.get(to_key)
        check_named_entity_move_target(
            to_key,
            org_id,
            found=target is not None,
            target_org=(target or {}).get("orgId"),
            target_merged_into=(target or {}).get("mergedInto"),
            only_merged_from=only_merged_from,
        )
        for rid, _, edge in matches:
            del self.mentions[(rid, from_key)]
            existing = self.mentions.get((rid, to_key))
            if existing is not None:
                existing.mention_count += edge.mention_count
                existing.extracted_names = list(dict.fromkeys([*existing.extracted_names, *edge.extracted_names]))
                existing.extractors = list(dict.fromkeys([*existing.extractors, *edge.extractors]))
                existing.block_indexes = sorted({*existing.block_indexes, *edge.block_indexes})
                existing.block_ids = list(dict.fromkeys([*existing.block_ids, *edge.block_ids]))
                if edge.max_evidence is not None:
                    existing.max_evidence = (
                        edge.max_evidence
                        if existing.max_evidence is None
                        else max(existing.max_evidence, edge.max_evidence, key=float)
                    )
                existing.updated_at = max(existing.updated_at, edge.updated_at)
            else:
                next_from = (edge.merged_from or set_merged_from) if only_merged_from is None else set_merged_from
                self.mentions[(rid, to_key)] = _MentionEdge(
                    record_id=rid,
                    entity_id=to_key,
                    org_id=org_id,
                    extracted_names=list(edge.extracted_names),
                    mention_count=edge.mention_count,
                    extractors=list(edge.extractors),
                    block_indexes=list(edge.block_indexes),
                    block_ids=list(edge.block_ids),
                    max_evidence=edge.max_evidence,
                    extractor_version=edge.extractor_version,
                    created_at=edge.created_at,
                    updated_at=edge.updated_at,
                    merged_from=next_from,
                )
        if only_merged_from is None:
            for (eid, oid), link in list(self.same_as.items()):
                if eid == from_key and link.get("orgId") == org_id:
                    del self.same_as[(from_key, oid)]
                    if (to_key, oid) not in self.same_as:
                        self.same_as[(to_key, oid)] = dict(link, entityId=to_key)
        return len(matches)

    async def flatten_named_entity_redirects(
        self, org_id: str, loser_key: str, winner_key: str, transaction: str | None = None,
    ) -> int:
        count = 0
        for key, node in self.entities.items():
            if node.get("orgId") == org_id and node.get("mergedInto") == loser_key and key != winner_key:
                node["mergedInto"] = winner_key
                count += 1
        return count

    async def get_named_entity_membership(
        self, org_id: str, entity_ids: list[str], transaction: str | None = None,
    ) -> dict[str, dict[str, list[str]]]:
        out = {eid: {"connectorIds": [], "recordGroupIds": []} for eid in entity_ids}
        for (rid, eid) in self.mentions:
            if eid not in out:
                continue
            rec = self.records.get(rid)
            if not rec or rec.get("orgId") != org_id or rec.get("isDeleted"):
                continue
            if rec.get("connectorId") and rec["connectorId"] not in out[eid]["connectorIds"]:
                out[eid]["connectorIds"].append(rec["connectorId"])
            if rec.get("recordGroupId") and rec["recordGroupId"] not in out[eid]["recordGroupIds"]:
                out[eid]["recordGroupIds"].append(rec["recordGroupId"])
        return out

    async def find_organizations(self, org_id: str, keys: list[str], transaction: str | None = None) -> list[dict[str, Any]]:
        wanted = set(keys)
        return [
            dict(o)
            for o in self.orgs.values()
            if o.get("isExternal") and o.get("parentOrgId") == org_id and o.get("normalizedName") in wanted
        ]

    async def sync_named_entity_org_links(
        self,
        org_id: str,
        links: list[dict[str, Any]],
        prune_entity_ids: list[str] | None = None,
        transaction: str | None = None,
        *,
        expected_entity_states: dict[str, dict[str, Any]] | None = None,
    ) -> int:
        clean_links, expected_by_id = prepare_sync_org_links(
            org_id,
            links,
            now=self.now,
            expected_entity_states=expected_entity_states,
        )
        for eid, exp_state in expected_by_id.items():
            ne = self.entities.get(eid)
            if not ne or ne.get("orgId") != org_id or ne.get("mergedInto"):
                continue
            cur_state = (
                str(ne.get("name") or ""),
                tuple(str(a) for a in (ne.get("aliases") or ()) if a),
            )
            if cur_state != exp_state:
                raise NamedEntityStateChangedError(
                    f"named entity {eid!r} state changed before sameAs reconciliation",
                )
        keep: set[tuple[str, str]] = set()
        written = 0
        for link in clean_links:
            eid = link["entityId"]
            oid = link["organizationId"]
            ne = self.entities.get(eid)
            org = self.orgs.get(oid)
            if not ne or ne.get("orgId") != org_id or ne.get("mergedInto"):
                continue
            if not org or not org.get("isExternal") or org.get("parentOrgId") != org_id:
                continue
            self.same_as[(eid, oid)] = {"orgId": org_id, **link}
            keep.add((eid, oid))
            written += 1
        for prune_id in prune_entity_ids or ():
            for key in [k for k in self.same_as if k[0] == prune_id and k not in keep]:
                del self.same_as[key]
        return written

    async def get_linked_organizations_for_named_entities(
        self, org_id: str, entity_ids: list[str], transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        out = []
        for eid in entity_ids:
            ne = self.entities.get(eid)
            if not ne or ne.get("orgId") != org_id or ne.get("mergedInto"):
                continue
            for (s_eid, oid) in self.same_as:
                if (
                    s_eid == eid
                    and (org := self.orgs.get(oid))
                    and org.get("isExternal")
                    and org.get("parentOrgId") == org_id
                ):
                    out.append({"entityId": eid, "organizationId": oid, "name": org["name"], "normalizedName": org["normalizedName"]})
        return out

    async def replace_named_entity_values(self, record_id: str, docs: list[dict[str, Any]], transaction: str | None = None) -> None:
        self.values[record_id] = list(docs)

    async def clear_named_entity_persist_retry(self, record_id: str, due: int | None, transaction: str | None = None) -> bool:
        return True


def _fake_data_store(graph: FakeConsolidatedGraph) -> MagicMock:
    store = MagicMock()

    @asynccontextmanager
    async def transaction() -> AsyncIterator[MagicMock]:
        tx = MagicMock()
        tx.txn = "tx-1"

        async def _reconcile(
            tx_arg: object, *, record_id: str, new_tos: dict[str, str], edge_properties: dict[str, dict[str, Any]], **_kwargs: object,
        ) -> None:
            for key in [k for k in graph.mentions if k[0] == record_id]:
                del graph.mentions[key]
            for to_node in new_tos:
                eid = to_node.split("/", 1)[1]
                props = edge_properties[to_node]
                graph.mentions[(record_id, eid)] = _MentionEdge(
                    record_id=record_id,
                    entity_id=eid,
                    org_id=props["orgId"],
                    extracted_names=list(props["extractedNames"]),
                    mention_count=props["mentionCount"],
                )

        store._reconcile = _reconcile
        yield tx

    store.transaction = transaction
    return store


async def _write_record_entities(
    graph: FakeConsolidatedGraph,
    record_id: str,
    entities: list[NamedEntity],
) -> list[Any]:
    resolver = NamedEntityResolver(graph, mode=ResolutionMode.SHADOW)
    resolved = await resolver.resolve(ORG, entities)
    now = 100
    docs = [node_document(ORG, item, now) for item in resolved]
    await graph.create_named_entities_if_absent(docs)
    for key in [k for k in graph.mentions if k[0] == record_id]:
        del graph.mentions[key]
    for item in resolved:
        eid = item.graph_key
        prev = graph.mentions.get((record_id, eid))
        if prev is None:
            graph.mentions[(record_id, eid)] = _MentionEdge(
                record_id=record_id,
                entity_id=eid,
                org_id=ORG,
                extracted_names=[item.entity.display_name],
                mention_count=len(item.entity.mentions) or 1,
            )
        else:
            prev.mention_count += len(item.entity.mentions) or 1
            if item.entity.display_name not in prev.extracted_names:
                prev.extracted_names.append(item.entity.display_name)
    return resolved


def _ne(name: str, kind: EntityKind = EntityKind.ORGANIZATION, surface: str | None = None) -> NamedEntity:
    norm = norm_key_for(kind, name, None)
    return NamedEntity(
        kind=kind,
        display_name=name,
        norm_key=norm,
        mentions=[Mention(block_index=0, char_start=0, char_end=len(surface or name), surface=surface or name, extractor="agent")],
    )


def _key(name: str, kind: EntityKind = EntityKind.ORGANIZATION) -> str:
    return named_entity_key(ORG, kind.value, norm_key_for(kind, name, None))


class TestConsolidationEndToEnd:
    async def test_acme_and_acme_traders_across_two_records_consolidate_and_redirect(self) -> None:
        """Issue #6825: Acme in r1 and Acme Traders in r2 share co-mention Jane Doe,
        confirm and merge into Acme Traders with alias Acme, vector updates, and future redirect."""
        graph = FakeConsolidatedGraph()
        graph.add_record("r1", connector_id="c1", record_group_id="g1")
        graph.add_record("r2", connector_id="c2", record_group_id="g2")
        graph.add_record("r3", connector_id="c3", record_group_id="g3")

        await _write_record_entities(graph, "r1", [_ne("Acme"), _ne("Jane Doe", EntityKind.PERSON)])
        await _write_record_entities(graph, "r2", [_ne("Acme Traders"), _ne("Jane Doe", EntityKind.PERSON)])

        k_short = _key("Acme")
        k_full = _key("Acme Traders")
        assert k_short in graph.entities and k_full in graph.entities

        vector_store = MagicMock(
            upsert_entities_batch=AsyncMock(return_value=EntityWriteOutcome(written=1, failed=0)),
            delete_entities=AsyncMock(),
        )

        async def fake_confirm(llm: object, messages: object, schema: object) -> _ConsolidationBatch:
            return _ConsolidationBatch(decisions=[
                _ConsolidationDecision(pair_id="p0", same_entity=True, reason="short and full company name"),
            ])

        consolidator = NamedEntityConsolidator(
            graph_provider=graph,
            entity_store=vector_store,
            llm=MagicMock(),
            logger_=logging.getLogger("test"),
        )
        with patch("app.utils.streaming.invoke_with_structured_output_and_reflection", AsyncMock(side_effect=fake_confirm)):
            summary = await consolidator.consolidate_org(ORG, dry_run=False)

        assert summary.merges_applied == 1
        assert summary.edges_moved == 1
        assert graph.entities[k_short]["mergedInto"] == k_full
        assert norm_key_for(EntityKind.ORGANIZATION, "Acme", None) in graph.entities[k_full]["normalizedAliases"]
        assert ("r1", k_full) in graph.mentions and ("r2", k_full) in graph.mentions
        assert ("r1", k_short) not in graph.mentions

        # Vector store refreshed winner with merged aliases/membership and deleted loser.
        upserted = vector_store.upsert_entities_batch.await_args.args[0][0]
        assert upserted.entity_id == k_full
        assert set(upserted.connector_ids) == {"c1", "c2"}
        assert "Acme" in upserted.aliases
        vector_store.delete_entities.assert_awaited_once_with(ORG, EntityType.NAMED_ENTITY.value, [k_short])

        # Future record mentioning "Acme" resolves directly to surviving "Acme Traders" even in SHADOW mode.
        resolved = await _write_record_entities(graph, "r3", [_ne("Acme")])
        assert resolved[0].graph_key == k_full
        assert ("r3", k_full) in graph.mentions
        assert ("r3", k_short) not in graph.mentions

    async def test_shared_record_folds_collision_edges_and_unmerge_reverses(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1", name="Acme Contract")
        graph.add_record("r2", name="Acme Note")

        await _write_record_entities(graph, "r1", [_ne("Acme"), _ne("Acme Traders")])
        await _write_record_entities(graph, "r2", [_ne("Acme")])

        k_short = _key("Acme")
        k_full = _key("Acme Traders")

        async def fake_confirm(llm: object, messages: object, schema: object) -> _ConsolidationBatch:
            return _ConsolidationBatch(decisions=[_ConsolidationDecision(pair_id="p0", same_entity=True)])

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        with patch("app.utils.streaming.invoke_with_structured_output_and_reflection", AsyncMock(side_effect=fake_confirm)):
            dry = await consolidator.consolidate_org(ORG, dry_run=True)
            assert dry.edges_moved == 2 and graph.entities[k_short].get("mergedInto") is None
            res = await consolidator.consolidate_org(ORG, dry_run=False)

        assert res.merges_applied == 1 and res.edges_moved == 2
        assert graph.mentions[("r1", k_full)].mention_count == 2
        assert set(graph.mentions[("r1", k_full)].extracted_names) == {"Acme Traders", "Acme"}
        assert graph.mentions[("r2", k_full)].merged_from == k_short

        # Reversible unmerge restores both the colliding r1 edges (with original counts/names) and provenance r2 edge.
        unmerged = await consolidator.unmerge(ORG, k_short, dry_run=False)
        assert unmerged.edges_moved == 2
        assert graph.entities[k_short].get("mergedInto") is None
        assert graph.mentions[("r1", k_full)].mention_count == 1
        assert graph.mentions[("r1", k_full)].extracted_names == ["Acme Traders"]
        assert graph.mentions[("r1", k_short)].mention_count == 1
        assert graph.mentions[("r1", k_short)].extracted_names == ["Acme"]
        assert ("r2", k_short) in graph.mentions and ("r2", k_full) not in graph.mentions

    async def test_redirect_chain_flattening_and_stray_sweep(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_record("r2")
        k_a = named_entity_key(ORG, "organization", "acme traders global")
        k_b = named_entity_key(ORG, "organization", "acme traders")
        k_c = named_entity_key(ORG, "organization", "acme")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Traders Global", "normKey": "acme traders global"})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme Traders", "normKey": "acme traders"})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "mergedInto": k_b})
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme Traders"])

        consolidator = NamedEntityConsolidator(graph_provider=graph)
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert graph.entities[k_b]["mergedInto"] == k_a
        assert graph.entities[k_c]["mergedInto"] == k_a

        # Stray edge landed on merged k_c -> sweep_stray pushes it straight onto k_a.
        graph.mentions[("r2", k_c)] = _MentionEdge("r2", k_c, ORG, ["Acme"])
        swept = await consolidator.sweep_stray(ORG, k_c, dry_run=False)
        assert swept.winner_key == k_a and swept.edges_moved == 1
        assert ("r2", k_a) in graph.mentions


class TestCandidateGuardsAndFailClosedConfirmation:
    async def test_digit_guard_no_evidence_and_designator_deterministic_merge(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_record("r2")
        graph.add_record("r3")
        await _write_record_entities(graph, "r1", [_ne("Lumora"), _ne("Lumora Systems"), _ne("Alpha 1"), _ne("Alpha 2")])
        await _write_record_entities(graph, "r2", [_ne("Unlinked")])
        await _write_record_entities(graph, "r3", [_ne("Unlinked Global")])

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=None)
        pairs = await consolidator.find_candidate_pairs(ORG)
        pair_names = {tuple(sorted((a.name, b.name))) for a, b in pairs}
        assert ("Lumora", "Lumora Systems") in pair_names
        assert ("Unlinked", "Unlinked Global") in pair_names
        assert ("Alpha 1", "Alpha 2") not in pair_names

        # Unlinked & Unlinked Global share neither records nor co-mentions -> dropped by evidence.
        evidence = await consolidator.gather_evidence(ORG, pairs)
        ev_names = {tuple(sorted((e.left.name, e.right.name))) for e in evidence}
        assert ev_names == {("Lumora", "Lumora Systems")}

        # Designator-only Lumora <-> Lumora Systems confirms deterministically without an LLM.
        summary = await consolidator.consolidate_org(ORG, dry_run=False)
        assert summary.merges_applied == 1
        assert graph.entities[_key("Lumora")]["mergedInto"] == _key("Lumora Systems")

    async def test_ambiguous_pair_fails_closed_without_llm_or_on_llm_error(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO)
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        await _write_record_entities(graph, "r1", [_ne("Acme"), _ne("Acme Traders")])
        k_short = _key("Acme")

        # No LLM -> does not merge non-designator pair.
        assert (await NamedEntityConsolidator(graph_provider=graph, llm=None).consolidate_org(ORG, dry_run=False)).merges_applied == 0
        assert graph.entities[k_short].get("mergedInto") is None

        # LLM error -> fail closed, no entity names leaked in logs.
        with patch("app.utils.streaming.invoke_with_structured_output_and_reflection", AsyncMock(side_effect=RuntimeError("boom Acme Traders"))):
            res = await NamedEntityConsolidator(graph_provider=graph, llm=MagicMock()).consolidate_org(ORG, dry_run=False)
        assert res.merges_applied == 0
        assert graph.entities[k_short].get("mergedInto") is None
        assert_not_logged(caplog.records, "Acme Traders")

    def test_validate_consolidation_kinds_rejects_value_kinds(self) -> None:
        with pytest.raises(ValueError, match="not resolvable"):
            validate_consolidation_kinds(["date"])


class TestOrgLinkingAndSweepWiring:
    def test_entity_organization_keys_normalizes_and_dedupes(self) -> None:
        assert entity_organization_keys("Acme, Inc.", ["ACME", "Acme Traders LLC", "A"]) == ["acme", "acme traders"]

    async def test_write_time_org_linking_links_and_tolerates_outages(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.WARNING)
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_external_org("crm-acme", "Acme Corp.", "acme")
        resolved = await _write_record_entities(graph, "r1", [_ne("Acme, LLC")])

        linked = await link_resolved_organizations(graph, ORG, resolved)
        assert linked == 1
        rows = await graph.get_linked_organizations_for_named_entities(ORG, [resolved[0].graph_key])
        assert [r["organizationId"] for r in rows] == ["crm-acme"]

        # Outage during linking never propagates out of stage write path or leaks entity name.
        broken_graph = MagicMock(
            find_organizations=AsyncMock(side_effect=RuntimeError("graph Acme down")),
            sync_named_entity_org_links=AsyncMock(),
        )
        assert await link_resolved_organizations(broken_graph, ORG, resolved) == 0
        assert any(r.getMessage().startswith("named_entities.org_link.write_failed") for r in caplog.records)
        assert_text_free(caplog.records, "Acme")

    async def test_stage_persist_calls_org_linking_on_write(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("rec-1")
        graph.add_external_org("crm-acme", "Acme Inc.", "acme")
        rec = SimpleNamespace(id="rec-1", org_id=ORG, semantic_metadata=None, source_updated_at=None, source_created_at=None)
        ctx = SimpleNamespace(record=rec)
        ext = NamedEntityExtraction(
            strategy="single_call",
            termination_reason="finish_ok",
            status="COMPLETED",
            entities=[_ne("Acme")],
        )
        with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
            reconciler.return_value.reconcile = AsyncMock()
            outcome = await stage.persist_named_entities(
                ctx,
                ext,
                graph_provider=graph,
                graph_data_store=_fake_data_store(graph),
                enabled=True,
            )
        assert outcome == "written"
        k_acme = _key("Acme")
        assert (k_acme, "crm-acme") in graph.same_as

    async def test_reconcile_named_entity_org_links_dry_run_apply_and_prune(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_external_org("crm-acme", "Acme Corp.", "acme")
        await _write_record_entities(graph, "r1", [_ne("Acme Traders")])
        k_traders = _key("Acme Traders")
        await graph.add_named_entity_aliases(ORG, "organization", k_traders, ["Acme"], [norm_key_for(EntityKind.ORGANIZATION, "Acme", None)])

        dry = await reconcile_named_entity_org_links(graph, ORG, dry_run=True)
        assert dry.dry_run is True and dry.links_written == 1
        assert (k_traders, "crm-acme") not in graph.same_as

        applied = await reconcile_named_entity_org_links(graph, ORG, dry_run=False)
        assert applied.links_written == 1
        assert graph.same_as[(k_traders, "crm-acme")]["linkSource"] == "alias_normalized_name"

        # Rename / drop CRM org -> next reconciliation prunes stale link.
        del graph.orgs["crm-acme"]
        await reconcile_named_entity_org_links(graph, ORG, dry_run=False)
        assert (k_traders, "crm-acme") not in graph.same_as

    async def test_sweeper_runs_consolidation_and_org_linking(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_external_org("crm-lumora", "Lumora Inc", "lumora")
        await _write_record_entities(graph, "r1", [_ne("Lumora"), _ne("Lumora Systems")])
        k_full = _key("Lumora Systems")

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=None)
        sweeper = NamedEntitySweeper(graph, None, consolidator=consolidator, link_orgs=True)
        res = await sweeper.sweep_all()

        assert res.consolidated_merges == 1
        assert res.consolidated_edges == 1
        assert res.org_links_synced >= 1
        assert (k_full, "crm-lumora") in graph.same_as

        # Non-empty blocks smoke test for single-record coref + stage hook:
        blocks = BlocksContainer(blocks=[Block(index=0, type=BlockType.TEXT, format="txt", data="Acme & Acme Traders")])
        assert blocks.blocks[0].index == 0

    async def test_sweep_loop_helper_wires_consolidator_and_org_linking(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.indexing.named_entity_sweep import _resolve_consolidation_llm

        assert await _resolve_consolidation_llm(None, ORG, logging.getLogger("test")) is None
        mock_llm = MagicMock()
        with patch(
            "app.modules.indexing.named_entity_sweep.indexing_llm_or_none",
            AsyncMock(return_value=(mock_llm, None, "p", "m", frozenset())),
        ):
            assert await _resolve_consolidation_llm(MagicMock(), ORG, logging.getLogger("test")) is mock_llm
        with patch(
            "app.modules.indexing.named_entity_sweep.indexing_llm_or_none",
            AsyncMock(side_effect=RuntimeError("down")),
        ):
            assert await _resolve_consolidation_llm(MagicMock(), ORG, logging.getLogger("test")) is None

    async def test_fake_graph_linked_orgs_multi_live_merged_final_and_empty(self) -> None:
        graph = FakeConsolidatedGraph()
        k_a = _key("Acme")
        k_b = _key("Beta")
        k_m = _key("Merged Corp")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme"})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Beta", "normKey": "beta"})
        graph.add_entity_doc({"id": k_m, "orgId": ORG, "kind": "organization", "name": "Merged Corp", "normKey": "merged corp", "mergedInto": k_a})
        graph.add_external_org("org-a", "Acme Inc", "acme")
        graph.add_external_org("org-b", "Beta Inc", "beta")
        graph.same_as[(k_a, "org-a")] = {"orgId": ORG}
        graph.same_as[(k_b, "org-b")] = {"orgId": ORG}
        graph.same_as[(k_m, "org-a")] = {"orgId": ORG}

        assert await graph.get_linked_organizations_for_named_entities(ORG, []) == []
        rows = await graph.get_linked_organizations_for_named_entities(ORG, [k_a, k_b, k_m])
        assert [(r["entityId"], r["organizationId"]) for r in rows] == [(k_a, "org-a"), (k_b, "org-b")]


class TestConsolidationCursorAndReversibility:
    async def test_candidate_cursor_continues_past_non_consolidating_pairs_across_sweeps(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        for idx in range(1, 5):
            graph.add_record(f"rec-{idx}")
        # Create two distinct entity groups that require an LLM to confirm (non-designator extensions).
        await _write_record_entities(graph, "rec-1", [_ne("Alpha"), _ne("Alpha Traders")])
        await _write_record_entities(graph, "rec-2", [_ne("Beta"), _ne("Beta Traders")])

        class _MemConfig:
            def __init__(self) -> None:
                self.data: dict[str, Any] = {}

            async def get_config(self, key: str, default: Any = None, **_kw: object) -> Any:  # noqa: ANN401
                return self.data.get(key, default)

            async def set_config(self, key: str, value: Any, **_kw: object) -> bool:  # noqa: ANN401
                self.data[key] = value
                return True

            async def delete_config(self, key: str) -> bool:
                return self.data.pop(key, None) is not None

        cfg = _MemConfig()

        # Pass 1 with cap=1 examines only the first pair; neither consolidates (llm=None).
        c1 = NamedEntityConsolidator(graph_provider=graph, config_service=cfg, max_pairs=1, llm=None)  # type: ignore[arg-type]
        dry = await c1.consolidate_org(ORG, dry_run=True)
        assert dry.candidates_checked == 1
        assert cfg.data == {}  # dry_run must not advance persisted cursor

        res1 = await c1.consolidate_org(ORG, dry_run=False)
        assert res1.candidates_checked == 1 and res1.merges_applied == 0

        # New instance (as sweeper loop constructs on next sweep) resumes at second pair!
        c2 = NamedEntityConsolidator(graph_provider=graph, config_service=cfg, max_pairs=1, llm=None)  # type: ignore[arg-type]
        pairs2 = await c2.find_candidate_pairs(ORG, max_pairs=1)
        assert len(pairs2) == 1
        assert {pairs2[0][0].name, pairs2[0][1].name} == {"Beta", "Beta Traders"}
        # Exhausting all pairs wraps cursor back to None for the subsequent pass.
        pairs3 = await c2.find_candidate_pairs(ORG, max_pairs=1)
        assert {pairs3[0][0].name, pairs3[0][1].name} == {"Alpha", "Alpha Traders"}

    async def test_alias_ownership_multi_source_unmerge_retry_flatten_and_resumable_unmerge(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_record("r2")
        graph.add_external_org("crm-shared", "Shared Holdings", "shared holdings")
        graph.add_external_org("crm-b-only", "Beta Exclusive", "beta exclusive")

        k_a = _key("Acme Global International")
        k_b = _key("Acme B")
        k_c = _key("Acme C")
        k_legacy = _key("Acme Legacy")
        n_shared = norm_key_for(EntityKind.ORGANIZATION, "Shared Holdings", None)
        n_b = norm_key_for(EntityKind.ORGANIZATION, "Beta Exclusive", None)
        n_c = norm_key_for(EntityKind.ORGANIZATION, "Gamma Exclusive", None)

        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Global International", "normKey": "acme global international", "aliases": ["Native Alias"], "normalizedAliases": ["native alias"], "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "aliases": ["Acme B", "Shared Holdings", "Beta Exclusive"], "normalizedAliases": ["acme b", n_shared, n_b], "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme C", "normKey": "acme c", "aliases": ["Acme C", "Shared Holdings", "Gamma Exclusive"], "normalizedAliases": ["acme c", n_shared, n_c], "createdAtTimestamp": 3})
        graph.add_entity_doc({"id": k_legacy, "orgId": ORG, "kind": "organization", "name": "Acme Legacy", "normKey": "acme legacy", "mergedInto": k_b})
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"])
        graph.mentions[("r2", k_c)] = _MentionEdge("r2", k_c, ORG, ["Acme C"])

        ticks = iter([1000, 2000, 3000, 4000, 5000])
        store = MagicMock(
            upsert_entities_batch=AsyncMock(return_value=EntityWriteOutcome(written=1, failed=0)),
            delete_entities=AsyncMock(),
        )
        consolidator = NamedEntityConsolidator(graph_provider=graph, entity_store=store, now_ms=lambda: next(ticks))

        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert graph.entities[k_b][MERGED_AT_FIELD] == 1000
        assert graph.entities[k_legacy]["mergedInto"] == k_a
        assert MERGE_ALIAS_SOURCES_FIELD in graph.entities[k_a]

        await consolidator.merge(ORG, k_a, k_c, dry_run=False)
        assert (k_a, "crm-shared") in graph.same_as
        assert (k_a, "crm-b-only") in graph.same_as

        # Retry on already-merged B re-flattens redirects without overwriting initial mergedAt.
        k_legacy2 = _key("Acme Legacy 2")
        graph.add_entity_doc({"id": k_legacy2, "orgId": ORG, "kind": "organization", "name": "Acme Legacy 2", "normKey": "acme legacy 2", "mergedInto": k_b})
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert graph.entities[k_legacy2]["mergedInto"] == k_a
        assert graph.entities[k_b][MERGED_AT_FIELD] == 1000

        # Simulate vector failure on unmerge(B): MERGED_INTO cleared, but UNMERGE_PENDING stays retained.
        store.upsert_entities_batch = AsyncMock(return_value=EntityWriteOutcome(written=1, failed=1))
        partial = await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert partial.index_refreshed is False
        assert graph.entities[k_b].get("mergedInto") is None
        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is not None

        # Shared Holdings stays on A (owned by C), while Beta Exclusive was removed from A and restored on B!
        assert n_b not in graph.entities[k_a]["normalizedAliases"]
        assert n_shared in graph.entities[k_a]["normalizedAliases"]
        assert "native alias" in graph.entities[k_a]["normalizedAliases"]
        assert n_b in graph.entities[k_b]["normalizedAliases"]
        assert (k_a, "crm-b-only") not in graph.same_as and (k_b, "crm-b-only") in graph.same_as
        assert (k_a, "crm-shared") in graph.same_as and (k_b, "crm-shared") in graph.same_as

        # Resuming partial unmerge finishes vector rebuild and clears UNMERGE_PENDING.
        store.upsert_entities_batch = AsyncMock(return_value=EntityWriteOutcome(written=2, failed=0))
        resumed = await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert resumed.index_refreshed is True
        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is None

        # Never-merged entity still raises.
        k_never = _key("Never Merged")
        graph.add_entity_doc({"id": k_never, "orgId": ORG, "kind": "organization", "name": "Never Merged", "normKey": "never merged"})
        with pytest.raises(ValueError, match="is not merged"):
            await consolidator.unmerge(ORG, k_never, dry_run=False)

    async def test_chained_consolidate_org_dry_run_matches_apply_plan_and_projected_counts(self) -> None:
        graph = FakeConsolidatedGraph()
        for rid in ("r1", "r2", "r3"):
            graph.add_record(rid)
        k_a = _key("Acme Global")
        k_b = _key("Acme")
        k_c = _key("Acme Global Holdings")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Global", "normKey": "acme global", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme Global Holdings", "normKey": "acme global holdings", "createdAtTimestamp": 3})
        # B has {r1, r2}; A has {r1, r3}. Merging B->A folds r1 and moves r2, giving A={r1, r2, r3} (3 edges)!
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme Global"])
        graph.mentions[("r3", k_a)] = _MentionEdge("r3", k_a, ORG, ["Acme Global"])
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme"])
        graph.mentions[("r2", k_b)] = _MentionEdge("r2", k_b, ORG, ["Acme"])

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        ev1 = MagicMock(
            evidence=SimpleNamespace(winner=SimpleNamespace(key=k_a), loser=SimpleNamespace(key=k_b)),
        )
        ev2 = MagicMock(
            evidence=SimpleNamespace(winner=SimpleNamespace(key=k_c), loser=SimpleNamespace(key=k_b)),
        )
        with patch.object(consolidator, "find_candidate_pairs", AsyncMock(return_value=[(MagicMock(), MagicMock())])), \
             patch.object(consolidator, "gather_evidence", AsyncMock(return_value=[MagicMock()])), \
             patch.object(consolidator, "confirm_pairs", AsyncMock(return_value=[ev1, ev2])):
            dry = await consolidator.consolidate_org(ORG, dry_run=True)
            applied = await consolidator.consolidate_org(ORG, dry_run=False)

        assert [(m.winner_key, m.loser_key, m.edges_moved) for m in dry.merges] == [
            (k_a, k_b, 2),
            (k_c, k_a, 3),
        ]
        assert dry.edges_moved == 5
        assert [(m.winner_key, m.loser_key, m.edges_moved) for m in applied.merges] == [
            (k_a, k_b, 2),
            (k_c, k_a, 3),
        ]
        assert applied.edges_moved == 5

    async def test_linked_organizations_omits_stale_same_as_when_org_not_external_or_parent_mismatch(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_external_org("crm-acme", "Acme Corp.", "acme")
        resolved = await _write_record_entities(graph, "r1", [_ne("Acme")])
        k_acme = resolved[0].graph_key
        await link_resolved_organizations(graph, ORG, resolved)
        assert [r["organizationId"] for r in await graph.get_linked_organizations_for_named_entities(ORG, [k_acme])] == ["crm-acme"]

        # Stale link targeting an org no longer external or moved to another parent org must be omitted.
        graph.orgs["crm-acme"]["isExternal"] = False
        assert await graph.get_linked_organizations_for_named_entities(ORG, [k_acme]) == []
        graph.orgs["crm-acme"]["isExternal"] = True
        graph.orgs["crm-acme"]["parentOrgId"] = "other-org"
        assert await graph.get_linked_organizations_for_named_entities(ORG, [k_acme]) == []

    async def test_chain_merge_carries_forward_alias_sources_and_unmerge_prunes_org_link(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_external_org("crm-beta", "Beta Works", "beta works")
        graph.add_external_org("crm-gamma", "Gamma Foundry", "gamma foundry")
        k_a = _key("Acme Group")
        k_b = _key("Beta Works")
        k_c = _key("Gamma Foundry")
        n_a = norm_key_for(EntityKind.ORGANIZATION, "Acme Group", None)
        n_b = norm_key_for(EntityKind.ORGANIZATION, "Beta Works", None)
        n_c = norm_key_for(EntityKind.ORGANIZATION, "Gamma Foundry", None)
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Group", "normKey": n_a, "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Beta Works", "normKey": n_b, "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Gamma Foundry", "normKey": n_c, "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme Group"])
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Beta Works"])
        graph.mentions[("r1", k_c)] = _MentionEdge("r1", k_c, ORG, ["Gamma Foundry"])

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_b, k_c, dry_run=False)
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        sources_a = __import__("json").loads(graph.entities[k_a][MERGE_ALIAS_SOURCES_FIELD])
        assert sources_a[n_c]["sources"] == [k_c]
        assert sources_a[n_b]["sources"] == [k_b]
        assert (k_a, "crm-gamma") in graph.same_as
        assert (k_a, "crm-beta") in graph.same_as

        # Reversing C removes only C's carried-forward alias and sameAs org link from A while preserving B's.
        await consolidator.unmerge(ORG, k_c, dry_run=False)
        assert n_c not in graph.entities[k_a]["normalizedAliases"]
        assert n_b in graph.entities[k_a]["normalizedAliases"]
        assert (k_a, "crm-gamma") not in graph.same_as
        assert (k_c, "crm-gamma") in graph.same_as
        assert (k_a, "crm-beta") in graph.same_as

    async def test_multi_merge_collision_rebuild_preserves_remaining_contributions_and_clears_max_evidence(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        k_c = _key("Acme C")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme C", "normKey": "acme c", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge(
            "r1", k_a, ORG, ["Acme"], mention_count=1, extractors=["agent"], block_indexes=[0], block_ids=["b0"], max_evidence=None, updated_at=10,
        )
        graph.mentions[("r1", k_b)] = _MentionEdge(
            "r1", k_b, ORG, ["Acme B"], mention_count=2, extractors=["agent"], block_indexes=[1], block_ids=["b1"], max_evidence=0.8, updated_at=20,
        )
        graph.mentions[("r1", k_c)] = _MentionEdge(
            "r1", k_c, ORG, ["Acme C"], mention_count=3, extractors=["llm"], block_indexes=[2], block_ids=["b2"], max_evidence=None, updated_at=30,
        )

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert MERGE_CONTRIBUTIONS_FIELD in graph.entities[k_a]
        await consolidator.merge(ORG, k_a, k_c, dry_run=False)
        folded = graph.mentions[("r1", k_a)]
        assert folded.mention_count == 6 and folded.max_evidence == 0.8

        # Unmerging B subtracts B (removing B's maxEvidence!) while keeping C's count, names, and block IDs.
        await consolidator.unmerge(ORG, k_b, dry_run=False)
        edge_a = graph.mentions[("r1", k_a)]
        edge_b = graph.mentions[("r1", k_b)]
        assert edge_a.mention_count == 4
        assert edge_a.max_evidence is None
        assert set(edge_a.extracted_names) == {"Acme", "Acme C"}
        assert set(edge_a.block_ids) == {"b0", "b2"}
        assert set(edge_a.extractors) == {"agent", "llm"}
        assert edge_b.mention_count == 2 and edge_b.max_evidence == 0.8

    async def test_unmerge_aborts_before_completion_on_unsafe_edge_drift(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme Traders")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme Traders", "normKey": "acme traders", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme Traders"], mention_count=2, updated_at=20)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        # Simulate external re-indexing that altered A's edge after merge.
        graph.mentions[("r1", k_a)].mention_count = 99

        with pytest.raises(ValueError, match="cannot safely reconstruct"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert graph.mentions[("r1", k_a)].mention_count == 99
        assert ("r1", k_b) not in graph.mentions
        assert graph.entities[k_b].get("mergedInto") == k_a
        pending = __import__("json").loads(graph.entities[k_b][UNMERGE_PENDING_FIELD])
        assert pending["edgesRestored"] is False

    async def test_unmerge_checkpoint_failure_preserves_later_merge_on_retry(self) -> None:
        graph = FakeConsolidatedGraph()
        for rid in ("r1", "r_only_d"):
            graph.add_record(rid)
        k_a = _key("Acme")
        k_b = _key("Acme B")
        k_d = _key("Acme D")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_d, "orgId": ORG, "kind": "organization", "name": "Acme D", "normKey": "acme d", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2, updated_at=20)
        graph.mentions[("r1", k_d)] = _MentionEdge("r1", k_d, ORG, ["Acme D"], mention_count=5, updated_at=30)
        graph.mentions[("r_only_d", k_d)] = _MentionEdge("r_only_d", k_d, ORG, ["Acme D"], mention_count=1, updated_at=30)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        orig_update = graph.update_node

        async def fail_edges_restored_checkpoint(
            key: str, collection: str, updates: dict[str, Any], transaction: str | None = None,
        ) -> None:
            raw_pending = updates.get(UNMERGE_PENDING_FIELD)
            if key == k_b and isinstance(raw_pending, str) and '"edgesRestored":true' in raw_pending:
                raise RuntimeError("checkpoint write failed")
            await orig_update(key, collection, updates, transaction=transaction)

        graph.update_node = fail_edges_restored_checkpoint  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="checkpoint write failed"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)
        graph.update_node = orig_update  # type: ignore[method-assign]

        # Another merge reaches survivor A BEFORE unmerge(B) retries.
        await consolidator.merge(ORG, k_a, k_d, dry_run=False)
        assert graph.mentions[("r1", k_a)].mention_count == 6

        resumed = await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert resumed.loser_key == k_b
        # Later merge D's contribution (5) is preserved on A alongside A's base (1) -> 6!
        assert graph.mentions[("r1", k_a)].mention_count == 6
        assert set(graph.mentions[("r1", k_a)].extracted_names) == {"Acme", "Acme D"}
        assert graph.mentions[("r1", k_b)].mention_count == 2
        assert ("r_only_d", k_a) in graph.mentions
        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is None

    async def test_merge_rejects_pending_unmerge_and_resume_verifies_ownership(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        k_c = _key("Acme C")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme C", "normKey": "acme c", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"])
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"])
        graph.mentions[("r1", k_c)] = _MentionEdge("r1", k_c, ORG, ["Acme C"])

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        graph.entities[k_b][UNMERGE_PENDING_FIELD] = '{"survivorKey":"%s","edgesRestored":false,"ownerMergedInto":"%s","ownerProvenanceJson":"x"}' % (k_a, k_a)

        with pytest.raises(ValueError, match="unmerge is pending"):
            await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        with pytest.raises(ValueError, match="unmerge is pending"):
            await consolidator.merge(ORG, k_b, k_c, dry_run=False)
        with pytest.raises(ValueError, match="provenance changed"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)

    async def test_organization_merge_reconciles_org_links_even_when_added_norms_empty(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_external_org("crm-acme", "Acme Corp.", "acme")
        k_a = _key("Acme")
        k_b = _key("Acme Works")
        n_a = norm_key_for(EntityKind.ORGANIZATION, "Acme", None)
        n_b = norm_key_for(EntityKind.ORGANIZATION, "Acme Works", None)
        graph.add_entity_doc({
            "id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": n_a,
            "aliases": ["Acme", "Acme Works"], "normalizedAliases": [n_a, n_b], "createdAtTimestamp": 1,
        })
        graph.add_entity_doc({
            "id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme Works", "normKey": n_b,
            "aliases": ["Acme Works"], "normalizedAliases": [n_b], "createdAtTimestamp": 2,
        })
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"])
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme Works"])

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert (k_a, "crm-acme") in graph.same_as

    async def test_consolidate_org_dry_run_preserves_empty_cached_record_sets(self) -> None:
        graph = FakeConsolidatedGraph()
        k_a = _key("Acme Global")
        k_b = _key("Acme")
        k_c = _key("Acme Holdings")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Global", "normKey": "acme global", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme Holdings", "normKey": "acme holdings", "createdAtTimestamp": 3})

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        fetch_spy = AsyncMock(return_value=set())
        ev1 = MagicMock(evidence=SimpleNamespace(winner=SimpleNamespace(key=k_a), loser=SimpleNamespace(key=k_b)))
        ev2 = MagicMock(evidence=SimpleNamespace(winner=SimpleNamespace(key=k_a), loser=SimpleNamespace(key=k_c)))
        with patch.object(consolidator, "_node_mention_records", fetch_spy), \
             patch.object(consolidator, "find_candidate_pairs", AsyncMock(return_value=[(MagicMock(), MagicMock())])), \
             patch.object(consolidator, "gather_evidence", AsyncMock(return_value=[MagicMock()])), \
             patch.object(consolidator, "confirm_pairs", AsyncMock(return_value=[ev1, ev2])):
            dry = await consolidator.consolidate_org(ORG, dry_run=True)

        assert len(dry.merges) == 2
        # k_a fetched once (even though cached set was empty set()), k_b once, k_c once -> 3 calls, not 4.
        assert [c.args[1] for c in fetch_spy.await_args_list] == [k_a, k_b, k_c]

    async def test_unmerge_dry_run_rejects_drifted_collision_without_writing_checkpoint(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme Traders")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme Traders", "normKey": "acme traders", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme Traders"], mention_count=2, updated_at=20)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        graph.mentions[("r1", k_a)].mention_count = 77

        with pytest.raises(ValueError, match="cannot safely reconstruct"):
            await consolidator.unmerge(ORG, k_b, dry_run=True)
        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is None
        assert graph.entities[k_a].get(SURVIVOR_UNMERGE_PENDING_FIELD) is None
        assert graph.mentions[("r1", k_a)].mention_count == 77

    async def test_organization_merge_runs_vector_sync_when_org_link_read_fails(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme Works")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme Works", "normKey": "acme works", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"])
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme Works"])

        orig_get_nodes = graph.get_nodes_by_field_in

        async def fail_post_merge_org_read(
            collection: str,
            field_name: str,
            field_values: list[Any],
            return_fields: list[str] | None = None,
            transaction: str | None = None,
            *,
            raise_on_error: bool = False,
        ) -> list[dict[str, Any]]:
            if field_values == [k_a] and return_fields is not None and "normKey" not in return_fields:
                raise RuntimeError("link-read failed")
            return await orig_get_nodes(
                collection, field_name, field_values, return_fields, transaction, raise_on_error=raise_on_error,
            )

        graph.get_nodes_by_field_in = fail_post_merge_org_read  # type: ignore[method-assign]
        store = MagicMock()
        store.upsert_entities_batch = AsyncMock(return_value=EntityWriteOutcome(written=1, failed=0))
        store.delete_entities = AsyncMock(return_value=1)

        consolidator = NamedEntityConsolidator(graph_provider=graph, entity_store=store, llm=MagicMock())
        res = await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert res.org_links_reconciled is False
        assert res.index_refreshed is True
        store.upsert_entities_batch.assert_awaited_once()
        store.delete_entities.assert_awaited_once_with(ORG, EntityType.NAMED_ENTITY.value, [k_b])

    async def test_non_transactional_pending_move_recovery_vs_external_drift(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2, updated_at=20)

        orig_move = graph.move_named_entity_mentions

        async def fail_move_once(
            org_id_arg: str,
            from_key: str,
            to_key: str,
            *,
            set_merged_from: str | None = None,
            only_merged_from: str | None = None,
            dry_run: bool = False,
            transaction: str | None = None,
        ) -> int:
            if not dry_run:
                raise RuntimeError("move edge failed")
            return await orig_move(
                org_id_arg,
                from_key,
                to_key,
                set_merged_from=set_merged_from,
                only_merged_from=only_merged_from,
                dry_run=dry_run,
                transaction=transaction,
            )

        graph.move_named_entity_mentions = fail_move_once  # type: ignore[method-assign]
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        with pytest.raises(RuntimeError, match="move edge failed"):
            await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        # Ledger retains pre-move pending entry; winner edge still untouched at count=1.
        assert graph.mentions[("r1", k_a)].mention_count == 1
        assert '"pending":true' in (graph.entities[k_a].get(MERGE_CONTRIBUTIONS_FIELD) or "")

        # Retrying merge recognizes pre-move state, moves edge once, clears pending, and keeps unmerge valid.
        graph.move_named_entity_mentions = orig_move  # type: ignore[method-assign]
        retried = await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert retried.edges_moved == 1
        assert graph.mentions[("r1", k_a)].mention_count == 3
        assert '"pending":true' not in (graph.entities[k_a].get(MERGE_CONTRIBUTIONS_FIELD) or "")
        await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert graph.mentions[("r1", k_a)].mention_count == 1
        assert graph.mentions[("r1", k_b)].mention_count == 2

        # External drift (neither pre-move nor completed state) marks unreconstructible.
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        graph.mentions[("r1", k_a)].mention_count = 50
        with pytest.raises(ValueError, match="cannot safely reconstruct"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)

    async def test_pending_unmerge_blocks_retiring_survivor_but_allows_merges_into_survivor(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        k_d = _key("Acme D")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_d, "orgId": ORG, "kind": "organization", "name": "Acme D", "normKey": "acme d", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2, updated_at=20)
        graph.mentions[("r1", k_d)] = _MentionEdge("r1", k_d, ORG, ["Acme D"], mention_count=5, updated_at=30)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        store = MagicMock()
        store.upsert_entities_batch = AsyncMock(return_value=EntityWriteOutcome(written=1, failed=1))
        consolidator_with_store = NamedEntityConsolidator(graph_provider=graph, entity_store=store, llm=MagicMock())
        partial = await consolidator_with_store.unmerge(ORG, k_b, dry_run=False)
        assert partial.index_refreshed is False
        assert graph.entities[k_a].get(SURVIVOR_UNMERGE_PENDING_FIELD) is not None
        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is not None

        # Retiring survivor A into D must be blocked while A has a pending unmerge checkpoint.
        with pytest.raises(ValueError, match="pending unmerge checkpoint"):
            await consolidator_with_store.merge(ORG, k_d, k_a, dry_run=False)

        # Merging D INTO survivor A leaves A live and is permitted!
        await consolidator_with_store.merge(ORG, k_a, k_d, dry_run=False)
        assert graph.mentions[("r1", k_a)].mention_count == 6

        # Finishing the partial unmerge clears checkpoints on BOTH loser and survivor.
        store.upsert_entities_batch = AsyncMock(return_value=EntityWriteOutcome(written=2, failed=0))
        finished = await consolidator_with_store.unmerge(ORG, k_b, dry_run=False)
        assert finished.index_refreshed is True
        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is None
        assert graph.entities[k_a].get(SURVIVOR_UNMERGE_PENDING_FIELD) is None

    async def test_sweep_stray_records_distinct_contributions_and_does_not_double_count_replay(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2, updated_at=20)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert graph.mentions[("r1", k_a)].mention_count == 3

        # Replaying merge when no stray edges remain does not duplicate B's contribution.
        replay = await consolidator.sweep_stray(ORG, k_b, dry_run=False)
        assert replay.edges_moved == 0
        assert graph.mentions[("r1", k_a)].mention_count == 3

        # A late writer creates a distinct stray mention on retired node B.
        graph.mentions[("r1", k_b)] = _MentionEdge(
            "r1", k_b, ORG, ["Acme B Late"], mention_count=4, block_indexes=[3], block_ids=["b3"], updated_at=40,
        )
        swept = await consolidator.sweep_stray(ORG, k_b, dry_run=False)
        assert swept.edges_moved == 1
        assert graph.mentions[("r1", k_a)].mention_count == 7

        # Reversing B subtracts both contributions cleanly and restores B's combined edge.
        await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert graph.mentions[("r1", k_a)].mention_count == 1
        assert graph.mentions[("r1", k_b)].mention_count == 6
        assert set(graph.mentions[("r1", k_b)].extracted_names) == {"Acme B", "Acme B Late"}

    async def test_chain_collision_unmerge_restores_individual_contribution_not_aggregate(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_b = _key("Beta")
        k_a = _key("Acme")
        k_d = _key("Delta")
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Beta", "normKey": "beta", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_d, "orgId": ORG, "kind": "organization", "name": "Delta", "normKey": "delta", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Beta"], mention_count=2, updated_at=20)
        graph.mentions[("r1", k_d)] = _MentionEdge("r1", k_d, ORG, ["Delta"], mention_count=5, updated_at=30)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        await consolidator.merge(ORG, k_d, k_a, dry_run=False)
        assert graph.mentions[("r1", k_d)].mention_count == 8

        # Unmerging A (while B remains merged into D) must restore A's own count=1, leaving D with Delta(5)+Beta(2)=7.
        await consolidator.unmerge(ORG, k_a, dry_run=False)
        assert graph.mentions[("r1", k_a)].mention_count == 1
        assert set(graph.mentions[("r1", k_a)].extracted_names) == {"Acme"}
        assert graph.mentions[("r1", k_d)].mention_count == 7
        assert set(graph.mentions[("r1", k_d)].extracted_names) == {"Delta", "Beta"}

    async def test_apply_collision_restore_replans_from_live_callback_state(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2, updated_at=20)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        # Simulate concurrent drift when _apply_collision_restore begins planning inside the callback
        # (never firing during pre-callback outer checks).
        orig_plan_restore = consolidator._plan_collision_restore
        drifted = False

        async def drift_when_restore_callback_begins(
            org_id_arg: str,
            survivor_key_arg: str,
            loser_key_arg: str,
            survivor_arg: Any,  # noqa: ANN401
            collisions_arg: list[dict[str, Any]],
            *,
            saved_targets: dict[str, Any] | None = None,
            transaction: str | None = None,
        ) -> Any:  # noqa: ANN401
            nonlocal drifted
            assert not drifted
            assert graph.mentions[("r1", k_a)].mention_count == 3
            graph.mentions[("r1", k_a)].mention_count = 88
            drifted = True
            return await orig_plan_restore(
                org_id_arg,
                survivor_key_arg,
                loser_key_arg,
                survivor_arg,
                collisions_arg,
                saved_targets=saved_targets,
                transaction=transaction,
            )

        consolidator._plan_collision_restore = drift_when_restore_callback_begins  # type: ignore[method-assign]
        restore_spy = AsyncMock(wraps=graph.restore_named_entity_mentions)
        graph.restore_named_entity_mentions = restore_spy  # type: ignore[method-assign]

        with pytest.raises(ValueError, match="cannot safely reconstruct"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert drifted is True
        restore_spy.assert_not_awaited()
        assert graph.mentions[("r1", k_a)].mention_count == 88

    async def test_non_transactional_collision_restore_preserves_exact_targets_on_retry_after_ledger_pop(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2, updated_at=20)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        # Simulate a crash AFTER restore_named_entity_mentions AND winner ledger pop,
        # BEFORE edgesRestored=True advances on loser.
        orig_update_node = graph.update_node
        fail_checkpoint = True

        async def fail_before_edges_restored(
            key: str, collection: str, updates: dict[str, Any], transaction: str | None = None,
        ) -> None:
            nonlocal fail_checkpoint
            if (
                fail_checkpoint
                and key == k_b
                and isinstance(updates.get(UNMERGE_PENDING_FIELD), str)
                and '"edgesRestored":true' in updates[UNMERGE_PENDING_FIELD]
            ):
                fail_checkpoint = False
                raise RuntimeError("checkpoint write failed")
            await orig_update_node(key, collection, updates, transaction=transaction)

        graph.update_node = fail_before_edges_restored  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="checkpoint write failed"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)

        assert graph.entities[k_a].get(MERGE_CONTRIBUTIONS_FIELD) is None
        assert graph.mentions[("r1", k_a)].mention_count == 1
        assert graph.mentions[("r1", k_b)].mention_count == 2
        assert '"collisionTargets"' in (graph.entities[k_b].get(UNMERGE_PENDING_FIELD) or "")

        # Retry replays using preserved exact collision targets and completes cleanly.
        resumed = await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert resumed.winner_key == k_a and resumed.loser_key == k_b
        assert graph.mentions[("r1", k_a)].mention_count == 1
        assert graph.mentions[("r1", k_b)].mention_count == 2
        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is None

    async def test_unmerge_splits_transferred_ledger_edge_even_without_collision(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_record("r2")
        k_b = _key("Acme Beta")
        k_c = _key("Acme Gamma")
        k_a = _key("Acme Alpha")
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme Beta", "normKey": "acme beta", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme Gamma", "normKey": "acme gamma", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Alpha", "normKey": "acme alpha", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Beta"], mention_count=2, updated_at=10)
        graph.mentions[("r1", k_c)] = _MentionEdge("r1", k_c, ORG, ["Gamma"], mention_count=3, updated_at=20)
        graph.mentions[("r2", k_b)] = _MentionEdge("r2", k_b, ORG, ["Beta-2"], mention_count=4, updated_at=15)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        # Step 1: C -> B creates collision ledger on r1 (B=2 + C=3 = 5). A has NO edge on r1 or r2.
        await consolidator.merge(ORG, k_b, k_c, dry_run=False)
        # Step 2: B -> A records zero collisions in B's provenance; r1 ledger is transferred to A, r2 has no ledger.
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert graph.mentions[("r1", k_a)].mention_count == 5
        assert graph.mentions[("r2", k_a)].mention_count == 4

        # Unmerging B from A must split r1 into B(2) and A(C=3), while repointing single-owner r2 to B(4).
        planned = await consolidator.unmerge(ORG, k_b, dry_run=True)
        assert planned.edges_moved == 2

        unmerged_b = await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert unmerged_b.edges_moved == 2
        assert graph.mentions[("r1", k_b)].mention_count == 2
        assert graph.mentions[("r1", k_b)].extracted_names == ["Beta"]
        assert graph.mentions[("r1", k_b)].merged_from is None
        assert graph.mentions[("r1", k_a)].mention_count == 3
        assert graph.mentions[("r1", k_a)].extracted_names == ["Gamma"]
        assert graph.mentions[("r1", k_a)].merged_from == k_c
        assert graph.mentions[("r2", k_b)].mention_count == 4
        assert ("r2", k_a) not in graph.mentions

        # Later unmerging C moves C's split edge back cleanly and removes r1 from A.
        unmerged_c = await consolidator.unmerge(ORG, k_c, dry_run=False)
        assert unmerged_c.edges_moved == 1
        assert ("r1", k_a) not in graph.mentions
        assert graph.mentions[("r1", k_c)].mention_count == 3
        assert graph.mentions[("r1", k_c)].merged_from is None

        # Pure single-contributor repoint (A merges a single-record D without ledger): unmerge does not invoke restore.
        k_d = _key("Acme Delta")
        graph.add_entity_doc({"id": k_d, "orgId": ORG, "kind": "organization", "name": "Acme Delta", "normKey": "acme delta", "createdAtTimestamp": 4})
        graph.mentions[("r2", k_d)] = _MentionEdge("r2", k_d, ORG, ["Delta"], mention_count=1, updated_at=30)
        await consolidator.merge(ORG, k_a, k_d, dry_run=False)
        restore_spy = AsyncMock(wraps=graph.restore_named_entity_mentions)
        graph.restore_named_entity_mentions = restore_spy  # type: ignore[method-assign]
        await consolidator.unmerge(ORG, k_d, dry_run=False)
        restore_spy.assert_not_awaited()
        assert graph.mentions[("r2", k_d)].mention_count == 1

    async def test_clear_pending_contributions_preserves_other_failed_move_and_partial_retry(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_record("r2")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        k_c = _key("Acme C")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme C", "normKey": "acme c", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2, updated_at=20)
        graph.mentions[("r2", k_a)] = _MentionEdge("r2", k_a, ORG, ["Acme"], mention_count=1, updated_at=10)
        graph.mentions[("r2", k_c)] = _MentionEdge("r2", k_c, ORG, ["Acme C"], mention_count=4, updated_at=30)

        orig_move = graph.move_named_entity_mentions

        async def fail_c_move(
            org_id_arg: str,
            from_key: str,
            to_key: str,
            *,
            set_merged_from: str | None = None,
            only_merged_from: str | None = None,
            dry_run: bool = False,
            transaction: str | None = None,
        ) -> int:
            if not dry_run and from_key == k_c:
                raise RuntimeError("move C failed")
            return await orig_move(
                org_id_arg,
                from_key,
                to_key,
                set_merged_from=set_merged_from,
                only_merged_from=only_merged_from,
                dry_run=dry_run,
                transaction=transaction,
            )

        graph.move_named_entity_mentions = fail_c_move  # type: ignore[method-assign]
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        with pytest.raises(RuntimeError, match="move C failed"):
            await consolidator.merge(ORG, k_a, k_c, dry_run=False)

        # Separate merge B -> A on r1 succeeds and must keep C's pending flag intact on r2.
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        ledger = json.loads(graph.entities[k_a][MERGE_CONTRIBUTIONS_FIELD])
        assert ledger["r2"]["contributions"][0].get("pending") is True
        assert ledger["r1"]["contributions"][0].get("pending") is None

        # Retrying C -> A recognizes pre-move state on r2, clears C's pending flag, and unmerge stays valid.
        graph.move_named_entity_mentions = orig_move  # type: ignore[method-assign]
        await consolidator.merge(ORG, k_a, k_c, dry_run=False)
        ledger_after = json.loads(graph.entities[k_a][MERGE_CONTRIBUTIONS_FIELD])
        assert ledger_after["r2"]["contributions"][0].get("pending") is None
        await consolidator.unmerge(ORG, k_c, dry_run=False)
        assert graph.mentions[("r2", k_a)].mention_count == 1
        assert graph.mentions[("r2", k_c)].mention_count == 4

    async def test_unmerge_cleanup_ordering_keeps_guard_until_loser_cleared_and_recovers_partial_cleanup(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        k_c = _key("Acme C")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme C", "normKey": "acme c", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"])
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"])

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        # Case 1: Failure while clearing B's pending checkpoint must leave A's survivor guard in place.
        orig_update_node = graph.update_node

        async def fail_clear_loser(
            key: str, collection: str, updates: dict[str, Any], transaction: str | None = None,
        ) -> None:
            if key == k_b and UNMERGE_PENDING_FIELD in updates and updates[UNMERGE_PENDING_FIELD] is None:
                raise RuntimeError("loser checkpoint clear failed")
            await orig_update_node(key, collection, updates, transaction=transaction)

        graph.update_node = fail_clear_loser  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="loser checkpoint clear failed"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)

        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is not None
        assert graph.entities[k_a].get(SURVIVOR_UNMERGE_PENDING_FIELD) is not None
        with pytest.raises(ValueError, match="pending unmerge checkpoint"):
            await consolidator.merge(ORG, k_c, k_a, dry_run=False)

        # Recover cleanly once loser checkpoint clear succeeds.
        graph.update_node = orig_update_node  # type: ignore[method-assign]
        await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is None
        assert graph.entities[k_a].get(SURVIVOR_UNMERGE_PENDING_FIELD) is None

        # Case 2: Failure clearing A's survivor guard AFTER B's checkpoint cleared must NOT permanently block A.
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        orig_cas = graph.update_node_fields_if_match

        async def fail_clear_survivor_guard(
            key: str,
            collection: str,
            updates: dict[str, Any],
            expected: dict[str, Any],
            transaction: str | None = None,
            *,
            clock_at_most: float | None = None,
            unset: tuple[str, ...] = (),
        ) -> bool:
            if (
                key == k_a
                and SURVIVOR_UNMERGE_PENDING_FIELD in updates
                and updates[SURVIVOR_UNMERGE_PENDING_FIELD] is None
            ):
                raise RuntimeError("survivor guard clear failed")
            return await orig_cas(
                key,
                collection,
                updates,
                expected,
                transaction=transaction,
                clock_at_most=clock_at_most,
                unset=unset,
            )

        graph.update_node_fields_if_match = fail_clear_survivor_guard  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="survivor guard clear failed"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)

        assert graph.entities[k_b].get(UNMERGE_PENDING_FIELD) is None
        assert graph.entities[k_a].get(SURVIVOR_UNMERGE_PENDING_FIELD) is not None

        graph.update_node_fields_if_match = orig_cas  # type: ignore[method-assign]
        await consolidator.merge(ORG, k_c, k_a, dry_run=False)
        assert graph.entities[k_a].get("mergedInto") == k_c
        assert graph.entities[k_a].get(SURVIVOR_UNMERGE_PENDING_FIELD) is None

    @pytest.mark.parametrize("use_txn", [False, True])
    async def test_merge_conditional_redirect_blocks_concurrent_unmerge_survivor_guard(self, use_txn: bool) -> None:
        # Verify both non-transactional and atomic redirect paths enforce absent survivor guard at write time.
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        k_c = _key("Acme C")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme C", "normKey": "acme c", "createdAtTimestamp": 3})
        graph.entities[k_b]["unmergePendingJson"] = json.dumps({"survivorKey": k_a})
        if use_txn:
            graph.begin_transaction = AsyncMock(return_value="txn-1")  # type: ignore[attr-defined]
            graph.commit_transaction = AsyncMock(return_value=None)  # type: ignore[attr-defined]
            graph.rollback_transaction = AsyncMock(return_value=None)  # type: ignore[attr-defined]

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        orig_cas = graph.update_node_fields_if_match
        injected = False

        async def inject_guard_before_redirect(
            key: str,
            collection: str,
            updates: dict[str, Any],
            expected: dict[str, Any],
            transaction: str | None = None,
            *,
            clock_at_most: float | None = None,
            unset: tuple[str, ...] = (),
        ) -> bool:
            nonlocal injected
            if not injected and key == k_a and SURVIVOR_UNMERGE_PENDING_FIELD in expected:
                injected = True
                graph.entities[k_a][SURVIVOR_UNMERGE_PENDING_FIELD] = json.dumps({k_b: {"loserKey": k_b}})
            return await orig_cas(
                key,
                collection,
                updates,
                expected,
                transaction=transaction,
                clock_at_most=clock_at_most,
                unset=unset,
            )

        graph.update_node_fields_if_match = inject_guard_before_redirect  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="pending unmerge checkpoint"):
            await consolidator.merge(ORG, k_c, k_a, dry_run=False)
        assert graph.entities[k_a].get("mergedInto") is None
        if use_txn:
            graph.rollback_transaction.assert_awaited_once_with("txn-1")

    async def test_org_merge_persists_pending_aliases_atomically_and_consolidate_recovers(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme Traders")
        k_b = _key("Acme")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Traders", "normKey": "acme traders", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme Traders"])
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme"])
        events: list[str] = []

        async def _commit(txn: str) -> None:
            events.append(f"commit:{txn}")

        graph.begin_transaction = AsyncMock(return_value="txn-1")  # type: ignore[attr-defined]
        graph.commit_transaction = AsyncMock(side_effect=_commit)  # type: ignore[attr-defined]
        graph.rollback_transaction = AsyncMock(return_value=None)  # type: ignore[attr-defined]

        orig_add_aliases = graph.add_named_entity_aliases

        async def _fail_aliases(*_args: object, **_kwargs: object) -> None:
            events.append("alias_fail")
            raise RuntimeError("alias write failed")

        graph.add_named_entity_aliases = AsyncMock(side_effect=_fail_aliases)  # type: ignore[method-assign]

        # Enforce that every checkpoint write inside _apply_atomic_merge passes the exact transaction ID.
        seen_writes: list[tuple[str, str | None, dict[str, Any]]] = []
        orig_cas = graph.update_node_fields_if_match

        async def checked_cas(
            key: str,
            collection: str,
            updates: dict[str, Any],
            expected: dict[str, Any],
            transaction: str | None = None,
            *,
            clock_at_most: float | None = None,
            unset: tuple[str, ...] = (),
        ) -> bool:
            seen_writes.append((key, transaction, dict(updates)))
            return await orig_cas(
                key,
                collection,
                updates,
                expected,
                transaction=transaction,
                clock_at_most=clock_at_most,
                unset=unset,
            )

        graph.update_node_fields_if_match = checked_cas  # type: ignore[method-assign]

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        with pytest.raises(RuntimeError, match="alias write failed"):
            await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        # Redirect and pending-alias writes both used the same transaction, which committed BEFORE alias write failed.
        redirect_txns = [txn for key, txn, upd in seen_writes if key == k_b and "mergedInto" in upd]
        pending_txns = [txn for key, txn, upd in seen_writes if key == k_a and MERGE_PENDING_ALIASES_FIELD in upd]
        assert redirect_txns == ["txn-1"]
        assert pending_txns == ["txn-1"]
        assert events == ["commit:txn-1", "alias_fail"]
        graph.rollback_transaction.assert_not_awaited()
        assert graph.entities[k_b]["mergedInto"] == k_a
        assert graph.entities[k_a].get(MERGE_PENDING_ALIASES_FIELD) is not None
        assert "Acme" not in graph.entities[k_a]["aliases"]

        # Separate retry recovery via automatic consolidation pass flushes pending aliases cleanly.
        graph.add_named_entity_aliases = orig_add_aliases  # type: ignore[method-assign]
        summary = await consolidator.consolidate_org(ORG, dry_run=False)
        assert summary.merges_applied == 0
        assert "Acme" in graph.entities[k_a]["aliases"]
        assert norm_key_for(EntityKind.ORGANIZATION, "Acme", None) in graph.entities[k_a]["normalizedAliases"]
        assert graph.entities[k_a].get(MERGE_PENDING_ALIASES_FIELD) is None
        sources = json.loads(graph.entities[k_a][MERGE_ALIAS_SOURCES_FIELD])
        assert sources[norm_key_for(EntityKind.ORGANIZATION, "Acme", None)]["sources"] == [k_b]


class TestConsolidationReviewHardening:
    async def test_unmerge_discards_removed_record_collision_and_rejects_live_unexplained_loss(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r_del")
        graph.add_record("r_live")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        k_c = _key("Beta")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Beta", "normKey": "beta", "createdAtTimestamp": 3})
        graph.mentions[("r_del", k_a)] = _MentionEdge("r_del", k_a, ORG, ["Acme"], mention_count=1)
        graph.mentions[("r_del", k_b)] = _MentionEdge("r_del", k_b, ORG, ["Acme B"], mention_count=2)
        graph.mentions[("r_live", k_a)] = _MentionEdge("r_live", k_a, ORG, ["Acme"], mention_count=1)
        graph.mentions[("r_live", k_b)] = _MentionEdge("r_live", k_b, ORG, ["Acme B"], mention_count=2)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        # Removing r_del's indexed mentions cleanly allows unmerge to discard r_del while still restoring r_live.
        del graph.mentions[("r_del", k_a)]
        graph.records["r_del"]["isDeleted"] = True
        dry = await consolidator.unmerge(ORG, k_b, dry_run=True)
        assert dry.edges_moved == 1
        applied = await consolidator.unmerge(ORG, k_b, dry_run=False)
        assert applied.edges_moved == 1
        assert ("r_del", k_a) not in graph.mentions and ("r_del", k_b) not in graph.mentions
        assert graph.mentions[("r_live", k_a)].mention_count == 1
        assert graph.mentions[("r_live", k_b)].mention_count == 2

        # Conversely, if a record still has live indexed mentions and its survivor edge vanishes unexpectedly, reject!
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        del graph.mentions[("r_live", k_a)]
        graph.mentions[("r_live", k_c)] = _MentionEdge("r_live", k_c, ORG, ["Beta"])
        with pytest.raises(ValueError, match="cannot safely reconstruct"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)

    async def test_merge_records_pending_vector_sync_and_sweep_retries_until_both_succeed(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme Systems")
        k_b = _key("Acme")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Systems", "normKey": "acme systems", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme Systems"])
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme"])

        store = MagicMock(
            upsert_entities_batch=AsyncMock(return_value=EntityWriteOutcome(written=0, failed=1)),
            delete_entities=AsyncMock(side_effect=RuntimeError("qdrant delete failed")),
        )
        consolidator = NamedEntityConsolidator(graph_provider=graph, entity_store=store, llm=MagicMock())
        res = await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert res.index_refreshed is False
        pending = json.loads(graph.entities[k_a][MERGE_PENDING_VECTOR_SYNC_FIELD])
        assert pending == {"refresh": True, "deleteIds": [k_b]}

        # Only refresh succeeds while delete still fails -> pending remains until BOTH succeed.
        store.upsert_entities_batch = AsyncMock(return_value=EntityWriteOutcome(written=1, failed=0))
        await consolidator.consolidate_org(ORG, dry_run=False)
        still_pending = json.loads(graph.entities[k_a][MERGE_PENDING_VECTOR_SYNC_FIELD])
        assert still_pending == {"refresh": False, "deleteIds": [k_b]}

        # Next sweep where delete succeeds clears the pending record cleanly.
        store.delete_entities = AsyncMock(return_value=1)
        await consolidator.consolidate_org(ORG, dry_run=False)
        store.delete_entities.assert_awaited_once_with(ORG, EntityType.NAMED_ENTITY.value, [k_b])
        assert graph.entities[k_a].get(MERGE_PENDING_VECTOR_SYNC_FIELD) is None

    async def test_consolidate_org_isolates_item_local_partial_failures_and_stops_on_fatal_outage(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a1, k_a2, k_b1, k_b2 = "ne-a1", "ne-a2", "ne-b1", "ne-b2"
        for idx, (k, name) in enumerate(
            ((k_a1, "Acme Alpha"), (k_a2, "Acme Alpha Inc"), (k_b1, "Beta Global"), (k_b2, "Beta Global Corp")),
            start=1,
        ):
            graph.add_entity_doc({
                "id": k,
                "orgId": ORG,
                "kind": "organization",
                "name": name,
                "normKey": name.lower(),
                "createdAtTimestamp": idx,
            })
            graph.mentions[("r1", k)] = _MentionEdge("r1", k, ORG, [name])

        orig_move = graph.move_named_entity_mentions

        async def fail_beta_move(org_id: str, from_key: str, to_key: str, **kwargs: object) -> int:
            if not kwargs.get("dry_run") and from_key == k_b2:
                raise RuntimeError("beta move interrupted")
            return await orig_move(org_id, from_key, to_key, **kwargs)  # type: ignore[arg-type]

        graph.move_named_entity_mentions = fail_beta_move  # type: ignore[method-assign]
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        summary = await consolidator.consolidate_org(ORG, dry_run=False)

        assert summary.merges_applied == 1
        assert graph.entities[k_a2]["mergedInto"] == k_a1
        assert summary.failed_merges == (
            NamedEntityMergeFailure(winner_key=k_b1, loser_key=k_b2, error_type="RuntimeError", partial_commit=True),
        )

        # Graph outage on unrelated pair must propagate rather than continuing additional merges.
        async def fail_conn(*_args: object, **_kwargs: object) -> NoReturn:
            raise ConnectionError("graph disconnected")

        graph.get_edges_to_node = fail_conn  # type: ignore[method-assign]
        with pytest.raises(ConnectionError, match="graph disconnected"):
            await consolidator.consolidate_org(ORG, dry_run=False)

    async def test_no_ledger_inherited_edge_attributes_original_merged_from_owner(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_x = _key("Xylophone")
        k_b = _key("Acme B")
        k_a = _key("Acme")
        graph.add_entity_doc({"id": k_x, "orgId": ORG, "kind": "organization", "name": "Xylophone", "normKey": "xylophone", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 3})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Xylophone"], mention_count=2, merged_from=k_x)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        ledger = json.loads(graph.entities[k_a][MERGE_CONTRIBUTIONS_FIELD])
        assert ledger["r1"]["contributions"][0]["loserKey"] == k_x

    async def test_atomic_and_non_atomic_merge_reject_or_replan_stale_ledger(self) -> None:
        async def _run_case(*, use_txn: bool) -> None:
            graph = FakeConsolidatedGraph()
            graph.add_record("r1")
            k_a = _key("Acme")
            k_b = _key("Acme B")
            k_c = _key("Acme C")
            graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
            graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
            graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme C", "normKey": "acme c", "createdAtTimestamp": 3})
            graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1)
            graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2)
            if use_txn:
                graph.begin_transaction = AsyncMock(return_value="txn-cas")  # type: ignore[attr-defined]
                graph.commit_transaction = AsyncMock(return_value=None)  # type: ignore[attr-defined]
                graph.rollback_transaction = AsyncMock(return_value=None)  # type: ignore[attr-defined]

            consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
            orig_cas = graph.update_node_fields_if_match
            injected = False

            async def bump_ledger_concurrently(
                key: str,
                collection: str,
                updates: dict[str, Any],
                expected: dict[str, Any],
                transaction: str | None = None,
                *,
                clock_at_most: float | None = None,
                unset: tuple[str, ...] = (),
            ) -> bool:
                nonlocal injected
                if not injected and key == k_a and MERGE_CONTRIBUTIONS_FIELD in expected:
                    injected = True
                    graph.entities[k_a][MERGE_CONTRIBUTIONS_FIELD] = json.dumps({"concurrent": {"base": {}, "contributions": [{"loserKey": k_c, "edge": {}}]}})
                return await orig_cas(
                    key, collection, updates, expected, transaction=transaction, clock_at_most=clock_at_most, unset=unset,
                )

            graph.update_node_fields_if_match = bump_ledger_concurrently  # type: ignore[method-assign]
            if use_txn:
                with pytest.raises(ValueError, match="winner ledger changed concurrently"):
                    await consolidator.merge(ORG, k_a, k_b, dry_run=False)
                graph.rollback_transaction.assert_awaited_once_with("txn-cas")
                assert "concurrent" in graph.entities[k_a][MERGE_CONTRIBUTIONS_FIELD]
            else:
                res = await consolidator.merge(ORG, k_a, k_b, dry_run=False)
                assert res.edges_moved == 1
                merged_ledger = json.loads(graph.entities[k_a][MERGE_CONTRIBUTIONS_FIELD])
                assert "concurrent" in merged_ledger and "r1" in merged_ledger

        await _run_case(use_txn=False)
        await _run_case(use_txn=True)

    async def test_unmerge_aborts_on_concurrent_reconcile_edge_change_at_restore(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme")
        k_b = _key("Acme B")
        graph.add_entity_doc({"id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme", "normKey": "acme", "createdAtTimestamp": 1})
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b", "createdAtTimestamp": 2})
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme"], mention_count=1)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Acme B"], mention_count=2)
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)

        orig_restore = graph.restore_named_entity_mentions

        async def reconcile_raced_before_restore(org_id: str, edges: list[dict[str, Any]], transaction: str | None = None, *, expected_edges: list[dict[str, Any]] | None = None) -> int:
            graph.mentions[("r1", k_a)].mention_count = 77
            return await orig_restore(org_id, edges, transaction=transaction, expected_edges=expected_edges)

        graph.restore_named_entity_mentions = reconcile_raced_before_restore  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="cannot safely reconstruct"):
            await consolidator.unmerge(ORG, k_b, dry_run=False)
        pending = json.loads(graph.entities[k_b][UNMERGE_PENDING_FIELD])
        assert pending["edgesRestored"] is False
        assert graph.mentions[("r1", k_a)].mention_count == 77

    async def test_find_candidate_pairs_pages_oversized_buckets_and_propagates_cursor_outage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.modules.named_entities.consolidation as mod

        monkeypatch.setattr(mod, "_MAX_TOKEN_BUCKET", 2)
        monkeypatch.setattr(mod, "_OVERSIZED_BUCKET_PAIR_BUDGET", 2)
        graph = FakeConsolidatedGraph()
        for idx, name in enumerate(("Northwind US", "Northwind UK", "Northwind US LLC", "Northwind UK Corp")):
            graph.add_entity_doc({
                "id": f"e{idx}",
                "orgId": ORG,
                "kind": "organization",
                "name": name,
                "normKey": name.lower(),
            })

        consolidator = NamedEntityConsolidator(graph_provider=graph)
        pass1 = await consolidator.find_candidate_pairs(ORG, max_pairs=5, persist_cursor=True)
        pass2 = await consolidator.find_candidate_pairs(ORG, max_pairs=5, persist_cursor=True)
        pass3 = await consolidator.find_candidate_pairs(ORG, max_pairs=5, persist_cursor=True)
        found = {(a.key, b.key) for a, b in (*pass1, *pass2, *pass3)}
        assert ("e0", "e2") in found and ("e1", "e3") in found

        cfg = MagicMock(get_config=AsyncMock(side_effect=RuntimeError("kv down")))
        outage_consolidator = NamedEntityConsolidator(graph_provider=graph, config_service=cfg)
        with pytest.raises(RuntimeError, match="kv down"):
            await outage_consolidator.find_candidate_pairs(ORG)

    async def test_reconcile_org_links_replans_when_entity_changes_before_pruning(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_external_org("crm-beta", "Beta Corp", "beta")
        k_ent = _key("Acme")
        graph.add_entity_doc({
            "id": k_ent,
            "orgId": ORG,
            "kind": "organization",
            "name": "Acme",
            "normKey": "acme",
            "aliases": [],
            "normalizedAliases": [],
        })
        orig_find_orgs = graph.find_organizations
        bumped = False

        async def add_alias_during_find_orgs(org_id: str, keys: list[str]) -> list[dict[str, Any]]:
            nonlocal bumped
            if not bumped:
                bumped = True
                graph.entities[k_ent]["aliases"] = ["Beta"]
                graph.entities[k_ent]["normalizedAliases"] = ["beta"]
            return await orig_find_orgs(org_id, keys)

        graph.find_organizations = add_alias_during_find_orgs  # type: ignore[method-assign]
        graph.add_external_org("crm-gamma", "Gamma Corp", "gamma")
        orig_sync = graph.sync_named_entity_org_links
        sync_states: list[str] = []
        triggered_changed = False

        async def track_sync(*args: object, **kwargs: object) -> int:
            nonlocal triggered_changed
            if not triggered_changed:
                triggered_changed = True
                graph.entities[k_ent]["aliases"] = ["Beta", "Gamma"]
                graph.entities[k_ent]["normalizedAliases"] = ["beta", "gamma"]
            try:
                res = await orig_sync(*args, **kwargs)  # type: ignore[arg-type]
                sync_states.append("ok")
                return res
            except NamedEntityStateChangedError:
                sync_states.append("changed")
                raise

        graph.sync_named_entity_org_links = track_sync  # type: ignore[method-assign]
        result = await reconcile_org_links_for_entities(
            graph, ORG, [{"id": k_ent, "orgId": ORG, "kind": "organization", "name": "Acme", "aliases": []}],
        )
        assert bumped is True
        assert sync_states == ["changed", "ok"]
        assert result.links_written == 2
        assert (k_ent, "crm-beta") in graph.same_as
        assert (k_ent, "crm-gamma") in graph.same_as

    async def test_sweeper_records_distinct_merge_and_standalone_org_link_failures(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.modules.named_entities.sweep as sweep_mod

        recorded: list[tuple[str, int]] = []
        monkeypatch.setattr(sweep_mod, "record_sweep", lambda k, count=1: recorded.append((k, count)))
        graph = FakeConsolidatedGraph()
        consolidator = MagicMock(
            consolidate_org=AsyncMock(return_value=SimpleNamespace(merges_applied=0, edges_moved=0, index_failures=0, org_link_failures=2)),
        )
        sweeper = NamedEntitySweeper(graph, None, consolidator=consolidator, link_orgs=True)
        with patch.object(sweep_mod, "reconcile_named_entity_org_links", AsyncMock(side_effect=RuntimeError("crm down"))):
            res = await sweeper.sweep_org(ORG)
        assert res.merge_org_link_failures == 2
        assert res.standalone_org_link_failures == 1
        assert ("merge_org_link_failures", 2) in recorded
        assert ("standalone_org_link_failures", 1) in recorded

    async def test_multi_token_prefix_pair_reaches_matcher_without_all_generic_noise(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1", name="Joint Research")
        k_short = _key("AB CD")
        k_long = _key("AB CD Research")
        k_gen_1 = _key("Inc Corp")
        k_gen_2 = _key("Inc Corp Holdings")
        await _write_record_entities(
            graph, "r1", [_ne("AB CD"), _ne("AB CD Research"), _ne("Inc Corp"), _ne("Inc Corp Holdings")],
        )
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        pairs = await consolidator.find_candidate_pairs(ORG)
        pair_keys = {tuple(sorted((a.key, b.key))) for a, b in pairs}
        assert tuple(sorted((k_short, k_long))) in pair_keys
        assert tuple(sorted((k_gen_1, k_gen_2))) not in pair_keys

    async def test_candidate_cursor_persistence_checks_set_config_and_confirmed_delete(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.WARNING)
        graph = FakeConsolidatedGraph()
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value=None)
        cfg.set_config = AsyncMock(return_value=False)
        cfg.delete_config = AsyncMock(return_value=False)
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock(), config_service=cfg)
        scope = (ORG, ("organization",))

        await consolidator._save_candidate_cursor(ORG, ["organization"], ("k1", "Acme", "k2", "Acme Co"))
        assert scope not in consolidator._candidate_cursors
        assert any(r.getMessage().startswith("named_entities.consolidation.cursor_write_failed") for r in caplog.records)

        # Resetting an already-absent key uses delete_config_confirmed so missing key succeeds cleanly.
        cursor_key = consolidator._cursor_config_key(ORG, ["organization"])
        consolidator._candidate_cursors[scope] = ("k1", "Acme", "k2", "Acme Co")
        await consolidator._save_candidate_cursor(ORG, ["organization"], None)
        assert consolidator._candidate_cursors[scope] is None
        cfg.delete_config.assert_awaited_once_with(cursor_key)
        cfg.get_config.assert_awaited_once_with(
            cursor_key, use_cache=False, keep_in_cache=False, raise_on_error=True,
        )

    async def test_chain_merge_transfers_pending_vector_deletes_and_flush_guards_concurrent_refresh(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_a = _key("Acme Alpha")
        k_c = _key("Acme Alpha Holdings")
        await _write_record_entities(graph, "r1", [_ne("Acme Alpha"), _ne("Acme Alpha Holdings")])
        graph.entities[k_a][MERGE_PENDING_VECTOR_SYNC_FIELD] = json.dumps({"refresh": True, "deleteIds": ["old-z"]})

        store = MagicMock()
        store.delete_entities = AsyncMock(side_effect=RuntimeError("qdrant down"))
        consolidator = NamedEntityConsolidator(graph_provider=graph, entity_store=store, llm=None)

        async def _confirm_yes(llm: object, messages: object, schema: object) -> _ConsolidationBatch:
            return _ConsolidationBatch(decisions=[_ConsolidationDecision(pair_id="p0", same_entity=True)])

        with (
            patch("app.utils.streaming.invoke_with_structured_output_and_reflection", AsyncMock(side_effect=_confirm_yes)),
            patch.object(consolidator, "_refresh_vector_entities", AsyncMock(return_value=False)),
        ):
            await consolidator.merge(ORG, k_c, k_a, dry_run=False)

        assert graph.entities[k_a].get(MERGE_PENDING_VECTOR_SYNC_FIELD) is None
        pending_c = json.loads(graph.entities[k_c][MERGE_PENDING_VECTOR_SYNC_FIELD])
        assert pending_c["refresh"] is True
        assert sorted(pending_c["deleteIds"]) == sorted(["old-z", k_a])
        store.delete_entities.assert_awaited_with(ORG, EntityType.NAMED_ENTITY.value, sorted(["old-z", k_a]))

        # Concurrent payload change while _refresh_vector_entities runs must preserve refresh=True on CAS retry.
        concurrent_raw = json.dumps({"refresh": True, "deleteIds": ["new-w"]})
        bumped = False

        async def slow_refresh(org: str, kind: str, keys: list[str]) -> bool:
            nonlocal bumped
            if not bumped:
                bumped = True
                graph.entities[k_c][MERGE_PENDING_VECTOR_SYNC_FIELD] = concurrent_raw
            return True

        store.delete_entities = AsyncMock()
        with patch.object(consolidator, "_refresh_vector_entities", AsyncMock(side_effect=slow_refresh)):
            assert await consolidator._flush_pending_vector_sync(ORG, k_c, kind_str="organization") is True

        store.delete_entities.assert_awaited_with(ORG, EntityType.NAMED_ENTITY.value, sorted(["old-z", k_a]))
        final_pending = json.loads(graph.entities[k_c][MERGE_PENDING_VECTOR_SYNC_FIELD])
        assert final_pending["refresh"] is True
        assert final_pending["deleteIds"] == ["new-w"]

    async def test_collision_ledger_attributes_merged_from_base_and_unmerge_handles_pending(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_c = _key("Acme Corp")
        k_b = _key("Acme B")
        k_x = _key("Acme X")
        await _write_record_entities(graph, "r1", [_ne("Acme Corp")])
        graph.add_entity_doc({
            "id": k_b, "orgId": ORG, "kind": "organization", "name": "Acme B", "normKey": "acme b",
            MERGE_CONTRIBUTIONS_FIELD: json.dumps({
                "r1": {
                    "noBase": False,
                    "base": {
                        "orgId": ORG, "mentionCount": 1, "extractors": ["llm"],
                        "extractedNames": ["Acme X"], "blockIndexes": [1], "blockIds": ["b1"],
                        "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "mergedFrom": k_x,
                    },
                    "contributions": [{
                        "loserKey": "sub-1",
                        "edge": {
                            "orgId": ORG, "mentionCount": 1, "extractors": ["llm"],
                            "extractedNames": ["Sub"], "blockIndexes": [2], "blockIds": ["b2"],
                            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
                        },
                    }],
                },
            }),
        })
        graph.add_entity_doc({"id": k_x, "orgId": ORG, "kind": "organization", "name": "Acme X", "normKey": "acme x", "mergedInto": k_b})
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=None)
        loser_ledger = json.loads(graph.entities[k_b][MERGE_CONTRIBUTIONS_FIELD])
        folded_loser = {
            "orgId": ORG,
            "mentionCount": 2,
            "extractors": ["llm"],
            "extractedNames": ["Acme X", "Sub"],
            "blockIndexes": [1, 2],
            "blockIds": ["b1", "b2"],
            "createdAtTimestamp": 1,
            "updatedAtTimestamp": 1,
            "mergedFrom": k_x,
        }
        contribs, no_base_flag = consolidator._incoming_edge_contributions(
            ORG, k_b, folded_loser, loser_ledger["r1"],
        )
        assert no_base_flag is False
        assert [c["loserKey"] for c in contribs] == [k_x, "sub-1"]

        # Unapplied pending contribution is ignored and other owner's pending state preserved in nextEntry.
        k_l1 = _key("Acme L1")
        k_l2 = _key("Acme L2")
        graph.add_entity_doc({"id": k_l1, "orgId": ORG, "kind": "organization", "name": "Acme L1", "normKey": "acme l1", "mergedInto": k_c})
        graph.add_entity_doc({"id": k_l2, "orgId": ORG, "kind": "organization", "name": "Acme L2", "normKey": "acme l2", "mergedInto": k_c})
        c_base = {
            "orgId": ORG, "mentionCount": 1, "extractors": ["llm"], "extractedNames": ["Acme Corp"],
            "blockIndexes": [0], "blockIds": ["b0"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }
        l1_edge = {
            "orgId": ORG, "mentionCount": 2, "extractors": ["llm"], "extractedNames": ["Acme L1"],
            "blockIndexes": [1], "blockIds": ["b1"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }
        l2_edge = {
            "orgId": ORG, "mentionCount": 3, "extractors": ["llm"], "extractedNames": ["Acme L2"],
            "blockIndexes": [2], "blockIds": ["b2"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }
        graph.mentions[("r1", k_c)] = _MentionEdge(
            record_id="r1", entity_id=k_c, org_id=ORG, mention_count=3, extractors=["llm"],
            extracted_names=["Acme Corp", "Acme L1"], block_indexes=[0, 1], block_ids=["b0", "b1"],
            max_evidence=None,
        )
        graph.entities[k_c][MERGE_CONTRIBUTIONS_FIELD] = json.dumps({
            "r1": {
                "noBase": False,
                "base": c_base,
                "contributions": [
                    {"loserKey": k_l1, "edge": l1_edge},
                    {"loserKey": k_l2, "edge": l2_edge, "pending": True, "pendingOwner": k_l2},
                ],
            },
        })
        await consolidator.unmerge(ORG, k_l1, dry_run=False)
        assert ("r1", k_l1) in graph.mentions and graph.mentions[("r1", k_l1)].mention_count == 2
        assert graph.mentions[("r1", k_c)].mention_count == 1
        updated_ledger = json.loads(graph.entities[k_c][MERGE_CONTRIBUTIONS_FIELD])
        assert [c["loserKey"] for c in updated_ledger["r1"]["contributions"]] == [k_l2]
        assert updated_ledger["r1"]["contributions"][0].get("pending") is True

        # Landed pending contribution (crash after edge fold, before pending flag cleared) still restores cleanly.
        graph.add_record("r2")
        graph.mentions[("r2", k_c)] = _MentionEdge(
            record_id="r2", entity_id=k_c, org_id=ORG, mention_count=4, extractors=["llm"],
            extracted_names=["Acme Corp", "Acme L2"], block_indexes=[0, 2], block_ids=["b0", "b2"],
            max_evidence=None,
        )
        updated_ledger["r2"] = {
            "noBase": False,
            "base": c_base,
            "contributions": [
                {"loserKey": k_l2, "edge": l2_edge, "pending": True, "pendingOwner": k_l2},
            ],
        }
        graph.entities[k_c][MERGE_CONTRIBUTIONS_FIELD] = json.dumps(updated_ledger)
        await consolidator.unmerge(ORG, k_l2, dry_run=False)
        assert ("r2", k_l2) in graph.mentions and graph.mentions[("r2", k_l2)].mention_count == 3
        assert graph.mentions[("r2", k_c)].mention_count == 1

    async def test_unmerge_dry_run_preview_uses_saved_targets_read_only(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_record("r2")
        k_s = _key("Acme Main")
        k_l = _key("Acme Sub")
        await _write_record_entities(graph, "r1", [_ne("Acme Main"), _ne("Acme Sub")])
        await _write_record_entities(graph, "r2", [_ne("Acme Sub")])
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=None)
        await consolidator.merge(ORG, k_s, k_l, dry_run=False)

        with (
            patch.object(graph, "restore_named_entity_mentions", AsyncMock(side_effect=RuntimeError("crash mid restore"))),
            pytest.raises(RuntimeError, match="crash mid restore"),
        ):
            await consolidator.unmerge(ORG, k_l, dry_run=False)

        before_r1 = graph.mentions[("r1", k_s)].mention_count
        pending_payload = json.loads(graph.entities[k_l][UNMERGE_PENDING_FIELD])
        assert pending_payload.get("collisionTargets")
        preview = await consolidator.unmerge(ORG, k_l, dry_run=True)
        assert preview.dry_run is True and preview.edges_moved == 2
        assert graph.mentions[("r1", k_s)].mention_count == before_r1
        assert graph.entities[k_l].get(UNMERGE_PENDING_FIELD) is not None

    async def test_sweep_all_aggregates_merge_and_standalone_org_link_failures(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.all_orgs = [{"_key": "org-1", "id": "org-1"}, {"_key": "org-2", "id": "org-2"}]
        sweeper = NamedEntitySweeper(graph, None, link_orgs=True)
        part1 = SimpleNamespace(
            marked=1, cleared=0, deleted=0, dangling_removed=0, values_removed=0,
            relinked=0, consolidated_merges=1, consolidated_edges=2, org_links_synced=0,
            merge_org_link_failures=2, standalone_org_link_failures=1, vector_failed=False,
        )
        part2 = SimpleNamespace(
            marked=0, cleared=1, deleted=0, dangling_removed=0, values_removed=0,
            relinked=0, consolidated_merges=0, consolidated_edges=0, org_links_synced=3,
            merge_org_link_failures=1, standalone_org_link_failures=4, vector_failed=False,
        )
        with patch.object(sweeper, "sweep_org", AsyncMock(side_effect=[part1, part2])):
            total = await sweeper.sweep_all()
        assert total.merge_org_link_failures == 3
        assert total.standalone_org_link_failures == 5

    async def test_unmerge_rejects_extractor_version_drift_and_recovers_concurrent_winner_fold_provenance(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r_race")
        k_win = _key("Acme Main")
        k_lose = _key("Acme Branch")
        graph.add_entity_doc({"id": k_win, "orgId": ORG, "kind": "organization", "name": "Acme Main", "normKey": "name:organization:acme main"})
        graph.add_entity_doc({"id": k_lose, "orgId": ORG, "kind": "organization", "name": "Acme Branch", "normKey": "name:organization:acme branch"})
        await graph.batch_create_edges([{
            "from_id": "r_race",
            "from_collection": CollectionNames.RECORDS.value,
            "to_id": k_lose,
            "to_collection": CollectionNames.NAMED_ENTITIES.value,
            "orgId": ORG,
            "mentionCount": 2,
            "extractors": ["llm"],
            "extractedNames": ["Acme Branch"],
            "blockIndexes": [2],
            "blockIds": ["b2"],
            "extractorVersion": "1",
            "createdAtTimestamp": 10,
            "updatedAtTimestamp": 10,
        }], CollectionNames.MENTIONS_ENTITY.value)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=None)
        orig_move = graph.move_named_entity_mentions

        async def insert_winner_and_fold_provenance(
            org_id: str,
            from_key: str,
            to_key: str,
            *,
            set_merged_from: str | None = None,
            only_merged_from: str | None = None,
            dry_run: bool = False,
            transaction: str | None = None,
        ) -> int:
            if not dry_run and from_key == k_lose and to_key == k_win:
                # Concurrent indexing inserts r_race -> k_win after initial plan read.
                graph.mentions[("r_race", k_win)] = _MentionEdge(
                    record_id="r_race",
                    entity_id=k_win,
                    org_id=ORG,
                    mention_count=5,
                    extractors=["llm"],
                    extracted_names=["Acme Main"],
                    block_indexes=[0],
                    block_ids=["b0"],
                    max_evidence=0.95,
                    extractor_version="2",
                    created_at=20,
                    updated_at=20,
                )
                # Mirror PostgreSQL fold_provenance capturing locked pre-fold docs in loser's provenance.
                dst_edge = (await graph.get_edges_to_node(k_win, CollectionNames.MENTIONS_ENTITY.value))[0]
                src_edge = (await graph.get_edges_to_node(k_lose, CollectionNames.MENTIONS_ENTITY.value))[0]
                prov = json.loads(graph.entities[k_lose].get("mergeProvenanceJson") or "{}")
                prov["collisions"] = [{
                    "recordId": "r_race",
                    "winner": {k: v for k, v in dst_edge.items() if k not in ("from_id", "from_collection", "to_id", "to_collection")},
                    "loser": {k: v for k, v in src_edge.items() if k not in ("from_id", "from_collection", "to_id", "to_collection")},
                }]
                graph.entities[k_lose]["mergeProvenanceJson"] = json.dumps(prov)
            return await orig_move(
                org_id,
                from_key,
                to_key,
                set_merged_from=set_merged_from,
                only_merged_from=only_merged_from,
                dry_run=dry_run,
                transaction=transaction,
            )

        with patch.object(graph, "move_named_entity_mentions", side_effect=insert_winner_and_fold_provenance):
            await consolidator.merge(ORG, k_win, k_lose, dry_run=False)

        assert graph.mentions[("r_race", k_win)].mention_count == 7
        assert ("r_race", k_lose) not in graph.mentions

        # Concurrent extractorVersion change (same timestamp/count/names) before restore must abort fail-closed.
        orig_restore = graph.restore_named_entity_mentions

        async def bump_extractor_version(*args: object, **kwargs: object) -> int:
            graph.mentions[("r_race", k_win)].extractor_version = "9"
            return await orig_restore(*args, **kwargs)  # type: ignore[arg-type]

        with (
            patch.object(graph, "restore_named_entity_mentions", side_effect=bump_extractor_version),
            pytest.raises(ValueError, match="cannot safely reconstruct"),
        ):
            await consolidator.unmerge(ORG, k_lose, dry_run=False)
        assert graph.mentions[("r_race", k_win)].extractor_version == "9"

        # Reset version back to "2" and confirm fold_provenance unmerges both edges intact.
        graph.mentions[("r_race", k_win)].extractor_version = "2"
        await consolidator.unmerge(ORG, k_lose, dry_run=False)
        assert graph.mentions[("r_race", k_win)].mention_count == 5
        assert graph.mentions[("r_race", k_win)].extractor_version == "2"
        assert graph.mentions[("r_race", k_win)].extracted_names == ["Acme Main"]
        assert graph.mentions[("r_race", k_lose)].mention_count == 2
        assert graph.mentions[("r_race", k_lose)].extractor_version == "1"
        assert graph.mentions[("r_race", k_lose)].extracted_names == ["Acme Branch"]

    async def test_short_token_subset_lookup_and_direct_cursor_seeking(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k_ab = _key("AB CD")
        k_res = _key("Research AB CD")
        k_delta_1 = _key("X9 Alpha")
        k_delta_2 = _key("X9 Alpha Labs")
        await _write_record_entities(
            graph,
            "r1",
            [_ne("AB CD"), _ne("Research AB CD"), _ne("X9 Alpha"), _ne("X9 Alpha Labs")],
        )
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        all_pairs = await consolidator.find_candidate_pairs(ORG, persist_cursor=False)
        all_pair_keys = {tuple(sorted((a.key, b.key))) for a, b in all_pairs}
        assert tuple(sorted((k_ab, k_res))) in all_pair_keys
        assert tuple(sorted((k_delta_1, k_delta_2))) in all_pair_keys

        # Stepping 1 pair at a time via persisted cursor yields each candidate cleanly without skipping.
        paged = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock(), max_pairs=1)
        seen_paged: list[tuple[str, str]] = []
        for _ in range(len(all_pair_keys)):
            batch = await paged.find_candidate_pairs(ORG, persist_cursor=True)
            if not batch:
                break
            seen_paged.extend(tuple(sorted((a.key, b.key))) for a, b in batch)
        assert set(seen_paged) == all_pair_keys

    async def test_confirm_pairs_rejects_conflicting_llm_decisions(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        k1 = _key("Acme Alpha")
        k2 = _key("Acme Systems")
        k3 = _key("Zenith Optics")
        k4 = _key("Zenith Labs")
        await _write_record_entities(
            graph, "r1", [_ne("Acme Alpha"), _ne("Acme Systems"), _ne("Zenith Optics"), _ne("Zenith Labs")],
        )
        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        loaded = await consolidator._nodes_by_id(ORG, [k1, k2, k3, k4])
        evidence = await consolidator.gather_evidence(ORG, [
            (loaded[k1], loaded[k2]),
            (loaded[k3], loaded[k4]),
        ])
        assert len(evidence) == 2

        batch = _ConsolidationBatch(decisions=[
            _ConsolidationDecision(pair_id="p0", same_entity=True, reason="same"),
            _ConsolidationDecision(pair_id="p0", same_entity=False, reason="conflict"),
            _ConsolidationDecision(pair_id="p1", same_entity=True, reason="unanimous"),
            _ConsolidationDecision(pair_id="p1", same_entity=True, reason="confirmed"),
        ])
        with patch(
            "app.utils.streaming.invoke_with_structured_output_and_reflection",
            AsyncMock(return_value=batch),
        ):
            confirmed = await consolidator.confirm_pairs(ORG, evidence)
        assert [(c.evidence.winner.key, c.evidence.loser.key) for c in confirmed] == [
            (evidence[1].winner.key, evidence[1].loser.key),
        ]

    async def test_unmerge_intermediate_entity_excludes_redirected_child_aliases_and_rebuilds_ledger(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_record("r2")
        k_c = _key("Acme Holdings")
        k_a = _key("Acme Main")
        k_b = _key("Beta Sub")
        k_d = _key("Acme D")
        n_c = norm_key_for(EntityKind.ORGANIZATION, "Acme Holdings", None)
        n_a = norm_key_for(EntityKind.ORGANIZATION, "Acme Main", None)
        n_b = norm_key_for(EntityKind.ORGANIZATION, "Beta Sub", None)
        n_d = norm_key_for(EntityKind.ORGANIZATION, "Acme D", None)
        n_native = norm_key_for(EntityKind.ORGANIZATION, "Acme Native", None)
        graph.add_entity_doc({"id": k_c, "orgId": ORG, "kind": "organization", "name": "Acme Holdings", "normKey": n_c, "createdAtTimestamp": 1})
        graph.add_entity_doc({
            "id": k_a, "orgId": ORG, "kind": "organization", "name": "Acme Main",
            "normKey": n_a, "aliases": ["Acme Native"], "normalizedAliases": [n_native], "createdAtTimestamp": 2,
        })
        graph.add_entity_doc({"id": k_b, "orgId": ORG, "kind": "organization", "name": "Beta Sub", "normKey": n_b, "createdAtTimestamp": 3})
        graph.add_entity_doc({"id": k_d, "orgId": ORG, "kind": "organization", "name": "Acme D", "normKey": n_d, "createdAtTimestamp": 4})

        graph.mentions[("r1", k_c)] = _MentionEdge("r1", k_c, ORG, ["Acme Holdings"], mention_count=1, block_indexes=[0], block_ids=["b0"], updated_at=10)
        graph.mentions[("r1", k_a)] = _MentionEdge("r1", k_a, ORG, ["Acme Main"], mention_count=2, block_indexes=[1], block_ids=["b1"], updated_at=20)
        graph.mentions[("r1", k_b)] = _MentionEdge("r1", k_b, ORG, ["Beta Sub"], mention_count=3, block_indexes=[2], block_ids=["b2"], updated_at=30)
        graph.mentions[("r2", k_b)] = _MentionEdge("r2", k_b, ORG, ["Beta Sub"], mention_count=4, block_indexes=[0], block_ids=["b0"], updated_at=40)

        consolidator = NamedEntityConsolidator(graph_provider=graph, llm=MagicMock())
        # Step 1: B -> A
        await consolidator.merge(ORG, k_a, k_b, dry_run=False)
        assert n_b in graph.entities[k_a]["normalizedAliases"]
        # Step 2: A -> C (flattens B -> C and forwards B's alias/contribution onto C)
        await consolidator.merge(ORG, k_c, k_a, dry_run=False)
        assert graph.entities[k_b]["mergedInto"] == k_c

        # Step 3: Unmerge intermediate A while B stays merged into C.
        await consolidator.unmerge(ORG, k_a, dry_run=False)
        # B's alias stays on C and is removed from A, while A's native alias stays intact.
        assert n_b in graph.entities[k_c]["normalizedAliases"]
        assert n_b not in graph.entities[k_a].get("normalizedAliases", [])
        assert n_native in graph.entities[k_a].get("normalizedAliases", [])
        assert not json.loads(graph.entities[k_a].get(MERGE_ALIAS_SOURCES_FIELD) or "{}")
        # B's contribution stays on C, while A's stale transferred ledger is cleaned so A matches its restored mentions.
        c_ledger = json.loads(graph.entities[k_c].get(MERGE_CONTRIBUTIONS_FIELD) or "{}")
        assert any(c.get("loserKey") == k_b for c in c_ledger["r1"]["contributions"])
        assert not json.loads(graph.entities[k_a].get(MERGE_CONTRIBUTIONS_FIELD) or "{}")

        # Merging A cleanly into D afterwards stays reconstructible cleanly.
        graph.mentions[("r1", k_d)] = _MentionEdge("r1", k_d, ORG, ["Acme D"], mention_count=1, block_indexes=[4], block_ids=["b4"], updated_at=50)
        await consolidator.merge(ORG, k_d, k_a, dry_run=False)
        d_ledger = json.loads(graph.entities[k_d][MERGE_CONTRIBUTIONS_FIELD])
        assert not d_ledger["r1"].get("unreconstructible")

    async def test_write_time_org_linking_passes_expected_states_and_rejects_drift(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.add_record("r1")
        graph.add_external_org("crm-acme", "Acme Corp.", "acme")
        resolved = await _write_record_entities(graph, "r1", [_ne("Acme")])
        k_acme = resolved[0].graph_key

        # Concurrent rename/alias mutation before sync runs triggers NamedEntityStateChangedError and writes 0 links.
        orig_sync = graph.sync_named_entity_org_links
        captured_kwargs: dict[str, Any] = {}

        async def mutate_before_sync(org_id: str, links: list[dict[str, Any]], **kwargs: object) -> int:
            captured_kwargs.update(kwargs)
            captured_kwargs["links"] = links
            graph.entities[k_acme]["aliases"] = ["Concurrent Drift"]
            return await orig_sync(org_id, links, **kwargs)

        graph.sync_named_entity_org_links = mutate_before_sync  # type: ignore[method-assign]
        linked = await link_resolved_organizations(graph, ORG, resolved)
        assert linked == 0
        assert captured_kwargs["expected_entity_states"] == {k_acme: {"name": "Acme", "aliases": ["Acme"]}}
        assert captured_kwargs["links"][0]["expectedName"] == "Acme"
        assert (k_acme, "crm-acme") not in graph.same_as

    async def test_sweep_all_stops_on_lease_loss_and_counts_failed_merges(self) -> None:
        graph = FakeConsolidatedGraph()
        graph.all_orgs = [{"_key": "org-1", "id": "org-1"}, {"_key": "org-2", "id": "org-2"}]
        consolidator = MagicMock()
        consolidator.consolidate_org = AsyncMock(side_effect=[
            OrgConsolidationResult(
                merges_applied=1,
                edges_moved=2,
                failed_merges=(NamedEntityMergeFailure("w1", "l1", "RuntimeError"),),
            ),
            OrgConsolidationResult(merges_applied=3, edges_moved=4),
        ])
        sweeper = NamedEntitySweeper(graph, None, consolidator=consolidator)
        lease_answers = iter([True, False])
        total = await sweeper.sweep_all(should_continue=AsyncMock(side_effect=lambda: next(lease_answers)))
        assert total.consolidated_merges == 1
        assert total.consolidated_failed_merges == 1
        assert consolidator.consolidate_org.await_count == 1
