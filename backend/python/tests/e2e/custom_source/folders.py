"""The folders of scenarios 12 and 13."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from source_app.crm import Entry, Thing
    from world import World


def acme_folders(world: World) -> dict[str, Entry]:
    crm = world.crm
    acme = crm.folder("Acme", only=("dana", "omar"))
    legal = crm.folder("Legal", acme, only=("dana",))
    drafts = crm.folder("Drafts", legal)
    proposals = crm.folder("Proposals", acme, also=("bob",))
    return {
        "acme": crm.entry("file", "Overview", acme),
        "legal": crm.entry("file", "Contract", legal),
        "drafts": crm.entry("file", "Draft", drafts),
        "proposals": crm.entry("file", "Proposal", proposals),
        "omars": crm.entry("file", "Memo", legal, only=("omar",)),
    }


def all_is_offered(world: World, thing: Thing) -> bool:
    """`combine: all`, on an entry that the CRM just shared that way. An install that does not offer it must refuse it by name."""
    if world.source.client.about()["capabilities"]["combineAll"]:
        return True
    folder = thing.id in world.crm.folders
    path, sent = ("/containers", world.push.container(thing)) if folder else ("/items/access", {"id": thing.id, "access": world.push.access(thing)})
    answer = world.source.client.push(path, "containers" if folder else "items", [sent])[0]
    if "error" not in answer:  # a live entry may still take readers away; then it must have done so
        world.answers.compare(deep=True)
        return False
    error = answer["error"]
    assert (error["code"], error["retryable"]) == ("not_supported_yet", False)
    return False
