"""Which of a search's matches the model is shown, when the chat extension has a say (``ChatExtension.hit_choice``).

Every match a choice sees passed the access check for the person asking. A choice only leaves matches out: what it
leaves out is not shown, named, counted or cited, so it is in no answer's sources either.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from app.utils.chat_helpers import folders_named

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from app.utils.chat_helpers import AdmitIds

T = TypeVar("T")


class HitChoice(Protocol):
    """The choice for one search: ``matches`` decides, and what is asked after it follows what it decided."""

    @property
    def chooses(self) -> bool:
        """False when every match is shown: nothing needs to be read only to choose from it."""
        ...

    async def matches(
        self, found: Sequence[T], records_of: Callable[[T], Collection[str]], *, best: int = 1,
    ) -> list[T]:
        """Of the matches found, best first, those to show, in the same order. ``records_of``: the ids of the records
        a match shows; one that stays shows all of them. ``best``: how many of the first are equally good."""
        ...

    async def beside(self, record_ids: Collection[str]) -> set[str] | None:
        """Of records the same search came to another way (by keyword, by name), those to show; None for all of them."""
        ...

    async def named(self, ids: Collection[str]) -> set[str] | None:
        """Of the records that belong to a record shown and that its header names (its parent, sub-tasks, attachments,
        joined tables, a deal's products), those to name; None for all of them."""
        ...

    async def around(self, ids: Collection[str]) -> set[str] | None:
        """Of what else that header names, those to name: the folders the record is in, and the records that only link to
        it or that it links to. They often lie where fewer people can go. None for all of them."""
        ...

    def note(self) -> str:
        """What the model reads after the results when only some matches may be shown: the same words whether or not
        one was left out. Empty when every match is shown."""
        ...


def choice_note(choice: HitChoice | None) -> str:
    return choice.note() if choice is not None else ""


def record_id_of(record: object) -> str:
    """A search record's own id, whichever store wrote it."""
    if not isinstance(record, dict):
        return ""
    return str(record.get("id") or record.get("_key") or record.get("_id") or "")


def hit_vrid(hit: Mapping[str, Any]) -> str:
    """The id a passage's record has in the search's records map. A flattened passage names the stored text it was read
    from first, which can be a part of the record."""
    return str((hit.get("metadata") or {}).get("virtualRecordId") or hit.get("virtual_record_id") or "")


def hit_records(records: Mapping[str, Any]) -> Callable[[dict[str, Any]], set[str]]:
    """``records_of`` for passages of a search: the record behind each, from its ``virtual_to_record_map``."""

    def _of(hit: dict[str, Any]) -> set[str]:
        record_id = record_id_of(records.get(hit_vrid(hit)))
        return {record_id} if record_id else set()

    return _of


def within_choice(choice: HitChoice | None, admit_ids: AdmitIds | None, *, around: bool = False) -> AdmitIds | None:
    """``admit_ids`` (the turn's own filters) for the records a header names, and of what it admits only what ``choice``
    names. ``around``: for the records that only link to the one shown or that it links to."""
    if choice is None:
        return admit_ids
    names = choice.around if around else choice.named

    async def _admit(ids: set[str]) -> set[str] | None:
        held = await admit_ids(ids) if admit_ids is not None else None
        kept = await names(ids if held is None else held)
        return held if kept is None else kept

    return _admit


async def shown_records(choice: HitChoice | None, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Of a list whose records are all as good a match, those ``choice`` shows."""
    kept = await choice.beside({record_id_of(r) for r in records}) if choice is not None else None
    return records if kept is None else [r for r in records if record_id_of(r) in kept]


async def keep_shown_locations(choice: HitChoice | None, records: Iterable[Any]) -> None:
    """Takes the ``Location`` line out of each record's text that names a folder ``choice`` does not name: a file can
    be open to someone its folder is not."""
    if choice is None:
        return
    located = [r for r in records if isinstance(r, dict) and folders_named(r.get("context_metadata"))]
    shown = await choice.around({i for r in located for i in folders_named(r["context_metadata"])}) if located else None
    if shown is None:
        return
    for record in located:
        record["context_metadata"] = "\n".join(
            line for line in record["context_metadata"].split("\n") if folders_named(line) <= shown
        )


__all__ = [
    "HitChoice", "choice_note", "hit_records", "hit_vrid", "keep_shown_locations", "record_id_of", "shown_records",
    "within_choice",
]
