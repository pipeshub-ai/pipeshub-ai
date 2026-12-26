"""The node relations that put one record inside another, for every store.

A child sits under its parent (``PARENT_CHILD``) and a file sits under the record that carries it
(``ATTACHMENT``: a page's or a mail's attachments). A reader that follows only one of them misses records:
a walk over ``PARENT_CHILD`` alone never reaches a page's attachments. So every reader takes the set from here,
and a query receives it as a parameter rather than as text spelled into the statement.
"""

from __future__ import annotations

from app.config.constants.arangodb import RecordRelations

CONTAINMENT_RELATIONS: tuple[str, ...] = (RecordRelations.PARENT_CHILD.value, RecordRelations.ATTACHMENT.value)


def containment_param(relations: tuple[str, ...] = CONTAINMENT_RELATIONS) -> list[str]:
    """``relations`` as a query parameter. Each must be a containment relation: a link relation passed here would
    let a walk that the access check prunes by containment reach records through links."""
    for relation in relations:
        if relation not in CONTAINMENT_RELATIONS:
            raise ValueError(f"not a containment relation: {relation!r}")
    return list(relations)
