"""The marks that say a record's edges of one person role may not name everyone its source shows.

One boolean record property per role (``PARTIAL_MARK_OF``), never null, true while the record may have a person of
this org's directory or source holding the role without an edge: past a cap, shown without a name, a person that could
not be written, an edge the store refused. An app and another org's member never set it: neither is a person of this
org a question can name. One boolean per role, not a list or a count, so each store serves "the org's marked records"
as a filter on a scan the question already bounds, and the record query's probe stops at the first readable one; a
record over one role's cap leaves every other role exact. No store indexes a mark: an index of true marks cannot find an
absent one, which reads as true. A new role adds a row here and the property to the record schema.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.base.data_processor.commenters import COMMENTERS_PARTIAL_FIELD

if TYPE_CHECKING:
    from collections.abc import Mapping

# A chat record's authors (``record_people.MULTI_AUTHOR_RECORD_TYPES``): true while a human writer of this org may have
# no ``AUTHORED_BY`` edge. Absent (a record stored before the field) reads as true.
AUTHORS_PARTIAL_FIELD = "authorsPartial"

PARTIAL_MARK_OF: Mapping[str, str] = MappingProxyType({
    EntityRelations.COMMENTED_BY.value: COMMENTERS_PARTIAL_FIELD,
    EntityRelations.AUTHORED_BY.value: AUTHORS_PARTIAL_FIELD,
})
PARTIAL_MARKS: frozenset[str] = frozenset(PARTIAL_MARK_OF.values())


def partial_mark(field: str) -> str:
    """``field`` checked to be a mark before a store statement spells it as a literal."""
    if field not in PARTIAL_MARKS:
        raise ValueError("not a partial mark")
    return field


__all__ = ["AUTHORS_PARTIAL_FIELD", "PARTIAL_MARKS", "PARTIAL_MARK_OF", "partial_mark"]
