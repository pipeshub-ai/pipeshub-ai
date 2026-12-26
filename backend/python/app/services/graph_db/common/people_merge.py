"""What phase 1 of a people merge writes, decided the same way on every store from the persons read inside its
transaction (``IGraphDBProvider.mark_people_merged``)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


# A folded person's key starts with this; no connector id or namespace starts with ``~``.
MERGED_KEY_PREFIX = "~merged:"


@dataclass(frozen=True)
class MarkPlan:
    marked: list[str]
    rekey: bool

    @property
    def writes(self) -> bool:
        return bool(self.marked or self.rekey)

    def result(self) -> dict[str, Any]:
        return {"marked": list(self.marked), "rekeyed": self.rekey}


def merged_key(into_id: str, person_id: str) -> str:
    """The key of a person folded into ``into_id``: off every lookup key, and found by its survivor's prefix."""
    return f"{MERGED_KEY_PREFIX}{into_id}:{person_id}"


def merged_prefix(into_id: str) -> str:
    return f"{MERGED_KEY_PREFIX}{into_id}:"


def is_merged(source_key: object) -> bool:
    return isinstance(source_key, str) and source_key.startswith(MERGED_KEY_PREFIX)


def plan_mark(
    into_id: str, from_ids: Iterable[str], *, source_key: str, holder_id: str | None, persons: Mapping[str, Mapping[str, Any]],
) -> MarkPlan | None:
    """``persons``: id -> ``{"email", "sourceKey", "other_edges"}`` for every person of the org that is ``into_id``, in
    ``from_ids`` or under ``source_key``, read (and on a store that can, locked) in the merge's transaction. None when
    the merge must wait for a later run: the survivor is gone or folded, or the key is held by another person than
    the caller read, or by one that can be neither the survivor nor folded."""
    survivor = persons.get(into_id)
    if survivor is None or is_merged(survivor.get("sourceKey")):
        return None
    holders = {pid for pid, p in persons.items() if p.get("sourceKey") == source_key}
    if holders != ({holder_id} if holder_id else set()):
        return None
    foldable = [
        pid for pid in sorted(set(from_ids))
        if pid != into_id and pid in persons and not persons[pid].get("email")
        and not is_merged(persons[pid].get("sourceKey")) and not persons[pid].get("other_edges")
    ]
    if any(h != into_id and h not in foldable for h in holders):
        return None
    return MarkPlan(foldable, survivor.get("sourceKey") != source_key)
