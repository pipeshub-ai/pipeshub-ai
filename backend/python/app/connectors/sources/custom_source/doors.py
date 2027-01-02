"""Which account a person's node carries grants of custom sources for, and what happens to the grants when that changes.

A grant given for an address stays with the account it was given to. An account opens its node (``settle``) only when
the user service says that it is not on hold; what the node carried for an earlier account is taken away first. An
address that has another owner now loses its old grants (``_take_back``). Whatever is taken away becomes a waiting row,
and a row becomes ``ready`` once its person may have the entry: the source is then asked to send the entry again.

Every step is one transaction and leaves a state from which the next pass goes on. It locks in the order of a push:
ledger rows, the source, pens, user nodes. ``settle_page`` is the pass over a whole organization.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.config.custom_source_stores import CustomSourcesNotSupported
from app.connectors.sources.custom_source import old_text
from app.connectors.sources.custom_source.model import lower_address
from app.connectors.sources.custom_source.push_addresses import (
    BATCH,
    AddressAnswer,
    asker,
    possible,
)
from app.core.org_context import for_org, spawn_detached
from app.services.graph_db.ingest_rows import RowKey, ingest_rows_for
from app.services.graph_db.push_rows import (
    HeldGrant,
    PersonNode,
    WaitingRow,
    pen_id,
    push_rows_for,
)
from app.services.permissions.epochs import principal_epoch_key
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Collection,
        Iterable,
        Mapping,
        Sequence,
    )

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_store.graph_data_store import (
        GraphDataStore,
        GraphTransactionStore,
    )
    from app.connectors.sources.custom_source.model import LedgerRow

USERS = CollectionNames.USERS.value
logger = logging.getLogger(__name__)
PEOPLE = CollectionNames.PEOPLE.value
PERMISSION = CollectionNames.PERMISSION.value
COLLECTION = {
    "item": CollectionNames.RECORDS.value,
    "container": CollectionNames.RECORD_GROUPS.value,
    "group": CollectionNames.GROUPS.value,
}
#: Entries changed in one transaction.
PAGE = 200
#: Persons, pens or addresses looked at in one step of the pass.
PERSONS = 200
#: "open" comes first: it takes access away, and a later phase that fails ends the pass.
_PHASES = ("open", "persons", "pens", "waiting")
#: Open nodes looked at in one step of the first phase: one question to the user service.
OPEN = BATCH
#: How often a node that is given something while it is emptied is emptied again.
REMOVALS = 5


def _owned(person: PersonNode, answer: AddressAnswer) -> bool:
    """Whether the node belongs to nobody and carries nothing, or to the answer's account in this life. An
    opened node's ``pushOwnerLife`` is ``<life>:<opening>``: what was cached under an earlier opening of the same life is
    not used again."""
    account, life = person.owner
    return not person.leftover and (not account or (account == answer.account_id and life.partition(":")[0] == answer.life))


def may_carry(person: PersonNode, answer: AddressAnswer) -> bool:
    """Whether the node belongs to the account of the answer and may hold its grants: nobody's, or already this one's."""
    return (
        answer.account_id is not None and not answer.on_hold and person.account_id == answer.account_id
        and _owned(person, answer)
    )


def ready_again(row: LedgerRow) -> LedgerRow:
    """The row so that the same list, sent again at the same version, is written again. Nothing is indexed again."""
    return replace(row, access_digest="", list_digest="", last_change_digest="", adds_due=True)


def _edge(collection: str, node_id: str, grant: HeldGrant) -> dict[str, Any]:
    now = get_epoch_timestamp_in_ms()
    return {
        "from_collection": collection, "from_id": node_id, "to_collection": COLLECTION[grant.entity], "to_id": grant.entry_id,
        "type": "USER", "role": "READER", "pushAddress": grant.address, "createdAtTimestamp": now, "updatedAtTimestamp": now,
    }


async def _sources(store: GraphDataStore, org_id: str) -> list[str]:
    found = await store.graph_provider.get_nodes_by_filters(
        CollectionNames.APPS.value, {"orgId": org_id, "ingestMode": "push"}, return_fields=["_key"], raise_on_error=True,
    )
    return sorted(str(a.get("_key") or a["id"]) for a in found or [])


async def has_source(store: GraphDataStore, org_id: str) -> bool:
    """Whether the organization has a custom source. One without has no pen, row or door, and nothing to do here."""
    return bool(await store.graph_provider.get_nodes_by_filters(
        CollectionNames.APPS.value, {"orgId": org_id, "ingestMode": "push"}, return_fields=["_key"], raise_on_error=True,
    ))


class Doors:
    def __init__(
        self, store: GraphDataStore,
        ask: Callable[[str, Collection[str]], Awaitable[Mapping[str, AddressAnswer]]],
        bump: Callable[[str, Sequence[str]], Awaitable[None]],
        drop_access: Callable[[str, str], Awaitable[None]],
    ) -> None:
        """``bump(org_id, account_ids)`` drops what is cached of what these accounts may read, or raises;
        ``drop_access(org_id, connector_id)`` drops a source's cached access."""
        self._store = store
        self._ask, self._bump, self._drop = ask, bump, drop_access
        self._rows = push_rows_for(store.graph_provider)
        self._ledger = ingest_rows_for(store.graph_provider)

    async def _write(self, work: Callable[[GraphTransactionStore], Awaitable[Any]]) -> Any:  # noqa: ANN401
        if not self._store.graph_provider.takes_custom_sources():
            raise CustomSourcesNotSupported
        return await self._store.execute_in_transaction(work, explicit=True)

    async def _write_access(
        self, org_id: str, sources: Callable[[], Iterable[str]], work: Callable[[GraphTransactionStore], Awaitable[Any]],
    ) -> Any:  # noqa: ANN401
        """A write that may let somebody in, and so hides the earlier texts still waiting in ``sources``."""
        while True:
            try:
                return await self._write(work)
            except old_text.TooManyOldTexts:
                for connector_id in sources():
                    await old_text.drain(self._store, org_id, connector_id)

    # ---------------------------------------------------------------- inside a transaction

    async def _claim(
        self, tx: GraphTransactionStore, org_id: str, connector_id: str, entry_ids: Iterable[str],
    ) -> dict[str, LedgerRow]:
        """The entries' ledger rows that are ``live``, locked, and then the source."""
        found = await self._ledger.read_rows(tx.txn, org_id, connector_id, sorted(set(entry_ids)))
        keys = [RowKey(r.id, r.entity, r.external_id) for r in found.values()]
        rows = await tx.lock_ingest_rows(org_id, connector_id, keys) if keys else {}
        # One that was deleted meanwhile came back empty.
        if fresh := [r.id for r in rows.values() if r.state == "undefined" and r.version is None and r.expires_at is None and r.session is None]:
            await tx.delete_ingest_rows(org_id, connector_id, fresh)
        await tx.touch_ingest_source(org_id, connector_id, {})
        return {r.id: r for r in rows.values() if r.state == "live"}

    async def _set(self, tx: GraphTransactionStore, person: PersonNode, **fields: object) -> None:
        await tx.batch_update_nodes([{"_key": person.id, "id": person.id, **fields}], USERS)

    async def _person(self, tx: GraphTransactionStore, org_id: str, seen: PersonNode) -> PersonNode | None:
        """The node as it is now, locked; None when it names another account than ``seen`` did."""
        await tx.lock_nodes(USERS, [seen.id])
        now = await self._rows.persons(org_id, [seen.account_id], tx.txn)
        return next((p for p in now if p.id == seen.id), None)

    async def _mark(
        self, tx: GraphTransactionStore, org_id: str, connector_id: str, live: Mapping[str, LedgerRow],
        found: Iterable[HeldGrant | WaitingRow], *, ready: bool,
    ) -> None:
        """A waiting row for each; with ``ready`` the entry's next push is written again."""
        rows = [
            WaitingRow(org_id, connector_id, g.entry_id, g.entity, g.address, ready) for g in found if g.entry_id in live
        ]
        if not rows:
            return
        await self._rows.save_waiting(tx.txn, org_id, rows)
        if ready:
            await tx.save_ingest_rows(org_id, [ready_again(live[i]) for i in sorted({r.entry_id for r in rows})])

    async def _pages(
        self, org_id: str, collection: str, node_id: str, address: str | None,
        change: Callable[[GraphTransactionStore, str, list[HeldGrant]], Awaitable[bool]],
    ) -> bool:
        """``change(tx, connector_id, grants)`` for the node's grants, a page of one source at a time, each in its own
        transaction. False as soon as one of them says that it may not go on."""
        after = ""
        while page := await self._rows.page_grants(org_id, collection, node_id, after, PAGE, address=address):
            by_source: dict[str, list[HeldGrant]] = defaultdict(list)
            for grant in page:
                by_source[grant.connector_id].append(grant)
            for connector_id, grants in sorted(by_source.items()):
                if not await self._write_access(
                    org_id, lambda _c=connector_id: [_c], lambda tx, c=connector_id, g=grants: change(tx, c, g),
                ):
                    return False
            after = page[-1].entry_id
        return True

    async def _still(
        self, tx: GraphTransactionStore, org_id: str, collection: str, node_id: str, grants: Sequence[HeldGrant],
        address: str | None = None,
    ) -> list[HeldGrant]:
        """Those entries' grants as they are now."""
        ids = [g.entry_id for g in grants]
        return await self._rows.page_grants(
            org_id, collection, node_id, "", len(ids) + 1, address=address, entry_ids=ids, tx=tx.txn,
        )

    async def _remove(
        self, tx: GraphTransactionStore, collection: str, node_id: str, grants: Sequence[HeldGrant],
    ) -> None:
        if grants:
            await tx.batch_delete_edges([_edge(collection, node_id, g) for g in grants], PERMISSION)

    # ---------------------------------------------------------------- opening

    async def open(self, org_id: str, persons: Sequence[PersonNode]) -> dict[str, AddressAnswer]:
        """Opens each node whose account is not on hold, and answers by address what is known of those now open. None
        while the store might refuse to close it again."""
        if not persons or not await self._store.graph_provider.can_open_push_doors():
            return {}
        nonce = uuid.uuid4().hex

        async def mark(tx: GraphTransactionStore) -> list[PersonNode]:
            await tx.lock_nodes(USERS, [p.id for p in persons])
            now = {p.id: p for p in await self._rows.persons(org_id, [p.account_id for p in persons], tx.txn)}
            held = [now[p.id] for p in persons if p.id in now]
            await tx.batch_update_nodes(
                [{"_key": p.id, "id": p.id, "pushCheck": f"{p.account_id}:{nonce}"} for p in held], USERS
            )
            return [replace(p, check=f"{p.account_id}:{nonce}") for p in held]

        marked = [p for p in await self._write(mark) if possible(lower_address(p.address))]
        if not marked:
            return {}
        answers = await self._ask(org_id, {lower_address(p.address) for p in marked})
        allowed: list[tuple[PersonNode, AddressAnswer]] = []
        for read in marked:
            person, answer = read, answers[lower_address(read.address)]
            # Also for an account on hold: the grants then wait, and go to whoever has their address.
            if person.leftover:
                if not await self._clean(org_id, person):
                    continue
                person = replace(person, leftover=False)
            if answer.on_hold or answer.account_id != person.account_id:
                continue
            if not _owned(person, answer):
                if not await self._clean(org_id, person):
                    continue
                person = replace(person, owner=("", ""))
            allowed.append((person, answer))

        async def write(tx: GraphTransactionStore) -> list[tuple[PersonNode, AddressAnswer]]:
            # The sources before the persons, as in every other write.
            if new := any(not p.is_open for p, _ in allowed):
                for connector_id in sources:
                    await tx.touch_ingest_source(org_id, connector_id, {})
            await tx.lock_nodes(USERS, [p.id for p, _ in allowed])
            now = {p.id: p for p in await self._rows.persons(org_id, [p.account_id for p, _ in allowed], tx.txn)}
            opened = [
                (now[p.id], a) for p, a in allowed
                if p.id in now and now[p.id].check == p.check and may_carry(now[p.id], a)
            ]
            if new and opened:
                for connector_id in sources:
                    await old_text.hide(tx, org_id, connector_id)
            # ``pushCheck`` stays until the cached access was dropped: a pass finds it and does that again.
            await tx.batch_update_nodes(
                [{"_key": p.id, "id": p.id, "pushOpenFor": p.account_id, "pushOwnerAccount": p.account_id,
                  "pushOwnerLife": p.owner[1] if p.is_open else f"{a.life}:{nonce}"} for p, a in opened], USERS,
            )
            return opened

        sources = await _sources(self._store, org_id) if allowed else []
        opened = await self._write_access(org_id, lambda: sources, write) if allowed else []
        if not opened:
            return {}
        # Only after the write that opened the node and changed its life: what was cached while it was closed names no source, so
        # nothing would look at the door for it again.
        await self._bump(org_id, [p.account_id for p, _ in opened])

        async def done(tx: GraphTransactionStore) -> None:
            await tx.lock_nodes(USERS, [p.id for p, _ in opened])
            now = await self._rows.persons(org_id, [p.account_id for p, _ in opened], tx.txn)
            mine = {p.id: p.check for p, _ in opened}
            await tx.batch_update_nodes(
                [{"_key": p.id, "id": p.id, "pushCheck": ""} for p in now if p.check and p.check == mine.get(p.id)], USERS
            )

        await self._write(done)
        return {lower_address(p.address): a for p, a in opened}

    async def _clean(self, org_id: str, seen: PersonNode) -> bool:
        """Closes the node and takes away what it carried for an earlier account or life. False when somebody else is at
        it, or the node has changed hands since."""

        async def close(tx: GraphTransactionStore) -> bool:
            now = await self._person(tx, org_id, seen)
            if now is None or (now.check, now.owner) != (seen.check, seen.owner):
                return False
            await self._set(tx, now, pushOpenFor="")
            return True

        async def page(tx: GraphTransactionStore, connector_id: str, grants: list[HeldGrant]) -> bool:
            live = await self._claim(tx, org_id, connector_id, [g.entry_id for g in grants])
            now = await self._person(tx, org_id, seen)
            if now is None or (now.check, now.owner) != (seen.check, seen.owner):
                return False
            held = await self._still(tx, org_id, USERS, seen.id, grants)
            await self._remove(tx, USERS, seen.id, held)
            await self._mark(tx, org_id, connector_id, live, held, ready=False)
            return True

        async def forget(tx: GraphTransactionStore) -> bool:
            now = await self._person(tx, org_id, seen)
            if now is None or (now.check, now.owner) != (seen.check, seen.owner):
                return False
            if await self._rows.page_grants(org_id, USERS, seen.id, "", 1, tx=tx.txn):
                return False
            await self._set(tx, now, pushOwnerAccount="", pushOwnerLife="", pushAddresses=[])
            return True

        return await self._write(close) and await self._pages(org_id, USERS, seen.id, None, page) and await self._write(forget)

    # ---------------------------------------------------------------- pens

    async def settle_pen(self, org_id: str, address: str, answer: AddressAnswer) -> None:
        """The grants on the pen of an address somebody has, or had: to the account's node when the address was never used
        before and the node is open, else they wait."""
        pen = pen_id(org_id, address)
        if answer.account_id is None and not answer.used_before:
            return
        person, sources = None, set()
        if not answer.used_before:
            person = await self._open_person(org_id, answer)
            if person is None:      # Not open yet: the grants stay where nobody reads them.
                return

        async def page(tx: GraphTransactionStore, connector_id: str, grants: list[HeldGrant]) -> bool:
            live = await self._claim(tx, org_id, connector_id, [g.entry_id for g in grants])
            await tx.lock_nodes(PEOPLE, [pen])
            now = None if person is None else await self._person(tx, org_id, person)
            if person is not None and not (now and now.is_open and may_carry(now, answer)):
                return False
            held = await self._still(tx, org_id, PEOPLE, pen, grants)
            wait = held
            if now is not None:
                # One grant for each person and entry: where the node has one, the address of the pen waits.
                there = {g.entry_id for g in await self._still(tx, org_id, USERS, now.id, grants)}
                move = [g for g in held if g.entry_id not in there]
                wait = [g for g in held if g.entry_id in there]
                if move:
                    sources.add(connector_id)
                    await old_text.hide(tx, org_id, connector_id)
                    await tx.batch_create_edges([_edge(USERS, now.id, g) for g in move], PERMISSION)
                    if address not in now.addresses:
                        await self._set(tx, now, pushAddresses=[*now.addresses, address])
            await self._remove(tx, PEOPLE, pen, held)
            await self._mark(tx, org_id, connector_id, live, wait, ready=False)
            return True

        async def drop(tx: GraphTransactionStore) -> None:
            await tx.lock_nodes(PEOPLE, [pen])
            if not await self._rows.page_grants(org_id, PEOPLE, pen, "", 1, tx=tx.txn):
                await tx.delete_nodes_and_edges([pen], PEOPLE)

        try:
            done = await self._pages(org_id, PEOPLE, pen, None, page)
        finally:
            await self._drop_all(org_id, sources)
        if done:
            await self._write(drop)

    async def _drop_all(self, org_id: str, connector_ids: Iterable[str]) -> None:
        for connector_id in sorted(connector_ids):
            await self._drop(org_id, connector_id)

    # ---------------------------------------------------------------- sweeping

    async def _open_person(self, org_id: str, answer: AddressAnswer) -> PersonNode | None:
        if answer.account_id is None or answer.on_hold:
            return None
        persons = await self._rows.persons(org_id, [answer.account_id])
        return next((p for p in persons if p.is_open and may_carry(p, answer)), None)

    async def sweep(self, org_id: str, answers: Mapping[str, AddressAnswer]) -> None:
        """For each address whose account is open now: the grants somebody else has for it are taken away, and its
        waiting rows become ready."""
        people: dict[str, list[PersonNode]] = defaultdict(list)
        for person in await self._rows.persons(org_id, sorted({x.account_id for x in answers.values() if x.account_id})):
            people[person.account_id].append(person)
        current = {
            a: x for a, x in answers.items()
            if x.account_id and any(p.is_open and may_carry(p, x) for p in people[x.account_id])
        }
        if used := [a for a, x in current.items() if x.used_before]:
            for person in await self._rows.holders_of(org_id, used):
                for address in person.addresses:
                    if address in used and person.account_id != current[address].account_id:
                        await self._take_back(org_id, person, address)
        for address in current:
            await self._make_ready(org_id, address)

    async def _take_back(self, org_id: str, person: PersonNode, address: str) -> None:
        sources: set[str] = set()

        async def page(tx: GraphTransactionStore, connector_id: str, grants: list[HeldGrant]) -> bool:
            live = await self._claim(tx, org_id, connector_id, [g.entry_id for g in grants])
            await tx.lock_nodes(USERS, [person.id])
            held = await self._still(tx, org_id, USERS, person.id, grants, address)
            # A job is on the entry's list: it asks who has the address itself. Taken at the next pass.
            held = [g for g in held if g.entry_id not in live or live[g.entry_id].list_job is None]
            await self._remove(tx, USERS, person.id, held)
            await self._mark(tx, org_id, connector_id, live, held, ready=True)
            if held:
                sources.add(connector_id)
            return True

        try:
            await self._pages(org_id, USERS, person.id, address, page)
        finally:
            await self._drop_all(org_id, sources)
        await self._forget_address(org_id, person, address)

    async def _forget_address(self, org_id: str, person: PersonNode, address: str) -> None:
        async def work(tx: GraphTransactionStore) -> None:
            now = await self._person(tx, org_id, person)
            if now is None or await self._rows.page_grants(org_id, USERS, person.id, "", 1, address=address, tx=tx.txn):
                return
            await self._set(tx, now, pushAddresses=[a for a in now.addresses if a != address])

        await self._write(work)

    async def _make_ready(self, org_id: str, address: str) -> None:
        after = ""
        while page := await self._rows.page_waiting(org_id, address, after, PAGE):
            by_source: dict[str, list[WaitingRow]] = defaultdict(list)
            for row in page:
                by_source[row.connector_id].append(row)
            for connector_id, rows in sorted(by_source.items()):
                async def work(tx: GraphTransactionStore, connector_id: str = connector_id, rows: list = rows) -> None:
                    ids = [r.entry_id for r in rows]
                    live = await self._claim(tx, org_id, connector_id, ids)
                    now = [
                        r for r in await self._rows.read_waiting(tx.txn, org_id, connector_id, ids)
                        if r.address == address and not r.ready
                    ]
                    idle = {i: r for i, r in live.items() if r.list_job is None}
                    await self._mark(tx, org_id, connector_id, idle, now, ready=True)

                await self._write(work)
            after = page[-1].entry_id

    # ---------------------------------------------------------------- when to do it

    async def settle(self, org_id: str, account_ids: Sequence[str]) -> None:
        """After an account joined or was confirmed, in an organization that has a source."""
        opened = await self.open(org_id, await self._rows.persons(org_id, account_ids))
        for address, answer in opened.items():
            await self.settle_pen(org_id, address, answer)
        await self.sweep(org_id, opened)

    async def settle_org(self, org_id: str) -> None:
        """The whole pass at once, for an organization that has just got a source: its people were there before."""
        after = None
        while True:
            _, after = await self.settle_page(org_id, after)
            if after is None:
                return

    async def settle_page(self, org_id: str, after: str | None) -> tuple[int, str | None]:
        """One step of the pass over an organization: how many it looked at, and where to go on (None: done)."""
        phase, _, last = (after or f"{_PHASES[0]}:").partition(":")
        full = PERSONS
        if not self._store.graph_provider.takes_custom_sources() or (
            after is None and not await has_source(self._store, org_id)
        ):
            return 0, None
        if phase == "persons":
            persons = await self._rows.page_unsettled(org_id, last, PERSONS)
            opened = await self.open(org_id, await self._openable(org_id, persons))
            # Their pens and waiting rows have phases of their own: one address at a time here would keep a large
            # organization's last people waiting for minutes.
            await self.sweep(org_id, {a: x for a, x in opened.items() if x.used_before})
            foreign = {
                (p.id, a): p for p in persons for a in p.addresses if a != lower_address(p.address)
            }
            if foreign:
                await self.sweep(org_id, await self._ask(org_id, {a for _, a in foreign}))
                for (_, address), person in foreign.items():
                    await self._forget_address(org_id, person, address)
            found, end = len(persons), persons[-1].id if persons else ""
        elif phase == "pens":
            pens = await self._rows.page_pens(org_id, last, PERSONS)
            answers = await self._ask(org_id, {a for _, a in pens}) if pens else {}
            for _, address in pens:
                await self.settle_pen(org_id, address, answers[address])
            found, end = len(pens), pens[-1][0] if pens else ""
        elif phase == "open":
            persons = await self._rows.page_open(org_id, last, OPEN)
            await self._check_lives(org_id, persons)
            found, end, full = len(persons), persons[-1].id if persons else "", OPEN
        else:
            addresses = await self._rows.waiting_addresses(org_id, last, PERSONS)
            if addresses:
                await self.sweep(org_id, await self._ask(org_id, addresses))
            found, end = len(addresses), addresses[-1] if addresses else ""
        if found == full:
            return found, f"{phase}:{end}"
        later = _PHASES[_PHASES.index(phase) + 1:]
        return found, f"{later[0]}:" if later else None

    async def _openable(self, org_id: str, persons: Sequence[PersonNode]) -> list[PersonNode]:
        """Those ``open`` has something to do for. It writes to each node before it asks, and people on hold and
        connectors' users without an account come back in every pass."""
        shut = {lower_address(p.address) for p in persons if not p.is_open and not p.leftover}
        answers = await self._ask(org_id, asked) if (asked := {a for a in shut if possible(a)}) else {}

        def can_open(person: PersonNode) -> bool:
            answer = answers.get(lower_address(person.address))
            return answer is not None and not answer.on_hold and answer.account_id == person.account_id

        return [p for p in persons if p.leftover or (p.check if p.is_open else can_open(p))]

    async def _check_lives(self, org_id: str, persons: Sequence[PersonNode]) -> None:
        """Closes the nodes that are open for an earlier life of their account: it came back without the step that closes
        them, or the graph was restored from a backup. Every pass looks at all of them, so none depends on when it runs."""
        due = [p for p in persons if possible(lower_address(p.address))]
        if not due:
            return
        answers = await self._ask(org_id, {lower_address(p.address) for p in due})
        for person in due:
            answer = answers[lower_address(person.address)]
            # An address that is somebody else's now says nothing about this account: its event is on the way.
            if answer.account_id == person.account_id and not _owned(person, answer):
                try:
                    await self._clean(org_id, person)
                except Exception as e:     # one that fails keeps nobody else open; the next pass tries again
                    error_class.log_failure(logger, "custom_source.close_person_failed", e, level=logging.WARNING)

    async def give_back(self, org_id: str, node_id: str) -> None:
        """Before a user node is removed for good: nothing it carries is handed on, all of it waits."""

        async def page(tx: GraphTransactionStore, connector_id: str, grants: list[HeldGrant]) -> bool:
            live = await self._claim(tx, org_id, connector_id, [g.entry_id for g in grants])
            await tx.lock_nodes(USERS, [node_id])
            held = await self._still(tx, org_id, USERS, node_id, grants)
            await self._remove(tx, USERS, node_id, held)
            await self._mark(tx, org_id, connector_id, live, held, ready=False)
            return True

        await self._pages(org_id, USERS, node_id, None, page)

    async def remove(self, org_id: str, node_id: str) -> None:
        """Removes a user node for good, after ``give_back``. A push that asked who has the address before the account went
        may still add a grant; the removal looks for one under the lock a push holds until its commit."""

        async def work(tx: GraphTransactionStore) -> bool:
            await tx.lock_nodes(USERS, [node_id])
            if await self._rows.page_grants(org_id, USERS, node_id, "", 1, tx=tx.txn):
                return False
            await tx.delete_nodes_and_edges([node_id], USERS)
            return True

        for _ in range(REMOVALS):
            await self.give_back(org_id, node_id)
            if await self._write(work):
                return
        raise RuntimeError("the user node was given new entries each time it was emptied; it stays until the next purge")


#: Seconds before an opening that failed is tried again; after the last one it is left to the clean-up pass.
_WAITS = (5, 15, 30, 60, 120)
_running: set[asyncio.Task] = set()     # asyncio itself keeps only a weak reference


def open_soon(
    store: GraphDataStore, config_service: ConfigurationService, org_id: str, account_ids: Sequence[str] | None = None,
) -> asyncio.Task:
    """Opens these accounts, or everybody in an organization that has just got a source, beside the request that asks for it."""

    async def run() -> None:
        with for_org(org_id, job="custom-source-doors"):
            for wait in (*_WAITS, None):
                try:
                    doors = doors_for(store, config_service)
                    if account_ids is None:
                        await doors.settle_org(org_id)
                    else:
                        for start in range(0, len(account_ids), PERSONS):
                            await doors.settle(org_id, account_ids[start:start + PERSONS])
                    return
                except Exception as e:
                    error_class.log_failure(logger, "custom_source.open_people_failed", e, level=logging.WARNING)
                if wait is not None:
                    await asyncio.sleep(wait)

    task = spawn_detached(run(), name="custom-source-doors")
    _running.add(task)
    task.add_done_callback(_running.discard)
    return task


def doors_for(store: GraphDataStore, config_service: ConfigurationService) -> Doors:
    from app.services.cache.invalidation_hooks import (
        get_permission_epochs,
        notify_connector_permissions_changed,
        notify_principals_changed,
    )

    async def bump(org_id: str, account_ids: Sequence[str]) -> None:
        epochs = get_permission_epochs()
        if epochs is None:
            raise RuntimeError("the permission epochs are not ready")
        await epochs.bump([principal_epoch_key(org_id, a) for a in account_ids])
        await notify_principals_changed(org_id)     # the version of the viewer scopes; one that fails is retried there

    async def drop(org_id: str, connector_id: str) -> None:
        await notify_connector_permissions_changed(connector_id, org_id)

    return Doors(store, asker(config_service), bump, drop)
