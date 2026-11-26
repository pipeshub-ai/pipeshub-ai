"""Which nodes the orphan sweep removes (``IGraphDBProvider.delete_orphan_nodes``).

Each provider reads one page of a collection with the fields below and a count of the edges that keep a node
(``blocking``); ``pick_orphans`` decides, so the rule is the same on every backend.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.taxonomy import TAXONOMY_COLLECTIONS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

PEOPLE = CollectionNames.PEOPLE.value
ORGS = CollectionNames.ORGS.value
USERS = CollectionNames.USERS.value

#: The order the sweep walks an org's collections in.
ORPHAN_SWEEP_COLLECTIONS: tuple[str, ...] = (*sorted(TAXONOMY_COLLECTIONS), PEOPLE, ORGS, USERS)

#: Node fields a provider returns for each row (plus ``id`` and ``blocking``).
ORPHAN_FIELDS: tuple[str, ...] = (
    "createdAtTimestamp", "updatedAtTimestamp", "isActive", "connectorStub", "kind", "isDeleted", "deletedAt",
    "mergedInto",
)


def check_orphan_collection(collection: str) -> None:
    if collection not in ORPHAN_SWEEP_COLLECTIONS:
        raise ValueError(f"{collection!r} is not swept for orphans")


def empty_page() -> dict[str, Any]:
    return {"examined": 0, "deleted": [], "legacy_candidates": 0, "next_key": None}


def _last_written(row: Mapping[str, Any]) -> float | None:
    for field in ("updatedAtTimestamp", "createdAtTimestamp"):
        value = row.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def pick_orphans(
    collection: str, rows: Iterable[Mapping[str, Any]], older_than_ms: int, *, include_legacy_stub_users: bool,
) -> tuple[list[str], int]:
    """``(ids to delete, legacy stub users only counted)`` among the rows of one page.

    ``blocking`` is the number of edges that keep the node: record links for a taxonomy node, edges other than
    BELONGS_TO an org for a user, any edge otherwise. A taxonomy row also says whether a merge points at it
    (``isMergeWinner``).
    """
    orphans: list[str] = []
    legacy = 0
    for row in rows:
        written = _last_written(row)
        if written is None or written >= older_than_ms or (row.get("blocking") or 0) > 0:
            continue
        if collection in TAXONOMY_COLLECTIONS and (row.get("mergedInto") or row.get("isMergeWinner")):
            continue
        if collection == USERS:
            if row.get("isActive") is not False or row.get("isDeleted") is True or row.get("deletedAt"):
                continue
            if row.get("connectorStub") is not True:
                # Written before stubs were marked; a person's account carries kind or a false mark.
                if row.get("connectorStub") is not None or row.get("kind"):
                    continue
                if not include_legacy_stub_users:
                    legacy += 1
                    continue
        orphans.append(str(row["id"]))
    return orphans, legacy
