"""Who may see a source field's values, decided once for every adapter.

A field is open to whoever may read its record only when the source shows it to every class of person who can open
that record. A field the source hides from any of them, or whose audience the source does not state, is RESTRICTED:
its values are never indexed or shown until a field grant for its audience is written. Open is never the fallback.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.attributes.definition import Visibility

if TYPE_CHECKING:
    from app.connectors.core.attributes.source import FieldSpec


def field_visibility(spec: FieldSpec, record_audiences: frozenset[str]) -> Visibility:
    if not record_audiences or spec.audiences is None or not record_audiences <= spec.audiences:
        return Visibility.RESTRICTED
    return Visibility.RECORD


def hidden_from(spec: FieldSpec, record_audiences: frozenset[str]) -> frozenset[str]:
    """The record audiences the source does not show the field to; all of them when it does not say."""
    return record_audiences if spec.audiences is None else record_audiences - spec.audiences
