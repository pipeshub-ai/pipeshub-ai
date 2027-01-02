"""Scenario 8: wrong data. A clear error naming the field, and the other items are saved."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

import pytest
from client import GaveUp, Refused
from source_app.export import file_of
from waiting import indexed

if TYPE_CHECKING:
    from collections.abc import Callable

    from world import World

Item = dict[str, Any]


def without_access(item: Item) -> None:
    del item["access"]


def without_content(item: Item) -> None:
    del item["content"]


def misspelt(item: Item) -> None:
    item["acess"] = item["access"]


def bad_date(item: Item) -> None:
    item["createdAt"] = "yesterday"


def bad_email(item: Item) -> None:
    item["access"]["grants"].append({"type": "user", "email": "not an address"})


def too_large(item: Item) -> None:
    item["content"]["text"] = "x" * (1024 * 1024 + 1)


def in_microseconds(item: Item) -> None:
    item["access"]["version"] *= 1000


def with_a_script(item: Item) -> None:
    item["url"] = "javascript:alert(1)"


def inherits_from_nothing(item: Item) -> None:
    item["access"] |= {"inheritFrom": "container", "combine": "any"}


WRONG = [
    (without_access, "access_required", "access"),
    (without_content, "content_missing", "content"),
    (misspelt, "invalid_entry", "acess"),
    (bad_date, "invalid_entry", "createdAt"),
    (bad_email, "invalid_entry", "access.grants.1.email"),
    (too_large, "text_too_large", "content.text"),
    (in_microseconds, "version_out_of_range", "access.version"),
    (with_a_script, "invalid_entry", "url"),
    (inherits_from_nothing, "invalid_entry", "access.inheritFrom"),
]


@pytest.mark.parametrize(("spoil", "code", "field"), WRONG, ids=[w[0].__name__ for w in WRONG])
def test_one_bad_entry_is_named_and_the_others_are_saved(spoil: Callable[[Item], None], code: str, field: str, world: World) -> None:
    before, wrong, after = (world.crm.entry("note", t, only=("dana",)) for t in ("First", "Wrong", "Last"))
    items = [world.push.item(e, world.push.content(e)) for e in (before, wrong, after)]
    spoil(items[1])
    first, bad, last = world.source.client.push("/items", "items", items)
    assert "error" not in first and "error" not in last
    error = bad["error"]
    assert (error["code"], error["retryable"]) == (code, False)
    assert error["message"]
    assert field in [f["field"] for f in error.get("fieldErrors", ())], f"the error does not name the field: {error}"
    world.crm.entries.pop(wrong.id)
    world.answers.compare(before, after)
    assert world.source.client.status([wrong.id])[0]["state"] == "unknown"


@pytest.mark.parametrize("what", ["folder", "note"])
def test_who_else_may_read_is_never_assumed(what: str, world: World) -> None:
    """Followed by a list, "inherit" could mean either or both. Left open, it is refused and nobody reads it."""
    acme = world.crm.folder("Acme", only=("dana", "omar"))
    world.push.folders(acme)
    client = world.source.client
    if what == "folder":
        inner = world.crm.folder("Inner", acme, also=("dana",), both=True)
        sent, path = world.push.container(inner), "containers"
    else:
        inner = world.crm.entry("note", "Plan", acme, also=("dana",), both=True)
        sent, path = world.push.item(inner, world.push.content(inner)), "items"
    del sent["access"]["combine"]
    error = client.push(f"/{path}", path, [sent])[0]["error"]
    assert (error["code"], error["retryable"]) == ("invalid_entry", False)
    assert "access.combine" in [f["field"] for f in error["fieldErrors"]]
    assert client.status([inner.id], path)[0]["state"] == "unknown"
    if what == "note":
        if not client.about()["capabilities"]["combineAll"]:
            world.crm.share(inner, also=("dana",))
        world.push.entries(inner)
        world.answers.compare(deep=True)


def test_a_file_of_another_size_is_refused(world: World) -> None:
    file = world.crm.entry("file", "Contract", only=("dana",))
    data = file_of(file)
    try:
        result = world.source.client.upload(file.id, "contract.pdf", data, size=len(data) + 1)
    except GaveUp as e:  # the link takes the announced size only, so storage refused the bytes
        assert str(e).startswith("storage did not take"), str(e)
        assert world.source.client.status([file.id])[0]["state"] == "unknown"
        return
    assert result["error"]["code"] == "size_mismatch"
    assert "contentRef" not in result


def test_a_file_with_the_wrong_hash_is_never_shown_as_good(world: World) -> None:
    """Either storage refuses the bytes, or the item is reported as failed, with the reason: the description allows both."""
    file = world.crm.entry("file", "Contract", only=("dana",))
    data = file_of(file)
    client = world.source.client
    client.give_up_after = 0
    try:
        result = client.upload(file.id, "contract.pdf", data, sha256=hashlib.sha256(b"something else").hexdigest())
    except GaveUp as e:  # storage did not take it
        assert str(e).startswith("storage did not take"), str(e)
        return
    if "error" in result:
        assert result["error"]["code"] == "hash_mismatch", result
        return
    world.push.client.push("/items", "items", [world.push.item(file, {"contentRef": result["contentRef"]})])
    assert indexed(client, file.id) == {file.id: "FAILED"}
    assert client.status([file.id])[0]["indexingReason"]
    assert [p["code"] for p in client.problems() if p["id"] == file.id] == ["indexing_failed"]


def test_the_same_id_twice_refuses_both(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    item = world.push.item(note, world.push.content(note))
    results = world.source.client.push("/items", "items", [item, item])
    assert [r["error"]["code"] for r in results] == ["duplicate_id"] * 2


@pytest.mark.parametrize(("body", "status", "reason", "limit"), [
    ({"items": [], "sesion": "s_1"}, 400, "invalid_request", None),
    ({}, 400, "invalid_request", None),
    ({"items": [{"id": str(i)} for i in range(101)]}, 400, "invalid_request", "itemsPerRequest"),
    ({"items": [{"id": "big", "title": "x" * (8 * 1024 * 1024)}]}, 413, "body_too_large", "requestBytes"),
], ids=["unknown field", "no list", "101 entries", "over 8 MB"])
def test_a_request_that_makes_no_sense_fails_whole(body: Item, status: int, reason: str, limit: str | None, world: World) -> None:
    with pytest.raises(Refused) as refused:
        world.source.client.call("POST", "/items", body)
    assert (refused.value.status, refused.value.reason) == (status, reason)
    assert refused.value.request_id
    if limit:
        assert refused.value.details["limit"] == limit


@pytest.mark.parametrize(("path", "name"), [("/items/access", "items"), ("/delete", "deletes"), ("/access/changes", "changes")])
def test_the_urgent_calls_take_less(path: str, name: str, world: World) -> None:
    with pytest.raises(Refused) as refused:
        world.source.client.call("POST", path, {name: [{"id": "x" * (1024 * 1024)}]})
    assert (refused.value.status, refused.value.reason) == (413, "body_too_large")
