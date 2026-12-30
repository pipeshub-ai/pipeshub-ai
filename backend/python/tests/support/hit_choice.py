"""Stand-ins for a chat extension's choice of a search's matches (``ChatExtension.hit_choice``) and for an answer's label."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app import edition_services
from app.modules.agents.chat_extension import ChatExtension
from app.modules.agents.privacy.ledger import LabelLedger

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    import pytest

NOTE = "\n\nSome matches may be missing here."


class LeavesOut:
    """A choice that never shows the ids given."""

    chooses = True

    def __init__(self, *ids: str) -> None:
        self.closed = set(ids)
        #: Of each time it decided: the first records it was given, best first, and how many of them were equally good.
        self.asked: list[tuple[list[str], int]] = []

    async def matches(
        self, found: Sequence[Any], records_of: Callable[[Any], Collection[str]], *, best: int = 1,
    ) -> list[Any]:
        self.asked.append(([next(iter(records_of(match)), "") for match in found], best))
        return [match for match in found if not set(records_of(match)) & self.closed]

    async def beside(self, record_ids: Collection[str]) -> set[str] | None:
        return set(record_ids) - self.closed

    async def named(self, ids: Collection[str]) -> set[str] | None:
        return set(ids) - self.closed

    async def around(self, ids: Collection[str]) -> set[str] | None:
        return set(ids) - self.closed

    def note(self) -> str:
        return NOTE


class Notes(LabelLedger):
    """What the writers say reached the model."""

    labels = True

    def __init__(self) -> None:
        self.records: set[str] = set()
        self.nodes: set[str] = set()

    def shown(self, *, records: Any = (), vrids: Any = (), nodes: Any = (), call_id: str | None = None) -> None:  # noqa: ANN401
        self.records.update(records)
        self.nodes.update(nodes)


class Chooses(ChatExtension):
    """The default extension, with a choice that leaves out ``closed``; None: with no say, as the default."""

    def __init__(self) -> None:
        self.closed: tuple[str, ...] | None = None

    def hit_choice(self, state: Mapping[str, Any]) -> Any:  # noqa: ANN401
        return None if self.closed is None else LeavesOut(*self.closed)


def choosing(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """For a fixture ``choose``: after ``choose("r2")`` every search has a choice that leaves ``r2`` out."""
    extension = Chooses()
    monkeypatch.setattr(edition_services, "chat_extension", lambda: extension)

    def _set(*closed: str) -> None:
        extension.closed = closed

    return _set
