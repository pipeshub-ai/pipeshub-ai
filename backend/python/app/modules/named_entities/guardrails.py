"""Checks on extracted entities: caps applied after extraction, and the name guard
applied as each mention is staged. Rejected items are dropped and counted."""

from __future__ import annotations

import re

from app.modules.named_entities.domain.config import NamedEntityBudgets
from app.modules.named_entities.domain.kinds import EntityKind, EntitySource, spec_for
from app.modules.named_entities.domain.models import NamedEntity
from app.modules.named_entities.normalizers.contacts import is_email_shaped


def _cap_rank(entity: NamedEntity) -> tuple[int, int, int]:
    """Names first, then everything else by where it first appears. Extraction order puts
    the deterministic hits first, longest span first, so a table of amounts would otherwise
    spend the caps before any name the model found, and its dates before any amount."""
    spec = spec_for(entity.kind)
    first = min(((m.block_index, m.char_start) for m in entity.mentions), default=(0, 0))
    return (0 if spec is not None and spec.source is EntitySource.SEMANTIC else 1, *first)


def apply_caps(
    entities: list[NamedEntity],
    budgets: NamedEntityBudgets,
    enabled: frozenset[EntityKind],
) -> tuple[list[NamedEntity], int]:
    dropped = 0
    kept: list[int] = []
    per_block: dict[int, int] = {}
    # Ranked to spend the caps, returned in document order.
    for at in sorted(range(len(entities)), key=lambda i: (*_cap_rank(entities[i]), i)):
        entity = entities[at]
        if entity.kind not in enabled:
            dropped += 1
            continue
        mentions = []
        for mention in entity.mentions:
            count = per_block.get(mention.block_index, 0)
            if count >= budgets.max_per_block:
                dropped += 1
                continue
            if len(mentions) >= budgets.max_mentions_per_entity:
                dropped += 1
                continue
            per_block[mention.block_index] = count + 1
            mentions.append(mention)
        if not mentions:
            continue
        if len(kept) >= budgets.max_entities:
            dropped += 1
            continue
        entity.mentions = mentions
        entity.display_name = entity.display_name[: budgets.max_text_chars]
        kept.append(at)
    return [entities[at] for at in sorted(kept)], dropped


# Kinds that name one specific thing. A common noun ("purchase order"), a
# description ("the company") or an identifier is not such a name.
_PROPER_NAME_KINDS = frozenset({
    EntityKind.PERSON, EntityKind.ORGANIZATION, EntityKind.PRODUCT, EntityKind.EVENT,
    EntityKind.LOCATION, EntityKind.CITY, EntityKind.STATE, EntityKind.COUNTRY_REGION,
})
# Several lower-case words are a description for these kinds ("purchase order",
# "procurement team"); places written in lower case ("new york") are still places,
# and one lower-case word is still a name ("kubernetes", "npm").
_LOWERCASE_PHRASE_KINDS = frozenset({
    EntityKind.ORGANIZATION, EntityKind.PRODUCT, EntityKind.EVENT, EntityKind.LOCATION,
})
# Ticket keys and document numbers are never a person, company or place; a
# product or event may be numbered ("F-150", "COP-2025").
_IDENTIFIER_KINDS = frozenset({
    EntityKind.PERSON,
    EntityKind.ORGANIZATION,
    EntityKind.LOCATION,
    EntityKind.CITY,
    EntityKind.STATE,
    EntityKind.COUNTRY_REGION,
    EntityKind.ADDRESS,
})
_DETERMINERS = frozenset({
    "the", "a", "an", "our", "their", "this", "that", "these", "those", "my", "your", "his", "her", "its",
})
_MAX_NAME_TOKENS = 8
# A postal address runs longer than a name.
_MAX_ADDRESS_TOKENS = 24
_URL = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|www\.)", re.IGNORECASE)
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
# Two path separators, or one plus a lower-case file name: "backend/python/pyproject.toml",
# "src/app.py"; "React/Node.js" is two names, not a path.
_PATH = re.compile(r"^\S*[/\\]\S*[/\\]\S*$|^[^\sA-Z]*[/\\][^\sA-Z]*\.[a-z0-9]{1,5}$")
# A bare file name: one case throughout before a document or source extension
# ("REPORT.md", "issue_reconciler.py"). No .js/.ts: "Node.js", "three.js" are names.
_FILE_NAME = re.compile(
    r"^[\w.-]+\.(?:py|md|txt|csv|json|ya?ml|toml|ini|cfg|log|sql|sh|html?|xml|"
    r"pdf|docx?|xlsx?|pptx?|go|rs|java|rb|php)$",
)
# Ticket keys and document numbers end in one or more digits ("ABC-16",
# "PA-2404", "LMS-MSA-2025-006"); model names such as "GPT-4" or "F-35" stay
# kept as products because product is outside _IDENTIFIER_KINDS. Route
# designations such as "I-95" or "US-101" are kept only for EntityKind.LOCATION.
_IDENTIFIER = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d+$")
_LOCATION_ROUTE = re.compile(r"^(?:[A-Z]{1,2}|HWY|RTE?)-\d{1,4}[A-Z]?$")
_TICKET_CUE_NOUNS = (
    r"(?:ticket|tickets|issue|issues|jira|linear|asana|shortcut|story|stories|"
    r"user\s+story|epic|epics|bug|bugs|task|tasks|subtask|pull\s+request|"
    r"merge\s+request|work\s*item|incident|incidents)"
)
_SIBLING_KEY_PREFIX = r"(?:[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d+(?:\s*(?:,|/|&|\band\b|\bor\b)\s*)+)*"
_TICKET_BEFORE_RE = re.compile(
    rf"\b{_TICKET_CUE_NOUNS}(?:\s+(?:id|key|number|num|no\.?))?\s*(?::|#|-|\(|\[|at)?\s*{_SIBLING_KEY_PREFIX}#?$",
    re.IGNORECASE,
)
_TICKET_AFTER_NOUNS = (
    r"(?:ticket|tickets|issue|issues|jira|linear|asana|shortcut|story|stories|"
    r"user\s+story|epic|epics|bug|bugs|task|tasks|subtask|pull\s+request|"
    r"merge\s+request|work\s*item)"
)
_TICKET_AFTER_RE = re.compile(
    rf"^\s*(?:\)?\s*(?:-|–|:)?\s*{_TICKET_AFTER_NOUNS}\b"
    r"|\([^)]*\b(?:ticket|issue|jira|linear|asana|shortcut|bug|task|story|epic|sprint|backlog)\b[^)]*\)"
    r"|(?:in|on|under)\s+(?:the\s+)?(?:jira|linear|asana|shortcut|sprint|backlog|kanban)\b)",
    re.IGNORECASE,
)
_ROUTE_CONTEXT = re.compile(
    r"\b(?:highway|highways|hwy|interstate|freeway|expressway|parkway|turnpike|"
    r"motorway|route|routes|rte|corridor|bypass|beltway|exit|exits|milepost|"
    r"mile\s*marker|junction|jct|interchange|overpass|underpass|on-?ramp|off-?ramp|"
    r"road|bridge|toll|detour|miles?|km|northbound|southbound|eastbound|westbound|"
    r"nb|sb|eb|wb|state\s+route|state\s+highway|county\s+road|farm[- ]to[- ]market|"
    r"us\s+route|us\s+highway|travel(?:ing|ed|s)?|commut(?:e|ing)|"
    r"driv(?:e|ing)|drove|head(?:ing|ed)|located\s+on)\b"
    r"|\b(?:along|onto|via|off|take|took)\s+(?:the\s+)?(?:[A-Z]{1,2}|HWY|RTE?)-\d+",
    re.IGNORECASE,
)


_CLAUSE_SEP_RE = re.compile(r"[.;\n]")
_NO_ABBR_END_RE = re.compile(r"\bno$", re.IGNORECASE)
_OTHER_ROUTE_OR_ID_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d+\b")


def _clause_spans(text: str) -> list[tuple[int, int]]:
    """Split *text* into clause ``(start, end)`` spans without breaking on ``no.`` abbreviations."""
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _CLAUSE_SEP_RE.finditer(text):
        pos = match.start()
        if match.group() == "." and _NO_ABBR_END_RE.search(text[:pos]):
            continue
        spans.append((start, pos))
        start = match.end()
    spans.append((start, len(text)))
    return spans


def extract_clause_with_position(text: str, start: int, end: int) -> tuple[str, int]:
    """Return the full sentence/clause containing ``[start, end)`` and the match's relative offset."""
    spans = _clause_spans(text)
    left, right = 0, len(text)
    for span_left, span_right in spans:
        if span_left <= start <= span_right:
            left = span_left
            right = span_right
            break
    if right < end:
        for _, span_right in spans:
            if span_right >= end:
                right = span_right
                break
    raw = text[left:right]
    leading = len(raw) - len(raw.lstrip())
    clause = raw.strip()
    rel_start = max(0, start - left - leading)
    return clause, rel_start


def _ticket_refers_to_match(clause: str, pos: int, length: int) -> bool:
    before = clause[:pos]
    after = clause[pos + length:]
    return bool(_TICKET_BEFORE_RE.search(before) or _TICKET_AFTER_RE.search(after))


def _is_route_in_context(text: str, context: str, position: int | None = None) -> bool:
    if not context or not _LOCATION_ROUTE.match(text):
        return False
    # Check the sentence containing the matched occurrence so an adjacent ticket
    # mention and route mention in the same paragraph do not cross-contaminate.
    if position is not None and 0 <= position <= len(context):
        local, local_pos = extract_clause_with_position(
            context, position, min(len(context), position + len(text)),
        )
    else:
        pattern = rf"(?<![A-Za-z0-9-]){re.escape(text)}(?![A-Za-z0-9-])"
        clauses = [context[s:e] for s, e in _clause_spans(context) if context[s:e].strip()]
        local = next((c for c in clauses if re.search(pattern, c)), context)
        match = re.search(pattern, local)
        local_pos = match.start() if match is not None else None
    if local_pos is not None:
        if _ticket_refers_to_match(local, local_pos, len(text)):
            return False
        comma_left = local.rfind(",", 0, local_pos)
        sub_left = comma_left + 1 if comma_left >= 0 else 0
        comma_right = local.find(",", min(len(local), local_pos + len(text)))
        sub_right = comma_right if comma_right != -1 else len(local)
        sub = local[sub_left:sub_right]
        sub_pos = local_pos - sub_left
        if _ticket_refers_to_match(sub, sub_pos, len(text)):
            return False
        if _ROUTE_CONTEXT.search(sub):
            return True
        if sub.strip(" \t()'\"") == text:
            prev_seg = local[local.rfind(",", 0, comma_left) + 1:comma_left] if comma_left >= 0 else ""
            after_start = comma_right + 1 if comma_right != -1 else len(local)
            next_comma = local.find(",", after_start)
            next_seg = local[after_start:next_comma if next_comma != -1 else len(local)] if comma_right != -1 else ""
            for adj in (prev_seg, next_seg):
                if adj and not _OTHER_ROUTE_OR_ID_RE.search(adj) and _ROUTE_CONTEXT.search(adj):
                    return True
        return False
    return bool(_ROUTE_CONTEXT.search(local))


def _is_file_name(text: str) -> bool:
    base = text.rpartition(".")[0]
    return bool(_FILE_NAME.match(text)) and base in (base.lower(), base.upper())


def _is_lowercase(text: str) -> bool:
    # Scripts without case (CJK, Arabic, Devanagari) read as neither.
    return text == text.lower() and text != text.upper()


def name_rejection(
    kind: EntityKind,
    surface: str,
    *,
    context: str = "",
    position: int | None = None,
) -> str | None:
    """Why ``surface`` is not a name of ``kind``, or None when it may be.

    Conservative on purpose: it rejects only what is never a name of the kind,
    and leaves the judgement calls to the extractor's kind guide."""
    text = " ".join(surface.split())
    if not any(char.isalpha() for char in text):
        return "no_letters"
    tokens = text.split(" ")
    if len(tokens) > (_MAX_ADDRESS_TOKENS if kind is EntityKind.ADDRESS else _MAX_NAME_TOKENS):
        return "too_long"
    if _URL.match(text) or is_email_shaped(text) or _UUID.match(text) or _PATH.match(text) or _is_file_name(text):
        return "identifier"
    if kind in _IDENTIFIER_KINDS and _IDENTIFIER.match(text) and not (
        kind is EntityKind.LOCATION and _is_route_in_context(text, context, position)
    ):
        return "identifier"
    if kind not in _PROPER_NAME_KINDS:
        return None
    if len(tokens) > 1 and tokens[0].lower() in _DETERMINERS and _is_lowercase(" ".join(tokens[1:])):
        return "description"
    if len(tokens) > 1 and kind in _LOWERCASE_PHRASE_KINDS and _is_lowercase(text):
        return "description"
    return None
