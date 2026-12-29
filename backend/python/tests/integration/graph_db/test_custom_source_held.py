"""An address on hold from the push to the confirmation to the resend, on each graph store: the rows the admin's list is
made of, ``resendNeeded`` and ``resend_needed``, and the doors. The user service is a stand-in for its two routes, which
its own tests hold to the same answers.

Environment: as in ``test_custom_source_graph_writes.py``.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jwt
import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors
from app.connectors.sources.custom_source import admin_router, problems
from app.connectors.sources.custom_source import doors as doors_module
from app.connectors.sources.custom_source.held import Held
from app.connectors.sources.custom_source.model import AccessChange
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.core.org_context import for_org
from app.services.graph_db.ingest_rows import ingest_rows_for
from tests.integration.graph_db.test_custom_source_doors import d  # noqa: F401
from tests.integration.graph_db.test_custom_source_writer import (
    CLIENT,
    UNCHANGED,
    answers,
    box,
    doc,
    to,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.integration.graph_db.test_custom_source_doors import Doored

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ANN = "ann@x.io"


class Node:
    """``/users/internal/push-holds``: the accounts are those ``Doored`` answers pushes with."""

    def __init__(self, source: Doored) -> None:
        self.d, self.asked = source, []

    async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        claims = jwt.decode(headers["Authorization"].split()[1], options={"verify_signature": False})
        confirm = url.endswith("/push-holds/confirm")
        assert claims["scopes"] == ["push_hold:confirm" if confirm else "push_address:read"]
        self.asked.append((claims["orgId"], confirm, json))
        accounts = self.d.accounts if claims["orgId"] == self.d.org else {}

        def seen(a: AddressAnswer) -> str:
            return f"{a.account_id}:{a.life}"

        if not confirm:
            return 200, {"holds": [
                {"address": x, "seen": seen(a)} for x in json["addresses"]
                if (a := accounts.get(x)) and a.account_id and a.on_hold
            ]}
        a = accounts.get(json["address"])
        if not a or seen(a) != json["seen"]:
            return 200, {"accountId": None, "lifted": False}
        if a.on_hold:
            accounts[json["address"]] = dataclasses.replace(a, on_hold=False)
        return 200, {"accountId": a.account_id, "lifted": a.on_hold}


class _Config:
    async def get_config(self, key: str, *_: object, **__: object) -> dict:
        return {"scopedJwtSecret": "x" * 40}


@pytest.fixture
def held(d: Doored, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Held]:  # noqa: F811
    monkeypatch.setattr(doors_module, "doors_for", lambda *_: d.new_doors())
    node = Node(d)

    def make() -> Held:
        store = Held(d.processor.data_store_provider, _Config(), transport=node)
        store.node = node
        return store

    return make


async def opened() -> None:
    """What the confirmation started beside itself."""
    while doors_module._running:
        await asyncio.gather(*doors_module._running)


def on_hold(d: Doored, name: str = "ann", life: str = "life-1") -> None:  # noqa: F811
    d.accounts[f"{name}@x.io"] = AddressAnswer(d.uid(name), life, on_hold=True, used_before=True)


async def listed(store: Held, d: Doored, connector: str | None = None) -> dict[str, str]:  # noqa: F811
    found, _ = await store.page(d.org, connector or d.conn, "", 100)
    return dict(found)


async def resend(d: Doored) -> tuple[int, list[tuple[str, str]]]:  # noqa: F811
    """What the source is told: the count, and the entries listed."""
    graph = d.provider
    answer = await problems.page(graph, ingest_rows_for(graph), d.org, d.conn, None, None)
    return (await problems.resend_needed(graph, d.org, d.conn),
            sorted((p["entity"], p["id"]) for p in answer["problems"] if p["code"] == "resend_needed"))


# -- the whole path ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("granted", ["item", "container"])
async def test_hold_push_confirm_resend(d: Doored, held, granted: str) -> None:  # noqa: F811
    on_hold(d)
    entries = [box(), doc("doc", "ann")] if granted == "item" else [box("box", "ann"), doc("doc", inherit="container")]
    entity, external_id = ("item", "doc") if granted == "item" else ("container", "box")
    await d.push(*entries)
    store = held()
    assert (await d.who("doc"), await resend(d)) == (set(), (0, []))
    seen = await listed(store, d)
    assert list(seen) == [ANN]

    # The source sends everything again on its own. That confirms nothing.
    assert await d.push(*entries) == [UNCHANGED, UNCHANGED]
    assert (await d.who("doc"), await resend(d), await d.waiting(external_id, entity)) == (set(), (0, []), {ANN: False})

    assert await store.confirm(d.org, d.conn, ANN, seen[ANN], "boss") == "applied"
    await opened()
    assert await resend(d) == (1, [(entity, external_id)])
    assert await d.who("doc") == set(), "what was held back is handed over by a push, never by the confirmation"
    assert await listed(store, d) == {}

    assert [a[1] for a in await d.push(*entries)].count("applied") == 1
    assert (await d.who("doc"), await resend(d), await d.waiting(external_id, entity)) == ({"ann"}, (0, []), {})
    assert await store.confirm(d.org, d.conn, ANN, seen[ANN], "boss") == "unchanged"


async def test_hold_change_call_confirm_resend(d: Doored, held) -> None:  # noqa: F811
    on_hold(d)
    await d.settle("bob")
    await d.push(box(), doc("doc", "bob"))
    change = AccessChange("item", "doc", version=2, base_version=1, add=to("ann"))
    await d.push(change)
    store = held()
    assert await d.waiting() == {ANN: False}

    assert await store.confirm(d.org, d.conn, ANN, (await listed(store, d))[ANN], "boss") == "applied"
    await opened()
    assert (await d.who("doc"), await resend(d)) == ({"bob"}, (1, [("item", "doc")]))

    # The same change again cannot build on what is stored now: the source then sends the whole list.
    [again] = await d.writer.apply(d.ctx, [change])
    assert again.error.code == "base_version_mismatch"
    await d.push(doc("doc", "bob", "ann", version=1, access_version=2))
    assert (await d.who("doc"), await resend(d), await d.waiting()) == ({"ann", "bob"}, (0, []), {})


async def test_a_grant_from_before_the_hold_comes_back_only_by_a_push(d: Doored, held) -> None:  # noqa: F811
    await d.settle("ann")
    await d.push(box(), doc("old", "ann"))
    assert await d.who("old") == {"ann"}
    # Removed and back: the node is closed, and the account is on hold in a new life.
    await d.provider.close_push_doors(d.org, [d.uid("ann")])
    on_hold(d, life="life-2")
    await d.push(doc("new", "ann"))
    store = held()

    assert await store.confirm(d.org, d.conn, ANN, (await listed(store, d))[ANN], "boss") == "applied"
    await opened()

    assert (await d.who("old"), await d.who("new"), await d.grants("ann")) == (set(), set(), [])
    assert await resend(d) == (2, sorted([("item", "old"), ("item", "new")]))


async def test_a_confirmation_in_one_source_asks_every_source_to_send_again(d: Doored, held) -> None:  # noqa: F811
    await d.provider.batch_update_nodes(
        [{"_key": d.other_conn, "id": d.other_conn, "ingestMode": "push", "type": Connectors.CUSTOM_SOURCE.value,
          "ingestCredentials": [CLIENT]}], C.APPS.value)
    other = dataclasses.replace(d.ctx, connector_id=d.other_conn)
    on_hold(d)
    await d.push(box(), doc("doc", "ann"))
    there = [box(), doc("there", "ann")]
    assert len(answers(await d.writer.apply(other, there))) == 2
    store = held()
    assert list(await listed(store, d)) == list(await listed(store, d, d.other_conn)) == [ANN]

    assert await store.confirm(d.org, d.conn, ANN, (await listed(store, d))[ANN], "boss") == "applied"
    await opened()

    assert await problems.resend_needed(d.provider, d.org, d.other_conn) == 1
    assert (await d.grants("ann"), await listed(store, d, d.other_conn)) == ([], {})


# -- what confirms nothing ---------------------------------------------------------------------------------------


async def test_an_address_this_source_does_not_wait_for_answers_alike(d: Doored, held) -> None:  # noqa: F811
    on_hold(d)
    on_hold(d, "bob")
    await d.push(box(), doc("doc", "ann"))
    store = held()
    seen = (await listed(store, d))[ANN]
    store.node.asked.clear()

    for connector, address in ((d.conn, "nobody@x.io"), (d.conn, "bob@x.io"), (d.other_conn, ANN)):
        assert await store.confirm(d.org, connector, address, seen, "boss") == "unchanged"
    # Somebody else's organization, bound to the request as theirs: the same source id and address mean nothing there.
    async def theirs() -> None:
        with for_org("0" * 24, job="custom-source-test"):
            assert await store.confirm("0" * 24, d.conn, ANN, seen, "boss") == "unchanged"
            assert await store.page("0" * 24, d.conn, "", 100) == ([], None)

    await asyncio.create_task(theirs(), context=contextvars.Context())

    assert store.node.asked == [], "the user service is not asked about an address that is not held here"
    assert d.accounts[ANN].on_hold


@pytest.mark.parametrize("since", ["removed", "new life", "next account"])
async def test_an_account_that_changed_since_it_was_listed_stays_shut(d: Doored, held, since: str) -> None:  # noqa: F811
    on_hold(d)
    await d.push(box(), doc("doc", "ann"))
    store = held()
    seen = (await listed(store, d))[ANN]
    if since == "removed":
        del d.accounts[ANN]
    else:
        on_hold(d, "ann" if since == "new life" else "bob", "life-2")
        if since == "next account":
            d.accounts[ANN] = d.accounts.pop("bob@x.io")

    assert await store.confirm(d.org, d.conn, ANN, seen, "boss") == "unchanged"
    await opened()

    assert (await d.who("doc"), await resend(d), await d.waiting()) == (set(), (0, []), {ANN: False})
    assert since == "removed" or d.accounts[ANN].on_hold


async def test_two_admins_at_once_lift_the_hold_once(d: Doored, held) -> None:  # noqa: F811
    on_hold(d)
    await d.push(box(), doc("doc", "ann"))
    store = held()
    seen = (await listed(store, d))[ANN]

    both = await asyncio.gather(*(held().confirm(d.org, d.conn, ANN, seen, who) for who in ("boss", "other")))
    await opened()

    assert sorted(both) == ["applied", "unchanged"]
    assert await resend(d) == (1, [("item", "doc")])
    await d.push(box(), doc("doc", "ann"))
    assert await d.who("doc") == {"ann"}


@pytest.mark.parametrize("finished_by", ["confirming again", "the hourly pass"])
async def test_a_stop_after_the_hold_was_lifted_is_finished(
    d: Doored, held, monkeypatch: pytest.MonkeyPatch, finished_by: str,  # noqa: F811
) -> None:
    on_hold(d)
    await d.push(box(), doc("doc", "ann"))
    store = held()
    seen = (await listed(store, d))[ANN]
    with monkeypatch.context() as patched:
        patched.setattr("app.connectors.sources.custom_source.held.open_soon", lambda *_: None)
        assert await store.confirm(d.org, d.conn, ANN, seen, "boss") == "applied"
    assert await resend(d) == (0, [])

    if finished_by == "the hourly pass":
        await d.hourly()
    else:
        assert await store.confirm(d.org, d.conn, ANN, seen, "boss") == "unchanged"
        await opened()

    assert await resend(d) == (1, [("item", "doc")])


# -- the list ----------------------------------------------------------------------------------------------------


async def test_the_list_is_paged_by_address_and_holds_only_what_can_be_confirmed(d: Doored, held) -> None:  # noqa: F811
    on_hold(d)
    on_hold(d, "cat")
    # Used before and nobody's: it waits, and nobody can confirm it.
    d.accounts["gone@x.io"] = AddressAnswer(used_before=True)
    await d.push(box(), doc("a", "ann", "cat"), doc("b", "ann"), doc("c", "gone"))
    store = held()

    assert await d.rows.page_held(d.org, d.conn, "", 2) == [ANN, "cat@x.io"]
    assert await d.rows.page_held(d.org, d.conn, "cat@x.io", 5) == ["gone@x.io"]
    assert await d.rows.page_held(d.org, d.other_conn, "", 5) == []
    assert [await d.rows.holds(d.org, c, ANN) for c in (d.conn, d.other_conn)] == [True, False]

    first, after = await store.page(d.org, d.conn, "", 1)
    assert ([a for a, _ in first], after) == ([ANN], ANN)
    second, after = await store.page(d.org, d.conn, after, 1)
    assert ([a for a, _ in second], after) == (["cat@x.io"], "cat@x.io")
    assert await store.page(d.org, d.conn, after, 1) == ([], None)
    assert [len(json["addresses"]) for _, _, json in store.node.asked] == [1, 1, 1]


def test_the_admin_routes_are_given_this_store(d: Doored) -> None:  # noqa: F811
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(graph_provider=d.provider), container=SimpleNamespace(config_service=_Config)),
    )
    assert isinstance(admin_router.held_store(request), Held)
