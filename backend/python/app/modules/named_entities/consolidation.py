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
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from itertools import combinations
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel, ConfigDict

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import MissingOrgContext, OrgMismatch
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
from app.modules.named_entities.graph_ops import (
    MERGED_INTO_FIELD,
    mention_edge_props,
    mention_edges_match,
)
from app.modules.named_entities.normalizers.names import canonical_name, norm_key_for
from app.modules.named_entities.org_linking import reconcile_org_links_for_entities
from app.modules.named_entities.write_retry import retry_named_entity_write
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.taxonomy import MAX_MERGE_REDIRECT_HOPS
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from langchain_core.language_models.chat_models import BaseChatModel

    from app.config.configuration_service import ConfigurationService
    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

MERGED_AT_FIELD = "mergedAt"
MERGE_ALIAS_SOURCES_FIELD = "mergeAliasSourcesJson"
MERGE_PENDING_ALIASES_FIELD = "mergePendingAliasesJson"
MERGE_PROVENANCE_FIELD = "mergeProvenanceJson"
MERGE_CONTRIBUTIONS_FIELD = "mergeEdgeContributionsJson"
MERGE_PENDING_VECTOR_SYNC_FIELD = "mergePendingVectorSyncJson"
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
    MERGE_PENDING_ALIASES_FIELD,
    MERGE_PROVENANCE_FIELD,
    MERGE_CONTRIBUTIONS_FIELD,
    MERGE_PENDING_VECTOR_SYNC_FIELD,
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
_OVERSIZED_BUCKET_PAIR_BUDGET = _MAX_TOKEN_BUCKET * (_MAX_TOKEN_BUCKET - 1) // 2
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
    merge_pending_aliases_json: str | None = None
    merge_provenance_json: str | None = None
    merge_edge_contributions_json: str | None = None
    merge_pending_vector_sync_json: str | None = None
    unmerge_pending_json: str | None = None
    unmerge_survivor_pending_json: str | None = None


@dataclass(frozen=True)
class _MergePlanState:
    kind: EntityKind
    winner_contributions: dict[str, Any]
    winner_contributions_changed: bool
    moved_collision_rids: set[str]
    loser_edge_rids: set[str]
    pre_confirmed_rids: set[str]
    provenance_payload: dict[str, Any]
    pending_alias_entry: dict[str, Any] | None
    pending_vector_sync_payload: dict[str, Any] | None


@dataclass(frozen=True)
class _RestorePlan:
    edges_to_restore: list[dict[str, Any]]
    winner_contributions: dict[str, Any]
    ledger_changed: bool
    targets: dict[str, dict[str, Any]]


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
class NamedEntityMergeFailure:
    winner_key: str
    loser_key: str
    error_type: str
    partial_commit: bool = False


@dataclass(frozen=True)
class OrgConsolidationResult:
    candidates_checked: int = 0
    pairs_confirmed: int = 0
    merges_applied: int = 0
    edges_moved: int = 0
    index_failures: int = 0
    dry_run: bool = False
    merges: tuple[NamedEntityMergeResult, ...] = field(default_factory=tuple)
    org_link_failures: int = 0
    failed_merges: tuple[NamedEntityMergeFailure, ...] = field(default_factory=tuple)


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


class UnmergeConflictError(ValueError):
    """Apply-time state conflict during ``unmerge`` after pending checkpoints exist."""


def _index_tokens_for_forms(forms: list[tuple[str, ...]]) -> set[str]:
    keys: set[str] = set()
    for tokens in forms:
        informative = {t for t in tokens if len(t) >= _MIN_SINGLE_TOKEN_CHARS and t not in _GENERIC_TOKENS}
        if informative:
            keys.update(informative)
        else:
            # Fall back to the longest token when every token is short or generic.
            best = max(tokens, key=len, default="")
            if len(best) >= 2:
                keys.add(best)
        # Index every non-generic adjacent bigram and short-token pair so subset forms
        # like "AB CD" <-> "Research AB CD" share a bucket without indexing all-generic phrases.
        for idx in range(len(tokens) - 1):
            pair = (tokens[idx], tokens[idx + 1])
            if any(tok not in _GENERIC_TOKENS for tok in pair):
                keys.add(f"{pair[0]} {pair[1]}")
        short_non_generic = [
            tok for tok in tokens if len(tok) < _MIN_SINGLE_TOKEN_CHARS and tok not in _GENERIC_TOKENS
        ]
        if 2 <= len(short_non_generic) <= 6:
            for i, left_tok in enumerate(short_non_generic):
                for right_tok in short_non_generic[i + 1 :]:
                    if left_tok != right_tok:
                        a, b = (left_tok, right_tok) if left_tok <= right_tok else (right_tok, left_tok)
                        keys.add(f"{a} {b}")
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


def _is_org_edge(edge: dict[str, Any], org_id: str) -> bool:
    return edge.get("orgId") in (None, org_id)


def _edge_props(edge: dict[str, Any], org_id: str) -> dict[str, Any]:
    return mention_edge_props(edge, org_id)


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
    return mention_edges_match(actual, expected, org_id)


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
        merge_pending_aliases_json=_json_field_str(row.get(MERGE_PENDING_ALIASES_FIELD)),
        merge_provenance_json=_json_field_str(row.get(MERGE_PROVENANCE_FIELD)),
        merge_edge_contributions_json=_json_field_str(row.get(MERGE_CONTRIBUTIONS_FIELD)),
        merge_pending_vector_sync_json=_json_field_str(row.get(MERGE_PENDING_VECTOR_SYNC_FIELD)),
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
        self._entity_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._llm = llm
        self._llm_factory = llm_factory
        self.page_size = max(1, page_size)
        self.evidence_batch_size = max(1, evidence_batch_size)
        self.max_pairs = max(1, max_pairs)
        self.now_ms = now_ms
        self.logger = logger_ or logger

    @contextlib.asynccontextmanager
    async def _lock_entities(self, org_id: str, *keys: str) -> AsyncIterator[None]:
        ordered = sorted({k for k in keys if k})
        locks = [self._entity_locks.setdefault((org_id, k), asyncio.Lock()) for k in ordered]
        acquired: list[asyncio.Lock] = []
        try:
            for lock in locks:
                await lock.acquire()
                acquired.append(lock)
            yield
        finally:
            for lock in reversed(acquired):
                lock.release()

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
                raise_on_error=True,
            )
        except Exception as exc:
            self.logger.warning(
                "named_entities.consolidation.cursor_read_failed org=%s error=%s",
                org_id, type(exc).__name__,
            )
            raise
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
        if self._config is None:
            self._candidate_cursors[scope] = cursor
            return
        key = self._cursor_config_key(org_id, kinds)
        try:
            if cursor is None:
                from app.config.configuration_service import delete_config_confirmed

                saved = bool(await delete_config_confirmed(self._config, key))
            else:
                saved = bool(await self._config.set_config(key, {"cursor": list(cursor)}, keep_in_cache=False))
        except Exception as exc:
            self.logger.warning(
                "named_entities.consolidation.cursor_write_failed org=%s error=%s",
                org_id, type(exc).__name__,
            )
            return
        if not saved:
            self.logger.warning(
                "named_entities.consolidation.cursor_write_failed org=%s error=%s",
                org_id, "WriteRejected",
            )
            return
        self._candidate_cursors[scope] = cursor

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
            oversized_checks = 0
            for kind_str, ordered, forms_by_idx, buckets in prepared:
                for tok in sorted(buckets):
                    if start_after is not None and (kind_str, tok) < start_after[:2]:
                        continue
                    bucket = buckets[tok]
                    if len(bucket) < 2:
                        continue
                    is_oversized = len(bucket) > _MAX_TOKEN_BUCKET
                    seeking = start_after is not None and (kind_str, tok) == start_after[:2]
                    if seeking:
                        assert start_after is not None
                        bucket_keys = [ordered[i].key for i in bucket]
                        start_pos = bisect_left(bucket_keys, start_after[2])
                    else:
                        bucket_keys = []
                        start_pos = 0
                    for pos_idx in range(start_pos, len(bucket)):
                        left_idx = bucket[pos_idx]
                        left = ordered[left_idx]
                        if seeking and pos_idx == start_pos and left.key == start_after[2]:
                            assert start_after is not None
                            right_start = bisect_right(bucket_keys, start_after[3], lo=pos_idx + 1)
                        else:
                            right_start = pos_idx + 1
                        for right_pos in range(right_start, len(bucket)):
                            right_idx = bucket[right_pos]
                            right = ordered[right_idx]
                            cur_pos = (kind_str, tok, left.key, right.key)
                            pair_key = (left.key, right.key)
                            if pair_key in seen_pairs:
                                continue
                            seen_pairs.add(pair_key)
                            if is_oversized:
                                if oversized_checks >= _OVERSIZED_BUCKET_PAIR_BUDGET:
                                    return found, last_pos or cur_pos
                                oversized_checks += 1
                            if digit_guard(left.name, right.name) and _pair_matches_forms(
                                forms_by_idx[left_idx], forms_by_idx[right_idx],
                            ):
                                if len(found) >= cap:
                                    return found, last_pos
                                found.append((left, right))
                            last_pos = cur_pos
            return found, None

        start_after = await self._load_candidate_cursor(org_id, valid_kinds)
        candidates, next_cursor = _collect(start_after)
        if start_after is not None and next_cursor is None and not candidates:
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
            decisions_by_pid: dict[str, list[_ConsolidationDecision]] = {}
            for item in parsed.decisions:
                decisions_by_pid.setdefault(str(item.pair_id), []).append(item)
            for pid, items in decisions_by_pid.items():
                ev = by_pid.get(pid)
                if ev is None:
                    continue
                if {bool(item.same_entity) for item in items} == {True}:
                    reason = next((item.reason for item in items if item.reason), "")
                    confirmed.append(ConfirmedPair(
                        evidence=ev, method="llm", reason=reason[:200],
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
        return await self._merge_impl(org_id, winner_key, loser_key, dry_run=dry_run)

    @staticmethod
    def _merge_vector_sync_dict(*raw_payloads: str | None, loser_key: str) -> dict[str, Any]:
        delete_ids: set[str] = {loser_key} if loser_key else set()
        for raw in raw_payloads:
            existing = _parse_json_dict(raw)
            delete_ids.update(
                str(x) for x in existing.get("deleteIds") or () if isinstance(x, str) and x
            )
        return {"refresh": True, "deleteIds": sorted(delete_ids)}

    async def _plan_merge_state(
        self,
        org_id: str,
        winner: NamedEntityNode,
        loser: NamedEntityNode,
        *,
        atomic_merge: bool,
        now: int,
        transaction: str | None = None,
    ) -> _MergePlanState:
        tx_kw = {"transaction": transaction} if transaction is not None else {}
        kind = EntityKind(winner.kind)
        winner_alias_sources = _parse_json_dict(winner.merge_alias_sources_json)
        winner_native_norms = {winner.norm_key, *winner.normalized_aliases} - set(winner_alias_sources.keys())
        loser_alias_sources = _parse_json_dict(loser.merge_alias_sources_json)
        displays_to_add, norms_to_add = _alias_writes_for(kind, winner, loser)
        added_norms: list[str] = []
        added_displays: list[str] = []
        delta_alias_sources: dict[str, dict[str, Any]] = {}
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
                    delta_alias_sources[norm] = {"alias": entry_alias, "sources": sorted(incoming_sources)}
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
            **tx_kw,
            raise_on_error=True,
        )
        winner_edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.NAMED_ENTITIES.value}/{winner.key}",
            CollectionNames.MENTIONS_ENTITY.value,
            **tx_kw,
            raise_on_error=True,
        )
        winner_by_rec = {
            rid: edge
            for edge in winner_edges
            if (rid := _edge_record_key(edge)) and _is_org_edge(edge, org_id)
        }
        mark_pending = not atomic_merge
        moved_collision_rids: set[str] = set()
        loser_edge_rids: set[str] = set()
        for edge in loser_edges:
            if not _is_org_edge(edge, org_id):
                continue
            rid = _edge_record_key(edge)
            if not rid:
                continue
            loser_edge_rids.add(rid)
            loser_props = _edge_props(edge, org_id)
            loser_entry = loser_contributions.get(rid)
            if rid in winner_by_rec:
                moved_collision_rids.add(rid)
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
                    pending_owner=loser.key,
                )
                winner_contributions_changed = True
            elif isinstance(loser_entry, dict) and isinstance(loser_entry.get("base"), dict) and rid not in winner_contributions:
                transferred_base = _edge_props(loser_entry["base"], org_id)
                if not loser_entry.get("noBase"):
                    transferred_base["mergedFrom"] = transferred_base.get("mergedFrom") or loser.key
                transferred_entry: dict[str, Any] = {
                    "base": transferred_base,
                    "contributions": [
                        {"loserKey": str(c["loserKey"]), "edge": _edge_props(c["edge"], org_id)}
                        for c in loser_entry.get("contributions") or []
                        if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
                    ],
                }
                if loser_entry.get("noBase"):
                    transferred_entry["noBase"] = True
                if loser_entry.get("unreconstructible"):
                    transferred_entry["unreconstructible"] = True
                winner_contributions[rid] = transferred_entry
                winner_contributions_changed = True

        # Recognize previously pending contributions from an earlier interrupted attempt
        # whose edge already landed on the survivor before this retry.
        pre_confirmed_rids: set[str] = set()
        if mark_pending:
            for rid, entry in winner_contributions.items():
                if rid in moved_collision_rids or rid in loser_edge_rids or not isinstance(entry, dict):
                    continue
                contribs = entry.get("contributions") or []
                has_owned_pending = any(
                    isinstance(c, dict)
                    and c.get("pending")
                    and (c.get("pendingOwner") == loser.key or (c.get("pendingOwner") is None and c.get("loserKey") == loser.key))
                    for c in contribs
                )
                if not has_owned_pending:
                    continue
                actual_w = winner_by_rec.get(rid)
                base_doc = entry.get("base")
                if actual_w is None or not isinstance(base_doc, dict):
                    continue
                all_docs = [c["edge"] for c in contribs if isinstance(c, dict) and isinstance(c.get("edge"), dict)]
                if not entry.get("noBase"):
                    all_docs = [_edge_props(base_doc, org_id), *all_docs]
                if _mention_edges_match(actual_w, _fold_mention_edge_props(org_id, all_docs), org_id):
                    pre_confirmed_rids.add(rid)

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

        provenance_payload = {
            "winnerKey": winner.key,
            "loserAliases": loser_aliases,
            "loserNormalizedAliases": loser_norms,
            "addedAliases": prev_added_displays,
            "addedNorms": prev_added_norms,
            "collisions": [collisions_by_rec[rid] for rid in sorted(collisions_by_rec)],
        }
        pending_alias_entry: dict[str, Any] | None = (
            {
                "displays": added_displays,
                "norms": added_norms,
                "aliasSources": delta_alias_sources,
            }
            if kind in ALIAS_KINDS and (added_norms or alias_sources_changed)
            else None
        )
        pending_vector_sync_payload = (
            self._merge_vector_sync_dict(
                winner.merge_pending_vector_sync_json,
                loser.merge_pending_vector_sync_json,
                loser_key=loser.key,
            )
            if kind in VECTOR_KINDS
            else None
        )
        return _MergePlanState(
            kind=kind,
            winner_contributions=winner_contributions,
            winner_contributions_changed=winner_contributions_changed,
            moved_collision_rids=moved_collision_rids,
            loser_edge_rids=loser_edge_rids,
            pre_confirmed_rids=pre_confirmed_rids,
            provenance_payload=provenance_payload,
            pending_alias_entry=pending_alias_entry,
            pending_vector_sync_payload=pending_vector_sync_payload,
        )

    async def _validate_merge_pair(
        self,
        org_id: str,
        winner_key: str,
        loser_key: str,
        *,
        prune_guards: bool,
        transaction: str | None = None,
    ) -> tuple[NamedEntityNode, NamedEntityNode]:
        nodes = await self._nodes_by_id(org_id, [winner_key, loser_key], transaction=transaction)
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
        if await self._reconcile_survivor_pending_guards(org_id, loser, prune=prune_guards, transaction=transaction):
            raise ValueError("cannot retire named entity while it has a pending unmerge checkpoint")
        if winner.merged_into:
            raise ValueError(f"winner {winner.key!r} was already merged into {winner.merged_into!r}")
        if loser.merged_into:
            final = await self._final(org_id, loser.merged_into)
            if final != winner.key:
                raise ValueError(f"loser {loser.key!r} was merged into {loser.merged_into!r}")
        return winner, loser

    async def _merge_impl(
        self,
        org_id: str,
        winner_key: str,
        loser_key: str,
        *,
        dry_run: bool = True,
        _progress: dict[str, bool] | None = None,
    ) -> NamedEntityMergeResult:
        """Merge *loser_key* into *winner_key*, preserving redirects and moving mentions."""
        if not org_id or not winner_key or not loser_key:
            raise ValueError("merge requires org_id, winner_key and loser_key")
        if winner_key == loser_key:
            raise ValueError("a named entity cannot be merged into itself")
        progress = _progress if _progress is not None else {}

        async with self._lock_entities(org_id, winner_key, loser_key):
            winner, loser = await self._validate_merge_pair(
                org_id, winner_key, loser_key, prune_guards=not dry_run,
            )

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

            now = self.now_ms()
            atomic_merge = self._supports_txn()
            kind = EntityKind(winner.kind)

            # Keep provenance, contribution ledger, pending aliases, vector sync, mention moves,
            # and redirects atomic when explicit transactions are supported.
            if atomic_merge:

                async def _apply_atomic_merge(txn: str | None) -> int:
                    tx_kw = {"transaction": txn} if txn is not None else {}
                    latest_winner, latest_loser = await self._validate_merge_pair(
                        org_id, winner.key, loser.key, prune_guards=True, transaction=txn,
                    )
                    plan = await self._plan_merge_state(
                        org_id,
                        latest_winner,
                        latest_loser,
                        atomic_merge=True,
                        now=now,
                        transaction=txn,
                    )

                    loser_updates: dict[str, Any] = {
                        MERGE_PROVENANCE_FIELD: _dump_json_dict(plan.provenance_payload),
                        MERGE_PENDING_VECTOR_SYNC_FIELD: None,
                        "updatedAtTimestamp": now,
                    }
                    if not latest_loser.merged_into:
                        loser_updates[MERGED_INTO_FIELD] = latest_winner.key
                        loser_updates[MERGED_AT_FIELD] = now
                    await self._update_loser_if_unguarded(
                        org_id,
                        latest_loser,
                        loser_updates,
                        expected_merged_into=latest_loser.merged_into,
                        now=now,
                        transaction=txn,
                    )

                    winner_updates: dict[str, Any] = {}
                    winner_expected: dict[str, Any] = {MERGED_INTO_FIELD: None}
                    if plan.winner_contributions_changed:
                        winner_updates[MERGE_CONTRIBUTIONS_FIELD] = _dump_json_dict(plan.winner_contributions)
                        winner_expected[MERGE_CONTRIBUTIONS_FIELD] = latest_winner.merge_edge_contributions_json
                    if plan.pending_alias_entry is not None:
                        pending_map = _parse_json_dict(latest_winner.merge_pending_aliases_json)
                        pending_map[latest_loser.key] = plan.pending_alias_entry
                        winner_updates[MERGE_PENDING_ALIASES_FIELD] = _dump_json_dict(pending_map)
                        winner_expected[MERGE_PENDING_ALIASES_FIELD] = latest_winner.merge_pending_aliases_json
                    if plan.pending_vector_sync_payload is not None:
                        winner_updates[MERGE_PENDING_VECTOR_SYNC_FIELD] = _dump_json_dict(plan.pending_vector_sync_payload)
                        winner_expected[MERGE_PENDING_VECTOR_SYNC_FIELD] = latest_winner.merge_pending_vector_sync_json
                    if winner_updates:
                        winner_updates["updatedAtTimestamp"] = now
                        applied_winner = await self.graph.update_node_fields_if_match(
                            latest_winner.key,
                            CollectionNames.NAMED_ENTITIES.value,
                            winner_updates,
                            winner_expected,
                            **tx_kw,
                        )
                        if not applied_winner:
                            raise ValueError("cannot merge named entities: winner ledger changed concurrently")
                    moved_count = await self.graph.move_named_entity_mentions(
                        org_id, latest_loser.key, latest_winner.key, set_merged_from=latest_loser.key, dry_run=False, **tx_kw,
                    )
                    await self.graph.flatten_named_entity_redirects(org_id, latest_loser.key, latest_winner.key, **tx_kw)
                    return moved_count

                progress["in_write_phase"] = True
                moved = await self._with_optional_txn(
                    [
                        CollectionNames.NAMED_ENTITIES.value,
                        CollectionNames.MENTIONS_ENTITY.value,
                        CollectionNames.SAME_AS.value,
                    ],
                    _apply_atomic_merge,
                    on_rollback_error=lambda: progress.__setitem__("rollback_failed", True),
                )
                progress["committed"] = True
                self.logger.info(
                    "named_entities.consolidation.merge status=applied org=%s winner=%s loser=%s edges=%d",
                    org_id, winner.key, loser.key, moved,
                )
                if kind in ALIAS_KINDS:
                    await self._flush_pending_alias_work(org_id, winner.key, now=now)
            else:
                plan: _MergePlanState | None = None
                for attempt in range(4):
                    if attempt > 0:
                        winner, loser = await self._validate_merge_pair(
                            org_id, winner_key, loser_key, prune_guards=True,
                        )
                    candidate_plan = await self._plan_merge_state(
                        org_id, winner, loser, atomic_merge=False, now=now,
                    )
                    winner_updates: dict[str, Any] = {}
                    winner_expected: dict[str, Any] = {MERGED_INTO_FIELD: None}
                    if candidate_plan.winner_contributions_changed:
                        winner_updates[MERGE_CONTRIBUTIONS_FIELD] = _dump_json_dict(candidate_plan.winner_contributions)
                        winner_expected[MERGE_CONTRIBUTIONS_FIELD] = winner.merge_edge_contributions_json
                    if candidate_plan.pending_alias_entry is not None:
                        pending_map = _parse_json_dict(winner.merge_pending_aliases_json)
                        pending_map[loser.key] = candidate_plan.pending_alias_entry
                        winner_updates[MERGE_PENDING_ALIASES_FIELD] = _dump_json_dict(pending_map)
                        winner_expected[MERGE_PENDING_ALIASES_FIELD] = winner.merge_pending_aliases_json
                    if candidate_plan.pending_vector_sync_payload is not None:
                        winner_updates[MERGE_PENDING_VECTOR_SYNC_FIELD] = _dump_json_dict(
                            candidate_plan.pending_vector_sync_payload,
                        )
                        winner_expected[MERGE_PENDING_VECTOR_SYNC_FIELD] = winner.merge_pending_vector_sync_json
                    if not winner_updates:
                        plan = candidate_plan
                        break
                    winner_updates["updatedAtTimestamp"] = now
                    progress["in_write_phase"] = True
                    applied = await retry_named_entity_write(
                        self.graph,
                        lambda wk=winner.key, wu=winner_updates, we=winner_expected: self.graph.update_node_fields_if_match(
                            wk,
                            CollectionNames.NAMED_ENTITIES.value,
                            wu,
                            we,
                        ),
                    )
                    if applied:
                        progress["committed"] = True
                        plan = candidate_plan
                        break
                if plan is None:
                    raise ValueError("cannot merge named entities: winner ledger changed concurrently")

                progress["in_write_phase"] = True
                await self._update_loser_if_unguarded(
                    org_id,
                    loser,
                    {
                        MERGE_PROVENANCE_FIELD: _dump_json_dict(plan.provenance_payload),
                        "updatedAtTimestamp": now,
                    },
                    expected_merged_into=loser.merged_into,
                    now=now,
                )
                progress["committed"] = True

                moved = await retry_named_entity_write(
                    self.graph,
                    lambda: self.graph.move_named_entity_mentions(
                        org_id, loser.key, winner.key, set_merged_from=loser.key, dry_run=False,
                    ),
                )
                progress["committed"] = True
                applied_rids = plan.moved_collision_rids | plan.pre_confirmed_rids
                if plan.loser_edge_rids and moved < len(plan.loser_edge_rids):
                    remaining_loser_edges = await self.graph.get_edges_to_node(
                        f"{CollectionNames.NAMED_ENTITIES.value}/{loser.key}",
                        CollectionNames.MENTIONS_ENTITY.value,
                        raise_on_error=True,
                    )
                    still_on_loser = {
                        r
                        for e in remaining_loser_edges
                        if (r := _edge_record_key(e)) and _is_org_edge(e, org_id)
                    }
                    applied_rids -= still_on_loser
                if plan.winner_contributions_changed or plan.pre_confirmed_rids:
                    await self._clear_pending_contributions_cas(
                        org_id,
                        winner.key,
                        owner_key=loser.key,
                        applied_rids=applied_rids,
                        now=now,
                    )
                if not loser.merged_into:
                    fresh_loser_map = await self._nodes_by_id(org_id, [loser.key])
                    fresh_loser = fresh_loser_map.get(loser.key)
                    if fresh_loser is None:
                        raise ValueError(f"loser named entity {loser.key!r} not found in org {org_id!r}")
                    await self._update_loser_if_unguarded(
                        org_id,
                        fresh_loser,
                        {
                            MERGED_INTO_FIELD: winner.key,
                            MERGED_AT_FIELD: now,
                            MERGE_PENDING_VECTOR_SYNC_FIELD: None,
                            "updatedAtTimestamp": now,
                        },
                        expected_merged_into=None,
                        now=now,
                    )
                elif loser.merge_pending_vector_sync_json:
                    await retry_named_entity_write(
                        self.graph,
                        lambda: self.graph.update_node_fields_if_match(
                            loser.key,
                            CollectionNames.NAMED_ENTITIES.value,
                            {MERGE_PENDING_VECTOR_SYNC_FIELD: None, "updatedAtTimestamp": now},
                            {MERGE_PENDING_VECTOR_SYNC_FIELD: loser.merge_pending_vector_sync_json},
                        ),
                    )
                await retry_named_entity_write(
                    self.graph,
                    lambda: self.graph.flatten_named_entity_redirects(org_id, loser.key, winner.key),
                )
                self.logger.info(
                    "named_entities.consolidation.merge status=applied org=%s winner=%s loser=%s edges=%d",
                    org_id, winner.key, loser.key, moved,
                )

                if kind in ALIAS_KINDS:
                    await self._flush_pending_alias_work(org_id, winner.key, now=now)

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

            refreshed = await self._sync_vectors_on_merge(org_id, winner.kind, winner.key, loser.key, now=now)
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
        initial_nodes = await self._nodes_by_id(org_id, [loser_key])
        initial_loser = initial_nodes.get(loser_key)
        if initial_loser is None:
            raise ValueError(f"named entity {loser_key!r} not found in org {org_id!r}")
        initial_pending = _parse_json_dict(initial_loser.unmerge_pending_json)
        if not initial_loser.merged_into and not initial_pending:
            raise ValueError(f"named entity {loser_key!r} is not merged")
        if initial_loser.merged_into and not initial_pending:
            initial_survivor = await self._final(org_id, initial_loser.merged_into)
        else:
            initial_survivor = str(initial_pending.get("survivorKey") or "")
            if not initial_survivor:
                raise ValueError(f"named entity {loser_key!r} has invalid pending unmerge record")

        async with self._lock_entities(org_id, initial_survivor, loser_key):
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
                try:
                    await self._assert_pending_ownership(org_id, loser, loaded.get(survivor_key), pending)
                except ValueError as exc:
                    if not dry_run:
                        raise UnmergeConflictError(str(exc)) from exc
                    raise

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
                survivor_map = await self._nodes_by_id(org_id, [survivor_key])
                survivor_doc = survivor_map.get(survivor_key)
                saved_targets = (
                    pending.get("collisionTargets")
                    if isinstance(pending.get("collisionTargets"), dict)
                    else None
                )
                needs_edge_restore = (
                    bool(collisions)
                    or self._ledger_needs_split(survivor_doc, loser.key)
                    or bool(saved_targets)
                )
                if needs_edge_restore and not pending.get("edgesRestored"):
                    plan = await self._plan_collision_restore(
                        org_id,
                        survivor_key,
                        loser.key,
                        survivor_doc,
                        collisions,
                        saved_targets=saved_targets,
                    )
                    planned_restores = len(plan.edges_to_restore) // 2
                    overlap = await self._split_repoint_overlap(
                        org_id, survivor_key, loser.key, plan,
                    )
                else:
                    planned_restores = 0
                    overlap = 0
                total_planned = max(0, repointed - overlap) + planned_restores
                self.logger.info(
                    "named_entities.consolidation.unmerge status=planned org=%s winner=%s loser=%s edges=%d",
                    org_id, survivor_key, loser.key, total_planned,
                )
                return NamedEntityMergeResult(survivor_key, loser.key, total_planned, dry_run=True)

            now = self.now_ms()
            if not resuming_pending:

                async def _write_start_checkpoints(txn: str | None) -> dict[str, Any]:
                    tx_kw = {"transaction": txn} if txn is not None else {}
                    pair = await self._nodes_by_id(org_id, [survivor_key, loser.key], transaction=txn)
                    survivor_doc = pair.get(survivor_key)
                    cur_loser = pair.get(loser.key)
                    if cur_loser is None or not cur_loser.merged_into:
                        raise ValueError(f"named entity {loser_key!r} is not merged")
                    if survivor_doc is not None and survivor_doc.merged_into:
                        raise ValueError(f"cannot start unmerge of {loser.key!r}: survivor state changed")
                    needs_split = self._ledger_needs_split(survivor_doc, loser.key)
                    start_pending: dict[str, Any] = {
                        "survivorKey": survivor_key,
                        "ownerMergedInto": cur_loser.merged_into,
                        "ownerMergedAt": cur_loser.merged_at,
                        "ownerProvenanceJson": cur_loser.merge_provenance_json or "",
                        "edgesRestored": not collisions and not needs_split,
                        "provenance": prov,
                    }
                    if survivor_doc is not None:
                        raw_survivor_pending = survivor_doc.unmerge_survivor_pending_json
                        survivor_pending = _parse_json_dict(raw_survivor_pending)
                        survivor_pending[loser.key] = {"loserKey": loser.key, "startedAt": now}
                        applied_guard = await self.graph.update_node_fields_if_match(
                            survivor_key,
                            CollectionNames.NAMED_ENTITIES.value,
                            {
                                SURVIVOR_UNMERGE_PENDING_FIELD: _dump_json_dict(survivor_pending),
                                "updatedAtTimestamp": now,
                            },
                            {
                                MERGED_INTO_FIELD: None,
                                SURVIVOR_UNMERGE_PENDING_FIELD: raw_survivor_pending,
                            },
                            **tx_kw,
                        )
                        if not applied_guard:
                            raise ValueError(f"cannot start unmerge of {loser.key!r}: survivor state changed")
                    await self.graph.update_node(
                        loser.key,
                        CollectionNames.NAMED_ENTITIES.value,
                        {UNMERGE_PENDING_FIELD: _dump_json_dict(start_pending), "updatedAtTimestamp": now},
                        **tx_kw,
                    )
                    return start_pending

                pending = await self._with_optional_txn([CollectionNames.NAMED_ENTITIES.value], _write_start_checkpoints)

            try:
                fresh_pair = await self._nodes_by_id(org_id, [survivor_key, loser.key])
                fresh_loser = fresh_pair.get(loser.key)
                fresh_survivor = fresh_pair.get(survivor_key)
                if fresh_loser is None:
                    raise ValueError(f"named entity {loser_key!r} not found in org {org_id!r}")
                await self._assert_pending_ownership(org_id, fresh_loser, fresh_survivor, pending)
                loser = fresh_loser

                restored_collisions = 0
                needs_edge_restore = (
                    bool(collisions)
                    or self._ledger_needs_split(fresh_survivor, loser.key)
                    or bool(pending.get("collisionTargets"))
                )
                if needs_edge_restore and not pending.get("edgesRestored"):
                    atomic_restore = self._supports_txn()

                    async def _apply_collision_restore(txn: str | None) -> tuple[int, dict[str, Any]]:
                        # Re-read and replan inside the transaction/callback so a stale outer snapshot
                        # never overwrites survivor changes or concurrent merges.
                        latest_pair = await self._nodes_by_id(org_id, [survivor_key, loser.key], transaction=txn)
                        latest_loser = latest_pair.get(loser.key)
                        latest_survivor = latest_pair.get(survivor_key)
                        if latest_loser is None:
                            raise ValueError(f"named entity {loser_key!r} not found in org {org_id!r}")
                        live_pending = _parse_json_dict(latest_loser.unmerge_pending_json) or dict(pending)
                        await self._assert_pending_ownership(org_id, latest_loser, latest_survivor, live_pending)
                        saved_targets = (
                            live_pending.get("collisionTargets")
                            if isinstance(live_pending.get("collisionTargets"), dict)
                            else None
                        )
                        plan = await self._plan_collision_restore(
                            org_id,
                            survivor_key,
                            loser.key,
                            latest_survivor,
                            collisions,
                            saved_targets=saved_targets,
                            transaction=txn,
                        )
                        tx_kw = {"transaction": txn} if txn is not None else {}
                        # On non-transactional stores, persist the exact restore targets before mutating
                        # edges or the survivor ledger so retries compare against the exact restored state.
                        if not atomic_restore and saved_targets is None and plan.targets:
                            persisted = {**live_pending, "collisionTargets": plan.targets}
                            await self.graph.update_node(
                                loser.key,
                                CollectionNames.NAMED_ENTITIES.value,
                                {UNMERGE_PENDING_FIELD: _dump_json_dict(persisted), "updatedAtTimestamp": now},
                                **tx_kw,
                            )
                        if plan.edges_to_restore:
                            restore_rids = {
                                str(e.get("from_id") or "")
                                for e in plan.edges_to_restore
                                if e.get("from_id")
                            }
                            expected_edges: list[dict[str, Any]] = []
                            for rid in sorted(restore_rids):
                                tgt = plan.targets.get(rid)
                                if isinstance(tgt, dict) and isinstance(tgt.get("pre"), dict):
                                    expected_edges.append({
                                        "from_id": rid,
                                        "from_collection": CollectionNames.RECORDS.value,
                                        "to_id": survivor_key,
                                        "to_collection": CollectionNames.NAMED_ENTITIES.value,
                                        **tgt["pre"],
                                    })
                                expected_edges.append({
                                    "from_id": rid,
                                    "from_collection": CollectionNames.RECORDS.value,
                                    "to_id": loser.key,
                                    "to_collection": CollectionNames.NAMED_ENTITIES.value,
                                    "expectedAbsent": True,
                                })
                            await self.graph.restore_named_entity_mentions(
                                org_id,
                                plan.edges_to_restore,
                                **tx_kw,
                                expected_edges=expected_edges or None,
                            )
                        if plan.ledger_changed:
                            await self.graph.update_node(
                                survivor_key,
                                CollectionNames.NAMED_ENTITIES.value,
                                {
                                    MERGE_CONTRIBUTIONS_FIELD: _dump_json_dict(plan.winner_contributions),
                                    "updatedAtTimestamp": now,
                                },
                                **tx_kw,
                            )
                        completed_pending = {k: v for k, v in live_pending.items() if k != "collisionTargets"}
                        completed_pending["edgesRestored"] = True
                        await self.graph.update_node(
                            loser.key,
                            CollectionNames.NAMED_ENTITIES.value,
                            {UNMERGE_PENDING_FIELD: _dump_json_dict(completed_pending), "updatedAtTimestamp": now},
                            **tx_kw,
                        )
                        return len(plan.edges_to_restore) // 2, completed_pending

                    restored_collisions, pending = await self._with_optional_txn(
                        [CollectionNames.NAMED_ENTITIES.value, CollectionNames.MENTIONS_ENTITY.value],
                        _apply_collision_restore,
                    )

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
                # Clean any non-collision empty ledger entry owned solely by this loser.
                await self._drop_empty_transferred_ledger(org_id, survivor_key, loser.key, now)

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
                        if survivor.merge_pending_aliases_json:
                            pending_alias_map = _parse_json_dict(survivor.merge_pending_aliases_json)
                            if loser.key in pending_alias_map:
                                pending_alias_map.pop(loser.key, None)
                                await self.graph.update_node_fields_if_match(
                                    survivor.key,
                                    CollectionNames.NAMED_ENTITIES.value,
                                    {
                                        MERGE_PENDING_ALIASES_FIELD: _dump_json_dict(pending_alias_map),
                                        "updatedAtTimestamp": now,
                                    },
                                    {MERGE_PENDING_ALIASES_FIELD: survivor.merge_pending_aliases_json},
                                )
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

                    await self._restore_unmerged_loser_aliases(org_id, loser, prov, now=now)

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
                if refreshed:
                    await self._remove_vector_sync_delete_id(org_id, survivor_key, loser.key, now=now)
                if refreshed and org_links_reconciled:
                    loser_ledger_changed, rebuilt_loser_ledger = await self._rebuild_unmerged_loser_ledger(
                        org_id, loser.key,
                    )
                    loser_clear_fields: dict[str, Any] = {
                        UNMERGE_PENDING_FIELD: None,
                        MERGE_PROVENANCE_FIELD: None,
                        "updatedAtTimestamp": now,
                    }
                    if loser_ledger_changed:
                        loser_clear_fields[MERGE_CONTRIBUTIONS_FIELD] = _dump_json_dict(rebuilt_loser_ledger)

                    # Always clear the loser's pending checkpoint before releasing the survivor's guard,
                    # so a mid-cleanup crash cannot let the survivor merge away while the loser stays pending.
                    async def _clear_unmerge_checkpoints(txn: str | None) -> None:
                        tx_kw = {"transaction": txn} if txn is not None else {}
                        await self.graph.update_node(
                            loser.key,
                            CollectionNames.NAMED_ENTITIES.value,
                            loser_clear_fields,
                            **tx_kw,
                        )
                        await self._remove_survivor_pending_entry(
                            org_id, survivor_key, loser.key, now=now, transaction=txn,
                        )

                    if self._supports_txn():
                        await self._with_optional_txn([CollectionNames.NAMED_ENTITIES.value], _clear_unmerge_checkpoints)
                    else:
                        await retry_named_entity_write(
                            self.graph,
                            lambda: self.graph.update_node(
                                loser.key,
                                CollectionNames.NAMED_ENTITIES.value,
                                loser_clear_fields,
                            ),
                        )
                        await retry_named_entity_write(
                            self.graph,
                            lambda: self._remove_survivor_pending_entry(
                                org_id, survivor_key, loser.key, now=now,
                            ),
                        )
                return NamedEntityMergeResult(
                    survivor_key,
                    loser.key,
                    moved,
                    dry_run=False,
                    index_refreshed=refreshed,
                    org_links_reconciled=org_links_reconciled,
                )
            except ValueError as exc:
                if isinstance(exc, UnmergeConflictError):
                    raise
                raise UnmergeConflictError(str(exc)) from exc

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
            if (rid := _edge_record_key(edge)) and _is_org_edge(edge, org_id)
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
        valid_kinds = validate_consolidation_kinds(kinds)
        if not dry_run:
            await self._reconcile_live_pending_work(org_id, valid_kinds)
        candidates = await self.find_candidate_pairs(
            org_id, valid_kinds, max_pairs=max_pairs, persist_cursor=not dry_run,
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
        poisoned_keys: set[str] = set()
        results: list[NamedEntityMergeResult] = []
        failed_merges: list[NamedEntityMergeFailure] = []
        merges_applied = 0
        edges_moved = 0
        index_failures = 0
        org_link_failures = 0
        for item in confirmed:
            ev = item.evidence
            winner_key = _follow_local(redirect_map, ev.winner.key)
            loser_key = _follow_local(redirect_map, ev.loser.key)
            if winner_key == loser_key:
                continue
            if winner_key in poisoned_keys or loser_key in poisoned_keys:
                continue
            if dry_run:
                if winner_key not in projected_records:
                    projected_records[winner_key] = await self._node_mention_records(org_id, winner_key)
                winner_recs = projected_records[winner_key]
                if loser_key not in projected_records:
                    projected_records[loser_key] = await self._node_mention_records(org_id, loser_key)
                loser_recs = projected_records[loser_key]
            progress: dict[str, bool] = {"in_write_phase": False, "committed": False, "rollback_failed": False}
            try:
                res = await self._merge_impl(
                    org_id, winner_key, loser_key, dry_run=dry_run, _progress=progress,
                )
            except Exception as exc:
                partial_commit = bool(progress["committed"])
                is_fatal = (
                    isinstance(
                        exc,
                        (
                            MissingOrgContext,
                            OrgMismatch,
                            ConnectionError,
                            TimeoutError,
                            OSError,
                            SchemaValidationError,
                        ),
                    )
                    or progress["rollback_failed"]
                    or (not isinstance(exc, ValueError) and not progress["in_write_phase"])
                )
                if is_fatal:
                    raise
                self.logger.warning(
                    "named_entities.consolidation.merge_failed org=%s winner=%s loser=%s partial=%s error=%s",
                    org_id, winner_key, loser_key, partial_commit, type(exc).__name__,
                )
                failed_merges.append(
                    NamedEntityMergeFailure(
                        winner_key=winner_key,
                        loser_key=loser_key,
                        error_type=type(exc).__name__,
                        partial_commit=partial_commit,
                    ),
                )
                if partial_commit:
                    poisoned_keys.update((winner_key, loser_key))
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
                if not res.org_links_reconciled:
                    org_link_failures += 1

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
            org_link_failures=org_link_failures,
            failed_merges=tuple(failed_merges),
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
    def _clear_pending_contributions(
        winner_contributions: dict[str, Any],
        *,
        owner_key: str | None = None,
        applied_rids: set[str] | None = None,
    ) -> bool:
        changed = False
        for rid, entry in winner_contributions.items():
            if applied_rids is not None and rid not in applied_rids:
                continue
            if not isinstance(entry, dict):
                continue
            for contrib in entry.get("contributions") or ():
                if not isinstance(contrib, dict) or not contrib.get("pending"):
                    continue
                pending_owner = contrib.get("pendingOwner")
                if owner_key is not None:
                    matches_owner = (
                        pending_owner == owner_key
                        or (pending_owner is None and contrib.get("loserKey") == owner_key)
                    )
                    if not matches_owner:
                        continue
                contrib.pop("pending", None)
                contrib.pop("pendingOwner", None)
                changed = True
        return changed

    async def _clear_pending_contributions_cas(
        self,
        org_id: str,
        winner_key: str,
        *,
        owner_key: str,
        applied_rids: set[str],
        now: int,
    ) -> None:
        for _ in range(4):
            loaded = await self._nodes_by_id(org_id, [winner_key])
            winner_doc = loaded.get(winner_key)
            if winner_doc is None or not winner_doc.merge_edge_contributions_json:
                return
            raw = winner_doc.merge_edge_contributions_json
            contributions = _parse_json_dict(raw)
            if not self._clear_pending_contributions(
                contributions, owner_key=owner_key, applied_rids=applied_rids,
            ):
                return
            applied = await retry_named_entity_write(
                self.graph,
                lambda c=contributions, expected_raw=raw: self.graph.update_node_fields_if_match(
                    winner_key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {MERGE_CONTRIBUTIONS_FIELD: _dump_json_dict(c), "updatedAtTimestamp": now},
                    {MERGE_CONTRIBUTIONS_FIELD: expected_raw},
                ),
            )
            if applied:
                return
        raise ValueError("cannot finalize pending contribution ledger: winner ledger changed concurrently")

    @staticmethod
    def _ledger_needs_split(survivor: NamedEntityNode | None, loser_key: str) -> bool:
        if survivor is None or not survivor.merge_edge_contributions_json:
            return False
        contributions = _parse_json_dict(survivor.merge_edge_contributions_json)
        for entry in contributions.values():
            if not isinstance(entry, dict):
                continue
            contribs = [
                c
                for c in entry.get("contributions") or []
                if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
            ]
            if any(str(c["loserKey"]) == loser_key for c in contribs):
                return True
            base = entry.get("base")
            if (
                not entry.get("noBase")
                and isinstance(base, dict)
                and base.get("mergedFrom") == loser_key
                and contribs
            ):
                return True
        return False

    async def _split_repoint_overlap(
        self,
        org_id: str,
        survivor_key: str,
        loser_key: str,
        plan: _RestorePlan,
    ) -> int:
        restore_rids = {
            rid
            for rid, tgt in plan.targets.items()
            if tgt.get("action") == "restore"
        }
        if not restore_rids:
            return 0
        survivor_edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.NAMED_ENTITIES.value}/{survivor_key}",
            CollectionNames.MENTIONS_ENTITY.value,
            raise_on_error=True,
        )
        return sum(
            1
            for e in survivor_edges
            if _edge_record_key(e) in restore_rids
            and _is_org_edge(e, org_id)
            and e.get("mergedFrom") == loser_key
        )

    async def _restore_unmerged_loser_aliases(
        self,
        org_id: str,
        loser: NamedEntityNode,
        prov: dict[str, Any],
        *,
        now: int,
    ) -> None:
        fresh = (await self._nodes_by_id(org_id, [loser.key])).get(loser.key) or loser
        loser_sources = _parse_json_dict(fresh.merge_alias_sources_json)
        external_owners = sorted({
            str(src)
            for entry in loser_sources.values()
            if isinstance(entry, dict)
            for src in entry.get("sources") or ()
            if isinstance(src, str) and src and src != fresh.key
        })
        owner_docs = await self._nodes_by_id(org_id, external_owners) if external_owners else {}
        returning_owners = {
            owner_id
            for owner_id, owner in owner_docs.items()
            if owner.merged_into == fresh.key
        }

        candidate_by_norm: dict[str, str] = {}
        for disp, norm in zip(fresh.aliases, fresh.normalized_aliases, strict=False):
            if norm and norm not in candidate_by_norm:
                candidate_by_norm[str(norm)] = str(disp or "")
        for norm in fresh.normalized_aliases:
            if norm and norm not in candidate_by_norm:
                candidate_by_norm[str(norm)] = ""
        prov_aliases = [str(a) for a in prov.get("loserAliases") or [] if a]
        prov_norms = [str(n) for n in prov.get("loserNormalizedAliases") or [] if n]
        for disp, norm in zip(prov_aliases, prov_norms, strict=False):
            if norm and not candidate_by_norm.get(norm):
                candidate_by_norm[norm] = disp
        for norm in prov_norms:
            if norm and norm not in candidate_by_norm:
                candidate_by_norm[norm] = ""

        kept_pairs: list[tuple[str, str]] = []
        next_loser_sources: dict[str, dict[str, Any]] = {}
        for norm, disp in candidate_by_norm.items():
            src_entry = loser_sources.get(norm)
            if not isinstance(src_entry, dict):
                kept_pairs.append((disp, norm))
                continue
            sources = [str(s) for s in src_entry.get("sources") or () if isinstance(s, str) and s]
            returning = [s for s in sources if s == fresh.key or s in returning_owners]
            if not returning:
                continue
            alias_text = str(disp or src_entry.get("alias") or "")
            kept_pairs.append((alias_text, norm))
            if any(s != fresh.key for s in returning):
                next_loser_sources[norm] = {"alias": alias_text, "sources": sorted(returning)}

        kept_norms = {n for _, n in kept_pairs}
        stale_displays: list[str] = []
        stale_norms: list[str] = []
        for cur_disp, cur_norm in zip(fresh.aliases, fresh.normalized_aliases, strict=False):
            if cur_norm not in kept_norms:
                if cur_disp:
                    stale_displays.append(cur_disp)
                if cur_norm and cur_norm not in stale_norms:
                    stale_norms.append(cur_norm)
        for cur_norm in fresh.normalized_aliases:
            if cur_norm not in kept_norms and cur_norm not in stale_norms:
                stale_norms.append(cur_norm)
        if stale_norms or stale_displays:
            await retry_named_entity_write(
                self.graph,
                lambda: self.graph.remove_named_entity_aliases(
                    org_id, fresh.kind, fresh.key, stale_displays, stale_norms,
                ),
            )

        remaining_cur = set(fresh.normalized_aliases) - set(stale_norms)
        missing_pairs = [(d, n) for d, n in kept_pairs if n not in remaining_cur]
        paired_missing = [(d, n) for d, n in missing_pairs if d]
        unpaired_missing_norms = [n for d, n in missing_pairs if not d]
        add_displays = [d for d, _ in paired_missing]
        add_norms = [*(n for _, n in paired_missing), *unpaired_missing_norms]
        if add_norms:
            await retry_named_entity_write(
                self.graph,
                lambda: self.graph.add_named_entity_aliases(
                    org_id, fresh.kind, fresh.key, add_displays, add_norms,
                ),
            )
        if next_loser_sources != loser_sources:
            await retry_named_entity_write(
                self.graph,
                lambda: self.graph.update_node(
                    fresh.key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {
                        MERGE_ALIAS_SOURCES_FIELD: _dump_json_dict(next_loser_sources),
                        "updatedAtTimestamp": now,
                    },
                ),
            )

    async def _rebuild_unmerged_loser_ledger(
        self,
        org_id: str,
        loser_key: str,
    ) -> tuple[bool, dict[str, Any]]:
        fresh = (await self._nodes_by_id(org_id, [loser_key])).get(loser_key)
        if fresh is None or not fresh.merge_edge_contributions_json:
            return False, {}
        raw_contribs = _parse_json_dict(fresh.merge_edge_contributions_json)
        if not raw_contribs:
            return False, {}

        loser_edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.NAMED_ENTITIES.value}/{loser_key}",
            CollectionNames.MENTIONS_ENTITY.value,
            raise_on_error=True,
        )
        actual_by_rid = {
            rid: _edge_props(edge, org_id)
            for edge in loser_edges
            if (rid := _edge_record_key(edge)) and _is_org_edge(edge, org_id)
        }
        sub_keys = sorted({
            str(c["loserKey"])
            for entry in raw_contribs.values()
            if isinstance(entry, dict)
            for c in entry.get("contributions") or ()
            if isinstance(c, dict) and c.get("loserKey")
        })
        sub_docs = await self._nodes_by_id(org_id, sub_keys) if sub_keys else {}
        returning_subs = {k for k, node in sub_docs.items() if node.merged_into == loser_key}

        next_contribs: dict[str, Any] = {}
        for rid, entry in raw_contribs.items():
            actual_edge = actual_by_rid.get(rid)
            if actual_edge is None or not isinstance(entry, dict) or not isinstance(entry.get("base"), dict):
                continue
            kept_sub = [
                {"loserKey": str(c["loserKey"]), "edge": _edge_props(c["edge"], org_id)}
                for c in entry.get("contributions") or ()
                if isinstance(c, dict)
                and str(c.get("loserKey") or "") in returning_subs
                and isinstance(c.get("edge"), dict)
            ]
            if not kept_sub:
                continue
            candidate_entry: dict[str, Any] = {
                "base": _edge_props(entry["base"], org_id),
                "contributions": kept_sub,
            }
            if entry.get("noBase"):
                candidate_entry["noBase"] = True
            _, incoming_bad = self._incoming_edge_contributions(
                org_id, loser_key, actual_edge, candidate_entry,
            )
            if not incoming_bad:
                next_contribs[rid] = candidate_entry
        return next_contribs != raw_contribs, next_contribs

    async def _drop_empty_transferred_ledger(
        self,
        org_id: str,
        survivor_key: str,
        loser_key: str,
        now: int,
    ) -> None:
        for _ in range(4):
            loaded = await self._nodes_by_id(org_id, [survivor_key])
            survivor = loaded.get(survivor_key)
            if survivor is None or not survivor.merge_edge_contributions_json:
                return
            contributions = _parse_json_dict(survivor.merge_edge_contributions_json)
            to_drop = [
                rid
                for rid, entry in contributions.items()
                if isinstance(entry, dict)
                and not entry.get("noBase")
                and isinstance(entry.get("base"), dict)
                and entry["base"].get("mergedFrom") == loser_key
                and not [
                    c for c in entry.get("contributions") or []
                    if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
                ]
            ]
            if not to_drop:
                return
            for rid in to_drop:
                contributions.pop(rid, None)
            applied = await self.graph.update_node_fields_if_match(
                survivor_key,
                CollectionNames.NAMED_ENTITIES.value,
                {
                    MERGE_CONTRIBUTIONS_FIELD: _dump_json_dict(contributions),
                    "updatedAtTimestamp": now,
                },
                {MERGE_CONTRIBUTIONS_FIELD: survivor.merge_edge_contributions_json},
            )
            if applied:
                return

    async def _reconcile_survivor_pending_guards(
        self,
        org_id: str,
        node: NamedEntityNode,
        *,
        prune: bool = True,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        tx_kw = {"transaction": transaction} if transaction is not None else {}
        cur = node
        for _ in range(4):
            raw = cur.unmerge_survivor_pending_json
            guards = _parse_json_dict(raw)
            if not guards:
                return {}
            referenced = await self._nodes_by_id(org_id, [str(k) for k in guards], transaction=transaction)
            active: dict[str, Any] = {}
            for key, info in guards.items():
                ref = referenced.get(str(key))
                if ref is None or not ref.unmerge_pending_json:
                    continue
                ref_pending = _parse_json_dict(ref.unmerge_pending_json)
                if str(ref_pending.get("survivorKey") or "") == cur.key:
                    active[str(key)] = info
            if len(active) == len(guards) or not prune:
                return active
            applied = await self.graph.update_node_fields_if_match(
                cur.key,
                CollectionNames.NAMED_ENTITIES.value,
                {
                    SURVIVOR_UNMERGE_PENDING_FIELD: _dump_json_dict(active),
                    "updatedAtTimestamp": self.now_ms(),
                },
                {SURVIVOR_UNMERGE_PENDING_FIELD: raw},
                **tx_kw,
            )
            if applied:
                return active
            reloaded = await self._nodes_by_id(org_id, [cur.key], transaction=transaction)
            next_node = reloaded.get(cur.key)
            if next_node is None:
                return active
            cur = next_node
        return _parse_json_dict(cur.unmerge_survivor_pending_json)

    async def _remove_survivor_pending_entry(
        self,
        org_id: str,
        survivor_key: str,
        loser_key: str,
        *,
        now: int,
        transaction: str | None = None,
    ) -> None:
        tx_kw = {"transaction": transaction} if transaction is not None else {}
        for _ in range(4):
            pair = await self._nodes_by_id(org_id, [survivor_key], transaction=transaction)
            survivor_doc = pair.get(survivor_key)
            if survivor_doc is None or not survivor_doc.unmerge_survivor_pending_json:
                return
            raw = survivor_doc.unmerge_survivor_pending_json
            survivor_pending = _parse_json_dict(raw)
            if loser_key not in survivor_pending:
                return
            survivor_pending.pop(loser_key, None)
            applied = await self.graph.update_node_fields_if_match(
                survivor_key,
                CollectionNames.NAMED_ENTITIES.value,
                {
                    SURVIVOR_UNMERGE_PENDING_FIELD: _dump_json_dict(survivor_pending),
                    "updatedAtTimestamp": now,
                },
                {SURVIVOR_UNMERGE_PENDING_FIELD: raw},
                **tx_kw,
            )
            if applied:
                return

    async def _update_loser_if_unguarded(
        self,
        org_id: str,
        loser: NamedEntityNode,
        updates: dict[str, Any],
        *,
        expected_merged_into: str | None,
        now: int,
        transaction: str | None = None,
    ) -> None:
        tx_kw = {"transaction": transaction} if transaction is not None else {}
        cur = loser
        for _ in range(2):
            applied = await self.graph.update_node_fields_if_match(
                cur.key,
                CollectionNames.NAMED_ENTITIES.value,
                updates,
                {
                    MERGED_INTO_FIELD: expected_merged_into,
                    SURVIVOR_UNMERGE_PENDING_FIELD: None,
                    UNMERGE_PENDING_FIELD: None,
                },
                **tx_kw,
            )
            if applied:
                return
            reloaded = await self._nodes_by_id(org_id, [cur.key], transaction=transaction)
            fresh = reloaded.get(cur.key)
            if fresh is None:
                raise ValueError(f"loser named entity {cur.key!r} not found in org {org_id!r}")
            if fresh.unmerge_pending_json:
                raise ValueError("cannot merge named entities while an unmerge is pending")
            if fresh.merged_into != expected_merged_into:
                raise ValueError(f"loser {cur.key!r} redirect state changed concurrently")
            had_raw_guard = bool(fresh.unmerge_survivor_pending_json)
            if await self._reconcile_survivor_pending_guards(
                org_id, fresh, prune=True, transaction=transaction,
            ) or not had_raw_guard:
                raise ValueError("cannot retire named entity while it has a pending unmerge checkpoint")
            reloaded2 = await self._nodes_by_id(org_id, [cur.key], transaction=transaction)
            cur = reloaded2.get(cur.key) or fresh
        raise ValueError("cannot retire named entity while it has a pending unmerge checkpoint")

    async def _enqueue_pending_alias_work(
        self,
        org_id: str,
        winner_key: str,
        loser_key: str,
        payload: dict[str, Any],
        *,
        now: int,
    ) -> None:
        for _ in range(4):
            loaded = await self._nodes_by_id(org_id, [winner_key])
            winner_doc = loaded.get(winner_key)
            if winner_doc is None:
                return
            raw = winner_doc.merge_pending_aliases_json
            pending_map = _parse_json_dict(raw)
            pending_map[loser_key] = payload
            applied = await self.graph.update_node_fields_if_match(
                winner_key,
                CollectionNames.NAMED_ENTITIES.value,
                {
                    MERGE_PENDING_ALIASES_FIELD: _dump_json_dict(pending_map),
                    "updatedAtTimestamp": now,
                },
                {MERGE_PENDING_ALIASES_FIELD: raw},
            )
            if applied:
                return

    async def _flush_pending_alias_work(
        self,
        org_id: str,
        winner_key: str,
        *,
        now: int | None = None,
    ) -> None:
        write_now = self.now_ms() if now is None else now
        for _ in range(4):
            loaded = await self._nodes_by_id(org_id, [winner_key])
            winner_doc = loaded.get(winner_key)
            if winner_doc is None or not winner_doc.merge_pending_aliases_json:
                return
            raw_pending = winner_doc.merge_pending_aliases_json
            pending_map = _parse_json_dict(raw_pending)
            if not pending_map:
                await self.graph.update_node_fields_if_match(
                    winner_key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {MERGE_PENDING_ALIASES_FIELD: None, "updatedAtTimestamp": write_now},
                    {MERGE_PENDING_ALIASES_FIELD: raw_pending},
                )
                return

            seen_norms = {winner_doc.norm_key, *winner_doc.normalized_aliases}
            flush_displays: list[str] = []
            flush_norms: list[str] = []
            raw_sources = winner_doc.merge_alias_sources_json
            live_sources = _parse_json_dict(raw_sources)
            sources_changed = False

            for entry in pending_map.values():
                if not isinstance(entry, dict):
                    continue
                for disp, norm in zip(entry.get("displays") or [], entry.get("norms") or [], strict=False):
                    disp_s = str(disp or "")
                    norm_s = str(norm or "")
                    if disp_s and norm_s and norm_s not in seen_norms:
                        seen_norms.add(norm_s)
                        flush_displays.append(disp_s)
                        flush_norms.append(norm_s)
                alias_sources = entry.get("aliasSources")
                if isinstance(alias_sources, dict):
                    for norm, src_entry in alias_sources.items():
                        if not isinstance(src_entry, dict):
                            continue
                        incoming = [str(s) for s in src_entry.get("sources") or [] if isinstance(s, str) and s]
                        existing = live_sources.get(norm)
                        cur_sources = (
                            [str(s) for s in existing.get("sources") or [] if isinstance(s, str) and s]
                            if isinstance(existing, dict)
                            else []
                        )
                        alias_text = str(existing.get("alias") if isinstance(existing, dict) else src_entry.get("alias") or "")
                        before = set(cur_sources)
                        for src in incoming:
                            if src not in cur_sources:
                                cur_sources.append(src)
                        if set(cur_sources) != before or not isinstance(existing, dict):
                            live_sources[str(norm)] = {"alias": alias_text, "sources": sorted(cur_sources)}
                            sources_changed = True

            if flush_norms:
                remaining_slots = max(0, 20 - len(winner_doc.normalized_aliases))
                if remaining_slots > 0:
                    add_disp = flush_displays[:remaining_slots]
                    add_norm = flush_norms[:remaining_slots]
                    await retry_named_entity_write(
                        self.graph,
                        lambda d=add_disp, n=add_norm, k=winner_doc.kind, eid=winner_doc.key: self.graph.add_named_entity_aliases(
                            org_id, k, eid, d, n,
                        ),
                    )

            updates: dict[str, Any] = {
                MERGE_PENDING_ALIASES_FIELD: None,
                "updatedAtTimestamp": write_now,
            }
            if sources_changed:
                updates[MERGE_ALIAS_SOURCES_FIELD] = _dump_json_dict(live_sources)
            applied = await self.graph.update_node_fields_if_match(
                winner_doc.key,
                CollectionNames.NAMED_ENTITIES.value,
                updates,
                {
                    MERGE_PENDING_ALIASES_FIELD: raw_pending,
                    MERGE_ALIAS_SOURCES_FIELD: raw_sources,
                },
            )
            if applied:
                return

    async def _reconcile_live_pending_work(self, org_id: str, kinds: Sequence[str]) -> None:
        live_nodes = await self._all_live_nodes(org_id, list(kinds))
        if not live_nodes:
            return
        now = self.now_ms()
        for start in range(0, len(live_nodes), self.page_size):
            batch_ids = [n.key for n in live_nodes[start: start + self.page_size]]
            loaded = await self._nodes_by_id(org_id, batch_ids)
            for node in loaded.values():
                if node.unmerge_survivor_pending_json:
                    await self._reconcile_survivor_pending_guards(org_id, node, prune=True)
                if node.merge_pending_aliases_json:
                    try:
                        kind = EntityKind(node.kind)
                    except ValueError:
                        kind = None
                    if kind in ALIAS_KINDS:
                        await self._flush_pending_alias_work(org_id, node.key, now=now)
                if node.merge_pending_vector_sync_json and self.store is not None:
                    await self._flush_pending_vector_sync(org_id, node.key, kind_str=node.kind, now=now)

    async def _with_optional_txn(
        self,
        write_collections: list[str],
        fn: Callable[[str | None], Awaitable[_T]],
        *,
        on_rollback_error: Callable[[], None] | None = None,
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
                    try:
                        await asyncio.shield(rollback(txn))
                    except Exception as rb_exc:
                        if on_rollback_error is not None:
                            on_rollback_error()
                        self.logger.warning(
                            "named_entities.consolidation.rollback_failed error=%s",
                            type(rb_exc).__name__,
                        )

        return await retry_named_entity_write(self.graph, _attempt)

    @staticmethod
    def _incoming_edge_contributions(
        org_id: str,
        loser_key: str,
        loser_props: dict[str, Any],
        loser_entry: object,
    ) -> tuple[list[dict[str, Any]], bool]:
        if isinstance(loser_entry, dict) and isinstance(loser_entry.get("base"), dict):
            no_base = bool(loser_entry.get("noBase"))
            loser_base = _edge_props(loser_entry["base"], org_id)
            loser_sub = [
                {"loserKey": str(c["loserKey"]), "edge": _edge_props(c["edge"], org_id)}
                for c in loser_entry.get("contributions") or []
                if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
            ]
            if loser_entry.get("unreconstructible"):
                owner_key = str(loser_props.get("mergedFrom") or "") or loser_key
                return ([{"loserKey": owner_key, "edge": loser_props}], True)
            expected_docs = [c["edge"] for c in loser_sub] if no_base else [loser_base, *[c["edge"] for c in loser_sub]]
            expected_loser = _fold_mention_edge_props(org_id, expected_docs)
            if _mention_edges_match(loser_props, expected_loser, org_id):
                if no_base:
                    return (loser_sub, False)
                base_owner = str(loser_base.get("mergedFrom") or "") or loser_key
                return ([{"loserKey": base_owner, "edge": loser_base}, *loser_sub], False)
            owner_key = str(loser_props.get("mergedFrom") or "") or loser_key
            return ([{"loserKey": owner_key, "edge": loser_props}], True)
        owner_key = str(loser_props.get("mergedFrom") or "") or loser_key
        return ([{"loserKey": owner_key, "edge": loser_props}], False)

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
        pending_owner: str | None = None,
    ) -> dict[str, Any]:
        tagged_incoming = [
            {
                "loserKey": str(c["loserKey"]),
                "edge": _edge_props(c["edge"], org_id),
                **(
                    {"pending": True, **({"pendingOwner": pending_owner} if pending_owner else {})}
                    if mark_pending
                    else {}
                ),
            }
            for c in incoming_contribs
        ]
        if not isinstance(existing_entry, dict) or not isinstance(existing_entry.get("base"), dict):
            entry: dict[str, Any] = {"base": actual_winner, "contributions": tagged_incoming}
            if incoming_bad:
                entry["unreconstructible"] = True
            return entry

        no_base = bool(existing_entry.get("noBase"))
        w_base = _edge_props(existing_entry["base"], org_id)
        w_sub: list[dict[str, Any]] = [
            {
                "loserKey": str(c["loserKey"]),
                "edge": _edge_props(c["edge"], org_id),
                **(
                    {"pending": True, **({"pendingOwner": str(c["pendingOwner"])} if c.get("pendingOwner") else {})}
                    if c.get("pending")
                    else {}
                ),
            }
            for c in existing_entry.get("contributions") or []
            if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
        ]
        confirmed_sub = [c for c in w_sub if not c.get("pending")]
        pending_sub = [c for c in w_sub if c.get("pending")]
        all_docs = [c["edge"] for c in w_sub] if no_base else [w_base, *[c["edge"] for c in w_sub]]
        conf_docs = [c["edge"] for c in confirmed_sub] if no_base else [w_base, *[c["edge"] for c in confirmed_sub]]
        expected_all = _fold_mention_edge_props(org_id, all_docs)
        expected_confirmed = _fold_mention_edge_props(org_id, conf_docs)

        entry_bad = bool(existing_entry.get("unreconstructible")) or incoming_bad
        if not entry_bad:
            if _mention_edges_match(actual_winner, expected_all, org_id):
                for c in w_sub:
                    c.pop("pending", None)
                    c.pop("pendingOwner", None)
            elif pending_sub and _mention_edges_match(actual_winner, expected_confirmed, org_id):
                # Prior move was recorded as pending and has not folded into survivor yet.
                pass
            else:
                pending_keys = await self._pending_unmerge_keys(org_id, [c["loserKey"] for c in w_sub])
                pruned_sub = [c for c in w_sub if c["loserKey"] not in pending_keys]
                pruned_docs = [c["edge"] for c in pruned_sub] if no_base else [w_base, *[c["edge"] for c in pruned_sub]]
                if pending_keys and pruned_docs and _mention_edges_match(
                    actual_winner,
                    _fold_mention_edge_props(org_id, pruned_docs),
                    org_id,
                ):
                    w_sub = pruned_sub
                else:
                    entry_bad = True
                    no_base = False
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
        if no_base:
            out_entry["noBase"] = True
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

    @staticmethod
    def _resolve_split_restore_plan(
        org_id: str,
        loser_key: str,
        base: dict[str, Any],
        contribs: list[dict[str, Any]],
        actual_survivor: dict[str, Any] | None,
        actual_loser: dict[str, Any] | None,
        loser_props: dict[str, Any],
        *,
        no_base: bool,
    ) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        """Compute restore action/expectations using only contributions that landed on the live edge."""
        base_belongs_to_loser = (not no_base and base.get("mergedFrom") == loser_key)

        def _compute_for(
            landed: list[dict[str, Any]],
            unapplied: list[dict[str, Any]],
        ) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]:
            reversed_contribs = [c for c in landed if c["loserKey"] == loser_key]
            landed_remaining = [c for c in landed if c["loserKey"] != loser_key]
            kept_pending = [
                c for c in unapplied if (c.get("pendingOwner") or c["loserKey"]) != loser_key
            ]
            next_contribs = [*landed_remaining, *kept_pending]
            if base_belongs_to_loser:
                base_clean = {k: v for k, v in base.items() if k != "mergedFrom"}
                restore_props = _fold_mention_edge_props(
                    org_id, [base_clean, *[c["edge"] for c in reversed_contribs]],
                )
                exp_pre = _fold_mention_edge_props(org_id, [base, *[c["edge"] for c in landed]])
                if not landed_remaining:
                    return ("repoint", restore_props, exp_pre, {}, None)
                exp_post = _fold_mention_edge_props(org_id, [c["edge"] for c in landed_remaining])
                if len(landed_remaining) == 1:
                    exp_post["mergedFrom"] = landed_remaining[0]["loserKey"]
                else:
                    exp_post.pop("mergedFrom", None)
                nxt: dict[str, Any] = {
                    "noBase": True,
                    "base": {
                        "orgId": org_id,
                        "mentionCount": 0,
                        "extractors": [],
                        "extractedNames": [],
                        "blockIndexes": [],
                        "blockIds": [],
                        "updatedAtTimestamp": 0,
                    },
                    "contributions": next_contribs,
                }
                return ("restore", restore_props, exp_pre, exp_post, nxt)

            unapplied_loser_edges = [c["edge"] for c in unapplied if c["loserKey"] == loser_key]
            restore_props = (
                _fold_mention_edge_props(org_id, [c["edge"] for c in reversed_contribs])
                if reversed_contribs
                else (
                    _fold_mention_edge_props(org_id, unapplied_loser_edges)
                    if unapplied_loser_edges
                    else loser_props
                )
            )
            if restore_props.get("mergedFrom") == loser_key:
                restore_props.pop("mergedFrom", None)
            pre_docs = [c["edge"] for c in landed] if no_base else [base, *[c["edge"] for c in landed]]
            exp_pre = _fold_mention_edge_props(org_id, pre_docs)
            if (
                no_base
                and len(landed) == 1
                and actual_survivor is not None
                and actual_survivor.get("mergedFrom") == landed[0]["loserKey"]
            ):
                exp_pre["mergedFrom"] = landed[0]["loserKey"]
            if no_base and not landed_remaining:
                return ("repoint", restore_props, exp_pre, {}, None)
            post_docs = [c["edge"] for c in landed_remaining] if no_base else [base, *[c["edge"] for c in landed_remaining]]
            exp_post = _fold_mention_edge_props(org_id, post_docs)
            if no_base and len(landed_remaining) == 1:
                exp_post["mergedFrom"] = landed_remaining[0]["loserKey"]
            nxt_entry: dict[str, Any] | None = None
            if next_contribs:
                nxt_entry = {"base": base, "contributions": next_contribs}
                if no_base:
                    nxt_entry["noBase"] = True
            return ("restore", restore_props, exp_pre, exp_post, nxt_entry)

        pending_contribs = [c for c in contribs if c.get("pending")]
        if not pending_contribs:
            return _compute_for(contribs, [])

        owner_keys = list(
            dict.fromkeys(str(c.get("pendingOwner") or c["loserKey"]) for c in pending_contribs),
        )
        candidate_sets: list[set[str]] = [set(owner_keys), set()]
        if 2 <= len(owner_keys) <= 8:
            candidate_sets.extend(
                set(subset)
                for size in range(len(owner_keys) - 1, 0, -1)
                for subset in combinations(owner_keys, size)
            )

        for allowed in candidate_sets:
            cand_landed = [
                c
                for c in contribs
                if not c.get("pending") or str(c.get("pendingOwner") or c["loserKey"]) in allowed
            ]
            cand_unapplied = [
                c
                for c in contribs
                if c.get("pending") and str(c.get("pendingOwner") or c["loserKey"]) not in allowed
            ]
            cand = _compute_for(cand_landed, cand_unapplied)
            cand_action, cand_loser, cand_pre, cand_post, _ = cand
            if cand_action == "repoint":
                matched = (
                    (actual_loser is None and actual_survivor is not None and _mention_edges_match(actual_survivor, cand_pre, org_id))
                    or (actual_survivor is None and actual_loser is not None and _mention_edges_match(actual_loser, cand_loser, org_id))
                )
            else:
                matched = (
                    (actual_loser is None and actual_survivor is not None and _mention_edges_match(actual_survivor, cand_pre, org_id))
                    or (
                        actual_loser is not None
                        and _mention_edges_match(actual_loser, cand_loser, org_id)
                        and actual_survivor is not None
                        and _mention_edges_match(actual_survivor, cand_post, org_id)
                    )
                )
            if matched:
                return cand

        return _compute_for(contribs, [])

    async def _plan_collision_restore(
        self,
        org_id: str,
        survivor_key: str,
        loser_key: str,
        survivor: NamedEntityNode | None,
        collisions: list[dict[str, Any]],
        *,
        saved_targets: dict[str, Any] | None = None,
        transaction: str | None = None,
    ) -> _RestorePlan:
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
            if (rid := _edge_record_key(e)) and _is_org_edge(e, org_id)
        }
        loser_by_rec = {
            rid: _edge_props(e, org_id)
            for e in loser_edges
            if (rid := _edge_record_key(e)) and _is_org_edge(e, org_id)
        }
        winner_contributions = _parse_json_dict(survivor.merge_edge_contributions_json) if survivor else {}
        edges_to_restore: list[dict[str, Any]] = []
        ledger_changed = False
        plan_targets: dict[str, dict[str, Any]] = {}

        if saved_targets is not None:
            for rid, raw_tgt in sorted(saved_targets.items()):
                if not isinstance(raw_tgt, dict):
                    continue
                actual_survivor = survivor_by_rec.get(rid)
                actual_loser = loser_by_rec.get(rid)
                expected_pre = _edge_props(raw_tgt.get("pre") or {}, org_id)
                loser_restore_props = _edge_props(raw_tgt.get("loser") or {}, org_id)
                action = str(raw_tgt.get("action") or "restore")
                next_entry = raw_tgt.get("nextEntry")
                expected_post = _edge_props(raw_tgt.get("post") or {}, org_id) if action == "restore" else {}
                later_merge_preserved = False

                if action == "discard":
                    if (
                        actual_loser is None
                        and actual_survivor is None
                        and await self._record_mentions_removed(org_id, rid, transaction=transaction)
                    ):
                        if rid in winner_contributions:
                            winner_contributions.pop(rid, None)
                            ledger_changed = True
                        plan_targets[rid] = dict(raw_tgt)
                        continue
                    raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")

                if (
                    actual_loser is None
                    and actual_survivor is None
                    and await self._record_mentions_removed(org_id, rid, transaction=transaction)
                ):
                    if rid in winner_contributions:
                        winner_contributions.pop(rid, None)
                        ledger_changed = True
                    plan_targets[rid] = {"action": "discard", "nextEntry": None}
                    continue

                if action == "repoint":
                    already_repointed = (
                        actual_survivor is None
                        and actual_loser is not None
                        and _mention_edges_match(actual_loser, loser_restore_props, org_id)
                    )
                    pre_repoint = (
                        actual_loser is None
                        and actual_survivor is not None
                        and _mention_edges_match(actual_survivor, expected_pre, org_id)
                    )
                    if not already_repointed and not pre_repoint:
                        raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")
                    if pre_repoint and actual_survivor is not None and actual_survivor.get("mergedFrom") != loser_key:
                        edges_to_restore.append({
                            "from_id": rid,
                            "from_collection": CollectionNames.RECORDS.value,
                            "to_id": survivor_key,
                            "to_collection": CollectionNames.NAMED_ENTITIES.value,
                            **loser_restore_props,
                            "mergedFrom": loser_key,
                        })
                elif (
                    actual_loser is not None
                    and _mention_edges_match(actual_loser, loser_restore_props, org_id)
                    and actual_survivor is not None
                ):
                    if _mention_edges_match(actual_survivor, expected_post, org_id):
                        pass
                    else:
                        live_entry = winner_contributions.get(rid)
                        if (
                            isinstance(live_entry, dict)
                            and not live_entry.get("unreconstructible")
                            and isinstance(live_entry.get("base"), dict)
                        ):
                            live_no_base = bool(live_entry.get("noBase"))
                            live_base = _edge_props(live_entry["base"], org_id)
                            live_contribs = [
                                _edge_props(c["edge"], org_id)
                                for c in live_entry.get("contributions") or []
                                if isinstance(c, dict)
                                and str(c.get("loserKey") or "") != loser_key
                                and isinstance(c.get("edge"), dict)
                            ]
                            live_expected = _fold_mention_edge_props(
                                org_id,
                                live_contribs if live_no_base else [expected_post, *live_contribs],
                            )
                            if (
                                live_contribs
                                and (live_no_base or _mention_edges_match(live_base, expected_post, org_id))
                                and _mention_edges_match(actual_survivor, live_expected, org_id)
                            ):
                                later_merge_preserved = True
                        if not later_merge_preserved:
                            raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")
                elif (
                    actual_loser is None
                    and actual_survivor is not None
                    and _mention_edges_match(actual_survivor, expected_pre, org_id)
                ):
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
                else:
                    raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")

                if not later_merge_preserved:
                    current_entry = winner_contributions.get(rid)
                    if next_entry is None:
                        if rid in winner_contributions:
                            winner_contributions.pop(rid, None)
                            ledger_changed = True
                    elif current_entry != next_entry:
                        winner_contributions[rid] = next_entry
                        ledger_changed = True
                plan_targets[rid] = dict(raw_tgt)

            return _RestorePlan(
                edges_to_restore=edges_to_restore,
                winner_contributions=winner_contributions,
                ledger_changed=ledger_changed,
                targets=plan_targets,
            )

        collisions_by_rid = {str(item["recordId"]): item for item in collisions}
        split_ledger_rids: set[str] = set()
        for rid, entry in winner_contributions.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("base"), dict):
                continue
            contribs = [
                c
                for c in entry.get("contributions") or []
                if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
            ]
            if any(str(c["loserKey"]) == loser_key for c in contribs):
                split_ledger_rids.add(rid)
            elif not entry.get("noBase") and entry["base"].get("mergedFrom") == loser_key and contribs:
                split_ledger_rids.add(rid)

        for rid in sorted(set(collisions_by_rid) | split_ledger_rids):
            item = collisions_by_rid.get(rid)
            fallback_winner = _edge_props(item.get("winner") if item and isinstance(item.get("winner"), dict) else {}, org_id)
            loser_props = _edge_props(item.get("loser") if item and isinstance(item.get("loser"), dict) else {}, org_id)
            actual_survivor = survivor_by_rec.get(rid)
            actual_loser = loser_by_rec.get(rid)

            entry = winner_contributions.get(rid)
            has_ledger = isinstance(entry, dict) and isinstance(entry.get("base"), dict)
            next_entry: dict[str, Any] | None = None
            action = "restore"

            if has_ledger:
                assert isinstance(entry, dict)
                if entry.get("unreconstructible"):
                    raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")
                no_base = bool(entry.get("noBase"))
                base = _edge_props(entry["base"], org_id)
                contribs = [
                    {
                        "loserKey": str(c["loserKey"]),
                        "edge": _edge_props(c["edge"], org_id),
                        **({"pending": True} if c.get("pending") else {}),
                        **({"pendingOwner": str(c["pendingOwner"])} if c.get("pendingOwner") else {}),
                    }
                    for c in entry.get("contributions") or []
                    if isinstance(c, dict) and c.get("loserKey") and isinstance(c.get("edge"), dict)
                ]
                action, loser_restore_props, expected_pre, expected_post, next_entry = (
                    self._resolve_split_restore_plan(
                        org_id,
                        loser_key,
                        base,
                        contribs,
                        actual_survivor,
                        actual_loser,
                        loser_props,
                        no_base=no_base,
                    )
                )
            else:
                base = fallback_winner
                contribs = [{"loserKey": loser_key, "edge": loser_props}]
                remaining = []
                loser_restore_props = loser_props
                expected_pre = _fold_mention_edge_props(org_id, [base, *[c["edge"] for c in contribs]])
                expected_post = _fold_mention_edge_props(org_id, [base, *[c["edge"] for c in remaining]])

            target_record: dict[str, Any] = {
                "pre": expected_pre,
                "post": expected_post,
                "loser": loser_restore_props,
                "action": action,
                "nextEntry": next_entry,
            }

            if action == "repoint":
                already_repointed = (
                    actual_survivor is None
                    and actual_loser is not None
                    and _mention_edges_match(actual_loser, loser_restore_props, org_id)
                )
                pre_repoint = (
                    actual_loser is None
                    and actual_survivor is not None
                    and _mention_edges_match(actual_survivor, expected_pre, org_id)
                )
                if not already_repointed and not pre_repoint:
                    raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")
                if pre_repoint and actual_survivor is not None and actual_survivor.get("mergedFrom") != loser_key:
                    edges_to_restore.append({
                        "from_id": rid,
                        "from_collection": CollectionNames.RECORDS.value,
                        "to_id": survivor_key,
                        "to_collection": CollectionNames.NAMED_ENTITIES.value,
                        **loser_restore_props,
                        "mergedFrom": loser_key,
                    })
                if has_ledger:
                    winner_contributions.pop(rid, None)
                    ledger_changed = True
                plan_targets[rid] = target_record
                continue

            if (
                actual_loser is not None
                and _mention_edges_match(actual_loser, loser_restore_props, org_id)
                and actual_survivor is not None
                and _mention_edges_match(actual_survivor, expected_post, org_id)
            ):
                if has_ledger and winner_contributions.get(rid) != next_entry:
                    if next_entry is not None:
                        winner_contributions[rid] = next_entry
                    else:
                        winner_contributions.pop(rid, None)
                    ledger_changed = True
                plan_targets[rid] = target_record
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
                if has_ledger:
                    if next_entry is not None:
                        winner_contributions[rid] = next_entry
                    else:
                        winner_contributions.pop(rid, None)
                    ledger_changed = True
                plan_targets[rid] = target_record
                continue

            if (
                actual_loser is None
                and actual_survivor is None
                and await self._record_mentions_removed(org_id, rid, transaction=transaction)
            ):
                if has_ledger and winner_contributions.pop(rid, None) is not None:
                    ledger_changed = True
                plan_targets[rid] = {"action": "discard", "nextEntry": None}
                continue

            raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")

        return _RestorePlan(
            edges_to_restore=edges_to_restore,
            winner_contributions=winner_contributions,
            ledger_changed=ledger_changed,
            targets=plan_targets,
        )

    async def _record_mentions_removed(
        self,
        org_id: str,
        record_id: str,
        *,
        transaction: str | None = None,
    ) -> bool:
        """Confirm that *record_id* has been removed/unindexed and holds no live mentions."""
        tx_kw = {"transaction": transaction} if transaction is not None else {}
        records = await self.graph.get_nodes_by_field_in(
            CollectionNames.RECORDS.value,
            "id",
            [record_id],
            return_fields=["id", "orgId", "isDeleted"],
            **tx_kw,
            raise_on_error=True,
        )
        rec = next((r for r in records or () if isinstance(r, dict)), None)
        if rec is None or rec.get("orgId") not in (None, org_id) or bool(rec.get("isDeleted")):
            return True
        get_edges = getattr(self.graph, "get_edges_from_node", None)
        if inspect.iscoroutinefunction(get_edges):
            outbound = await get_edges(
                f"{CollectionNames.RECORDS.value}/{record_id}",
                CollectionNames.MENTIONS_ENTITY.value,
                **tx_kw,
                raise_on_error=True,
            )
            return not any(_is_org_edge(e, org_id) for e in outbound or ())
        return False

    async def _final(self, org_id: str, target_key: str) -> str:
        resolved = await self.graph.resolve_named_entity_redirects(org_id, [target_key])
        return str((resolved or {}).get(target_key) or target_key)

    async def _remove_vector_sync_delete_id(
        self,
        org_id: str,
        survivor_key: str,
        loser_key: str,
        *,
        now: int,
    ) -> None:
        for _ in range(4):
            loaded = await self._nodes_by_id(org_id, [survivor_key])
            survivor_doc = loaded.get(survivor_key)
            if survivor_doc is None or not survivor_doc.merge_pending_vector_sync_json:
                return
            raw = survivor_doc.merge_pending_vector_sync_json
            pending = _parse_json_dict(raw)
            delete_ids = [str(x) for x in pending.get("deleteIds") or () if x and str(x) != loser_key]
            need_refresh = bool(pending.get("refresh"))
            next_payload = {"refresh": need_refresh, "deleteIds": sorted(set(delete_ids))} if (need_refresh or delete_ids) else None
            applied = await self.graph.update_node_fields_if_match(
                survivor_key,
                CollectionNames.NAMED_ENTITIES.value,
                {MERGE_PENDING_VECTOR_SYNC_FIELD: _dump_json_dict(next_payload), "updatedAtTimestamp": now},
                {MERGE_PENDING_VECTOR_SYNC_FIELD: raw},
            )
            if applied:
                return

    async def _flush_pending_vector_sync(
        self,
        org_id: str,
        winner_key: str,
        *,
        kind_str: str,
        fallback_delete_ids: Sequence[str] = (),
        now: int | None = None,
    ) -> bool:
        if self.store is None:
            return True
        try:
            kind = EntityKind(kind_str)
        except ValueError:
            return True
        if kind not in VECTOR_KINDS:
            return True
        loaded = await self._nodes_by_id(org_id, [winner_key])
        winner_doc = loaded.get(winner_key)
        raw_pending = winner_doc.merge_pending_vector_sync_json if winner_doc is not None else None
        pending = _parse_json_dict(raw_pending)
        need_refresh = bool(pending.get("refresh", True)) if pending else True
        delete_ids = sorted({
            *(str(x) for x in pending.get("deleteIds") or () if isinstance(x, str) and x),
            *(str(x) for x in fallback_delete_ids if x),
        })
        refresh_ok = await self._refresh_vector_entities(org_id, kind_str, [winner_key]) if need_refresh else True
        delete_ok = True
        if delete_ids:
            try:
                await self.store.delete_entities(org_id, EntityType.NAMED_ENTITY.value, delete_ids)
            except Exception as exc:
                self.logger.warning(
                    "named_entities.consolidation.vector_delete_failed org=%s entity=%s error=%s",
                    org_id, delete_ids[0], type(exc).__name__,
                )
                delete_ok = False
        if winner_doc is not None and winner_doc.merge_pending_vector_sync_json:
            write_now = self.now_ms() if now is None else now
            deleted_set = set(delete_ids) if delete_ok else set()
            for attempt in range(4):
                cur_doc = winner_doc if attempt == 0 else (await self._nodes_by_id(org_id, [winner_key])).get(winner_key)
                if cur_doc is None or not cur_doc.merge_pending_vector_sync_json:
                    break
                cur_raw = cur_doc.merge_pending_vector_sync_json
                cur_pending = _parse_json_dict(cur_raw)
                rem_refresh = bool(cur_pending.get("refresh")) and not (refresh_ok and cur_raw == raw_pending)
                rem_delete_ids = sorted({
                    str(x)
                    for x in cur_pending.get("deleteIds") or ()
                    if isinstance(x, str) and x and str(x) not in deleted_set
                })
                next_payload = (
                    {"refresh": rem_refresh, "deleteIds": rem_delete_ids}
                    if (rem_refresh or rem_delete_ids)
                    else None
                )
                applied = await self.graph.update_node_fields_if_match(
                    winner_key,
                    CollectionNames.NAMED_ENTITIES.value,
                    {MERGE_PENDING_VECTOR_SYNC_FIELD: _dump_json_dict(next_payload), "updatedAtTimestamp": write_now},
                    {MERGE_PENDING_VECTOR_SYNC_FIELD: cur_raw},
                )
                if applied:
                    break
        return bool(refresh_ok and delete_ok)

    async def _sync_vectors_on_merge(
        self,
        org_id: str,
        kind_str: str,
        winner_key: str,
        loser_key: str,
        *,
        now: int | None = None,
    ) -> bool:
        return await self._flush_pending_vector_sync(
            org_id,
            winner_key,
            kind_str=kind_str,
            fallback_delete_ids=(loser_key,),
            now=now,
        )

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
