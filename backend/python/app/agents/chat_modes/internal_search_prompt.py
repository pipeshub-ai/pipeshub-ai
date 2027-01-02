"""The enterprise-search (`internal_search`) mode text.

With ANSWER_COMPOSITION_RULES and THOROUGH_RETRIEVAL both off it is the
grounding and fetch paragraphs alone, byte for byte what this mode has always
sent. Each switch adds its own paragraphs; the result depends only on the
switches and on whether the entity tools are granted, never on the question.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.agents.actions.knowledge_graph.ops.fetch import FETCH_RECORD_TOOL_NAME
from app.modules.agents.record_escalation.policy import FULL_READ_SKIP

if TYPE_CHECKING:
    from collections.abc import Mapping

_GROUNDING = (
    "Answer ONLY from the organization's internal knowledge base / provided context and "
    "attachments. Do not use your own training knowledge to answer factual questions. If the "
    "answer is not present in the retrieved context, say so explicitly rather than guessing. "
    "Once you have read the records the answer rests on (or there is nothing further to fetch), if "
    "they only mention or use a term without explaining it, say the documents do "
    "not explain it (you may describe how they use it). Never supply a definition or fact from "
    "your own knowledge as if the documents stated it, and never cite a block for something it "
    "does not say."
)

_FETCH_WHEN_NEEDED = (
    "The context you are given contains the most relevant BLOCKS from each document — not "
    "the full documents. For questions that can be answered by locating the right passage "
    "(a date, a name, a number, a status), the blocks are sufficient. For questions that "
    "need whole-document content — a summary, what the risks or key points are, a review, "
    "a comparison, anything covering all of something — a handful of blocks cannot support "
    "the answer. When a candidate list appears below the context blocks showing how much of "
    "each record you hold (\"you have N of M blocks\"), call "
    f"`{FETCH_RECORD_TOOL_NAME}` "
    "with those record IDs before answering."
)

# A block can hold an outdated value, half a list, or a step without its
# conditions; "blocks are sufficient for a single fact" let answers rest on one.
_READ_IN_FULL = (
    "The context you are given contains the most relevant BLOCKS from each document — not "
    "the full documents. Before answering, read in full the records your answer will rest "
    f"on: in ONE `{FETCH_RECORD_TOOL_NAME}` call, pass the IDs of the records that are "
    "about the specific thing the question asks (usually one to three; skip records "
    "that only share words with it). Do this for a single fact too: a block can hold an "
    "outdated value, part of a list, or a step without its conditions, and the rest of the "
    f"record settles which. Skip it only when {FULL_READ_SKIP} "
    "(the candidate list below the context shows \"you have N of M blocks\"). If a fetched "
    "record comes back with blocks not shown and the part you need could be among them, read "
    "on with `start_block` before answering. A record listed in results with no blocks shown "
    "has not been read."
)

_SEARCH_AGAIN = (
    "That first context comes from one search worded like the question, and documents "
    "rarely use the question's wording. Before answering, check that it states each thing "
    "the question asks for; for any part it does not, search again in the terms a document "
    "would use — the system, team, customer, ticket or incident id, product name, or a "
    "synonym for the question's phrasing — rather than answering around the gap."
)

# Only when the entity tools are granted: the mode text is not filtered by the
# grant the way Finding Information is, so it must not name a withheld tool.
# `find_records_by_entity` is left to `search_entities`' own schema: it is
# granted only once that tool has returned an entity id.
_SEARCH_ENTITIES = (
    " When the question names a specific team, customer, project, product, system or "
    "document, also look it up with `knowledgegraph__search_entities` (in a document's terms "
    "once you have seen them) and reach the records tagged with the matching entity through "
    "`knowledgegraph__search` with `entity_ids`."
)

_LIST_THE_SET = (
    " For a question about all, each, every or \"across\" something, one search returns a "
    "sample, not the set: list the records of the folder (`knowledgegraph__list_files`, "
    "`knowledgegraph__navigate`){or_entity} the question covers instead of sampling with more "
    "searches, and fetch the listed records the answer needs. Only where there is no such "
    "folder{or_entity}, keep searching with different terms until new searches stop turning "
    "up new records."
)

_COMPOSE = (
    "Compose the answer so it stands on its own for someone who has not read the question. "
    "Its first sentence gives the direct answer together with what it is about — the "
    "customer, incident, system, meeting, document or time window asked about, in the "
    "question's words, with the source's name in parentheses where it differs — so \"In the "
    "March 3 capacity incident, the SLA was breached for about 45 minutes\", not \"About 45 "
    "minutes\". Correct the question's premise only where that changes the answer, never "
    "silently. Then what the sources attach to it — who said or decided it, in which "
    "thread, ticket, meeting or document, and when, named in the prose "
    "(a citation marker alone does not say who; when a fact comes from a chat message, "
    "meeting turn or email, name the person or bot who said it); numbers, names, versions "
    "and thresholds exactly as the source states them, with their qualifiers (never round, "
    "re-bound or paraphrase a value: \"150 ms\" is not \"below 150 ms\", \"about\", \"at "
    "most\" and AND/OR conditions stay as written); and the conditions, exceptions, owners "
    "and follow-ups the source ties to them. Cover every part the question names, at the "
    "depth it needs, and stop there: no sections it did not ask for (background, related "
    "checks, next steps). For a procedure, checklist or policy, give every step or "
    "requirement of the record that defines it for the exact scope asked about (product, "
    "deployment mode, region, customer) — not a blend of several records' versions, which "
    "states rules that no source holds."
)

_SEEK_OTHER_VERSIONS = (
    "When the question asks about a discrepancy, a change over time, or what different "
    "people, teams or sources said — or once you have found one source's value for "
    "something several threads, emails or meetings discuss — search for other sources on "
    "the same subject before answering, and report each version with its source."
)

_REPORT_VERSIONS = (
    "When the question asks about a discrepancy, a change over time, or what different "
    "people, teams or sources said, report each version with its source."
)

# Supersession, then scope, then corroboration, then recency: "authoritative or
# most recent" let a formal page beat the draft that explicitly replaced it.
# Recency was read off knowledge-base upload times, which order uploads, not documents.
# It ranks the values; the always-on DISAGREEING_SOURCES_RULE still has every
# value stated and cited, so the two never disagree.
_RESOLVE_CONFLICTS = (
    "When sources disagree, still give each value with its citation; to say which one "
    "applies, prefer in order: a record saying it updates, corrects or replaces the other "
    "(updated, final, vN, deprecated, change log); a narrower record applying a broader rule "
    "to the exact scope asked (an ADR or exception under a standard); the value most "
    "independent sources state; the most recent, by a date the record states or its source "
    "system gives it (an upload time is neither). Title or formality never decides. Name "
    "each other version as a labelled difference: what it said, where, and why it was not "
    "used. When none of these settles it, say the sources disagree and leave it open."
)

# A looser mention in the same record (a weekday beside a dated deadline) was
# being reported as a rival value, which reads as an unresolved contradiction;
# a different person's value in the same thread or meeting is still a version,
# and so is a second precise value in one record (a summary against its table).
_SECOND_VALUE = (
    "Present a second value for what was asked only when another record, a different person "
    "in the same thread, meeting or email, or a second precise statement within one record "
    "(an explicit revision, or a summary and a table that disagree) gives a different value "
    "for the same item and scope. Within one record, a looser or partial mention that fits "
    "the precise value — a day or time without the date, a rounded figure, a later aside — is "
    "not a rival version: answer with the precise value and leave that mention out. Two "
    "precise values that differ in one record are both reported, each with where it appears."
)


# The paragraphs a caller may replace (``sections``), by name. An empty replacement leaves the paragraph out.
OTHER_SOURCES_SECTION = "other_sources"
CONFLICTS_SECTION = "conflicts"
SECOND_VALUE_SECTION = "second_value"
REPLACEABLE_SECTIONS = frozenset({OTHER_SOURCES_SECTION, CONFLICTS_SECTION, SECOND_VALUE_SECTION})


def internal_search_instructions(
    *, composition: bool, thorough: bool, entity_tools: bool, sections: Mapping[str, str] | None = None,
) -> str:
    """The `internal_search` addendum for these switches.

    `entity_tools` is whether `knowledgegraph__search_entities` is granted to
    this chat; it only matters under `thorough`. `sections` replaces the named
    paragraphs of `REPLACEABLE_SECTIONS` (other names are ignored); without it
    the text depends only on the switches.
    """
    chosen = {name: text for name, text in (sections or {}).items() if name in REPLACEABLE_SECTIONS}

    def section(name: str, default: str) -> str:
        return chosen.get(name, default)

    paragraphs = [_GROUNDING, _READ_IN_FULL if thorough else _FETCH_WHEN_NEEDED]
    if thorough:
        or_entity = " or entity" if entity_tools else ""
        paragraphs.append(
            _SEARCH_AGAIN
            + (_SEARCH_ENTITIES if entity_tools else "")
            + _LIST_THE_SET.format(or_entity=or_entity)
        )
    if composition:
        others = section(OTHER_SOURCES_SECTION, _SEEK_OTHER_VERSIONS if thorough else _REPORT_VERSIONS)
        paragraphs.append(" ".join(p for p in (_COMPOSE, others, section(CONFLICTS_SECTION, _RESOLVE_CONFLICTS)) if p))
        paragraphs.append(section(SECOND_VALUE_SECTION, _SECOND_VALUE))
    elif thorough:
        paragraphs.append(section(OTHER_SOURCES_SECTION, _SEEK_OTHER_VERSIONS))
    return "\n\n".join(p for p in paragraphs if p)
