"""The one pipeline from search hits to the units the model can be shown.

The search tool, first-turn prefetch and the legacy retrieval tool all go
through ``KnowledgeContextBuilder.build``, so they cannot drift apart:

    hits -> units -> rank, keep the best -> neighbours -> FK tables -> graph context

With an ``EvidencePlan`` (an org in a Private mode) the rank step is ``select_evidence``: rerank and cut to the
evidence budget, on the units of the records retrieval admitted, and no neighbours are added past that budget. The
enriched units are cut to that budget once more, so FK tables and graph headers cannot take the evidence past it.

A ``hosted`` plan (the standard mode's optional rerank) changes the order only: the caller's count is kept and
neighbours are added as without a plan.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from app.modules.retrieval import degraded_notice
from app.modules.retrieval.context.evidence import fit_to_budget, select_evidence
from app.modules.retrieval.context.hit_choice import keep_shown_locations, within_choice
from app.modules.retrieval.context.neighbours import expand_neighbours
from app.modules.retrieval.context.ranking import carrying_order, rank_units
from app.utils.chat_helpers import (
    enrich_records_with_address_links,
    enrich_records_with_graph_context,
    enrich_virtual_record_id_to_result_with_fk_children,
    folders_named,
    get_flattened_results,
    keep_record_text_inside_connection,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from app.config.configuration_service import ConfigurationService
    from app.modules.retrieval.context.evidence import EvidencePlan, SelectedEvidence
    from app.modules.retrieval.context.hit_choice import HitChoice
    from app.modules.retrieval.context.units import Unit
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.utils.chat_helpers import AdmitIds


@dataclass
class KnowledgeContext:
    ranked: list[Unit]
    """Chosen units, most relevant first; neighbours and FK tables after the hits."""
    virtual_record_id_to_result: dict[str, Any]
    """The records those units belong to, and nothing else."""
    selection: SelectedEvidence | None = None
    """How the evidence was chosen, when an ``EvidencePlan`` was given."""
    storage_incomplete: bool = False
    """A record of the results could not be read from storage (not one the store says is gone): the context is partial,
    and whoever shows it to the model must say so."""


def withholding(
    admit_ids: AdmitIds | None, withheld: Collection[str], graph_provider: IGraphDBProvider | None,
) -> AdmitIds:
    """``admit_ids`` that also leaves out every record whose virtual record id is in ``withheld``. A record with none
    (a folder, a group) is not one a review can name, and stays. Raises when the ids cannot be resolved, so the
    enrichment asking names nothing."""

    async def _admit(ids: set[str]) -> set[str] | None:
        held = await admit_ids(ids) if admit_ids is not None else None
        kept = set(ids if held is None else held)
        if not kept:
            return kept
        if graph_provider is None:
            raise RuntimeError("no graph to resolve the withheld records")
        vrid_of = await graph_provider.get_virtual_record_ids_for_record_ids(sorted(kept), raise_on_error=True)
        return {rid for rid in kept if (vrid_of or {}).get(rid) not in withheld}

    return _admit


async def keep_locations_not_withheld(records: Iterable[Any], admit: AdmitIds) -> None:
    """Takes the ``Location`` line out of each record's text that names a parent ``admit`` leaves out (a record the review
    withheld); a folder stays. When that cannot be told, no such line stays."""
    located = [r for r in records if isinstance(r, dict) and folders_named(r.get("context_metadata"))]
    if not located:
        return
    try:
        kept = await admit({i for r in located for i in folders_named(r["context_metadata"])})
    except Exception as exc:
        logger.warning("context.location_withheld_check_unavailable", extra={"error_class": type(exc).__name__})
        kept = set()
    for record in located:
        record["context_metadata"] = "\n".join(
            line for line in record["context_metadata"].split("\n") if kept is None or folders_named(line) <= kept
        )


class KnowledgeContextBuilder:
    def __init__(
        self,
        *,
        blob_store: BlobStorage,
        graph_provider: IGraphDBProvider | None,
        org_id: str,
        user_id: str,
        config_service: ConfigurationService | None = None,
        connection_sources: Mapping[str, Iterable[str]] | None = None,
        admit_ids: AdmitIds | None = None,
        choice: HitChoice | None = None,
    ) -> None:
        """``connection_sources`` is a connected app's limit, which keeps a
        parent outside it out of the graph context. ``admit_ids`` is the turn's
        people scope, which keeps out whatever it does not admit the same way.
        ``choice`` made the choice among the hits, and holds for what their
        headers name too."""
        self._connection_sources = connection_sources
        self._admit_ids = within_choice(choice, admit_ids)
        self._admit_links = within_choice(choice, admit_ids, around=True)
        self._choice = choice
        self._blob_store = blob_store
        self._graph_provider = graph_provider
        self._org_id = org_id
        self._user_id = user_id
        self._config_service = config_service

    async def build(
        self,
        search_results: list[dict[str, Any]],
        virtual_to_record_map: dict[str, Any],
        *,
        is_multimodal_llm: bool,
        max_units: int | None = None,
        include_fk_children: bool = False,
        withheld: Collection[str] = (),
        evidence: EvidencePlan | None = None,
    ) -> KnowledgeContext:
        """``max_units`` caps the units shown. Hits take it first; neighbours
        get only the slots the hits left, as they always did.

        ``include_fk_children`` adds the DDL of tables related by foreign key
        to any SQL table that was kept. ``withheld``: virtual record ids a review
        of the search left out; no enrichment names one (a related table, a
        parent, a relation or an address link).
        """
        records: dict[str, Any] = {}
        with degraded_notice.collect() as noted:
            units = await get_flattened_results(
                search_results,
                self._blob_store,
                self._org_id,
                is_multimodal_llm,
                records,
                virtual_to_record_map,
                graph_provider=self._graph_provider,
                user_id=self._user_id,
            )
        storage_incomplete = degraded_notice.STORAGE_UNAVAILABLE in noted
        units = [unit for unit in units if records.get(unit.get("virtual_record_id")) is not None]
        selection: SelectedEvidence | None = None
        if evidence is not None and evidence.hosted:
            # ``max_units`` is this caller's count for the merged results; the plan's is one search's.
            cap = max_units if max_units is not None else evidence.keep_max
            selection = await select_evidence(
                units, readable=virtual_to_record_map, records=records, plan=replace(evidence, keep_max=cap),
            )
            if selection.rerank.get("scored"):
                # A record too long to show whole is trimmed by score: the reranker's passage is the one kept.
                selection.units = carrying_order(selection.units)
            spare = None if max_units is None else max(max_units - len(selection.units), 0)
            ranked = expand_neighbours(selection.units, records, limit=spare)
        elif evidence is not None:
            selection = await select_evidence(
                units, readable=virtual_to_record_map, records=records, plan=evidence,
            )
            ranked = selection.units
        else:
            ranked = rank_units(units, max_units)
            spare = None if max_units is None else max(max_units - len(ranked), 0)
            ranked = expand_neighbours(ranked, records, limit=spare)

        kept = {unit.get("virtual_record_id") for unit in ranked}
        records = {vrid: record for vrid, record in records.items() if vrid in kept}
        admit_ids, admit_links = self._admit_ids, self._admit_links
        if withheld:
            # A record the review left out is not named inside a kept one either: not as its parent, relation or link.
            admit_ids = withholding(admit_ids, withheld, self._graph_provider)
            admit_links = withholding(admit_links, withheld, self._graph_provider)
        if include_fk_children:
            await enrich_virtual_record_id_to_result_with_fk_children(
                records, self._blob_store, self._org_id, self._graph_provider, ranked,
                user_id=self._user_id, connection_sources=self._connection_sources, withheld=withheld,
                admit_ids=self._admit_ids,
            )
        if ranked and self._graph_provider:
            await enrich_records_with_graph_context(
                records,
                self._graph_provider,
                ranked,
                virtual_to_record_map,
                blob_store=self._blob_store,
                org_id=self._org_id,
                config_service=self._config_service,
                user_id=self._user_id,
                connection_sources=self._connection_sources,
                admit_ids=admit_ids,
            )
            await enrich_records_with_address_links(
                records, self._graph_provider, self._org_id, user_id=self._user_id,
                connection_sources=self._connection_sources, admit_ids=admit_links,
            )
        await keep_record_text_inside_connection(
            records.values(), self._graph_provider, self._user_id, self._org_id, self._connection_sources,
            admit_ids=admit_ids,
        )
        await keep_shown_locations(self._choice, records.values())
        if withheld:
            await keep_locations_not_withheld(records.values(), withholding(None, withheld, self._graph_provider))
        if selection is not None and evidence is not None and evidence.evidence_tokens is not None:
            # Enrichment appended related tables and record headers past the first cut: the budget holds for what is shown.
            selection.units = ranked
            ranked = fit_to_budget(selection, records, evidence.evidence_tokens, evidence.query)
            kept = {unit.get("virtual_record_id") for unit in ranked}
            records = {vrid: record for vrid, record in records.items() if vrid in kept}
        return KnowledgeContext(
            ranked=ranked, virtual_record_id_to_result=records, selection=selection, storage_incomplete=storage_incomplete,
        )
