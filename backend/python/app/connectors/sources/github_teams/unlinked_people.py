"""The people GitHub shows no email address for, named to the connector's admin.

PipesHub links people by email only, so these people see nothing from the connector. What a run could not read proves
nothing: a person whose profile or listing was not read is neither named nor taken off the list an earlier run made.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

PEOPLE_NOT_LINKED = "github_people_not_linked"
PEOPLE_UNREAD = "github_people_unread"
#: The app document is read by every search, so it holds this many names at most. ``items`` counts everybody.
MAX_NAMED = 100


class UnlinkedPeople:
    """What one sync learned. Holds no I/O."""

    def __init__(self) -> None:
        self._unlinked: set[str] = set()
        self._linked: set[str] = set()
        self._unread: set[str] = set()

    def judge(self, login: str, *, linked: bool) -> None:
        (self._linked if linked else self._unlinked).add(login)

    def unread(self, name: str) -> None:
        """An organization whose people, or a person whose email, this run could not read."""
        self._unread.add(name.casefold())

    def read(self, name: str) -> None:
        """What ``unread`` named was read another way."""
        self._unread.discard(name.casefold())

    @property
    def read_everyone(self) -> bool:
        return not self._unread

    def warnings(self, stored: Iterable[Mapping[str, Any]] = ()) -> list[dict[str, object]]:
        """The connector's ``last_permission_warnings``; empty when everybody is linked. ``stored``: the ones of the
        run before, whose people stay named while this run did not read everyone and did not see them linked."""
        # GitHub takes "Ann" and "ann" for one account; a name is shown the way it was read last.
        linked = {login.casefold() for login in self._linked}
        names, before = {login.casefold(): login for login in self._unlinked}, 0
        for warning in stored if self._unread else ():
            if warning.get("code") != PEOPLE_NOT_LINKED:
                continue
            named = {str(login).casefold(): str(login) for login in warning.get("people") or []}
            names = {key: login for key, login in named.items() if key not in linked} | names
            # It counted everybody and named the first of them: those behind them stay counted.
            items = warning.get("items")
            before = items - len(named.keys() & linked) if isinstance(items, int) else 0
        found: list[dict[str, object]] = []
        if names or before > 0:
            found.append({
                "code": PEOPLE_NOT_LINKED, "items": max(len(names), before), "people": [names[key] for key in sorted(names)][:MAX_NAMED],
            })
        if self._unread:
            found.append({"code": PEOPLE_UNREAD})
        return found
