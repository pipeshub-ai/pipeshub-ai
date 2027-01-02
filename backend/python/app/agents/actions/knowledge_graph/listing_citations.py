"""Citations for what a listing shows about a record.

navigate and lookup_record show records' names, dates and statuses but none of
their content, so an answer built from them ("the latest checklist was created
on Oct 26") had nothing to cite. Each record they list gets a record-level
Citation ID: the citation opens that record and quotes the listing's own facts,
never words from inside the record.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.connectors.core.base.source_metadata import keep_shown_fields
from app.models.entities import learn_app_types, substitute_user_email
from app.modules.retrieval.selection_scope import connection_sources_of
from app.utils.chat_helpers import (
    CitationRefMapper,
    attach_connector_instance_names,
    build_record_page_web_url,
    resolve_frontend_url,
)
from app.utils.citations import LISTED_FACTS_KEY, listing_citation_url

from .ops.results import dedupe_append_tool_records
from .views import _compact_date

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from app.modules.agents.qna.chat_state import ChatState

    from .models import NodeRow

logger = logging.getLogger(__name__)

# Set on a state that renders a listing for an API caller rather than a chat
# answer: a Citation ID names a citation only an answer can resolve.
LISTING_CITATIONS_OFF_KEY = "listing_citations_off"

# Lines of `Record.to_llm_context()` that state facts about the record rather
# than identify it (ids, URLs, MIME type). The dates follow
# `RecordDates.header_lines`, which an uploaded file's header uses too.
_FACT_LINE_PREFIXES = (
    "Created At:", "Last Updated", "Document Date:", "File Last Modified:", "Uploaded At:", "* ",
)


def row_facts(row: NodeRow) -> str:
    """What a listing row states about its record, as the citation shows it."""
    created = _compact_date(row.source_created_at)
    modified = _compact_date(row.source_modified_at)
    facts = [
        f"{'Uploaded' if row.upload_dated else 'Created'} {created}" if created else None,
        f"modified {modified}" if modified and modified != created and not row.upload_dated else None,
        row.context_summary,
    ]
    return " · ".join(fact for fact in facts if fact)


def context_facts(context_block: str | None) -> str:
    """The fact lines of a record's `Record.to_llm_context()` block."""
    lines = (line.strip() for line in (context_block or "").splitlines())
    return " · ".join(line.removeprefix("* ") for line in lines if line.startswith(_FACT_LINE_PREFIXES))


async def cite_listed_records(
    state: ChatState,
    graph_provider: Any,  # noqa: ANN401
    org_id: str,
    facts: Mapping[str, str],
    shown: Callable[[Mapping[str, str]], Mapping[str, str]] | None = None,
) -> dict[str, str]:
    """Give each record in *facts* (Record ID -> what the listing says about it)
    a Citation ID. Returns Record ID -> Citation ID.

    A listing that may shorten what it shows passes *shown*: it is called with
    the Citation IDs, once they are known, and returns the facts as the listing
    then printed them, which the citations quote instead. A record it does not
    return was left out of the listing and is not cited.

    Only ever called with records the listing already checked the user may
    open. Returns nothing when the records cannot be loaded; the listing is
    then shown without Citation IDs, as before. Nothing either for a run that
    has no answer to cite into (``LISTING_CITATIONS_OFF_KEY``: an API route).

    A record the turn's own filters leave out (its people or dates, held the way
    ``fetch_record`` holds them) gets no Citation ID, so an answer never cites
    what a read of that record would refuse. The listing still shows the row.
    When the filters cannot be checked, no record is cited.
    """
    if not facts or state.get(LISTING_CITATIONS_OFF_KEY):
        return {}
    from app.agents.actions.knowledge_graph.ops.scope import ids_by_turn_filters

    try:
        kept = await ids_by_turn_filters(state, graph_provider, org_id, list(facts))
    except Exception:
        logger.warning("Could not check the turn's filters for %d listed records; none cited", len(facts), exc_info=True)
        return {}
    if kept is not None:
        facts = {rid: text for rid, text in facts.items() if rid in kept}
        if not facts:
            return {}
    frontend_url = await resolve_frontend_url(state.get("config_service"))
    try:
        docs = await graph_provider.get_records_by_record_ids(list(facts), org_id)
    except Exception:
        logger.warning("Could not load %d listed records to cite", len(facts), exc_info=True)
        return {}

    listed: dict[str, dict[str, Any]] = {}
    for doc in docs or []:
        record_id = doc.get("_key") or doc.get("id")
        if record_id in facts:
            listed[record_id] = {**doc, "id": record_id, LISTED_FACTS_KEY: facts[record_id]}
            listed[record_id].pop("sourceAttributes", None)  # the run's journal keeps this copy, and no citation shows them
            link = doc.get("webUrl")
            if isinstance(link, str):  # a shared mailbox's link opens as the person who asked
                listed[record_id]["webUrl"] = substitute_user_email(link, state.get("user_email"), doc.get("connectorName"))
    await keep_shown_fields(listed.values())
    urls = {rid: listing_citation_url(build_record_page_web_url(frontend_url, rid)) for rid in listed}
    listed = {rid: doc for rid, doc in listed.items() if urls[rid]}
    if not listed:
        return {}
    await attach_connector_instance_names(graph_provider, listed.values(), connection_sources_of(state.get("filters")))
    await learn_app_types(graph_provider, [doc.get("connectorId") for doc in listed.values()])

    ref_mapper = state.get("citation_ref_mapper")
    if not isinstance(ref_mapper, CitationRefMapper):
        ref_mapper = state["citation_ref_mapper"] = CitationRefMapper()
    # A record listed again keeps one copy that quotes every listing: its Citation
    # ID is the same, and the answer may cite what either listing said (an amount
    # one matched, the entity another connected it to).
    refs = {rid: ref_mapper.get_or_create_ref(urls[rid]) for rid in listed}
    if shown is not None:
        printed = shown(refs)
        listed = {rid: {**doc, LISTED_FACTS_KEY: printed[rid]} for rid, doc in listed.items() if rid in printed}
        refs = {rid: ref for rid, ref in refs.items() if rid in listed}
    from app.modules.agents.privacy.ledger import note_shown

    # A citation quotes the listing's facts about each of these records.
    note_shown(records=list(listed))
    state["tool_records"] = dedupe_append_tool_records(state.get("tool_records"), list(listed.values()))
    return refs
