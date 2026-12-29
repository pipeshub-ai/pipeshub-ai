"""Random changes in the CRM, and after every one the same question to everybody. Prints its seed; `--seed` repeats its choices."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest
from people import Person
from world import Install, World, make_world

if TYPE_CHECKING:
    from collections.abc import Callable

    from source_app.crm import Entry, Folder

NAMES = ("dana", "omar", "bob")
EVERY = 25  # changes between two comparisons of everything


class RandomLife:
    def __init__(self, world: World) -> None:
        self.world, self.crm, self.push = world, world.crm, world.push
        self.dice = world.crm.dice
        self.old: list[tuple[str, dict]] = []  # pushes to send again later, as a slow network would
        self.done: list[str] = []
        self.both = world.source.client.about()["capabilities"]["combineAll"]  # some installs refuse it

    def some(self) -> tuple[str, ...]:
        return tuple(n for n in NAMES if self.dice.random() < 0.45)

    def entry(self) -> Entry:
        return self.dice.choice(self.crm.live())

    def folder(self) -> Folder:
        return self.dice.choice(list(self.crm.folders.values()))

    # Each returns the entries whose answers may have changed

    def add(self) -> list[Entry]:
        kind, only = self.dice.choice(("note", "file", "ticket")), self.some()
        made = self.crm.entry(kind, "Item", self.folder(), **({"only": only} if only and self.dice.random() < 0.3 else {"also": only}))
        self.push.entries(made)
        return [made]

    def add_under(self) -> list[Entry]:
        above = self.entry()
        if above.under or not above.folder:
            return []
        made = self.crm.entry("note", "Reply", self.crm.folders[above.folder], under=above, also=self.some())
        self.push.entries(made)
        return [made]

    def rewrite(self) -> list[Entry]:
        entry = self.entry()
        for name in sorted(self.crm.readers(entry.id)):
            self.world.answers.learn(name, entry)  # the old text is there, so that it goes says something
        old = self.crm.rewrite(entry)
        self.push.entries(entry)
        self.world.answers.old_words_are_gone(old, entry, chat=False)
        return [entry]

    def share(self) -> list[Entry]:
        entry = self.entry()
        self.old.append(("/items/access", {"id": entry.id, "access": self.push.access(entry)}))
        self._share(entry)
        self.push.sharing(entry)
        return self.below(entry)

    def share_folder(self) -> list[Entry]:
        folder = self.folder()
        self.old.append(("/containers", self.push.container(folder)))
        self._share(folder)
        self.push.sharing(folder)
        return self.crm.live()

    def _share(self, thing: Entry | Folder) -> None:
        if self.crm.place(thing) and self.dice.random() < 0.6:
            self.crm.share(thing, also=self.some(), both=self.dice.random() < 0.3 and self.both)
        else:
            self.crm.share(thing, only=self.some())

    def move(self) -> list[Entry]:
        entry = self.entry()
        if entry.under or any(e.under == entry.id for e in self.crm.live()):
            return []
        self.crm.move(entry, self.folder())
        self.push.entries(entry)
        return [entry]

    def move_folder(self) -> list[Entry]:
        folder = self.dice.choice([f for f in self.crm.folders.values() if f.inside])
        to = self.dice.choice([f for f in self.crm.folders.values() if folder.id not in self.above(f)])
        self.crm.move(folder, to)
        self.push.folders(folder)
        return self.crm.live()

    def delete(self) -> list[Entry]:
        entry = self.entry()
        if len(self.crm.live()) < 6 or any(e.under == entry.id for e in self.crm.live()):
            return []
        self.old.append(("/items/access", {"id": entry.id, "access": self.push.access(entry)}))
        self.crm.delete(entry)
        self.push.deleted(entry)
        return [entry]

    def restore(self) -> list[Entry]:
        gone = [e for e in self.crm.entries.values() if e.gone and not (e.under and self.crm.entries[e.under].gone)]
        if not gone:
            return []
        entry = self.dice.choice(gone)
        self.crm.restore(entry)
        self.push.restored(entry)
        return [entry]

    def send_old(self) -> list[Entry]:
        """Something sent long ago arrives now. It must change nothing."""
        if not self.old:
            return []
        path, entry = self.old.pop(self.dice.randrange(len(self.old)))
        self.push.client.push(path, "containers" if path == "/containers" else "items", [entry])
        return self.crm.live()

    def above(self, folder: Folder | None) -> set[str]:
        return {folder.id} | self.above(self.crm.folders.get(folder.inside or "")) if folder else set()

    def below(self, entry: Entry) -> list[Entry]:
        return [entry, *(e for e in self.crm.live() if e.under == entry.id)]

    def step(self) -> None:
        change: Callable[[], list[Entry]] = self.dice.choice([
            self.add, self.add_under, self.rewrite, self.share, self.share, self.share_folder, self.move, self.move_folder,
            self.delete, self.restore, self.send_old])
        touched = change()
        if touched:
            self.done.append(change.__name__)
            sample = self.dice.sample(touched, min(3, len(touched)))
            self.world.answers.compare(*sample)


@pytest.mark.timeout(4 * 3600)  # longer than the longest run asked for (--random-minutes 120) and its comparisons
def test_random_changes(install: Install, world: World, pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch) -> None:
    minutes, on_standin = pytestconfig.getoption("--random-minutes"), install.standin is not None
    if not minutes and not on_standin:
        pytest.fail("Give --random-minutes for a running PipesHub (the gate asks for 120)")
    if minutes and install.restart:
        monkeypatch.setattr(Person, "tries", 14)  # about 165 s: people meet the killed service while it starts
    world = make_world(install, world.source, pytestconfig.getoption("--seed"))
    world.crm.files_as_notes = pytestconfig.getoption("--files-as-notes")
    print(f"\nseed {world.crm.seed}")
    crm = world.crm
    top = [crm.folder("One", only=("dana", "omar")), crm.folder("Two", only=("bob",))]
    inner = crm.folder("Inner", top[0], also=("bob",))
    for folder in (*top, inner, crm.folder("Innermost", inner)):
        crm.entry("note", "Start", folder)
        crm.entry("file", "Start", folder)
    world.push.everything()
    life, end, count, kills = RandomLife(world), time.monotonic() + minutes * 60, 0, 0
    next_kill = time.monotonic() + 120
    try:
        with ThreadPoolExecutor(1) as pool:
            while time.monotonic() < end if minutes else count < 150:
                count += 1
                restart = None
                if install.restart and (count % 40 == 0 or (minutes and time.monotonic() > next_kill)):  # a slow install kills too
                    next_kill = time.monotonic() + 240
                    restart = pool.submit(install.restart)
                life.step()
                if restart:
                    restart.result()  # raises what the command failed with
                    kills += 1
                if count % EVERY == 0:
                    world.answers.compare(deep=count % (EVERY * 2) == 0)
            world.answers.compare(deep=True)
    except Exception as e:
        e.add_note(f"seed {crm.seed}, change {count}, {kills} kills, the last ones: {life.done[-10:]}")
        raise
    print(f"{count} changes, {kills} kills, {world.answers.asked} questions, {len(crm.entries)} entries")
    assert kills or not install.restart, "nothing was killed"
    assert set(life.done) >= {"share", "share_folder", "move_folder", "delete", "restore", "send_old"}, "too few changes to prove anything"
