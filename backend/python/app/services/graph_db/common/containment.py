"""The node relations that put one record inside another, for every store.

A child sits under its parent (``PARENT_CHILD``) and a file sits under the record that carries it
(``ATTACHMENT``: a page's or a mail's attachments). A reader that follows only one of them misses records:
a walk over ``PARENT_CHILD`` alone never reaches a page's attachments. So every reader takes the set from here,
and a query receives it as a parameter rather than as text spelled into the statement.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import RecordRelations

if TYPE_CHECKING:
    from collections.abc import Mapping

CONTAINMENT_RELATIONS: tuple[str, ...] = (RecordRelations.PARENT_CHILD.value, RecordRelations.ATTACHMENT.value)


def containment_param(relations: tuple[str, ...] = CONTAINMENT_RELATIONS) -> list[str]:
    """``relations`` as a query parameter. Each must be a containment relation: a link relation passed here would
    let a walk that the access check prunes by containment reach records through links."""
    for relation in relations:
        if relation not in CONTAINMENT_RELATIONS:
            raise ValueError(f"not a containment relation: {relation!r}")
    return list(relations)


def attachment_param() -> list[str]:
    """The relation from a record to the files it carries, as a query parameter: a row's attached-file read follows
    only it, never ``PARENT_CHILD``."""
    return containment_param((RecordRelations.ATTACHMENT.value,))


def walk_containment(spec: Mapping[str, Any]) -> list[str]:
    """The relations a pushed record query walk follows below its roots: the spec's own (``ATTACHMENT`` alone for a
    walk to a record's attachments), both when it names none."""
    return containment_param(tuple(spec.get("containment") or CONTAINMENT_RELATIONS))
