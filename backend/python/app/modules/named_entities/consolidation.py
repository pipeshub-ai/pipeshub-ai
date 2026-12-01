"""Background and operator consolidation for duplicate named entities.

Finds same-kind candidate pairs whose names or learned aliases share a prefix or
token-subset structure, gates on digits and live graph evidence (shared records
or co-mentions), confirms merges deterministically or via a fail-closed LLM
judge, moves mention and ``sameAs`` edges to the surviving node, records
reversible ``mergedInto``/``mergedAt`` redirects, learns aliases on the winner,
flattens redirect chains, and synchronises ``EntityVectorStore`` points.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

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

    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

MERGED_AT_FIELD = "mergedAt"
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
]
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
    )


def _alias_writes_for(kind: EntityKind, winner: NamedEntityNode, loser: NamedEntityNode) -> tuple[list[str], list[str]]:
    displays: list[str] = []
    keys: list[str] = []
    seen = {winner.norm_key, *winner.normalized_aliases}
    for raw in (loser.name, *loser.aliases):
        display = canonical_name(raw, kind)
        if not display:
            continue
        letters = display.replace("&", "").replace(".", "")
        if letters.isupper() and len(letters) < _MIN_ACRONYM_ALIAS:
            continue
        norm = norm_key_for(kind, display, None)
        if norm and norm not in seen:
            seen.add(norm)
            displays.append(display[:256])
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

    async def find_candidate_pairs(
        self,
        org_id: str,
        kinds: Sequence[str] | None = None,
        *,
        max_pairs: int | None = None,
    ) -> list[tuple[NamedEntityNode, NamedEntityNode]]:
        """Return bounded same-kind candidate pairs matching by prefix or token subset."""
        if not org_id:
            return []
        valid_kinds = validate_consolidation_kinds(kinds)
        nodes = await self._all_live_nodes(org_id, valid_kinds)
        cap = max(1, max_pairs if max_pairs is not None else self.max_pairs)

        by_kind: dict[str, list[NamedEntityNode]] = {}
        for node in nodes:
            by_kind.setdefault(node.kind, []).append(node)

        candidates: list[tuple[NamedEntityNode, NamedEntityNode]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for kind_str, group in sorted(by_kind.items()):
            kind = EntityKind(kind_str)
            ordered = sorted(group, key=lambda n: n.key)
            forms_by_idx = [_entity_token_forms(node, kind) for node in ordered]
            buckets: dict[str, list[int]] = {}
            for idx, forms in enumerate(forms_by_idx):
                for tok in _index_tokens_for_forms(forms):
                    buckets.setdefault(tok, []).append(idx)

            for bucket in buckets.values():
                if len(bucket) < 2 or len(bucket) > _MAX_TOKEN_BUCKET:
                    continue
                for pos, left_idx in enumerate(bucket):
                    left = ordered[left_idx]
                    for right_idx in bucket[pos + 1:]:
                        right = ordered[right_idx]
                        pair_key = (left.key, right.key)
                        if pair_key in seen_pairs:
                            continue
                        seen_pairs.add(pair_key)
                        if not digit_guard(left.name, right.name):
                            continue
                        if not _pair_matches_forms(forms_by_idx[left_idx], forms_by_idx[right_idx]):
                            continue
                        candidates.append((left, right))
                        if len(candidates) >= cap:
                            return candidates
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
        if winner.merged_into:
            raise ValueError(f"winner {winner.key!r} was already merged into {winner.merged_into!r}")
        if loser.merged_into:
            final = await self._final(org_id, loser.merged_into)
            if final != winner.key:
                raise ValueError(f"loser {loser.key!r} was merged into {loser.merged_into!r}")

        moved = await retry_named_entity_write(
            self.graph,
            lambda: self.graph.move_named_entity_mentions(
                org_id, loser.key, winner.key, set_merged_from=loser.key, dry_run=dry_run,
            ),
        )
        self.logger.info(
            "named_entities.consolidation.merge status=%s org=%s winner=%s loser=%s edges=%d",
            "planned" if dry_run else "applied", org_id, winner.key, loser.key, moved,
        )
        if dry_run:
            return NamedEntityMergeResult(winner.key, loser.key, moved, dry_run=True)

        kind = EntityKind(winner.kind)
        if kind in ALIAS_KINDS:
            displays, norm_aliases = _alias_writes_for(kind, winner, loser)
            if norm_aliases:
                await retry_named_entity_write(
                    self.graph,
                    lambda: self.graph.add_named_entity_aliases(
                        org_id, winner.kind, winner.key, displays, norm_aliases,
                    ),
                )

        if not loser.merged_into:
            now = self.now_ms()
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

        refreshed = await self._sync_vectors_on_merge(org_id, winner.kind, winner.key, loser.key)
        return NamedEntityMergeResult(winner.key, loser.key, moved, dry_run=False, index_refreshed=refreshed)

    async def unmerge(
        self,
        org_id: str,
        loser_key: str,
        *,
        dry_run: bool = True,
    ) -> NamedEntityMergeResult:
        """Reverse a merge of *loser_key* by restoring its provenance-marked edges."""
        if not org_id or not loser_key:
            raise ValueError("unmerge requires org_id and loser_key")
        nodes = await self._nodes_by_id(org_id, [loser_key])
        loser = nodes.get(loser_key)
        if loser is None:
            raise ValueError(f"named entity {loser_key!r} not found in org {org_id!r}")
        if not loser.merged_into:
            raise ValueError(f"named entity {loser_key!r} is not merged")

        survivor_key = await self._final(org_id, loser.merged_into)
        moved = await retry_named_entity_write(
            self.graph,
            lambda: self.graph.move_named_entity_mentions(
                org_id,
                survivor_key,
                loser.key,
                set_merged_from=None,
                only_merged_from=loser.key,
                dry_run=dry_run,
            ),
        )
        self.logger.info(
            "named_entities.consolidation.unmerge status=%s org=%s winner=%s loser=%s edges=%d",
            "planned" if dry_run else "applied", org_id, survivor_key, loser.key, moved,
        )
        if dry_run:
            return NamedEntityMergeResult(survivor_key, loser.key, moved, dry_run=True)

        now = self.now_ms()
        await retry_named_entity_write(
            self.graph,
            lambda: self.graph.update_node(
                loser.key,
                CollectionNames.NAMED_ENTITIES.value,
                {MERGED_INTO_FIELD: None, MERGED_AT_FIELD: None, "updatedAtTimestamp": now},
            ),
        )
        if loser.kind == EntityKind.ORGANIZATION.value:
            fresh = await self.graph.get_nodes_by_field_in(
                CollectionNames.NAMED_ENTITIES.value,
                "id",
                [survivor_key, loser.key],
                return_fields=["id", "orgId", "kind", "name", "aliases", MERGED_INTO_FIELD],
                raise_on_error=True,
            )
            await reconcile_org_links_for_entities(self.graph, org_id, fresh, dry_run=False)

        refreshed = await self._refresh_vector_entities(org_id, loser.kind, [survivor_key, loser.key])
        return NamedEntityMergeResult(survivor_key, loser.key, moved, dry_run=False, index_refreshed=refreshed)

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
        candidates = await self.find_candidate_pairs(org_id, kinds, max_pairs=max_pairs)
        if not candidates:
            return OrgConsolidationResult(dry_run=dry_run)
        evidence = await self.gather_evidence(org_id, candidates)
        if not evidence:
            return OrgConsolidationResult(candidates_checked=len(candidates), dry_run=dry_run)
        confirmed = await self.confirm_pairs(org_id, evidence)
        if not confirmed:
            return OrgConsolidationResult(candidates_checked=len(candidates), dry_run=dry_run)

        redirect_map: dict[str, str] = {}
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
            try:
                res = await self.merge(org_id, winner_key, loser_key, dry_run=dry_run)
            except ValueError as exc:
                self.logger.warning(
                    "named_entities.consolidation.merge_skipped org=%s winner=%s loser=%s error=%s",
                    org_id, winner_key, loser_key, type(exc).__name__,
                )
                continue
            results.append(res)
            edges_moved += res.edges_moved
            if not dry_run:
                redirect_map[loser_key] = winner_key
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

    async def _nodes_by_id(self, org_id: str, keys: list[str]) -> dict[str, NamedEntityNode]:
        if not keys:
            return {}
        rows = await self.graph.get_nodes_by_field_in(
            CollectionNames.NAMED_ENTITIES.value,
            "id",
            list(dict.fromkeys(keys)),
            return_fields=_NODE_FIELDS,
            raise_on_error=True,
        )
        out: dict[str, NamedEntityNode] = {}
        for row in rows or []:
            node = _node_from_row(org_id, row)
            if node is not None:
                out[node.key] = node
        return out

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
