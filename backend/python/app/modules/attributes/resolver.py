"""Survivorship: the one function that turns a subject's claims on a key into the value filters see.

The projector and the graph evaluator both call ``resolve``, so a key never resolves one way in the index and another
in the graph. It is pure: claims, verdicts and the subject's content revision in, a ``Resolution`` out.

Order: the source's own value, then a person's correction, then the best automatic extraction. A model's value never
overrides the source's; a disagreement is reported (``conflict``), never resolved by recency or confidence.

A source value that could not be read whole (``claims.unreadable``, or a list holding an item that is not a value of the
key's type, or one longer than ``claims.MAX_STORED_VALUES``) is unknown for every type and cardinality: the source has
a value, so it is never absent, and the part that was read is never the whole. A PERSON or REFERENCE value is one only
in its stored form (``source_refs``).

A key retyped since a claim was made (``AttributeDefinition.type_gen`` above 0) may hold a value that parses under the
new type as another value. The source's claim is judged by ``values_pass.connector_stale``. An extracted claim or a
correction counts only when it carries the definition's ``type_gen`` (``tg``): the type it was made against. Otherwise
an extraction is a draft and a correction is skipped; a rejection, which only removes a value, still holds.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import Enum

from app.modules.attributes.canonical import (
    canonical_bool,
    canonical_epoch_ms,
    canonical_keyword,
    canonical_number,
)
from app.modules.attributes.claims import MAX_STORED_VALUES, is_unreadable
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
    ClaimMethod,
)
from app.modules.attributes.governance import Verdict, VerdictAction
from app.modules.attributes.source_refs import REF_TYPES, of_type

_EXTRACTOR_VERSION = re.compile(r"@(\d+)$")


class Review(str, Enum):
    #: Counts in exact totals.
    AUTO = "auto"
    #: Never counts; makes the subject unknown for the key until reviewed.
    DRAFT = "draft"


class ResolvedState(str, Enum):
    VALUE = "value"
    #: A claim exists but cannot be trusted now (a stale values chunk, a draft): neither a match nor a miss.
    UNKNOWN = "unknown"
    ABSENT = "absent"


@dataclass(frozen=True)
class ExtractedClaim:
    value: object
    confidence: float
    #: ``<extractor>@<version>``.
    extractor: str
    review: Review
    content_rev: str
    model: str = ""
    observed_at: int = 0
    #: The key's ``type_gen`` when the claim was made (``tg``; 0 when it carries none).
    type_gen: int = 0

    @property
    def extractor_version(self) -> int:
        found = _EXTRACTOR_VERSION.search(self.extractor)
        return int(found.group(1)) if found else 0


@dataclass(frozen=True)
class Resolution:
    state: ResolvedState
    value: object = None
    method: ClaimMethod | None = None
    #: A visible extracted value differs from the winner; reported, never used to change it.
    conflict: bool = False
    #: A draft or out-of-date extraction exists for the key.
    draft: bool = False


ABSENT = Resolution(ResolvedState.ABSENT)


def canonical_claim_value(definition: AttributeDefinition, value: object) -> object:
    """``value`` in the form two claims on this key are compared in; None when it is not a value of the key's type.

    A list is a value only whole: one longer than ``MAX_STORED_VALUES``, or holding an item that is not a value of the
    key's type, is None, never the items that could be read. An empty item (None, blank text) holds nothing and is
    skipped."""
    if definition.cardinality is Cardinality.MANY and isinstance(value, (list, tuple, set, frozenset)):
        if len(value) > MAX_STORED_VALUES:
            return None
        one = _one(definition)
        items: set[object] = set()
        for v in value:
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            canon = canonical_claim_value(one, v)
            if canon is None:
                return None
            items.add(canon)
        return frozenset(items) if items else None
    match definition.type:
        case AttributeType.NUMBER:
            return canonical_number(value)
        case AttributeType.DATE:
            return canonical_epoch_ms(value)
        case AttributeType.BOOL:
            return canonical_bool(value)
        case t if t in REF_TYPES:
            # A bare id or name is no account or record: which one it names cannot be told, so it is unknown, never a
            # value another form could equal.
            text = canonical_keyword(value)
            return text if of_type(t, text) is not None else None
        case _:
            return canonical_keyword(value)


def _made_against(definition: AttributeDefinition, type_gen: int) -> bool:
    """Whether a claim or verdict made at ``type_gen`` was made against the key's current type."""
    return definition.type_gen <= 0 or type_gen == definition.type_gen


def _one(definition: AttributeDefinition) -> AttributeDefinition:
    return replace(definition, cardinality=Cardinality.ONE)


def parse_extracted_claims(extracted_attributes: object, key: str) -> list[ExtractedClaim]:
    """Every extractor's claims on ``key`` from a subject's ``extractedAttributes``
    (``{extractor id: {key: [{"v", "c", "x", "m", "r", "cr", "t", "tg"}]}}``). A malformed claim is skipped: it cannot
    win, and the rest still can."""
    out: list[ExtractedClaim] = []
    if not isinstance(extracted_attributes, Mapping):
        return out
    for by_key in extracted_attributes.values():
        claims = by_key.get(key) if isinstance(by_key, Mapping) else None
        for claim in claims if isinstance(claims, list) else []:
            if not isinstance(claim, Mapping) or "v" not in claim:
                continue
            try:
                confidence = float(claim.get("c", 0.0))
                if not math.isfinite(confidence):
                    # NaN compares false both ways, so it would hold whatever place it had in the ranking.
                    continue
                out.append(ExtractedClaim(
                    value=claim["v"], confidence=confidence, extractor=str(claim.get("x", "")),
                    review=Review(claim.get("r", Review.DRAFT.value)), content_rev=str(claim.get("cr", "")),
                    model=str(claim.get("m", "")), observed_at=int(claim.get("t", 0)),
                    type_gen=int(claim.get("tg", 0)),
                ))
            except (TypeError, ValueError, OverflowError):
                continue
    return out


def resolve(
    definition: AttributeDefinition,
    *,
    connector_value: object = None,
    connector_stale: bool = False,
    extracted: Iterable[ExtractedClaim] = (),
    verdicts: Iterable[Verdict] = (),
    content_rev: str = "",
) -> Resolution:
    """The subject's value for ``definition``'s key. ``connector_value`` None means the source gave none;
    ``connector_stale`` that the source's value was read before the subject last changed."""
    methods = definition.claim_methods
    mine = [v for v in verdicts if v.key == definition.key]
    rejected = {(canonical_claim_value(definition, v.value), v.content_rev)
                for v in mine if v.action is VerdictAction.REJECT}
    live: list[ExtractedClaim] = []
    draft = False
    if ClaimMethod.EXTRACTED in methods:
        for claim in extracted:
            canon = canonical_claim_value(definition, claim.value)
            if canon is None:
                continue
            if (canon, "") in rejected or (canon, claim.content_rev) in rejected:
                continue
            if claim.review is Review.AUTO and claim.content_rev == content_rev and _made_against(definition,
                                                                                                    claim.type_gen):
                live.append(claim)
            else:
                draft = True
    live.sort(key=lambda c: (c.confidence, c.extractor_version, c.observed_at), reverse=True)

    if ClaimMethod.CONNECTOR in methods and is_unreadable(connector_value):
        # The source holds a value this record's claim could not carry whole: neither absent, nor a value another claim
        # may stand in for.
        return Resolution(ResolvedState.UNKNOWN, method=ClaimMethod.CONNECTOR, draft=draft)
    if ClaimMethod.CONNECTOR in methods and connector_stale:
        # The source may have set, changed or cleared the value since its chunk was read: neither absent nor a model's
        # value may stand in for it.
        return Resolution(ResolvedState.UNKNOWN, method=ClaimMethod.CONNECTOR, draft=draft)
    if ClaimMethod.CONNECTOR in methods and connector_value is not None:
        source = canonical_claim_value(definition, connector_value)
        if source is None:
            return Resolution(ResolvedState.UNKNOWN, method=ClaimMethod.CONNECTOR, draft=draft)
        conflict = any(canonical_claim_value(definition, c.value) != source for c in live)
        return Resolution(ResolvedState.VALUE, source, ClaimMethod.CONNECTOR, conflict=conflict, draft=draft)

    if ClaimMethod.CORRECTION in methods:
        # A rejection only ever removes a value, so one made under an older type still holds.
        correction = next((v for v in reversed(mine)
                           if v.action is VerdictAction.CORRECT and _made_against(definition, v.type_gen)), None)
        if correction is not None and (value := canonical_claim_value(definition, correction.value)) is not None:
            conflict = any(canonical_claim_value(definition, c.value) != value for c in live)
            return Resolution(ResolvedState.VALUE, value, ClaimMethod.CORRECTION, conflict=conflict, draft=draft)

    if live:
        best = canonical_claim_value(definition, live[0].value)
        return Resolution(ResolvedState.VALUE, best, ClaimMethod.EXTRACTED, draft=draft)
    return Resolution(ResolvedState.UNKNOWN, draft=True) if draft else ABSENT
