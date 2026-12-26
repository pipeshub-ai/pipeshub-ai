"""``EntityResolver``: map extracted taxonomy names to canonical per-org nodes.

Runs once per record, after classification and before any write. The
record keeps the names extracted from its own content; the resolution decides
which canonical node each of them links to in the graph and the entity index.
See the package docstring for the three tiers.

Failure policy: a lookup that could not run is never read as "no match".
A vector or graph lookup that still fails after one retry raises
``EntityLookupUnavailableError`` before anything is written, and the record's
enrichment is redelivered (``app.modules.entity_resolution.lookup``); in
``SHADOW`` mode it is logged. A model failure never fails the record: the names
of that call become new nodes and a counter is bumped.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any, TypeVar

from langchain_core.messages import HumanMessage

from app import platform_events
from app.exceptions.indexing_exceptions import EntityLookupUnavailableError
from app.modules.entity_resolution.keys import taxonomy_node_key
from app.modules.entity_resolution.languages import canonical_language
from app.modules.entity_resolution.lookup import run_lookup
from app.modules.entity_resolution.models import (
    CATEGORY,
    LANGUAGE,
    MAX_ALIASES_PER_NODE,
    ORGANIZATION,
    SUBCATEGORY_CHAIN,
    TOPIC,
    EntityResolution,
    ExtractedName,
    MergeDecision,
    MergeDecisions,
    ResolutionMode,
    ResolutionStats,
    ResolvedEntity,
    TaxonomyKind,
    WinnerCandidate,
    name_key,
)
from app.modules.entity_resolution.normalizer import (
    display_form,
    is_acceptable_name,
    normalize_name,
    spelling_key,
)
from app.modules.entity_resolution.organizations import usable_organization_names
from app.modules.entity_resolution.prompt import build_prompt, candidate_handles
from app.modules.pipeline.ai_mode import KNOWLEDGE, indexing_allows
from app.services.graph_db.taxonomy import MAX_MERGE_REDIRECT_HOPS, MERGED_INTO_FIELD
from app.services.model_identity.errors import recovered_refusals
from app.utils.aimodels import INDEXING_SDK_RETRIES
from app.utils.llm import get_llm_for_role
from app.utils.streaming import invoke_with_structured_output_and_reflection

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

    from langchain_core.language_models import BaseChatModel

    from app.config.configuration_service import ConfigurationService
    from app.models.blocks import SemanticMetadata
    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.modules.transformers.transformer import TransformContext
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

T = TypeVar("T")

LLM_ROLE = "indexing"

# Bounds each provider call of the merge decision, not the wait for the shared
# indexing model slot: a busy slot is backpressure, and timing it out would make
# every unresolved name of the record a new node for good.
MERGE_CALL_TIMEOUT_SECONDS = 60.0

# Existing nodes offered to the model per unresolved name. Measured on the
# resolution eval: the right node is first 90% of the time and within the
# top 3 every time (tests/evals/entity_resolution, KG-12).
MERGE_CANDIDATES = 3

# How long an org's name is reused to filter the org out of the
# organisations its own documents name.
ORG_NAME_TTL_SECONDS = 600.0


class EntityResolver:
    """Resolves one record's taxonomy names. Safe to share across records.

    Always on: the default mode is ``APPLY``. ``SHADOW`` and ``OFF`` exist for
    tests and for callers that construct the resolver themselves.
    """

    def __init__(
        self,
        logger: logging.Logger,
        config_service: ConfigurationService,
        graph_provider: IGraphDBProvider,
        entity_vector_store: EntityVectorStore | None = None,
        *,
        mode: ResolutionMode = ResolutionMode.APPLY,
        max_aliases: int = MAX_ALIASES_PER_NODE,
    ) -> None:
        self.logger = logger
        self.config_service = config_service
        self.graph_provider = graph_provider
        self.entity_vector_store = entity_vector_store
        self.mode = ResolutionMode(mode)
        self.max_aliases = max_aliases
        # Keyed by org: each org can configure its own model for this role.
        self._llms: dict[str, BaseChatModel] = {}
        self._llm_lock = asyncio.Lock()
        self._org_names: dict[str, tuple[str, float]] = {}

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def resolve(self, ctx: TransformContext) -> EntityResolution | None:
        """Resolve ``ctx.record.semantic_metadata``.

        In ``APPLY`` mode the metadata keeps the record's own cleaned names
        (blank, invalid and repeated ones dropped, languages in their ISO
        form) and the resolution is attached to ``ctx.entity_resolution``.
        Returns the resolution (also in shadow mode) or ``None`` when nothing
        ran.
        """
        mode = self.mode
        if mode is ResolutionMode.OFF:
            return None
        record = ctx.record
        metadata = getattr(record, "semantic_metadata", None)
        org_id = getattr(record, "org_id", None) or ""
        if metadata is None or not org_id:
            return None

        if mode is ResolutionMode.APPLY:
            # The labels are this record's own words whether or not
            # resolution succeeds, and they are stored either way.
            metadata.own_labels = True
        started = time.monotonic()
        stats = ResolutionStats()
        try:
            organizations = await self._organization_names(org_id, record, metadata)
            names, resolution = await self._resolve(org_id, metadata, mode, stats, organizations)
        except EntityLookupUnavailableError:
            self.logger.warning(
                "entity_resolution deferred: a lookup could not run mode=%s org=%s record=%s %s",
                mode.value, org_id, getattr(record, "id", "?"),
                " ".join(f"{k}={v}" for k, v in stats.as_dict().items()),
            )
            if mode is ResolutionMode.SHADOW:
                return None
            raise
        except Exception:
            if mode is ResolutionMode.SHADOW:
                self.logger.warning(
                    "entity_resolution shadow failed for record %s",
                    getattr(record, "id", "?"), exc_info=True,
                )
                return None
            raise
        stats.latency_ms = int((time.monotonic() - started) * 1000)
        platform_events.emit("entity_resolution.record.resolved", mode=mode.value, duration_seconds=time.monotonic() - started)

        if mode is ResolutionMode.APPLY:
            self._keep_own_names(metadata, names)
            ctx.entity_resolution = resolution
        else:
            self.logger.info(
                "entity_resolution shadow org=%s record=%s decisions=%s",
                org_id, getattr(record, "id", "?"),
                json.dumps(resolution.decisions_for_log(), ensure_ascii=False),
            )
        self.logger.info(
            "entity_resolution mode=%s org=%s record=%s %s",
            mode.value, org_id, getattr(record, "id", "?"),
            " ".join(f"{k}={v}" for k, v in stats.as_dict().items()),
        )
        return resolution

    # ------------------------------------------------------------------
    # Pipeline
    # ------------------------------------------------------------------

    async def _resolve(
        self,
        org_id: str,
        metadata: SemanticMetadata,
        mode: ResolutionMode,
        stats: ResolutionStats,
        organizations: list[str] | None = None,
    ) -> tuple[list[ExtractedName], EntityResolution]:
        resolution = EntityResolution(org_id=org_id, mode=mode, stats=stats)
        names = self._collect_names(metadata, stats, organizations or [])

        existing = await self._tier0(org_id, names, stats)
        unresolved: list[ExtractedName] = []
        for name in names:
            node = existing.get((name.kind.collection, name.normalized))
            if node is None:
                if name.kind is LANGUAGE:
                    # Languages are a closed set mapped through the ISO table;
                    # a miss is simply a new per-org node, never a model call.
                    self._new_entity(org_id, resolution, name, name.display, name.normalized)
                else:
                    unresolved.append(name)
                continue
            stats.tier0_hits += 1
            entity = self._existing_entity(resolution, name.kind, node, decision="exact")
            self._attach(resolution, name, entity)

        candidates = await self._tier1(org_id, unresolved, stats)
        decisions = await self._tier2(org_id, metadata, unresolved, candidates, stats)
        await self._apply_decisions(org_id, resolution, unresolved, candidates, decisions)
        await self._follow_merge_redirects(org_id, resolution, names)

        self._record_outcomes(resolution)
        return names, resolution

    async def _follow_merge_redirects(
        self, org_id: str, resolution: EntityResolution, names: list[ExtractedName],
    ) -> None:
        """Send a new name whose deterministic key is a merged-away node to
        the node it was merged into.

        Tier 0 skips merged nodes, so their names come back as new, with the
        merged node's own key; creating "it" would be a no-op and the record
        would link to the hidden node. One lookup per collection with new
        names; one that cannot run raises, since keeping the names new would
        link the record to a hidden node.
        """
        new_by_collection: dict[str, list[ResolvedEntity]] = {}
        for entity in resolution.entries.values():
            # Organisations are never merged into one another (no redirects).
            if entity.is_new and entity.kind is not ORGANIZATION:
                new_by_collection.setdefault(entity.kind.collection, []).append(entity)
        by_index = {name.index: name for name in names}
        for collection, entities in new_by_collection.items():
            targets = await self._graph_lookup(
                "redirect",
                lambda collection=collection, entities=entities: self._redirect_targets(
                    org_id, collection, [e.key for e in entities],
                ),
                resolution.stats,
            )
            for entity in entities:
                winner = targets.get(entity.key)
                if winner is None:
                    continue
                resolution.entries.pop((collection, entity.normalized), None)
                resolution.stats.new_nodes -= 1
                resolution.stats.merge_redirects += 1
                target = self._existing_entity(resolution, entity.kind, winner, decision="redirect")
                for index, assigned in list(resolution.assignments.items()):
                    if assigned is entity and index in by_index:
                        self._attach(resolution, by_index[index], target)

    async def _redirect_targets(
        self, org_id: str, collection: str, keys: list[str],
    ) -> dict[str, dict[str, Any]]:
        """``{key: winner node}`` for the ``keys`` that are merged nodes of
        ``org_id`` whose redirect chain ends at a live node of the org."""
        fields = ["id", "name", "aliases", "orgId", MERGED_INTO_FIELD]

        async def lookup(ids: set[str]) -> dict[str, dict[str, Any]]:
            rows = await self.graph_provider.get_nodes_by_field_in(
                collection, "id", sorted(ids), return_fields=fields, raise_on_error=True,
            )
            return {
                key: row for row in rows or []
                if (key := str(row.get("id") or row.get("_key") or "")) and row.get("orgId") == org_id
            }

        # Every chain advances together, one lookup per hop for all keys.
        at: dict[str, str] = {}
        seen: dict[str, set[str]] = {}
        for key, row in (await lookup(set(keys))).items():
            if hop := row.get(MERGED_INTO_FIELD):
                at[key], seen[key] = str(hop), {key}
        out: dict[str, dict[str, Any]] = {}
        while at:
            nodes = await lookup(set(at.values()))
            moving: dict[str, str] = {}
            for key, hop in at.items():
                node = nodes.get(hop)
                if node is None:
                    continue
                if not node.get(MERGED_INTO_FIELD):
                    out[key] = {**node, "id": hop}
                    continue
                seen[key].add(hop)
                nxt = str(node[MERGED_INTO_FIELD])
                if nxt not in seen[key] and len(seen[key]) <= MAX_MERGE_REDIRECT_HOPS:
                    moving[key] = nxt
            at = moving
        return out

    # ---- collection --------------------------------------------------

    def _collect_names(
        self, metadata: SemanticMetadata, stats: ResolutionStats, organizations: list[str] = (),
    ) -> list[ExtractedName]:
        """Clean and dedupe the resolvable names, in metadata order.

        Subcategories keep their chain semantics: a level is only kept when
        every level above it was kept, matching how the graph transformer
        links them.
        """
        names: list[ExtractedName] = []
        seen: set[tuple[str, str]] = set()

        def add(kind: TaxonomyKind, raw: object) -> bool:
            if not isinstance(raw, str):
                return False
            stats.names_seen += 1
            if not is_acceptable_name(normalize_name(raw)):
                stats.names_dropped += 1
                return False
            normalized = name_key(kind.collection, raw)
            dedupe_key = (kind.collection, normalized)
            if dedupe_key in seen:
                stats.names_deduped += 1
                return False
            seen.add(dedupe_key)
            names.append(
                ExtractedName(
                    index=len(names),
                    kind=kind,
                    raw=raw,
                    display=display_form(raw),
                    normalized=normalized,
                )
            )
            return True

        categories = metadata.categories or []
        category_kept = bool(categories) and add(CATEGORY, categories[0])

        # The chain hangs off the category (the graph links level 1 to it),
        # so without a category no level is kept either.
        chain_values = (
            metadata.sub_category_level_1,
            metadata.sub_category_level_2,
            metadata.sub_category_level_3,
        ) if category_kept else ()
        for kind, value in zip(SUBCATEGORY_CHAIN, chain_values):
            if not value or not add(kind, value):
                break

        for topic in metadata.topics or []:
            add(TOPIC, topic)

        for raw in metadata.languages or []:
            if isinstance(raw, str) and (language := canonical_language(raw)):
                add(LANGUAGE, language)

        for raw in organizations:
            add(ORGANIZATION, raw)
        return names

    async def _organization_names(self, org_id: str, record: object, metadata: SemanticMetadata) -> list[str]:
        """The organisations ``metadata`` names that are worth resolving: not
        the org itself, not the application the record came from."""
        names = list(getattr(metadata, "organizations", None) or [])
        if not names:
            return []
        connector = getattr(record, "connector_name", None)
        return usable_organization_names(
            names, org_name=await self._org_name(org_id),
            connector_name=str(getattr(connector, "value", connector) or ""),
        )

    async def _org_name(self, org_id: str) -> str:
        cached = self._org_names.get(org_id)
        if cached is not None and time.monotonic() - cached[1] < ORG_NAME_TTL_SECONDS:
            return cached[0]
        try:
            doc = await self.graph_provider.get_document(org_id, ORGANIZATION.collection)
        except Exception:
            # Unfiltered for this record: at worst the org becomes one of
            # its own organisations, which the next lookup stops.
            self.logger.warning("entity_resolution: org name lookup failed for org %s", org_id, exc_info=True)
            return ""
        name = str((doc or {}).get("name") or "")
        self._org_names[org_id] = (name, time.monotonic())
        return name

    # ---- tier 0 ------------------------------------------------------

    async def _graph_lookup(
        self, lookup: str, call: Callable[[], Awaitable[T]], stats: ResolutionStats,
    ) -> T:
        def failed() -> None:
            stats.graph_failures += 1

        return await run_lookup(call, lookup=lookup, logger=self.logger, on_failure=failed)

    async def _tier0(
        self, org_id: str, names: list[ExtractedName], stats: ResolutionStats,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        by_collection: dict[str, list[str]] = {}
        for name in names:
            by_collection.setdefault(name.kind.collection, []).append(name.normalized)
        return await self._lookup_existing(org_id, by_collection, stats)

    async def _lookup_existing(
        self, org_id: str, by_collection: dict[str, list[str]], stats: ResolutionStats,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for collection, normalized_names in by_collection.items():
            wanted = set(normalized_names)
            rows = await self._graph_lookup(
                "exact",
                lambda collection=collection, wanted=wanted: (
                    self.graph_provider.find_organizations(org_id, sorted(wanted))
                    if collection == ORGANIZATION.collection
                    else self.graph_provider.find_taxonomy_nodes(collection, org_id, sorted(wanted))
                ),
                stats,
            )
            nodes: list[tuple[dict[str, Any], str | None, list[str]]] = []
            for row in rows or []:
                key = row.get("id") or row.get("_key")
                if not key:
                    continue
                node = {
                    "id": str(key),
                    "name": row.get("name") or str(key),
                    "aliases": [str(a) for a in (row.get("aliases") or []) if a],
                }
                normalized = row.get("normalizedName")
                alias_forms = [str(a) for a in (row.get("normalizedAliases") or []) if a]
                nodes.append((node, str(normalized) if normalized else None, alias_forms))
            # A node reached by its own name wins over one reached by an alias;
            # among nodes sharing an alias the lowest key wins, whatever order
            # the provider returned them in. A connector's account wins over
            # an organisation extraction made under the same key.
            if collection == ORGANIZATION.collection:
                nodes.sort(key=lambda entry: (
                    entry[0]["id"] == taxonomy_node_key(org_id, collection, entry[1] or ""), entry[0]["id"],
                ))
            else:
                nodes.sort(key=lambda entry: entry[0]["id"])
            for node, normalized, _alias_forms in nodes:
                if normalized in wanted:
                    found.setdefault((collection, normalized), node)
            for node, _normalized, alias_forms in nodes:
                for alias in alias_forms:
                    if alias in wanted:
                        found.setdefault((collection, alias), node)
        return found

    # ---- tier 1 ------------------------------------------------------

    async def _tier1(
        self, org_id: str, unresolved: list[ExtractedName], stats: ResolutionStats
    ) -> dict[int, tuple[WinnerCandidate, ...]]:
        """Up to ``MERGE_CANDIDATES`` live nodes per unresolved name, best
        first. The right node is often second (KG-12), so one is not enough.
        Raises ``EntityLookupUnavailableError`` when a search or the winner
        check cannot run: those names are not known to be new."""
        offered: dict[int, tuple[WinnerCandidate, ...]] = {n.index: () for n in unresolved}
        if self.entity_vector_store is None or not unresolved:
            return offered

        groups: dict[tuple[str, str | None], list[ExtractedName]] = {}
        for name in unresolved:
            groups.setdefault((name.kind.entity_type.value, name.kind.level), []).append(name)

        store = self.entity_vector_store

        def vector_failed() -> None:
            stats.vector_failures += 1

        for (entity_type, level), group in groups.items():
            matches = await run_lookup(
                lambda group=group, entity_type=entity_type, level=level: store.find_candidates(
                    [n.display for n in group], org_id, entity_type, level=level, k=MERGE_CANDIDATES,
                ),
                lookup="candidates",
                logger=self.logger,
                on_failure=vector_failed,
            )
            found: dict[int, list[WinnerCandidate]] = {}
            for name, name_matches in zip(group, matches):
                for match in name_matches or []:
                    winner = self._winner_from_match(match, entity_type, level)
                    if winner is not None:
                        found.setdefault(name.index, []).append(winner)
            if not found:
                continue
            live = await self._live_node_ids(
                org_id, group[0].kind.collection,
                {w.entity_id for winners in found.values() for w in winners},
                stats,
            )
            for index, winners in found.items():
                kept = tuple(w for w in winners if w.entity_id in live)
                stats.stale_winners += len(winners) - len(kept)
                if kept:
                    stats.winners_offered += 1
                    offered[index] = kept
        return offered

    async def _live_node_ids(
        self, org_id: str, collection: str, ids: set[str], stats: ResolutionStats,
    ) -> set[str]:
        """The ``ids`` that are canonical nodes of ``org_id`` in the graph.

        The vector store can point at a node that was deleted, or at a legacy
        node shared across orgs (created before resolution, or copied onto a
        duplicate); merging into either would write this org's aliases where
        they do not belong. A check that cannot run raises like a failed
        vector lookup, and is counted as an error rather than as stale winners.
        """
        rows = await self._graph_lookup(
            "winner_check",
            lambda: self.graph_provider.get_nodes_by_field_in(
                collection, "id", sorted(ids),
                return_fields=["id", "orgId", "normalizedName", "mergedInto", "parentOrgId", "isExternal"],
                raise_on_error=True,
            ),
            stats,
        )
        if collection == ORGANIZATION.collection:
            # The org's external organisations; the org itself and
            # other orgs' accounts share the collection.
            live = {
                str(row.get("id") or row.get("_key"))
                for row in rows or []
                if (row.get("id") or row.get("_key"))
                and row.get("parentOrgId") == org_id
                and row.get("isExternal") is True
            }
        else:
            live = {
                str(row.get("id") or row.get("_key"))
                for row in rows or []
                if (row.get("id") or row.get("_key"))
                and row.get("orgId") == org_id
                and row.get("normalizedName")
                and not row.get("mergedInto")
            }
        if ids - live:
            platform_events.emit("entity_resolution.names.fell_back", reason="stale_winner", count=len(ids - live))
        return live

    @staticmethod
    def _winner_from_match(
        match: dict[str, Any] | None, entity_type: str, level: str | None
    ) -> WinnerCandidate | None:
        if not match:
            return None
        if match.get("entityType") != entity_type:
            return None
        if (match.get("level") or None) != level:
            return None
        entity_id = match.get("entityId")
        if not entity_id:
            return None
        return WinnerCandidate(
            entity_id=str(entity_id),
            name=str(match.get("name") or entity_id),
            aliases=tuple(str(a) for a in (match.get("aliases") or []) if a),
        )

    # ---- tier 2 ------------------------------------------------------

    def _needs_model(
        self, unresolved: list[ExtractedName], candidates: dict[int, tuple[WinnerCandidate, ...]]
    ) -> bool:
        if any(candidates.get(n.index) for n in unresolved):
            return True
        per_kind: dict[str, int] = {}
        for name in unresolved:
            # Spellings of one organisation already share a key: new names
            # alone leave the model nothing to group.
            if name.kind is ORGANIZATION:
                continue
            per_kind[name.kind.collection] = per_kind.get(name.kind.collection, 0) + 1
        return any(count >= 2 for count in per_kind.values())

    async def _tier2(
        self,
        org_id: str,
        metadata: SemanticMetadata,
        unresolved: list[ExtractedName],
        candidates: dict[int, tuple[WinnerCandidate, ...]],
        stats: ResolutionStats,
    ) -> dict[int, MergeDecision]:
        if not unresolved or not self._needs_model(unresolved, candidates):
            return {}
        if not await self._model_allowed(org_id):
            # The names stay unresolved and become new nodes, as when the model call fails.
            platform_events.emit("entity_resolution.names.fell_back", reason="ai_mode", count=len(unresolved))
            return {}
        stats.model_calls += 1
        prompt = build_prompt(metadata.summary, unresolved, candidates)
        with recovered_refusals():
            try:
                llm = await self._get_llm(org_id)
                response = await invoke_with_structured_output_and_reflection(
                    llm, [HumanMessage(content=prompt)], MergeDecisions,
                    call_timeout=MERGE_CALL_TIMEOUT_SECONDS,
                )
            except Exception:
                response = None
                self.logger.warning("entity_resolution: merge model call raised", exc_info=True)
        if response is None:
            # Rebuilt from current config on the next record, so a replaced or
            # re-keyed indexing model is picked up without a restart.
            self._llms.pop(org_id, None)
            stats.model_failures += 1
            platform_events.emit("entity_resolution.model.called", result="failed")
            platform_events.emit("entity_resolution.names.fell_back", reason="model_error", count=len(unresolved))
            return {}
        valid_indexes = {n.index for n in unresolved}
        node_ids = {handle: node_id for node_id, handle in candidate_handles(unresolved, candidates).items()}
        decisions: dict[int, MergeDecision] = {}
        for answer in response.decisions:
            if answer.i in valid_indexes and answer.i not in decisions:
                decisions[answer.i] = answer.model_copy(
                    update={"target": node_ids.get(answer.target, answer.target)},
                )
        if not decisions:
            # Parsed, but answered nothing it was asked: every name falls back
            # to new, and the model is rebuilt, exactly as when the call fails.
            self._llms.pop(org_id, None)
            stats.model_failures += 1
            platform_events.emit("entity_resolution.model.called", result="empty")
            platform_events.emit("entity_resolution.names.fell_back", reason="model_empty", count=len(unresolved))
            return {}
        platform_events.emit("entity_resolution.model.called", result="ok")
        return decisions

    async def _model_allowed(self, org_id: str) -> bool:
        """Whether the org's AI mode lets indexing merge names with the model (``knowledge``). A mode that cannot be
        decided makes no call: the names fall back to new nodes, never to a guess."""
        try:
            return await indexing_allows(KNOWLEDGE, org_id)
        except Exception as exc:
            self.logger.warning("entity_resolution.ai_mode_unknown", extra={"error_type": type(exc).__name__})
            return False

    async def _get_llm(self, org_id: str) -> BaseChatModel:
        llm = self._llms.get(org_id)
        if llm is not None:
            return llm
        async with self._llm_lock:
            llm = self._llms.get(org_id)
            if llm is None:
                llm = await self._load_llm(org_id)
                self._llms[org_id] = llm
        return llm

    async def _load_llm(self, org_id: str) -> BaseChatModel:
        llm, _ = await get_llm_for_role(
            self.config_service, LLM_ROLE, reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
        )
        return llm

    # ---- decisions ---------------------------------------------------

    async def _apply_decisions(
        self,
        org_id: str,
        resolution: EntityResolution,
        unresolved: list[ExtractedName],
        candidates: dict[int, tuple[WinnerCandidate, ...]],
        decisions: dict[int, MergeDecision],
    ) -> None:
        stats = resolution.stats
        by_index = {n.index: n for n in unresolved}
        parent: dict[int, int] = {n.index: n.index for n in unresolved}

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[max(ra, rb)] = min(ra, rb)

        # Pointer decisions first: they only group items, they never pick a node.
        merged_to_winner: dict[int, WinnerCandidate] = {}
        proposed_new: dict[int, str] = {}
        for name in unresolved:
            decision = decisions.get(name.index)
            if decision is None:
                proposed_new[name.index] = ""
                continue
            if not decision.same:
                proposed_new[name.index] = decision.canonical_name or ""
                continue
            # The offered node is the stronger answer: an item pointer only
            # groups names that still need a node.
            winner = next(
                (c for c in candidates.get(name.index, ()) if c.entity_id == decision.target), None,
            )
            if winner is not None:
                merged_to_winner[name.index] = winner
                continue
            if decision.same_as_item >= 0:
                other = by_index.get(decision.same_as_item)
                if other is None or other.index == name.index or other.kind != name.kind:
                    stats.rejected_decisions += 1
                    platform_events.emit("entity_resolution.names.fell_back", reason="rejected_item")
                    proposed_new[name.index] = ""
                    continue
                union(name.index, other.index)
                continue
            stats.rejected_decisions += 1
            platform_events.emit("entity_resolution.names.fell_back", reason="rejected_target")
            proposed_new[name.index] = ""

        # Group members follow their component leader.
        components: dict[int, list[ExtractedName]] = {}
        for name in unresolved:
            components.setdefault(find(name.index), []).append(name)

        # Canonical display forms may name a node the raw spelling did not
        # match; look those up once, batched, before creating anything.
        proposals: dict[int, tuple[str, str]] = {}
        pending_lookup: dict[str, list[str]] = {}
        for leader, members in components.items():
            if any(m.index in merged_to_winner for m in members):
                continue
            head = min(members, key=lambda m: m.index)
            display, normalized = self._canonical_form(
                head, proposed_new.get(head.index, ""), stats,
            )
            proposals[leader] = (display, normalized)
            if (head.kind.collection, normalized) not in resolution.entries:
                pending_lookup.setdefault(head.kind.collection, []).append(normalized)
        looked_up = (
            await self._lookup_existing(org_id, pending_lookup, stats) if pending_lookup else {}
        )

        for leader, group in sorted(components.items()):
            members = sorted(group, key=lambda m: m.index)
            head = members[0]
            winner_members = [m for m in members if m.index in merged_to_winner]
            if winner_members:
                # Each name holds one pointer and a winner member holds none,
                # so a component reaches at most one winner member.
                winner = merged_to_winner[winner_members[0].index]
                entity = self._existing_entity(
                    resolution, head.kind,
                    {"id": winner.entity_id, "name": winner.name, "aliases": list(winner.aliases)},
                    decision="merge",
                )
                stats.merges += len(winner_members)
                stats.in_record_merges += len(members) - len(winner_members)
                for member in members:
                    self._attach(resolution, member, entity)
                continue

            display, normalized = proposals[leader]
            known = resolution.entries.get((head.kind.collection, normalized))
            if known is None:
                node = looked_up.get((head.kind.collection, normalized))
                if node is not None:
                    known = self._existing_entity(
                        resolution, head.kind, node, decision="canonical_exact"
                    )
                    stats.tier0_hits += 1
            if known is not None:
                entity = known
                for member in members:
                    self._attach(resolution, member, entity)
            else:
                entity = self._new_entity(org_id, resolution, head, display, normalized)
                for member in members[1:]:
                    self._attach(resolution, member, entity)
            stats.in_record_merges += len(members) - 1

    def _new_entity(
        self,
        org_id: str,
        resolution: EntityResolution,
        name: ExtractedName,
        display: str,
        normalized: str,
    ) -> ResolvedEntity:
        entity = ResolvedEntity(
            kind=name.kind,
            key=taxonomy_node_key(org_id, name.kind.collection, normalized),
            name=display,
            normalized=normalized,
            is_new=True,
            decision="new",
        )
        resolution.add(entity)
        resolution.stats.new_nodes += 1
        self._attach(resolution, name, entity)
        return entity

    def _canonical_form(
        self, head: ExtractedName, canonical_name: str, stats: ResolutionStats,
    ) -> tuple[str, str]:
        """The model's cleaned display form, if it only changes presentation.

        A form that adds or drops words would be looked up as an existing node
        the model was never offered, merging unvalidated; the prompt allows
        casing and punctuation fixes only, so that is all that is accepted.
        """
        if canonical_name:
            display = display_form(canonical_name)
            normalized = name_key(head.kind.collection, display)
            if is_acceptable_name(normalize_name(display)):
                if spelling_key(normalized) == spelling_key(head.normalized):
                    return display, normalized
                stats.rejected_decisions += 1
                platform_events.emit("entity_resolution.names.fell_back", reason="rejected_canonical")
        return head.display, head.normalized

    # ---- helpers -----------------------------------------------------

    def _existing_entity(
        self,
        resolution: EntityResolution,
        kind: TaxonomyKind,
        node: dict[str, Any],
        *,
        decision: str,
    ) -> ResolvedEntity:
        name = str(node.get("name") or node["id"])
        normalized = name_key(kind.collection, name)
        entity = resolution.entries.get((kind.collection, normalized))
        if entity is None:
            entity = ResolvedEntity(
                kind=kind,
                key=str(node["id"]),
                name=name,
                normalized=normalized,
                is_new=False,
                decision=decision,
                aliases=[str(a) for a in (node.get("aliases") or []) if a],
            )
            resolution.add(entity)
        return entity

    def _attach(
        self, resolution: EntityResolution, name: ExtractedName, entity: ResolvedEntity
    ) -> None:
        stats = resolution.stats
        resolution.assignments[name.index] = entity
        resolution.by_extracted[(name.kind.collection, name.normalized)] = entity
        entity.extracted_names.append(name.raw)
        if name.normalized == entity.normalized:
            return
        known = {name_key(entity.kind.collection, a) for a in entity.aliases}
        if name.normalized in known:
            return
        if len(entity.aliases) >= self.max_aliases:
            stats.alias_cap_hits += 1
            platform_events.emit("entity_resolution.names.fell_back", reason="alias_cap")
            return
        entity.aliases.append(name.display)
        entity.new_aliases.append(name.display)

    def _record_outcomes(self, resolution: EntityResolution) -> None:
        counts: dict[tuple[str, str], int] = {}
        for entity in resolution.entries.values():
            key = (entity.kind.entity_type.value, entity.decision)
            counts[key] = counts.get(key, 0) + len(entity.extracted_names)
        for (kind, outcome), count in counts.items():
            platform_events.emit("entity_resolution.names.resolved", kind=kind, outcome=outcome, count=count)
        platform_events.emit("entity_resolution.names.resolved", kind="any", outcome="dropped", count=resolution.stats.names_dropped)

    # ---- apply -------------------------------------------------------

    @staticmethod
    def _keep_own_names(metadata: SemanticMetadata, names: list[ExtractedName]) -> None:
        """Write back the record's own names, cleaned, in place: a canonical
        node's name is the spelling of whichever record created it, not
        necessarily this one's."""
        by_slot: dict[str, list[str]] = {}
        for name in names:
            by_slot.setdefault(name.kind.slot, []).append(name.display)

        metadata.categories = by_slot.get(CATEGORY.slot, [])[:1]
        chain = [by_slot.get(kind.slot, [None])[0] for kind in SUBCATEGORY_CHAIN]
        metadata.sub_category_level_1 = chain[0] or None
        metadata.sub_category_level_2 = (chain[1] if chain[0] else None) or None
        metadata.sub_category_level_3 = (chain[2] if chain[0] and chain[1] else None) or None
        metadata.topics = by_slot.get(TOPIC.slot, [])
        metadata.languages = by_slot.get(LANGUAGE.slot, [])
        if metadata.organizations is not None:
            metadata.organizations = by_slot.get(ORGANIZATION.slot, [])
        metadata.own_labels = True


__all__ = ["LLM_ROLE", "EntityResolver"]
