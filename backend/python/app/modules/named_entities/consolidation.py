"""Background and operator consolidation for duplicate named entities.

Finds same-kind candidate pairs whose names or learned aliases share a prefix or
token-subset structure, gates on digits and live graph evidence (shared records
or co-mentions), confirms merges deterministically or via a fail-closed LLM
judge, moves mention and ``sameAs`` edges to the surviving node, records
reversible ``mergedInto``/``mergedAt`` redirects, learns aliases on the winner,
flattens redirect chains, and synchronises ``EntityVectorStore`` points.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel, ConfigDict

from app.config.constants.arangodb import CollectionNames
from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.entity_resolution.gates import digit_guard
from app.modules.entity_resolution.normalizer import spelling_key
from app.modules.entity_resolution.organizations import organization_key
from app.modules.named_entities.coref import (
    _DIVISION_WORDS,
    _ORGANIZATION_DESIGNATORS,
    names_one_organization,
)
from app.modules.named_entities.domain.kinds import (
    ALIAS_KINDS,
    VECTOR_KINDS,
    EntityKind,
    spec_for,
)
from app.modules.named_entities.graph_ops import MERGED_INTO_FIELD
from app.modules.named_entities.normalizers.names import canonical_name, norm_key_for
from app.modules.named_entities.org_linking import reconcile_org_links_for_entities
from app.modules.named_entities.write_retry import retry_named_entity_write
from app.services.graph_db.taxonomy import MAX_MERGE_REDIRECT_HOPS
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain_core.language_models.chat_models import BaseChatModel

    from app.config.configuration_service import ConfigurationService
    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

MERGED_AT_FIELD = "mergedAt"
MERGE_ALIAS_SOURCES_FIELD = "mergeAliasSourcesJson"
MERGE_PROVENANCE_FIELD = "mergeProvenanceJson"
MERGE_CONTRIBUTIONS_FIELD = "mergeEdgeContributionsJson"
UNMERGE_PENDING_FIELD = "unmergePendingJson"
SURVIVOR_UNMERGE_PENDING_FIELD = "unmergeSurvivorPendingJson"
_CURSOR_CONFIG_PREFIX = "/services/namedEntities/consolidationCursor"
DEFAULT_CONSOLIDATION_KINDS: tuple[str, ...] = (EntityKind.ORGANIZATION.value,)
_NODE_FIELDS = [
    "id",
    "orgId",
    "kind",
    "name",
    "normKey",
    "aliases",
    "normalizedAliases",
    "createdAtTimestamp",
    MERGED_INTO_FIELD,
    MERGED_AT_FIELD,
    MERGE_ALIAS_SOURCES_FIELD,
    MERGE_PROVENANCE_FIELD,
    MERGE_CONTRIBUTIONS_FIELD,
    UNMERGE_PENDING_FIELD,
    SURVIVOR_UNMERGE_PENDING_FIELD,
]
_T = TypeVar("_T")
_EDGE_META_KEYS = frozenset({
    "from_id",
    "from_collection",
    "to_id",
    "to_collection",
    "_from",
    "_to",
    "_id",
    "_key",
    "_rev",
})
_PAGE_SIZE = 500
_EVIDENCE_BATCH = 50
_MAX_PAIRS = 500
_LLM_CONFIRM_BATCH = 15
_MAX_TOKEN_BUCKET = 200
_MIN_ACRONYM_ALIAS = 3
_MIN_SINGLE_TOKEN_CHARS = 3

_LEGAL_TOKENS = frozenset({
    "inc", "incorporated", "llc", "ltd", "limited", "gmbh", "corp", "corporation",
    "co", "company", "ag", "se", "plc", "llp", "lp", "sa", "nv", "bv", "pty",
    "pvt", "private", "kk", "oy", "oyj", "ab", "spa", "sas", "sarl", "srl",
    "sdn", "bhd", "kg", "kgaa",
})
_STOP_TOKENS = frozenset({
    "the", "and", "for", "with", "of", "in", "on", "at", "by", "from", "to",
})
_GENERIC_TOKENS = _STOP_TOKENS | _ORGANIZATION_DESIGNATORS | _DIVISION_WORDS | _LEGAL_TOKENS
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)


class _ConsolidationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pair_id: str
    same_entity: bool
    reason: str = ""


class _ConsolidationBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decisions: list[_ConsolidationDecision]


@dataclass(frozen=True)
class NamedEntityNode:
    key: str
    org_id: str
    kind: str
    name: str
    norm_key: str
    aliases: tuple[str, ...] = ()
    normalized_aliases: tuple[str, ...] = ()
    created_at: int = 0
    merged_into: str | None = None
    merged_at: int | None = None
    merge_alias_sources_json: str | None = None
    merge_provenance_json: str | None = None
    merge_edge_contributions_json: str | None = None
    unmerge_pending_json: str | None = None
    unmerge_survivor_pending_json: str | None = None


@dataclass(frozen=True)
class PairEvidence:
    left: NamedEntityNode
    right: NamedEntityNode
    winner: NamedEntityNode
    loser: NamedEntityNode
    shared_records: tuple[dict[str, Any], ...] = ()
    shared_comentions: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ConfirmedPair:
    evidence: PairEvidence
    method: str
    reason: str = ""


@dataclass(frozen=True)
class NamedEntityMergeResult:
    winner_key: str
    loser_key: str
    edges_moved: int
    dry_run: bool
    index_refreshed: bool = True
    org_links_reconciled: bool = True


@dataclass(frozen=True)
class OrgConsolidationResult:
    candidates_checked: int = 0
    pairs_confirmed: int = 0
    merges_applied: int = 0
    edges_moved: int = 0
    index_failures: int = 0
    dry_run: bool = False
    merges: tuple[NamedEntityMergeResult, ...] = field(default_factory=tuple)


def validate_consolidation_kinds(kinds: Sequence[str] | None) -> list[str]:
    """Validate and deduplicate entity kinds eligible for consolidation."""
    requested = list(dict.fromkeys(kinds or DEFAULT_CONSOLIDATION_KINDS))
    valid: list[str] = []
    for raw in requested:
        try:
            kind = EntityKind(raw)
        except ValueError as exc:
            raise ValueError(f"unknown entity kind {raw!r}") from exc
        spec = spec_for(kind)
        if spec is None or not spec.resolvable:
            raise ValueError(f"entity kind {raw!r} is not resolvable and cannot be consolidated")
        valid.append(kind.value)
    return valid


def _tokenize_name(name: str, kind: EntityKind) -> tuple[str, ...]:
    canonical = canonical_name(name, kind).casefold()
    cleaned = _NON_WORD_RE.sub(" ", canonical).strip()
    return tuple(tok for tok in cleaned.split() if tok)


def _entity_token_forms(node: NamedEntityNode, kind: EntityKind) -> list[tuple[str, ...]]:
    forms: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    for raw in (node.name, *node.aliases):
        tokens = _tokenize_name(raw, kind)
        if tokens and tokens not in seen:
            seen.add(tokens)
            forms.append(tokens)
    return forms


def _index_tokens_for_forms(forms: list[tuple[str, ...]]) -> set[str]:
    keys: set[str] = set()
    for tokens in forms:
        informative = {t for t in tokens if len(t) >= _MIN_SINGLE_TOKEN_CHARS and t not in _GENERIC_TOKENS}
        if informative:
            keys.update(informative)
            continue
        # Fall back to the longest token when every token is short or generic.
        best = max(tokens, key=len, default="")
        if len(best) >= 2:
            keys.add(best)
    return keys


def _pair_matches_forms(
    left_forms: Sequence[tuple[str, ...]],
    right_forms: Sequence[tuple[str, ...]],
) -> bool:
    for left_tokens in left_forms:
        for right_tokens in right_forms:
            if left_tokens == right_tokens:
                return True
            short, full = (
                (left_tokens, right_tokens)
                if len(left_tokens) <= len(right_tokens)
                else (right_tokens, left_tokens)
            )
            if not short or len(short) == len(full) and short != full:
                continue
            if len(short) == 1:
                word = short[0]
                if len(word) < _MIN_SINGLE_TOKEN_CHARS or word in _GENERIC_TOKENS:
                    continue
                if full[0] == word or word in full:
                    return True
                continue
            if full[: len(short)] == short:
                return True
            if set(short) < set(full) and any(tok not in _GENERIC_TOKENS for tok in short):
                return True
    return False


def _choose_winner_loser(
    left: NamedEntityNode,
    right: NamedEntityNode,
    kind: EntityKind,
) -> tuple[NamedEntityNode, NamedEntityNode]:
    """Choose which node absorbs the other.

    When one name strictly extends the other ("Acme" vs "Acme Traders"), the
    fuller specific form wins and absorbs the short form as a learned alias,
    matching in-record coref (``coref.link_short_forms``). Ties in specificity
    prefer the older node (with missing timestamp ordered last), then key order.
    """
    left_tokens = _tokenize_name(left.name, kind)
    right_tokens = _tokenize_name(right.name, kind)
    if len(left_tokens) != len(right_tokens):
        return (left, right) if len(left_tokens) > len(right_tokens) else (right, left)

    left_canon = canonical_name(left.name, kind)
    right_canon = canonical_name(right.name, kind)
    if len(left_canon) != len(right_canon):
        return (left, right) if len(left_canon) > len(right_canon) else (right, left)

    def age_key(node: NamedEntityNode) -> tuple[int, str]:
        return (node.created_at if node.created_at > 0 else 2**63 - 1, node.key)

    return (left, right) if age_key(left) <= age_key(right) else (right, left)


def _parse_json_dict(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _dump_json_dict(payload: dict[str, Any] | None) -> str | None:
    if not payload:
        return None
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _json_field_str(raw: object) -> str | None:
    if isinstance(raw, dict):
        return _dump_json_dict(raw)
    if isinstance(raw, str) and raw.strip():
        return raw
    return None


def _edge_record_key(edge: dict[str, Any]) -> str:
    raw = edge.get("from_id")
    if isinstance(raw, str) and raw:
        return raw
    arango_from = edge.get("_from")
    if isinstance(arango_from, str) and "/" in arango_from:
        return arango_from.split("/", 1)[1]
    return ""


def _edge_props(edge: dict[str, Any], org_id: str) -> dict[str, Any]:
    props = {k: v for k, v in edge.items() if k not in _EDGE_META_KEYS and v is not None}
    props.setdefault("orgId", org_id)
    return props


def _fold_mention_edge_props(org_id: str, docs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Fold *docs* into the base edge using exact Arango/Neo4j/Postgres move semantics."""
    if not docs:
        return {"orgId": org_id}
    out = dict(_edge_props(docs[0], org_id))
    out["mentionCount"] = sum(int(d.get("mentionCount") or 0) for d in docs)
    out["extractors"] = list(dict.fromkeys(str(x) for d in docs for x in (d.get("extractors") or []) if x is not None))
    out["extractedNames"] = list(
        dict.fromkeys(str(x) for d in docs for x in (d.get("extractedNames") or []) if x is not None),
    )
    out["blockIndexes"] = sorted({int(x) for d in docs for x in (d.get("blockIndexes") or []) if x is not None})
    out["blockIds"] = list(dict.fromkeys(str(x) for d in docs for x in (d.get("blockIds") or []) if x is not None))
    out["updatedAtTimestamp"] = max(int(d.get("updatedAtTimestamp") or 0) for d in docs)
    if "createdAtTimestamp" not in out:
        out["createdAtTimestamp"] = out["updatedAtTimestamp"]
    max_evidences = [d["maxEvidence"] for d in docs if d.get("maxEvidence") is not None]
    if max_evidences:
        out["maxEvidence"] = max(max_evidences, key=float)
    else:
        out.pop("maxEvidence", None)
    return out


def _mention_edges_match(actual: dict[str, Any], expected: dict[str, Any], org_id: str) -> bool:
    """Compare stored edge fields ignoring driver array order differences."""
    left = _edge_props(actual, org_id)
    right = _edge_props(expected, org_id)
    if left.get("orgId") != right.get("orgId"):
        return False
    if left.get("mergedFrom") != right.get("mergedFrom"):
        return False
    if int(left.get("mentionCount") or 0) != int(right.get("mentionCount") or 0):
        return False
    if int(left.get("updatedAtTimestamp") or 0) != int(right.get("updatedAtTimestamp") or 0):
        return False
    for set_key in ("extractors", "extractedNames", "blockIds"):
        if {str(x) for x in left.get(set_key) or ()} != {str(x) for x in right.get(set_key) or ()}:
            return False
    if {int(x) for x in left.get("blockIndexes") or ()} != {int(x) for x in right.get("blockIndexes") or ()}:
        return False
    left_max = left.get("maxEvidence")
    right_max = right.get("maxEvidence")
    if (left_max is None) != (right_max is None):
        return False
    if left_max is not None and abs(float(left_max) - float(right_max)) > 1e-9:
        return False
    return True


def _node_from_row(org_id: str, row: dict[str, Any]) -> NamedEntityNode | None:
    key = str(row.get("id") or row.get("_key") or "").strip()
    kind = str(row.get("kind") or "").strip()
    name = str(row.get("name") or "").strip()
    if not key or not kind or not name:
        return None
    row_org = row.get("orgId")
    if row_org is not None and row_org != org_id:
        return None
    merged_raw = row.get(MERGED_INTO_FIELD)
    merged_into = str(merged_raw) if isinstance(merged_raw, str) and merged_raw else None
    merged_at_raw = row.get(MERGED_AT_FIELD)
    merged_at = int(merged_at_raw) if merged_at_raw is not None else None
    return NamedEntityNode(
        key=key,
        org_id=str(row_org or org_id),
        kind=kind,
        name=name,
        norm_key=str(row.get("normKey") or ""),
        aliases=tuple(str(a) for a in row.get("aliases") or [] if a),
        normalized_aliases=tuple(str(a) for a in row.get("normalizedAliases") or [] if a),
        created_at=int(row.get("createdAtTimestamp") or 0),
        merged_into=merged_into,
        merged_at=merged_at,
        merge_alias_sources_json=_json_field_str(row.get(MERGE_ALIAS_SOURCES_FIELD)),
        merge_provenance_json=_json_field_str(row.get(MERGE_PROVENANCE_FIELD)),
        merge_edge_contributions_json=_json_field_str(row.get(MERGE_CONTRIBUTIONS_FIELD)),
        unmerge_pending_json=_json_field_str(row.get(UNMERGE_PENDING_FIELD)),
        unmerge_survivor_pending_json=_json_field_str(row.get(SURVIVOR_UNMERGE_PENDING_FIELD)),
    )


def _candidate_aliases_for(kind: EntityKind, node: NamedEntityNode) -> list[tuple[str, str]]:
    """Return deduplicated ``(display, norm_key)`` aliases derived from *node*."""
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in (node.name, *node.aliases):
        display = canonical_name(raw, kind)
        if not display:
            continue
        letters = display.replace("&", "").replace(".", "")
        if letters.isupper() and len(letters) < _MIN_ACRONYM_ALIAS:
            continue
        norm = norm_key_for(kind, display, None)
        if norm and norm not in seen:
            seen.add(norm)
            candidates.append((display[:256], norm))
    return candidates


def _alias_writes_for(kind: EntityKind, winner: NamedEntityNode, loser: NamedEntityNode) -> tuple[list[str], list[str]]:
    displays: list[str] = []
    keys: list[str] = []
    seen = {winner.norm_key, *winner.normalized_aliases}
    for display, norm in _candidate_aliases_for(kind, loser):
        if norm not in seen:
            seen.add(norm)
            displays.append(display)
            keys.append(norm)
    return displays, keys


def _is_deterministic_match(evidence: PairEvidence) -> tuple[bool, str]:
    left, right = evidence.left, evidence.right
    kind = EntityKind(left.kind)
    if left.norm_key and (
        left.norm_key == right.norm_key
        or left.norm_key in right.normalized_aliases
        or right.norm_key in left.normalized_aliases
    ):
        return True, "learned_alias_overlap"
    if kind is EntityKind.ORGANIZATION:
        if names_one_organization(left.name, right.name):
            return True, "organization_designator"
        left_org_key = organization_key(left.name)
        if left_org_key and left_org_key == organization_key(right.name):
            return True, "organization_key"
    left_spelled = spelling_key(left.name)
    if left_spelled and left_spelled == spelling_key(right.name):
        return True, "spelling_key"
    if _tokenize_name(left.name, kind) == _tokenize_name(right.name, kind):
        return True, "canonical_tokens"
    return False, ""


def _follow_local(redirect_map: dict[str, str], key: str) -> str:
    cur = key
    for _ in range(MAX_MERGE_REDIRECT_HOPS):
        nxt = redirect_map.get(cur)
        if not nxt or nxt == cur:
            return cur
        cur = nxt
    return cur


class NamedEntityConsolidator:
    """Finds, confirms and applies reversible merges across named entities."""

    def __init__(
        self,
        *,
        graph_provider: IGraphDBProvider,
        entity_store: EntityVectorStore | None = None,
        config_service: ConfigurationService | None = None,
        llm: BaseChatModel | None = None,
        llm_factory: Callable[[str], Awaitable[BaseChatModel | None]] | None = None,
        page_size: int = _PAGE_SIZE,
        evidence_batch_size: int = _EVIDENCE_BATCH,
        max_pairs: int = _MAX_PAIRS,
        now_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
        logger_: logging.Logger | None = None,
    ) -> None:
        self.graph = graph_provider
        self.store = entity_store
        self._config = config_service
        self._candidate_cursors: dict[tuple[str, tuple[str, ...]], tuple[str, str, str, str] | None] = {}
        self._llm = llm
        self._llm_factory = llm_factory
        self.page_size = max(1, page_size)
        self.evidence_batch_size = max(1, evidence_batch_size)
        self.max_pairs = max(1, max_pairs)
        self.now_ms = now_ms
        self.logger = logger_ or logger

    async def _all_live_nodes(self, org_id: str, kinds: list[str]) -> list[NamedEntityNode]:
        nodes: list[NamedEntityNode] = []
        after: str | None = None
        while True:
            rows = await self.graph.page_named_entities_for_consolidation(
                org_id, kinds, self.page_size, after_key=after,
            )
            for row in rows:
                node = _node_from_row(org_id, row)
                if node is not None and not node.merged_into:
                    nodes.append(node)
            if len(rows) < self.page_size:
                break
            after = str(rows[-1].get("id") or "")
            if not after:
                break
        return nodes

    @staticmethod
    def _cursor_config_key(org_id: str, kinds: Sequence[str]) -> str:
        return f"{_CURSOR_CONFIG_PREFIX}/{org_id}/{'-'.join(sorted(kinds))}"

    async def _load_candidate_cursor(
        self, org_id: str, kinds: Sequence[str],
    ) -> tuple[str, str, str, str] | None:
        scope = (org_id, tuple(sorted(kinds)))
        if scope in self._candidate_cursors:
            return self._candidate_cursors[scope]
        if self._config is None:
            return None
        try:
            stored = await self._config.get_config(
                self._cursor_config_key(org_id, kinds),
                default=None,
                use_cache=False,
                keep_in_cache=False,
            )
        except Exception as exc:
            self.logger.warning(
                "named_entities.consolidation.cursor_read_failed org=%s error=%s",
                org_id, type(exc).__name__,
            )
            return None
        raw = stored.get("cursor") if isinstance(stored, dict) else stored
        if isinstance(raw, list | tuple) and len(raw) == 4:
            cur = (str(raw[0]), str(raw[1]), str(raw[2]), str(raw[3]))
            self._candidate_cursors[scope] = cur
            return cur
        return None

    async def _save_candidate_cursor(
        self,
        org_id: str,
        kinds: Sequence[str],
        cursor: tuple[str, str, str, str] | None,
    ) -> None:
        scope = (org_id, tuple(sorted(kinds)))
        self._candidate_cursors[scope] = cursor
        if self._config is None:
            return
        key = self._cursor_config_key(org_id, kinds)
        try:
            if cursor is None:
                await self._config.delete_config(key)
            else:
                await self._config.set_config(key, {"cursor": list(cursor)}, keep_in_cache=False)
        except Exception as exc:
            self.logger.warning(
                "named_entities.consolidation.cursor_write_failed org=%s error=%s",
                org_id, type(exc).__name__,
            )

    async def find_candidate_pairs(
        self,
        org_id: str,
        kinds: Sequence[str] | None = None,
        *,
        max_pairs: int | None = None,
        persist_cursor: bool = True,
    ) -> list[tuple[NamedEntityNode, NamedEntityNode]]:
        """Return bounded same-kind candidate pairs, continuing cleanly across passes."""
        if not org_id:
            return []
        valid_kinds = validate_consolidation_kinds(kinds)
        nodes = await self._all_live_nodes(org_id, valid_kinds)
        cap = max(1, max_pairs if max_pairs is not None else self.max_pairs)

        by_kind: dict[str, list[NamedEntityNode]] = {}
        for node in nodes:
            by_kind.setdefault(node.kind, []).append(node)

        prepared: list[tuple[str, list[NamedEntityNode], list[list[tuple[str, ...]]], dict[str, list[int]]]] = []
        for kind_str, group in sorted(by_kind.items()):
            kind = EntityKind(kind_str)
            ordered = sorted(group, key=lambda n: n.key)
            forms_by_idx = [_entity_token_forms(node, kind) for node in ordered]
            buckets: dict[str, list[int]] = {}
            for idx, forms in enumerate(forms_by_idx):
                for tok in _index_tokens_for_forms(forms):
                    buckets.setdefault(tok, []).append(idx)
            prepared.append((kind_str, ordered, forms_by_idx, buckets))

        def _collect(
            start_after: tuple[str, str, str, str] | None,
        ) -> tuple[list[tuple[NamedEntityNode, NamedEntityNode]], tuple[str, str, str, str] | None]:
            found: list[tuple[NamedEntityNode, NamedEntityNode]] = []
            seen_pairs: set[tuple[str, str]] = set()
            last_pos: tuple[str, str, str, str] | None = None
            for kind_str, ordered, forms_by_idx, buckets in prepared:
                for tok in sorted(buckets):
                    bucket = buckets[tok]
                    if len(bucket) < 2 or len(bucket) > _MAX_TOKEN_BUCKET:
                        continue
                    for pos_idx, left_idx in enumerate(bucket):
                        left = ordered[left_idx]
                        for right_idx in bucket[pos_idx + 1:]:
                            right = ordered[right_idx]
                            pair_key = (left.key, right.key)
                            if pair_key in seen_pairs:
                                continue
                            seen_pairs.add(pair_key)
                            cur_pos = (kind_str, tok, left.key, right.key)
                            if start_after is not None and cur_pos <= start_after:
                                continue
                            if not digit_guard(left.name, right.name):
                                continue
                            if not _pair_matches_forms(forms_by_idx[left_idx], forms_by_idx[right_idx]):
                                continue
                            if len(found) >= cap:
                                return found, last_pos
                            found.append((left, right))
                            last_pos = cur_pos
            return found, None

        start_after = await self._load_candidate_cursor(org_id, valid_kinds)
        candidates, next_cursor = _collect(start_after)
        if start_after is not None and not candidates:
            candidates, next_cursor = _collect(None)
        if persist_cursor:
            await self._save_candidate_cursor(org_id, valid_kinds, next_cursor)
        return candidates

    async def gather_evidence(
        self,
        org_id: str,
        pairs: Sequence[tuple[NamedEntityNode, NamedEntityNode]],
        *,
        max_shared_records: int = 5,
        max_shared_comentions: int = 5,
        max_record_sample: int = 100,
        max_bridge_degree: int = 500,
    ) -> list[PairEvidence]:
        """Filter *pairs* down to those connected by shared live records or co-mentions."""
        if not org_id or not pairs:
            return []
        by_pair: dict[tuple[str, str], tuple[NamedEntityNode, NamedEntityNode]] = {}
        ordered_keys: list[tuple[str, str]] = []
        for left, right in pairs:
            if left.kind != right.kind or left.key == right.key:
                continue
            key = (left.key, right.key)
            if key not in by_pair:
                by_pair[key] = (left, right)
                ordered_keys.append(key)

        out: list[PairEvidence] = []
        for start in range(0, len(ordered_keys), self.evidence_batch_size):
            batch = ordered_keys[start: start + self.evidence_batch_size]
            rows = await self.graph.get_named_entity_pair_evidence(
                org_id,
                batch,
                max_shared_records=max_shared_records,
                max_shared_comentions=max_shared_comentions,
                max_record_sample=max_record_sample,
                max_bridge_degree=max_bridge_degree,
            )
            for row in rows or []:
                left_id = str(row.get("leftId") or "")
                right_id = str(row.get("rightId") or "")
                nodes = by_pair.get((left_id, right_id))
                if nodes is None:
                    continue
                left, right = nodes
                winner, loser = _choose_winner_loser(left, right, EntityKind(left.kind))
                out.append(PairEvidence(
                    left=left,
                    right=right,
                    winner=winner,
                    loser=loser,
                    shared_records=tuple(row.get("sharedRecords") or ()),
                    shared_comentions=tuple(row.get("sharedCoMentions") or ()),
                ))
        return out

    async def confirm_pairs(
        self,
        org_id: str,
        evidence_list: Sequence[PairEvidence],
    ) -> list[ConfirmedPair]:
        """Confirm candidate pairs deterministically or via a fail-closed LLM judge."""
        if not org_id or not evidence_list:
            return []
        confirmed: list[ConfirmedPair] = []
        ambiguous: list[PairEvidence] = []
        for ev in evidence_list:
            ok, reason = _is_deterministic_match(ev)
            if ok:
                confirmed.append(ConfirmedPair(evidence=ev, method="deterministic", reason=reason))
            else:
                ambiguous.append(ev)

        if not ambiguous:
            return confirmed

        llm = self._llm
        if llm is None and self._llm_factory is not None:
            try:
                llm = await self._llm_factory(org_id)
            except Exception as exc:
                self.logger.warning(
                    "named_entities.consolidation.llm_unavailable org=%s error=%s",
                    org_id, type(exc).__name__,
                )
                return confirmed
        if llm is None:
            self.logger.info(
                "named_entities.consolidation.skipped_without_llm org=%s count=%d",
                org_id, len(ambiguous),
            )
            return confirmed

        confirmed.extend(await self._confirm_with_llm(org_id, llm, ambiguous))
        return confirmed

    async def _confirm_with_llm(
        self,
        org_id: str,
        llm: BaseChatModel,
        pairs: Sequence[PairEvidence],
    ) -> list[ConfirmedPair]:
        from langchain_core.messages import HumanMessage

        from app.utils.streaming import invoke_with_structured_output_and_reflection

        confirmed: list[ConfirmedPair] = []
        for start in range(0, len(pairs), _LLM_CONFIRM_BATCH):
            batch = pairs[start: start + _LLM_CONFIRM_BATCH]
            lines: list[str] = []
            by_pid: dict[str, PairEvidence] = {}
            for offset, ev in enumerate(batch):
                pid = f"p{offset}"
                by_pid[pid] = ev
                shared = "; ".join(
                    f"{str(r.get('recordName') or '')[:80]}"
                    f" [L={','.join(str(x)[:40] for x in (r.get('leftNames') or ())[:3])};"
                    f" R={','.join(str(x)[:40] for x in (r.get('rightNames') or ())[:3])}]"
                    for r in ev.shared_records[:5]
                ) or "none"
                comentions = ", ".join(
                    f"{str(c.get('name') or '')[:60]} ({str(c.get('kind') or '')[:24]})"
                    for c in ev.shared_comentions[:5]
                ) or "none"
                lines.append(
                    f"{pid} | kind={ev.left.kind} | left={ev.left.name[:120]!r}"
                    f" | right={ev.right.name[:120]!r} | shared_records={shared}"
                    f" | shared_comentions={comentions}"
                )
            prompt = (
                "Decide whether each pair of extracted named entities refers to the exact same "
                "real-world entity across the indexed workspace.\n"
                "Rules: answer same_entity=true only when the names and shared evidence clearly "
                "indicate a short form / full form / alternate spelling of the same entity. "
                "Answer same_entity=false for distinct subsidiaries or divisions, product/version "
                "numbers, unrelated entities sharing a word, or insufficient evidence.\n"
                "Return JSON {\"decisions\": [{\"pair_id\": \"...\", \"same_entity\": true|false, \"reason\": \"...\"}]}.\n"
                + "\n".join(lines)
            )
            try:
                parsed = await invoke_with_structured_output_and_reflection(
                    llm, [HumanMessage(content=prompt)], _ConsolidationBatch,
                )
            except Exception as exc:
                self.logger.warning(
                    "named_entities.consolidation.llm_failed org=%s batch=%d error=%s",
                    org_id, len(batch), type(exc).__name__,
                )
                continue
            if parsed is None:
                continue
            for item in parsed.decisions:
                ev = by_pid.get(item.pair_id)
                if ev is not None and item.same_entity:
                    confirmed.append(ConfirmedPair(
                        evidence=ev, method="llm", reason=item.reason[:200],
                    ))
        return confirmed

    async def merge(
        self,
        org_id: str,
        winner_key: str,
        loser_key: str,
        *,
        dry_run: bool = True,
    ) -> NamedEntityMergeResult:
        """Merge *loser_key* into *winner_key*, preserving redirects and moving mentions."""
        if not org_id or not winner_key or not loser_key:
            raise ValueError("merge requires org_id, winner_key and loser_key")
        if winner_key == loser_key:
            raise ValueError("a named entity cannot be merged into itself")

        nodes = await self._nodes_by_id(org_id, [winner_key, loser_key])
        winner = nodes.get(winner_key)
        loser = nodes.get(loser_key)
        if winner is None:
            raise ValueError(f"winner named entity {winner_key!r} not found in org {org_id!r}")
        if loser is None:
            raise ValueError(f"loser named entity {loser_key!r} not found in org {org_id!r}")
        if winner.kind != loser.kind:
            raise ValueError(f"cannot merge different entity kinds: {loser.kind!r} into {winner.kind!r}")
        if winner.unmerge_pending_json or loser.unmerge_pending_json:
            raise ValueError("cannot merge named entities while an unmerge is pending")
        if _parse_json_dict(loser.unmerge_survivor_pending_json) or loser.unmerge_survivor_pending_json:
            raise ValueError("cannot retire named entity while it has a pending unmerge checkpoint")
        if winner.merged_into:
            raise ValueError(f"winner {winner.key!r} was already merged into {winner.merged_into!r}")
        if loser.merged_into:
            final = await self._final(org_id, loser.merged_into)
            if final != winner.key:
                raise ValueError(f"loser {loser.key!r} was merged into {loser.merged_into!r}")

        if dry_run:
            moved = await retry_named_entity_write(
                self.graph,
                lambda: self.graph.move_named_entity_mentions(
                    org_id, loser.key, winner.key, set_merged_from=loser.key, dry_run=True,
                ),
            )
            self.logger.info(
                "named_entities.consolidation.merge status=planned org=%s winner=%s loser=%s edges=%d",
                org_id, winner.key, loser.key, moved,
            )
            return NamedEntityMergeResult(winner.key, loser.key, moved, dry_run=True)

        kind = EntityKind(winner.kind)
        winner_alias_sources = _parse_json_dict(winner.merge_alias_sources_json)
        winner_native_norms = {winner.norm_key, *winner.normalized_aliases} - set(winner_alias_sources.keys())
        loser_alias_sources = _parse_json_dict(loser.merge_alias_sources_json)
        displays_to_add, norms_to_add = _alias_writes_for(kind, winner, loser)
        added_norms: list[str] = []
        added_displays: list[str] = []
        alias_sources_changed = False
        if kind in ALIAS_KINDS:
            remaining_slots = max(0, 20 - len(winner.normalized_aliases))
            candidates = _candidate_aliases_for(kind, loser)
            allowed_new_norms = set(norms_to_add[:remaining_slots])
            for display, norm in candidates:
                if norm in winner_native_norms:
                    continue
                if norm not in winner.normalized_aliases and norm not in allowed_new_norms:
                    continue
                loser_entry = loser_alias_sources.get(norm)
                forwarded_sources = (
                    [str(s) for s in loser_entry.get("sources") or [] if isinstance(s, str) and s]
                    if isinstance(loser_entry, dict)
                    else []
                )
                loser_owns_natively = (
                    norm == loser.norm_key
                    or not forwarded_sources
                    or loser.key in forwarded_sources
                )
                incoming_sources = list(forwarded_sources)
                if loser_owns_natively and loser.key not in incoming_sources:
                    incoming_sources.append(loser.key)

                entry = winner_alias_sources.get(norm)
                sources = (
                    [str(s) for s in entry.get("sources") or [] if isinstance(s, str) and s]
                    if isinstance(entry, dict)
                    else []
                )
                entry_alias = str(entry.get("alias") or display) if isinstance(entry, dict) else display
                before_sources = set(sources)
                for src in incoming_sources:
                    if src not in sources:
                        sources.append(src)
                if set(sources) != before_sources or not isinstance(entry, dict):
                    winner_alias_sources[norm] = {"alias": entry_alias, "sources": sorted(sources)}
                    alias_sources_changed = True
                if norm in allowed_new_norms:
                    added_displays.append(display)
                    added_norms.append(norm)

        existing_prov = _parse_json_dict(loser.merge_provenance_json)
        collisions_by_rec: dict[str, dict[str, Any]] = {
            str(c.get("recordId") or ""): dict(c)
            for c in existing_prov.get("collisions") or []
            if isinstance(c, dict) and c.get("recordId")
        }
        winner_contributions = _parse_json_dict(winner.merge_edge_contributions_json)
        loser_contributions = _parse_json_dict(loser.merge_edge_contributions_json)
        winner_contributions_changed = False
        loser_edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.NAMED_ENTITIES.value}/{loser.key}",
            CollectionNames.MENTIONS_ENTITY.value,
            raise_on_error=True,
        )
        winner_edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.NAMED_ENTITIES.value}/{winner.key}",
            CollectionNames.MENTIONS_ENTITY.value,
            raise_on_error=True,
        )
        winner_by_rec = {
            rid: edge
            for edge in winner_edges
            if (rid := _edge_record_key(edge)) and edge.get("orgId") in (None, org_id)
        }
        atomic_merge = self._supports_txn()
        mark_pending = not atomic_merge
        for edge in loser_edges:
            if edge.get("orgId") not in (None, org_id):
                continue
            rid = _edge_record_key(edge)
            if not rid:
                continue
            loser_props = _edge_props(edge, org_id)
            loser_entry = loser_contributions.get(rid)
            if rid in winner_by_rec:
                actual_winner = _edge_props(winner_by_rec[rid], org_id)
                if rid not in collisions_by_rec:
                    collisions_by_rec[rid] = {
                        "recordId": rid,
                        "winner": actual_winner,
                        "loser": loser_props,
                    }
                incoming_contribs, incoming_bad = self._incoming_edge_contributions(
                    org_id, loser.key, loser_props, loser_entry,
                )
                winner_contributions[rid] = await self._merge_edge_contribution_entry(
                    org_id,
                    winner_contributions.get(rid),
                    actual_winner,
                    incoming_contribs,
                    incoming_bad=incoming_bad,
                    mark_pending=mark_pending,
                )
                winner_contributions_changed = True
            elif isinstance(loser_entry, dict) and isinstance(loser_entry.get("base"), dict) and rid not in winner_contributions:
                transferred_base = _edge_props(loser_entry["base"], org_id)
                transferred_base["mergedFrom"] = transferred_base.get("mergedFrom") or loser.key
                transferred_entry: dict[str, Any] = {
                    "base": transferred_base,
                    "contributions": [
                        {"loserKey": str(c["loserKey"]), "edge": _edge_props(c["edge"], org_id)}
                        for c in loser_entry.get("contributions") or []
                        if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
                    ],
                }
                if loser_entry.get("unreconstructible"):
                    transferred_entry["unreconstructible"] = True
                winner_contributions[rid] = transferred_entry
                winner_contributions_changed = True

        loser_aliases = (
            list(existing_prov["loserAliases"])
            if loser.merged_into and isinstance(existing_prov.get("loserAliases"), list)
            else list(loser.aliases)
        )
        loser_norms = (
            list(existing_prov["loserNormalizedAliases"])
            if loser.merged_into and isinstance(existing_prov.get("loserNormalizedAliases"), list)
            else list(loser.normalized_aliases)
        )
        prev_added_norms = list(existing_prov.get("addedNorms") or [])
        prev_added_displays = list(existing_prov.get("addedAliases") or [])
        for d, n in zip(added_displays, added_norms, strict=True):
            if n not in prev_added_norms:
                prev_added_norms.append(n)
                prev_added_displays.append(d)

        now = self.now_ms()
        provenance_payload = {
            "winnerKey": winner.key,
            "loserAliases": loser_aliases,
            "loserNormalizedAliases": loser_norms,
            "addedAliases": prev_added_displays,
            "addedNorms": prev_added_norms,
            "collisions": [collisions_by_rec[rid] for rid in sorted(collisions_by_rec)],
        }
        # Keep provenance, contribution ledger, mention moves, and redirects atomic when possible.
        if atomic_merge:

            async def _apply_atomic_merge(txn: str | None) -> int:
                tx_kw = {"transaction": txn} if txn is not None else {}
                await self.graph.update_node(
                    loser.key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {
                        MERGE_PROVENANCE_FIELD: _dump_json_dict(provenance_payload),
                        "updatedAtTimestamp": now,
                    },
                    **tx_kw,
                )
                if winner_contributions_changed:
                    await self.graph.update_node(
                        winner.key,
                        CollectionNames.NAMED_ENTITIES.value,
                        {
                            MERGE_CONTRIBUTIONS_FIELD: _dump_json_dict(winner_contributions),
                            "updatedAtTimestamp": now,
                        },
                        **tx_kw,
                    )
                moved_count = await self.graph.move_named_entity_mentions(
                    org_id, loser.key, winner.key, set_merged_from=loser.key, dry_run=False, **tx_kw,
                )
                if not loser.merged_into:
                    await self.graph.update_node(
                        loser.key,
                        CollectionNames.NAMED_ENTITIES.value,
                        {MERGED_INTO_FIELD: winner.key, MERGED_AT_FIELD: now, "updatedAtTimestamp": now},
                        **tx_kw,
                    )
                await self.graph.flatten_named_entity_redirects(org_id, loser.key, winner.key, **tx_kw)
                return moved_count

            moved = await self._with_optional_txn(
                [
                    CollectionNames.NAMED_ENTITIES.value,
                    CollectionNames.MENTIONS_ENTITY.value,
                    CollectionNames.SAME_AS.value,
                ],
                _apply_atomic_merge,
            )
            self.logger.info(
                "named_entities.consolidation.merge status=applied org=%s winner=%s loser=%s edges=%d",
                org_id, winner.key, loser.key, moved,
            )
            if kind in ALIAS_KINDS:
                if added_norms:
                    await retry_named_entity_write(
                        self.graph,
                        lambda: self.graph.add_named_entity_aliases(
                            org_id, winner.kind, winner.key, added_displays, added_norms,
                        ),
                    )
                if alias_sources_changed:
                    await retry_named_entity_write(
                        self.graph,
                        lambda: self.graph.update_node(
                            winner.key,
                            CollectionNames.NAMED_ENTITIES.value,
                            {
                                MERGE_ALIAS_SOURCES_FIELD: _dump_json_dict(winner_alias_sources),
                                "updatedAtTimestamp": now,
                            },
                        ),
                    )
        else:
            await retry_named_entity_write(
                self.graph,
                lambda: self.graph.update_node(
                    loser.key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {
                        MERGE_PROVENANCE_FIELD: _dump_json_dict(provenance_payload),
                        "updatedAtTimestamp": now,
                    },
                ),
            )
            if winner_contributions_changed:
                await retry_named_entity_write(
                    self.graph,
                    lambda: self.graph.update_node(
                        winner.key,
                        CollectionNames.NAMED_ENTITIES.value,
                        {
                            MERGE_CONTRIBUTIONS_FIELD: _dump_json_dict(winner_contributions),
                            "updatedAtTimestamp": now,
                        },
                    ),
                )

            moved = await retry_named_entity_write(
                self.graph,
                lambda: self.graph.move_named_entity_mentions(
                    org_id, loser.key, winner.key, set_merged_from=loser.key, dry_run=False,
                ),
            )
            if winner_contributions_changed and self._clear_pending_contributions(winner_contributions):
                await retry_named_entity_write(
                    self.graph,
                    lambda: self.graph.update_node(
                        winner.key,
                        CollectionNames.NAMED_ENTITIES.value,
                        {
                            MERGE_CONTRIBUTIONS_FIELD: _dump_json_dict(winner_contributions),
                            "updatedAtTimestamp": now,
                        },
                    ),
                )
            self.logger.info(
                "named_entities.consolidation.merge status=applied org=%s winner=%s loser=%s edges=%d",
                org_id, winner.key, loser.key, moved,
            )

            if kind in ALIAS_KINDS:
                if added_norms:
                    await retry_named_entity_write(
                        self.graph,
                        lambda: self.graph.add_named_entity_aliases(
                            org_id, winner.kind, winner.key, added_displays, added_norms,
                        ),
                    )
                if alias_sources_changed:
                    await retry_named_entity_write(
                        self.graph,
                        lambda: self.graph.update_node(
                            winner.key,
                            CollectionNames.NAMED_ENTITIES.value,
                            {
                                MERGE_ALIAS_SOURCES_FIELD: _dump_json_dict(winner_alias_sources),
                                "updatedAtTimestamp": now,
                            },
                        ),
                    )

            if not loser.merged_into:
                await retry_named_entity_write(
                    self.graph,
                    lambda: self.graph.update_node(
                        loser.key,
                        CollectionNames.NAMED_ENTITIES.value,
                        {MERGED_INTO_FIELD: winner.key, MERGED_AT_FIELD: now, "updatedAtTimestamp": now},
                    ),
                )
            await retry_named_entity_write(
                self.graph,
                lambda: self.graph.flatten_named_entity_redirects(org_id, loser.key, winner.key),
            )

        org_links_reconciled = True
        if kind == EntityKind.ORGANIZATION:
            try:
                fresh_winner = await self.graph.get_nodes_by_field_in(
                    CollectionNames.NAMED_ENTITIES.value,
                    "id",
                    [winner.key],
                    return_fields=["id", "orgId", "kind", "name", "aliases", "normalizedAliases", MERGED_INTO_FIELD],
                    raise_on_error=True,
                )
                await reconcile_org_links_for_entities(self.graph, org_id, fresh_winner, dry_run=False)
            except Exception as exc:
                org_links_reconciled = False
                self.logger.warning(
                    "named_entities.consolidation.org_links_failed org=%s entity=%s error=%s",
                    org_id, winner.key, type(exc).__name__,
                )

        refreshed = await self._sync_vectors_on_merge(org_id, winner.kind, winner.key, loser.key)
        return NamedEntityMergeResult(
            winner.key,
            loser.key,
            moved,
            dry_run=False,
            index_refreshed=refreshed,
            org_links_reconciled=org_links_reconciled,
        )

    async def unmerge(
        self,
        org_id: str,
        loser_key: str,
        *,
        dry_run: bool = True,
    ) -> NamedEntityMergeResult:
        """Reverse a merge of *loser_key*, restoring collisions, aliases, links, and vectors."""
        if not org_id or not loser_key:
            raise ValueError("unmerge requires org_id and loser_key")
        nodes = await self._nodes_by_id(org_id, [loser_key])
        loser = nodes.get(loser_key)
        if loser is None:
            raise ValueError(f"named entity {loser_key!r} not found in org {org_id!r}")
        pending = _parse_json_dict(loser.unmerge_pending_json)
        resuming_pending = bool(pending)
        if not loser.merged_into and not pending:
            raise ValueError(f"named entity {loser_key!r} is not merged")

        if loser.merged_into and not resuming_pending:
            survivor_key = await self._final(org_id, loser.merged_into)
        else:
            survivor_key = str(pending.get("survivorKey") or "")
            if not survivor_key:
                raise ValueError(f"named entity {loser_key!r} has invalid pending unmerge record")
            loaded = await self._nodes_by_id(org_id, [survivor_key])
            await self._assert_pending_ownership(org_id, loser, loaded.get(survivor_key), pending)

        prov = pending.get("provenance") if isinstance(pending.get("provenance"), dict) else {}
        if not prov:
            prov = _parse_json_dict(loser.merge_provenance_json)
        collisions = [c for c in prov.get("collisions") or [] if isinstance(c, dict) and c.get("recordId")]

        if dry_run:
            repointed = await retry_named_entity_write(
                self.graph,
                lambda: self.graph.move_named_entity_mentions(
                    org_id,
                    survivor_key,
                    loser.key,
                    set_merged_from=None,
                    only_merged_from=loser.key,
                    dry_run=True,
                ),
            )
            if collisions and not pending.get("edgesRestored"):
                survivor_map = await self._nodes_by_id(org_id, [survivor_key])
                planned_edges, _, _ = await self._plan_collision_restore(
                    org_id, survivor_key, loser.key, survivor_map.get(survivor_key), collisions,
                )
                planned_restores = len(planned_edges) // 2
            else:
                planned_restores = 0
            total_planned = repointed + planned_restores
            self.logger.info(
                "named_entities.consolidation.unmerge status=planned org=%s winner=%s loser=%s edges=%d",
                org_id, survivor_key, loser.key, total_planned,
            )
            return NamedEntityMergeResult(survivor_key, loser.key, total_planned, dry_run=True)

        now = self.now_ms()
        if not resuming_pending:
            pending = {
                "survivorKey": survivor_key,
                "ownerMergedInto": loser.merged_into,
                "ownerMergedAt": loser.merged_at,
                "ownerProvenanceJson": loser.merge_provenance_json or "",
                "edgesRestored": not collisions,
                "provenance": prov,
            }

            async def _write_start_checkpoints(txn: str | None) -> None:
                tx_kw = {"transaction": txn} if txn is not None else {}
                pair = await self._nodes_by_id(org_id, [survivor_key], transaction=txn)
                survivor_doc = pair.get(survivor_key)
                survivor_pending = _parse_json_dict(
                    survivor_doc.unmerge_survivor_pending_json if survivor_doc else None,
                )
                survivor_pending[loser.key] = {"loserKey": loser.key, "startedAt": now}
                if survivor_doc is not None:
                    await self.graph.update_node(
                        survivor_key,
                        CollectionNames.NAMED_ENTITIES.value,
                        {
                            SURVIVOR_UNMERGE_PENDING_FIELD: _dump_json_dict(survivor_pending),
                            "updatedAtTimestamp": now,
                        },
                        **tx_kw,
                    )
                await self.graph.update_node(
                    loser.key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {UNMERGE_PENDING_FIELD: _dump_json_dict(pending), "updatedAtTimestamp": now},
                    **tx_kw,
                )

            await self._with_optional_txn([CollectionNames.NAMED_ENTITIES.value], _write_start_checkpoints)

        fresh_pair = await self._nodes_by_id(org_id, [survivor_key, loser.key])
        fresh_loser = fresh_pair.get(loser.key)
        fresh_survivor = fresh_pair.get(survivor_key)
        if fresh_loser is None:
            raise ValueError(f"named entity {loser_key!r} not found in org {org_id!r}")
        await self._assert_pending_ownership(org_id, fresh_loser, fresh_survivor, pending)
        loser = fresh_loser

        restored_collisions = 0
        if collisions and not pending.get("edgesRestored"):
            next_pending = {**pending, "edgesRestored": True}

            async def _apply_collision_restore(txn: str | None) -> int:
                # Re-read and replan inside the transaction/callback so a stale outer snapshot
                # never overwrites survivor changes or concurrent merges.
                latest_pair = await self._nodes_by_id(org_id, [survivor_key, loser.key], transaction=txn)
                latest_loser = latest_pair.get(loser.key)
                latest_survivor = latest_pair.get(survivor_key)
                if latest_loser is None:
                    raise ValueError(f"named entity {loser_key!r} not found in org {org_id!r}")
                await self._assert_pending_ownership(org_id, latest_loser, latest_survivor, pending)
                edges_to_restore, winner_contributions, ledger_changed = await self._plan_collision_restore(
                    org_id, survivor_key, loser.key, latest_survivor, collisions, transaction=txn,
                )
                tx_kw = {"transaction": txn} if txn is not None else {}
                if edges_to_restore:
                    await self.graph.restore_named_entity_mentions(
                        org_id, edges_to_restore, **tx_kw,
                    )
                if ledger_changed:
                    await self.graph.update_node(
                        survivor_key,
                        CollectionNames.NAMED_ENTITIES.value,
                        {
                            MERGE_CONTRIBUTIONS_FIELD: _dump_json_dict(winner_contributions),
                            "updatedAtTimestamp": now,
                        },
                        **tx_kw,
                    )
                await self.graph.update_node(
                    loser.key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {UNMERGE_PENDING_FIELD: _dump_json_dict(next_pending), "updatedAtTimestamp": now},
                    **tx_kw,
                )
                return len(edges_to_restore) // 2

            restored_collisions = await self._with_optional_txn(
                [CollectionNames.NAMED_ENTITIES.value, CollectionNames.MENTIONS_ENTITY.value],
                _apply_collision_restore,
            )
            pending = next_pending

        repointed = await retry_named_entity_write(
            self.graph,
            lambda: self.graph.move_named_entity_mentions(
                org_id,
                survivor_key,
                loser.key,
                set_merged_from=None,
                only_merged_from=loser.key,
                dry_run=False,
            ),
        )

        moved = repointed + restored_collisions
        self.logger.info(
            "named_entities.consolidation.unmerge status=applied org=%s winner=%s loser=%s edges=%d",
            org_id, survivor_key, loser.key, moved,
        )

        if loser.merged_into or loser.merged_at is not None:
            await retry_named_entity_write(
                self.graph,
                lambda: self.graph.update_node(
                    loser.key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {MERGED_INTO_FIELD: None, MERGED_AT_FIELD: None, "updatedAtTimestamp": now},
                ),
            )

        if EntityKind(loser.kind) in ALIAS_KINDS:
            fresh_nodes = await self._nodes_by_id(org_id, [survivor_key])
            survivor = fresh_nodes.get(survivor_key)
            if survivor is not None:
                alias_sources = _parse_json_dict(survivor.merge_alias_sources_json)
                next_sources: dict[str, dict[str, Any]] = {}
                drop_displays: list[str] = []
                drop_norms: list[str] = []
                alias_sources_changed = False
                for norm, entry in alias_sources.items():
                    if not isinstance(entry, dict):
                        continue
                    sources = [str(s) for s in entry.get("sources") or [] if s]
                    alias_text = str(entry.get("alias") or "")
                    if loser.key in sources:
                        sources = [s for s in sources if s != loser.key]
                        alias_sources_changed = True
                    if sources:
                        next_sources[norm] = {"alias": alias_text, "sources": sources}
                    else:
                        if alias_text:
                            drop_displays.append(alias_text)
                        drop_norms.append(norm)

                prov_added_aliases = [str(a) for a in prov.get("addedAliases") or [] if a]
                prov_added_norms = [str(n) for n in prov.get("addedNorms") or [] if n]
                for alias_text, norm in zip(prov_added_aliases, prov_added_norms, strict=False):
                    if norm not in next_sources and norm not in drop_norms:
                        drop_displays.append(alias_text)
                        drop_norms.append(norm)

                if drop_norms or drop_displays:
                    await retry_named_entity_write(
                        self.graph,
                        lambda: self.graph.remove_named_entity_aliases(
                            org_id, survivor.kind, survivor.key, drop_displays, drop_norms,
                        ),
                    )
                keep_displays: list[str] = []
                keep_norms: list[str] = []
                for norm, entry in next_sources.items():
                    alias_text = str(entry.get("alias") or "")
                    if alias_text and norm not in survivor.normalized_aliases and norm not in keep_norms:
                        keep_displays.append(alias_text)
                        keep_norms.append(norm)
                if keep_norms:
                    await retry_named_entity_write(
                        self.graph,
                        lambda: self.graph.add_named_entity_aliases(
                            org_id, survivor.kind, survivor.key, keep_displays, keep_norms,
                        ),
                    )
                if alias_sources_changed:
                    await retry_named_entity_write(
                        self.graph,
                        lambda: self.graph.update_node(
                            survivor.key,
                            CollectionNames.NAMED_ENTITIES.value,
                            {
                                MERGE_ALIAS_SOURCES_FIELD: _dump_json_dict(next_sources),
                                "updatedAtTimestamp": now,
                            },
                        ),
                    )

            loser_aliases = [str(a) for a in prov.get("loserAliases") or [] if a]
            loser_norms = [str(n) for n in prov.get("loserNormalizedAliases") or [] if n]
            if loser_aliases and loser_norms:
                await retry_named_entity_write(
                    self.graph,
                    lambda: self.graph.add_named_entity_aliases(
                        org_id, loser.kind, loser.key, loser_aliases, loser_norms,
                    ),
                )

        org_links_reconciled = True
        if loser.kind == EntityKind.ORGANIZATION.value:
            try:
                fresh = await self.graph.get_nodes_by_field_in(
                    CollectionNames.NAMED_ENTITIES.value,
                    "id",
                    [survivor_key, loser.key],
                    return_fields=["id", "orgId", "kind", "name", "aliases", "normalizedAliases", MERGED_INTO_FIELD],
                    raise_on_error=True,
                )
                await reconcile_org_links_for_entities(self.graph, org_id, fresh, dry_run=False)
            except Exception as exc:
                org_links_reconciled = False
                self.logger.warning(
                    "named_entities.consolidation.org_links_failed org=%s entity=%s error=%s",
                    org_id, loser.key, type(exc).__name__,
                )

        refreshed = await self._refresh_vector_entities(org_id, loser.kind, [survivor_key, loser.key])
        if refreshed and org_links_reconciled:

            async def _clear_unmerge_checkpoints(txn: str | None) -> None:
                tx_kw = {"transaction": txn} if txn is not None else {}
                pair = await self._nodes_by_id(org_id, [survivor_key], transaction=txn)
                survivor_doc = pair.get(survivor_key)
                if survivor_doc is not None and survivor_doc.unmerge_survivor_pending_json:
                    survivor_pending = _parse_json_dict(survivor_doc.unmerge_survivor_pending_json)
                    if loser.key in survivor_pending:
                        survivor_pending.pop(loser.key, None)
                        await self.graph.update_node(
                            survivor_key,
                            CollectionNames.NAMED_ENTITIES.value,
                            {
                                SURVIVOR_UNMERGE_PENDING_FIELD: _dump_json_dict(survivor_pending),
                                "updatedAtTimestamp": now,
                            },
                            **tx_kw,
                        )
                await self.graph.update_node(
                    loser.key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {
                        UNMERGE_PENDING_FIELD: None,
                        MERGE_PROVENANCE_FIELD: None,
                        "updatedAtTimestamp": now,
                    },
                    **tx_kw,
                )

            await self._with_optional_txn([CollectionNames.NAMED_ENTITIES.value], _clear_unmerge_checkpoints)
        return NamedEntityMergeResult(
            survivor_key,
            loser.key,
            moved,
            dry_run=False,
            index_refreshed=refreshed,
            org_links_reconciled=org_links_reconciled,
        )

    async def sweep_stray(
        self,
        org_id: str,
        loser_key: str,
        *,
        dry_run: bool = True,
    ) -> NamedEntityMergeResult:
        """Move any stray mention edges left on an already-merged node *loser_key*."""
        nodes = await self._nodes_by_id(org_id, [loser_key])
        loser = nodes.get(loser_key)
        if loser is None:
            raise ValueError(f"named entity {loser_key!r} not found in org {org_id!r}")
        if not loser.merged_into:
            raise ValueError(f"named entity {loser_key!r} is not merged")
        winner_key = await self._final(org_id, loser.merged_into)
        return await self.merge(org_id, winner_key, loser.key, dry_run=dry_run)

    async def _node_mention_records(self, org_id: str, entity_key: str) -> set[str]:
        edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.NAMED_ENTITIES.value}/{entity_key}",
            CollectionNames.MENTIONS_ENTITY.value,
            raise_on_error=True,
        )
        return {
            rid
            for edge in edges or []
            if (rid := _edge_record_key(edge)) and edge.get("orgId") in (None, org_id)
        }

    async def consolidate_org(
        self,
        org_id: str,
        kinds: Sequence[str] | None = None,
        *,
        dry_run: bool = False,
        max_pairs: int | None = None,
    ) -> OrgConsolidationResult:
        """Discover, confirm and merge duplicate named entities for *org_id*."""
        if not org_id:
            return OrgConsolidationResult(dry_run=dry_run)
        candidates = await self.find_candidate_pairs(
            org_id, kinds, max_pairs=max_pairs, persist_cursor=not dry_run,
        )
        if not candidates:
            return OrgConsolidationResult(dry_run=dry_run)
        evidence = await self.gather_evidence(org_id, candidates)
        if not evidence:
            return OrgConsolidationResult(candidates_checked=len(candidates), dry_run=dry_run)
        confirmed = await self.confirm_pairs(org_id, evidence)
        if not confirmed:
            return OrgConsolidationResult(candidates_checked=len(candidates), dry_run=dry_run)

        redirect_map: dict[str, str] = {}
        absorbed: set[str] = set()
        projected_records: dict[str, set[str]] = {}
        projected_extra_counts: dict[str, int] = {}
        results: list[NamedEntityMergeResult] = []
        merges_applied = 0
        edges_moved = 0
        index_failures = 0
        for item in confirmed:
            ev = item.evidence
            winner_key = _follow_local(redirect_map, ev.winner.key)
            loser_key = _follow_local(redirect_map, ev.loser.key)
            if winner_key == loser_key:
                continue
            if dry_run:
                if winner_key not in projected_records:
                    projected_records[winner_key] = await self._node_mention_records(org_id, winner_key)
                winner_recs = projected_records[winner_key]
                if loser_key not in projected_records:
                    projected_records[loser_key] = await self._node_mention_records(org_id, loser_key)
                loser_recs = projected_records[loser_key]
            try:
                res = await self.merge(org_id, winner_key, loser_key, dry_run=dry_run)
            except ValueError as exc:
                self.logger.warning(
                    "named_entities.consolidation.merge_skipped org=%s winner=%s loser=%s error=%s",
                    org_id, winner_key, loser_key, type(exc).__name__,
                )
                continue
            if dry_run:
                step_edges = res.edges_moved
                if loser_key in absorbed:
                    if loser_recs:
                        step_edges = len(loser_recs)
                    else:
                        step_edges = res.edges_moved + projected_extra_counts.get(loser_key, 0)
                if loser_recs:
                    winner_recs.update(loser_recs)
                    projected_records[loser_key] = set()
                else:
                    projected_extra_counts[winner_key] = projected_extra_counts.get(winner_key, 0) + step_edges
                absorbed.add(winner_key)
                res = NamedEntityMergeResult(winner_key, loser_key, step_edges, dry_run=True)

            results.append(res)
            edges_moved += res.edges_moved
            redirect_map[loser_key] = winner_key
            if not dry_run:
                merges_applied += 1
                if not res.index_refreshed:
                    index_failures += 1

        self.logger.info(
            "named_entities.consolidation.done org=%s candidates=%d confirmed=%d merges=%d edges=%d dry_run=%s",
            org_id, len(candidates), len(confirmed), merges_applied, edges_moved, dry_run,
        )
        return OrgConsolidationResult(
            candidates_checked=len(candidates),
            pairs_confirmed=len(confirmed),
            merges_applied=merges_applied,
            edges_moved=edges_moved,
            index_failures=index_failures,
            dry_run=dry_run,
            merges=tuple(results),
        )

    async def _nodes_by_id(
        self,
        org_id: str,
        keys: list[str],
        *,
        transaction: str | None = None,
    ) -> dict[str, NamedEntityNode]:
        if not keys:
            return {}
        rows = await self.graph.get_nodes_by_field_in(
            CollectionNames.NAMED_ENTITIES.value,
            "id",
            list(dict.fromkeys(keys)),
            return_fields=_NODE_FIELDS,
            **({"transaction": transaction} if transaction is not None else {}),
            raise_on_error=True,
        )
        out: dict[str, NamedEntityNode] = {}
        for row in rows or []:
            node = _node_from_row(org_id, row)
            if node is not None:
                out[node.key] = node
        return out

    def _supports_txn(self) -> bool:
        begin = getattr(self.graph, "begin_transaction", None)
        commit = getattr(self.graph, "commit_transaction", None)
        rollback = getattr(self.graph, "rollback_transaction", None)
        opens = getattr(self.graph, "opens_explicit_transaction", None)
        return (
            inspect.iscoroutinefunction(begin)
            and inspect.iscoroutinefunction(commit)
            and inspect.iscoroutinefunction(rollback)
            and (opens is None or (callable(opens) and opens(True)))
        )

    @staticmethod
    def _clear_pending_contributions(winner_contributions: dict[str, Any]) -> bool:
        changed = False
        for entry in winner_contributions.values():
            if not isinstance(entry, dict):
                continue
            for contrib in entry.get("contributions") or ():
                if isinstance(contrib, dict) and contrib.pop("pending", None) is not None:
                    changed = True
        return changed

    async def _with_optional_txn(
        self,
        write_collections: list[str],
        fn: Callable[[str | None], Awaitable[_T]],
    ) -> _T:
        if not self._supports_txn():
            return await retry_named_entity_write(self.graph, lambda: fn(None))

        begin = self.graph.begin_transaction
        commit = self.graph.commit_transaction
        rollback = self.graph.rollback_transaction
        read_colls = [CollectionNames.RECORDS.value, CollectionNames.NAMED_ENTITIES.value]

        async def _attempt() -> _T:
            txn = await begin(read=read_colls, write=write_collections, explicit=True)
            committed = False
            try:
                result = await fn(txn)
                await commit(txn)
                committed = True
                return result
            finally:
                if not committed:
                    with contextlib.suppress(Exception):
                        await asyncio.shield(rollback(txn))

        return await retry_named_entity_write(self.graph, _attempt)

    @staticmethod
    def _incoming_edge_contributions(
        org_id: str,
        loser_key: str,
        loser_props: dict[str, Any],
        loser_entry: object,
    ) -> tuple[list[dict[str, Any]], bool]:
        if isinstance(loser_entry, dict) and isinstance(loser_entry.get("base"), dict):
            loser_base = _edge_props(loser_entry["base"], org_id)
            loser_sub = [
                {"loserKey": str(c["loserKey"]), "edge": _edge_props(c["edge"], org_id)}
                for c in loser_entry.get("contributions") or []
                if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
            ]
            if loser_entry.get("unreconstructible"):
                return ([{"loserKey": loser_key, "edge": loser_props}], True)
            expected_loser = _fold_mention_edge_props(org_id, [loser_base, *[c["edge"] for c in loser_sub]])
            if _mention_edges_match(loser_props, expected_loser, org_id):
                return ([{"loserKey": loser_key, "edge": loser_base}, *loser_sub], False)
            return ([{"loserKey": loser_key, "edge": loser_props}], True)
        return ([{"loserKey": loser_key, "edge": loser_props}], False)

    async def _pending_unmerge_keys(self, org_id: str, keys: list[str]) -> set[str]:
        loaded = await self._nodes_by_id(org_id, keys)
        return {k for k, node in loaded.items() if node.unmerge_pending_json}

    async def _merge_edge_contribution_entry(
        self,
        org_id: str,
        existing_entry: object,
        actual_winner: dict[str, Any],
        incoming_contribs: list[dict[str, Any]],
        *,
        incoming_bad: bool,
        mark_pending: bool = False,
    ) -> dict[str, Any]:
        tagged_incoming = [
            {
                "loserKey": str(c["loserKey"]),
                "edge": _edge_props(c["edge"], org_id),
                **({"pending": True} if mark_pending else {}),
            }
            for c in incoming_contribs
        ]
        if not isinstance(existing_entry, dict) or not isinstance(existing_entry.get("base"), dict):
            entry: dict[str, Any] = {"base": actual_winner, "contributions": tagged_incoming}
            if incoming_bad:
                entry["unreconstructible"] = True
            return entry

        w_base = _edge_props(existing_entry["base"], org_id)
        w_sub: list[dict[str, Any]] = [
            {
                "loserKey": str(c["loserKey"]),
                "edge": _edge_props(c["edge"], org_id),
                **({"pending": True} if c.get("pending") else {}),
            }
            for c in existing_entry.get("contributions") or []
            if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
        ]
        confirmed_sub = [c for c in w_sub if not c.get("pending")]
        pending_sub = [c for c in w_sub if c.get("pending")]
        expected_all = _fold_mention_edge_props(org_id, [w_base, *[c["edge"] for c in w_sub]])
        expected_confirmed = _fold_mention_edge_props(org_id, [w_base, *[c["edge"] for c in confirmed_sub]])

        entry_bad = bool(existing_entry.get("unreconstructible")) or incoming_bad
        if not entry_bad:
            if _mention_edges_match(actual_winner, expected_all, org_id):
                for c in w_sub:
                    c.pop("pending", None)
            elif pending_sub and _mention_edges_match(actual_winner, expected_confirmed, org_id):
                # Prior move was recorded as pending and has not folded into survivor yet.
                pass
            else:
                pending_keys = await self._pending_unmerge_keys(org_id, [c["loserKey"] for c in w_sub])
                pruned_sub = [c for c in w_sub if c["loserKey"] not in pending_keys]
                if pending_keys and _mention_edges_match(
                    actual_winner,
                    _fold_mention_edge_props(org_id, [w_base, *[c["edge"] for c in pruned_sub]]),
                    org_id,
                ):
                    w_sub = pruned_sub
                else:
                    entry_bad = True
                    w_base = actual_winner
                    w_sub = []

        for inc in tagged_incoming:
            already_pending = any(
                c.get("pending")
                and c["loserKey"] == inc["loserKey"]
                and _mention_edges_match(c["edge"], inc["edge"], org_id)
                for c in w_sub
            )
            if not already_pending:
                w_sub.append(inc)
        out_entry: dict[str, Any] = {"base": w_base, "contributions": w_sub}
        if entry_bad:
            out_entry["unreconstructible"] = True
        return out_entry

    async def _assert_pending_ownership(
        self,
        org_id: str,
        loser: NamedEntityNode,
        survivor: NamedEntityNode | None,
        pending: dict[str, Any],
    ) -> None:
        survivor_key = str(pending.get("survivorKey") or "")
        if survivor is None or not survivor_key:
            raise ValueError(f"cannot resume unmerge of {loser.key!r}: missing survivor {survivor_key!r}")
        if not pending.get("edgesRestored"):
            if not loser.merged_into:
                raise ValueError(f"cannot resume unmerge of {loser.key!r}: redirect cleared before completion")
            if "ownerMergedInto" in pending and loser.merged_into != pending["ownerMergedInto"]:
                raise ValueError(f"cannot resume unmerge of {loser.key!r}: redirect owner changed")
            if "ownerMergedAt" in pending and loser.merged_at != pending["ownerMergedAt"]:
                raise ValueError(f"cannot resume unmerge of {loser.key!r}: mergedAt changed")
            if "ownerProvenanceJson" in pending and (loser.merge_provenance_json or "") != pending["ownerProvenanceJson"]:
                raise ValueError(f"cannot resume unmerge of {loser.key!r}: provenance changed")
            if survivor.merged_into or await self._final(org_id, loser.merged_into) != survivor_key:
                raise ValueError(f"cannot resume unmerge of {loser.key!r}: survivor state changed")
            return

        if survivor.merged_into:
            raise ValueError(f"cannot resume unmerge of {loser.key!r}: survivor merged into another node")
        if "ownerMergedInto" in pending and loser.merged_into is not None and loser.merged_into != pending["ownerMergedInto"]:
            raise ValueError(f"cannot resume unmerge of {loser.key!r}: redirect owner changed")
        if "ownerProvenanceJson" in pending and (loser.merge_provenance_json or "") != pending["ownerProvenanceJson"]:
            raise ValueError(f"cannot resume unmerge of {loser.key!r}: provenance changed")

    async def _plan_collision_restore(
        self,
        org_id: str,
        survivor_key: str,
        loser_key: str,
        survivor: NamedEntityNode | None,
        collisions: list[dict[str, Any]],
        *,
        transaction: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
        tx_kw = {"transaction": transaction} if transaction is not None else {}
        survivor_edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.NAMED_ENTITIES.value}/{survivor_key}",
            CollectionNames.MENTIONS_ENTITY.value,
            **tx_kw,
            raise_on_error=True,
        )
        loser_edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.NAMED_ENTITIES.value}/{loser_key}",
            CollectionNames.MENTIONS_ENTITY.value,
            **tx_kw,
            raise_on_error=True,
        )
        survivor_by_rec = {
            rid: _edge_props(e, org_id)
            for e in survivor_edges
            if (rid := _edge_record_key(e)) and e.get("orgId") in (None, org_id)
        }
        loser_by_rec = {
            rid: _edge_props(e, org_id)
            for e in loser_edges
            if (rid := _edge_record_key(e)) and e.get("orgId") in (None, org_id)
        }
        winner_contributions = _parse_json_dict(survivor.merge_edge_contributions_json) if survivor else {}
        edges_to_restore: list[dict[str, Any]] = []
        ledger_changed = False

        for item in collisions:
            rid = str(item["recordId"])
            fallback_winner = _edge_props(item.get("winner") if isinstance(item.get("winner"), dict) else {}, org_id)
            loser_props = _edge_props(item.get("loser") if isinstance(item.get("loser"), dict) else {}, org_id)
            actual_survivor = survivor_by_rec.get(rid)
            actual_loser = loser_by_rec.get(rid)

            entry = winner_contributions.get(rid)
            if isinstance(entry, dict) and isinstance(entry.get("base"), dict):
                if entry.get("unreconstructible"):
                    raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")
                base = _edge_props(entry["base"], org_id)
                contribs = [
                    {
                        "loserKey": str(c["loserKey"]),
                        "edge": _edge_props(c["edge"], org_id),
                        **({"pending": True} if c.get("pending") else {}),
                    }
                    for c in entry.get("contributions") or []
                    if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
                ]
                reversed_contribs = [c for c in contribs if c["loserKey"] == loser_key]
                remaining = [c for c in contribs if c["loserKey"] != loser_key]
                loser_restore_props = (
                    _fold_mention_edge_props(org_id, [c["edge"] for c in reversed_contribs])
                    if reversed_contribs
                    else loser_props
                )
            else:
                base = fallback_winner
                contribs = [{"loserKey": loser_key, "edge": loser_props}]
                remaining = []
                loser_restore_props = loser_props

            expected_pre = _fold_mention_edge_props(org_id, [base, *[c["edge"] for c in contribs]])
            expected_post = _fold_mention_edge_props(org_id, [base, *[c["edge"] for c in remaining]])

            if (
                actual_loser is not None
                and _mention_edges_match(actual_loser, loser_restore_props, org_id)
                and actual_survivor is not None
                and _mention_edges_match(actual_survivor, expected_post, org_id)
            ):
                if isinstance(entry, dict) and len(remaining) != len(contribs):
                    if remaining:
                        winner_contributions[rid] = {"base": base, "contributions": remaining}
                    else:
                        winner_contributions.pop(rid, None)
                    ledger_changed = True
                continue

            if actual_loser is None and actual_survivor is not None and _mention_edges_match(actual_survivor, expected_pre, org_id):
                edges_to_restore.append({
                    "from_id": rid,
                    "from_collection": CollectionNames.RECORDS.value,
                    "to_id": survivor_key,
                    "to_collection": CollectionNames.NAMED_ENTITIES.value,
                    **expected_post,
                })
                edges_to_restore.append({
                    "from_id": rid,
                    "from_collection": CollectionNames.RECORDS.value,
                    "to_id": loser_key,
                    "to_collection": CollectionNames.NAMED_ENTITIES.value,
                    **loser_restore_props,
                })
                if isinstance(entry, dict):
                    if remaining:
                        winner_contributions[rid] = {"base": base, "contributions": remaining}
                    else:
                        winner_contributions.pop(rid, None)
                    ledger_changed = True
                continue

            raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")

        return edges_to_restore, winner_contributions, ledger_changed

    async def _final(self, org_id: str, target_key: str) -> str:
        resolved = await self.graph.resolve_named_entity_redirects(org_id, [target_key])
        return str((resolved or {}).get(target_key) or target_key)

    async def _sync_vectors_on_merge(
        self,
        org_id: str,
        kind_str: str,
        winner_key: str,
        loser_key: str,
    ) -> bool:
        if self.store is None:
            return True
        try:
            kind = EntityKind(kind_str)
        except ValueError:
            return True
        if kind not in VECTOR_KINDS:
            return True
        refreshed = await self._refresh_vector_entities(org_id, kind_str, [winner_key])
        try:
            await self.store.delete_entities(org_id, EntityType.NAMED_ENTITY.value, [loser_key])
        except Exception as exc:
            self.logger.warning(
                "named_entities.consolidation.vector_delete_failed org=%s entity=%s error=%s",
                org_id, loser_key, type(exc).__name__,
            )
            return False
        return refreshed

    async def _refresh_vector_entities(self, org_id: str, kind_str: str, entity_ids: list[str]) -> bool:
        if self.store is None or not entity_ids:
            return True
        try:
            kind = EntityKind(kind_str)
        except ValueError:
            return True
        if kind not in VECTOR_KINDS:
            return True
        try:
            nodes = await self._nodes_by_id(org_id, entity_ids)
            membership = await self.graph.get_named_entity_membership(org_id, entity_ids)
            records: list[EntityRecord] = []
            for node in nodes.values():
                if node.merged_into:
                    continue
                scope = membership.get(node.key) or {}
                records.append(EntityRecord(
                    entity_id=node.key,
                    entity_type=EntityType.NAMED_ENTITY,
                    name=node.name,
                    org_id=org_id,
                    kind=node.kind,
                    aliases=list(node.aliases),
                    connector_ids=list(scope.get("connectorIds") or ()),
                    record_group_ids=list(scope.get("recordGroupIds") or ()),
                    type_category=EntityTypeCategory.PREDEFINED,
                ))
            if not records:
                return True
            outcome = await self.store.upsert_entities_batch(records, merge_membership=False)
            return not bool(getattr(outcome, "failed", 0))
        except Exception as exc:
            self.logger.warning(
                "named_entities.consolidation.vector_refresh_failed org=%s count=%d error=%s",
                org_id, len(entity_ids), type(exc).__name__,
            )
            return False
