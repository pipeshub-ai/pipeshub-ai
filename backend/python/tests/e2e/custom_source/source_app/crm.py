"""The CRM: folders in several levels, notes, tickets, files and companies, people, and who may read what.

It has its own words for its permissions, and `readers` works them out from those alone. Nothing here knows how PipesHub
stores or checks access: that is what makes a comparison worth something.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Any, Literal

Kind = Literal["note", "ticket", "file", "company"]


@dataclass
class Account:
    """Somebody with a login in the CRM."""

    name: str
    email: str
    active: bool = True


@dataclass
class Sharing:
    """`open_to`: names on its own list. `follows`: people of the place it is in may read it too.
    `both`: only people of that place who are also on the list."""

    open_to: set[str] = field(default_factory=set)
    follows: bool = True
    both: bool = False


@dataclass
class Folder:
    id: str
    title: str
    word: str
    inside: str | None
    sharing: Sharing
    changed: int = 0
    shared: int = 0
    deleted: int | None = None
    gone: bool = False


@dataclass
class Entry:
    id: str
    kind: Kind
    title: str
    word: str  # in the title only
    folder: str | None
    sharing: Sharing
    code: str = ""  # in the text only
    second_code: str = ""  # in the text only, never asked for before access is taken away
    under: str | None = None  # another entry, such as a reply under a note
    people: tuple[tuple[str, str], ...] = ()  # (what they are to it, name); being named lets nobody read it
    status: str | None = None
    due: str | None = None
    region: str | None = None
    type: str | None = None  # what it is for PipesHub, when the kind does not say it
    about: str | None = None  # a ticket's company
    changed: int = 0
    shared: int = 0
    file_type: Literal["pdf", "docx"] = "pdf"
    deleted: int | None = None  # the time it was deleted, kept after it is restored
    gone: bool = False

    @property
    def text(self) -> str:
        if self.kind == "company":
            return ""
        return f"The shipping code of {self.word} is {self.code}. The return code of {self.word} is {self.second_code}."


Thing = Folder | Entry


class Crm:
    def __init__(self, accounts: list[Account], seed: int | None = None) -> None:
        self.seed = random.randrange(10**9) if seed is None else seed
        self.dice = random.Random(self.seed)
        # Words are new in every run, also when a run is repeated from its seed: old runs must not answer for this one.
        self._words = random.SystemRandom()
        self._used: set[str] = set()
        self.accounts = {a.name: a for a in accounts}
        self.folders: dict[str, Folder] = {}
        self.entries: dict[str, Entry] = {}
        self._last = 0
        self.files_as_notes = False  # for an install that takes no files yet

    # Who may read what

    def readers(self, thing_id: str) -> set[str]:
        """Names of everybody who may read this folder or entry now."""
        thing = self.thing(thing_id)
        if thing.gone:
            return set()
        listed = {name for name in thing.sharing.open_to if self.accounts[name].active}
        if not thing.sharing.follows:
            return listed
        place = self.place(thing)
        around = self.readers(place) if place else set()
        return around & listed if thing.sharing.both else around | listed

    def place(self, thing: Thing) -> str | None:
        """Where its readers come from: the entry it is under, else its folder."""
        return thing.inside if isinstance(thing, Folder) else thing.under or thing.folder

    def thing(self, thing_id: str) -> Thing:
        return self.folders.get(thing_id) or self.entries[thing_id]

    def live(self) -> list[Entry]:
        return [e for e in self.entries.values() if not e.gone]

    def level(self, folder_id: str | None) -> int:
        return 0 if folder_id is None else 1 + self.level(self.folders[folder_id].inside)

    # Making and changing things

    def now(self) -> int:
        """Milliseconds, and never the same twice, so that two changes in one millisecond keep their order."""
        self._last = max(self._last + 1, int(time.time() * 1000))
        return self._last

    def new_word(self) -> str:
        while True:
            word = "".join(self._words.choice("bdfgklmnprstvz") + self._words.choice("aeiou") for _ in range(5))
            if word not in self._used:
                self._used.add(word)
                return word

    def folder(self, name: str, inside: Folder | None = None, *, only: tuple[str, ...] = (), also: tuple[str, ...] = (),
               both: bool = False) -> Folder:
        word = self.new_word()
        made = Folder(f"folder-{self.new_word()}", f"{name} {word.title()}", word, inside.id if inside else None,
                      _sharing(only, also, both=both, has_place=inside is not None), self.now(), self.now())
        self.folders[made.id] = made
        return made

    def entry(self, kind: Kind, name: str, folder: Folder | None = None, *, under: Entry | None = None,
              only: tuple[str, ...] = (), also: tuple[str, ...] = (), both: bool = False, **more: Any) -> Entry:  # noqa: ANN401
        if self.files_as_notes and kind == "file":
            kind = "note"
        word = self.new_word()
        made = Entry(f"{kind}-{self.new_word()}", kind, f"{name} {word.title()}", word, folder.id if folder else None,
                     _sharing(only, also, both=both, has_place=bool(folder or under)), self.new_word(), self.new_word(),
                     under.id if under else None, changed=self.now(), shared=self.now(), **more)
        self.entries[made.id] = made
        return made

    def rewrite(self, entry: Entry) -> tuple[str, str, str]:
        """New title and text. Returns the words that must not be found any more."""
        old = (entry.word, entry.code, entry.second_code)
        word = self.new_word()
        entry.title = entry.title.replace(entry.word.title(), word.title())
        entry.word, entry.code, entry.second_code = word, self.new_word(), self.new_word()
        entry.changed = self.now()
        return old

    def share(self, thing: Thing, *, only: tuple[str, ...] | None = None, also: tuple[str, ...] | None = None,
              both: bool = False) -> None:
        """`only`: closed to everybody else. `also`: the people of the place, and these. With `both`: of the place and these."""
        if (only is None) == (also is None):
            raise ValueError("say either only or also")
        thing.sharing = Sharing(set(only if only is not None else also or ()), follows=only is None, both=both)
        thing.shared = self.now()

    def move(self, thing: Thing, to: Folder) -> None:
        if isinstance(thing, Folder):
            thing.inside = to.id
        else:
            thing.folder, thing.under = to.id, None
        thing.changed = thing.shared = self.now()

    def move_with_replies(self, entry: Entry, to: Folder) -> list[Entry]:
        """Returns what moved, the entry itself first."""
        replies = [e for e in self.live() if e.under == entry.id]
        self.move(entry, to)
        for reply in replies:
            reply.folder = to.id
            reply.changed = reply.shared = self.now()
        return [entry, *replies]

    def delete(self, entry: Entry) -> None:
        entry.gone, entry.deleted = True, self.now()

    def delete_folder(self, folder: Folder) -> list[Thing]:
        """With everything in it. Returns what is gone, the folder first."""
        inside: list[Thing] = [f for f in self.folders.values() if f.inside == folder.id and not f.gone]
        gone: list[Thing] = [folder]
        folder.gone, folder.deleted = True, self.now()
        for below in inside:
            gone += self.delete_folder(below)
        for entry in [e for e in self.live() if e.folder == folder.id]:
            self.delete(entry)
            gone.append(entry)
        return gone

    def restore(self, entry: Thing) -> None:
        entry.gone = False
        if isinstance(entry, Entry) and entry.under:  # a reply comes back beside the entry it answers, which may have moved
            entry.folder = self.entries[entry.under].folder
        entry.changed = entry.shared = self.now()

    def leaves(self, name: str) -> list[Thing]:
        """The login is closed. Returns what has to be shared again without it."""
        self.accounts[name].active = False
        listed: list[Thing] = [t for t in (*self.folders.values(), *self.live()) if name in t.sharing.open_to]
        for thing in listed:
            thing.shared = self.now()
        return listed


def _sharing(only: tuple[str, ...], also: tuple[str, ...], *, both: bool, has_place: bool) -> Sharing:
    if only and also:
        raise ValueError("say either only or also")
    return Sharing(set(only or also), follows=has_place and not only, both=both)
