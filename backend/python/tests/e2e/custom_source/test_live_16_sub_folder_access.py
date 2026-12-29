"""Scenario 16: a folder, a sub-folder and items, with every way to take readers from above or not.

Acme is open to Dana and Omar. Closed, inside it, only to Bob: who reads the top does not read it, and who reads it does
not read the top. `any` adds a list to the people from above, `all` needs both. An install that does not offer `all` must
refuse it, and then nobody reads that entry.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from source_app.crm import Thing
    from world import World

EXPECTED = {
    "item: from above": {"dana", "omar"},
    "item: any": {"dana", "omar", "bob"},
    "item: all": {"omar"},
    "item: none": {"bob"},
    "item in closed": {"bob"},
    "item in closed: any": {"bob", "omar"},
    "item in closed: none": {"dana"},
    "sub: any": {"dana", "omar", "bob"},
    "sub: all": {"omar"},
    "item in sub: from above": {"dana", "omar", "bob"},
    "item in sub: all": {"bob"},
    "item in the narrow sub": {"omar"},
    "reply: from above": {"bob"},
    "reply: any": {"bob", "dana"},
    "reply: all": {"bob"},
    "reply: none": {"omar"},
}


def made(world: World) -> dict[str, Thing]:
    crm = world.crm
    acme = crm.folder("Acme", only=("dana", "omar"))
    closed = crm.folder("Closed", acme, only=("bob",))
    wide = crm.folder("Wide", acme, also=("bob",))
    narrow = crm.folder("Narrow", acme, also=("omar", "bob"), both=True)
    alone = crm.entry("note", "Alone", acme, only=("bob",))
    return {
        "item: from above": crm.entry("note", "Item", acme),
        "item: any": crm.entry("note", "Item", acme, also=("bob",)),
        "item: all": crm.entry("note", "Item", acme, also=("omar", "bob"), both=True),
        "item: none": alone,
        "item in closed": crm.entry("note", "Item", closed),
        "item in closed: any": crm.entry("note", "Item", closed, also=("omar",)),
        "item in closed: none": crm.entry("note", "Item", closed, only=("dana",)),
        "sub: any": wide,
        "sub: all": narrow,
        "item in sub: from above": crm.entry("note", "Item", wide),
        "item in sub: all": crm.entry("note", "Item", wide, also=("bob",), both=True),
        "item in the narrow sub": crm.entry("note", "Item", narrow),
        "reply: from above": crm.entry("note", "Reply", acme, under=alone),
        "reply: any": crm.entry("note", "Reply", acme, under=alone, also=("dana",)),
        "reply: all": crm.entry("note", "Reply", acme, under=alone, also=("bob", "dana"), both=True),
        "reply: none": crm.entry("note", "Reply", acme, under=alone, only=("omar",)),
    }


def only_if_offered(world: World, things: dict[str, Thing]) -> None:
    """Pushes everything, or, where `all` is not offered, everything else, after `all` was refused by name."""
    if world.source.client.about()["capabilities"]["combineAll"]:
        world.push.everything()
        return
    needs_all = {name: thing for name, thing in things.items() if thing.sharing.both}
    narrow, refused = things.pop("item in the narrow sub"), {}
    for thing in (*needs_all.values(), narrow):
        (world.crm.folders if thing.id in world.crm.folders else world.crm.entries).pop(thing.id)
    world.push.everything()
    world.answers.compare(deep=True)
    for name, thing in needs_all.items():
        folder = name.startswith("sub")
        path, sent = ("containers", world.push.container(thing)) if folder else ("items", world.push.item(thing, world.push.content(thing)))
        result = world.source.client.push(f"/{path}", path, [sent])[0]
        assert world.source.client.status([thing.id], path)[0]["state"] == "unknown", f"{name} was stored: {result}"
        refused[name] = (result["error"]["code"], result["error"]["retryable"])
        things.pop(name)
        if not folder:
            for person in world.org.people.values():
                assert thing.code not in person.search(thing.title).text.lower(), f"LEAK: {name} was refused and is shown"
    world.answers.compare(deep=True)
    assert set(refused.values()) == {("not_supported_yet", False)}, refused


def test_everybody_at_every_level(world: World) -> None:
    things = made(world)
    assert {name: world.crm.readers(thing.id) for name, thing in things.items()} == EXPECTED, "the CRM's own answer, by hand"
    only_if_offered(world, things)
    world.answers.compare(deep=True)


def test_the_sub_folder_moves(world: World) -> None:
    """What takes its readers from above follows at once, what has its own list stays, and moving back gives it all back."""
    crm = world.crm
    sales, board = crm.folder("Sales", only=("dana", "omar")), crm.folder("Board", only=("bob",))
    sub = crm.folder("Offers", sales)
    below = crm.folder("Old offers", sub)
    follows, deep = crm.entry("note", "Offer", sub), crm.entry("note", "Offer", below)
    added, own = crm.entry("note", "Offer", sub, also=("bob",)), crm.entry("note", "Offer", sub, only=("dana",))
    world.push.everything()
    world.answers.compare(deep=True)
    for place, readers in ((board, {"bob"}), (sales, {"dana", "omar"})):
        crm.move(sub, place)
        world.push.folders(sub)
        assert [crm.readers(e.id) for e in (follows, deep, added, own)] == [readers, readers, readers | {"bob"}, {"dana"}]
        world.answers.compare(deep=True)


def test_a_reader_added_a_list_replaced_and_a_folder_renamed(world: World) -> None:
    crm = world.crm
    acme = crm.folder("Acme", only=("dana",))
    direct, inherited = crm.entry("note", "Plan", only=("dana",)), crm.entry("note", "Plan", acme)
    world.push.everything()
    world.answers.compare(deep=True)
    for readers in (("dana", "omar"), ("bob",), ("dana",)):  # one more, a whole new list, and back
        for thing in (direct, acme):
            crm.share(thing, only=readers)
        world.push.sharing(direct, acme)
        assert crm.readers(inherited.id) == set(readers)
        world.answers.compare(deep=True)
    old = acme.word
    acme.word = crm.new_word()
    acme.title, acme.changed = f"Acme {acme.word.title()}", crm.now()
    world.push.folders(acme)
    assert old not in world.org.people["dana"].browse().text.lower(), "the old name is still shown"
    world.answers.compare(deep=True)


def test_a_folder_is_deleted_with_what_is_in_it_and_comes_back(world: World) -> None:
    crm, client = world.crm, world.source.client
    acme = crm.folder("Acme", only=("dana", "omar"))
    sub = crm.folder("Offers", acme, only=("bob",))
    beside = crm.entry("note", "Beside", only=("dana",))
    inside = [crm.entry("note", "Inside", acme), crm.entry("note", "Inside", sub), crm.entry("note", "Inside", sub, only=("dana",))]
    world.push.everything()
    world.answers.compare(deep=True)
    refused = client.push("/delete", "deletes", [{"entity": "container", "id": acme.id, "version": crm.now()}])[0]
    assert refused["error"]["code"] == "has_children"
    world.answers.compare(deep=True)

    gone = crm.delete_folder(acme)
    for expected in ("applied", "unchanged"):
        assert [r["result"] for r in world.push.deleted(acme)] == [expected]
        world.answers.compare(deep=True)
    states = client.status([acme.id, sub.id], "containers") + client.status([e.id for e in inside])
    assert [s["state"] for s in states] == ["deleted"] * len(gone)
    assert client.status([beside.id])[0]["state"] == "live"

    for thing, state in zip([acme, sub, *inside], states, strict=True):
        thing.deleted = state["deleteVersion"]
        crm.restore(thing)
        world.push.restored(thing)
        world.answers.compare()
    world.answers.compare(deep=True)
