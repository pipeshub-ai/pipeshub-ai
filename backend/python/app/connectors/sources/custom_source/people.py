"""Who gets the grant for each address a source names: the account that has it, or a pen for one nobody has or had.

``resolve`` asks the user service before the writing transaction, for all addresses at once. ``recheck`` looks at the
nodes again inside it, locked until the commit, and makes the pens. Neither creates a user, a member or a link to a
source. What an account may not have now gets no node: its address waits (``push_rows.WaitingRow``).
"""

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.connectors.sources.custom_source.doors import may_carry
from app.connectors.sources.custom_source.model import lower_address
from app.connectors.sources.custom_source.push_addresses import AddressAnswer, possible
from app.services.graph_db.push_rows import pen_id, push_rows_for
from app.utils.time_conversion import get_epoch_timestamp_in_ms

_COLLECTIONS = {"user": CollectionNames.USERS.value, "pen": CollectionNames.PEOPLE.value}

Ask = Callable[[str, Collection[str]], Awaitable[Mapping[str, AddressAnswer]]]


@dataclass(frozen=True)
class Holder:
    """``node_id`` None: nothing may be granted to this address now. With ``waits`` it is kept as a waiting row, else no
    account can ever have it. ``is_open`` False: nobody has opened the account's node yet, so what it gets is not read."""

    node_id: str | None = None
    kind: Literal["user", "pen"] | None = None
    answer: AddressAnswer = AddressAnswer()
    waits: bool = False
    is_open: bool = True

    @property
    def collection(self) -> str | None:
        return _COLLECTIONS.get(self.kind)


class PeopleChanged(RuntimeError):
    """An address changed hands while it was being locked: run the transaction again."""


async def resolve(store: DataStoreProvider, org_id: str, emails: Iterable[str], ask: Ask) -> dict[str, Holder]:
    """A holder for every address, keyed by the address lowered A to Z."""
    addresses = {lower_address(e) for e in emails}
    out = {a: Holder() for a in addresses if not possible(a)}
    wanted = addresses - out.keys()
    if not wanted:
        return out
    answers = await ask(org_id, wanted)
    if missing := wanted - answers.keys():
        raise RuntimeError(f"no answer for {len(missing)} addresses")
    accounts = {answers[a].account_id for a in wanted if answers[a].account_id and not answers[a].on_hold}
    nodes = {p.account_id: p for p in await push_rows_for(store.graph_provider).persons(org_id, sorted(accounts))} \
        if accounts else {}
    for address in wanted:
        answer = answers[address]
        node = nodes.get(answer.account_id)
        if node is not None and may_carry(node, answer):
            out[address] = Holder(node.id, "user", answer, is_open=node.is_open)
        elif answer.account_id is None and not answer.used_before and not answer.on_hold:
            out[address] = Holder(pen_id(org_id, address), "pen", answer)
        else:
            out[address] = Holder(answer=answer, waits=True)
    return out


async def recheck(
    tx: GraphTransactionStore, org_id: str, holders: Mapping[str, Holder], *, record: bool = True,
) -> dict[str, Holder]:
    """What ``resolve`` answered, with every holder's node locked and, for a user, owned by the account. Raises
    ``PeopleChanged`` when a node is not that account's any more. Without ``record`` no pen is made and nothing is
    written on a node."""
    now = get_epoch_timestamp_in_ms()
    pens = {h.node_id: a for a, h in holders.items() if h.kind == "pen"}
    if pens and record:
        await tx.batch_upsert_nodes(
            [{"_key": i, "id": i, "orgId": org_id, "pushAddress": pens[i], "createdAtTimestamp": now, "updatedAtTimestamp": now}
             for i in sorted(pens)], CollectionNames.PEOPLE.value,
        )
    users: dict[str, list[str]] = {}
    for address, holder in holders.items():
        if holder.kind == "user":
            users.setdefault(holder.node_id, []).append(address)
    if not users:
        return dict(holders)
    await tx.lock_nodes(CollectionNames.USERS.value, users)
    rows = tx.push_rows()
    accounts = sorted({h.answer.account_id for h in holders.values() if h.kind == "user"})
    nodes = {p.id: p for p in await rows.persons(org_id, accounts, tx.txn)}
    changed = []
    for node_id, addresses in sorted(users.items()):
        node, answer = nodes.get(node_id), holders[addresses[0]].answer
        if node is None or not may_carry(node, answer):
            raise PeopleChanged("an account's node changed hands")
        # The first grant makes the node the account's.
        fields = {} if node.owner[0] else {"pushOwnerAccount": answer.account_id, "pushOwnerLife": answer.life}
        if new := sorted(set(addresses) - set(node.addresses)):
            fields["pushAddresses"] = [*node.addresses, *new]
        if fields:
            changed.append({"_key": node_id, "id": node_id, **fields})
    if changed and record:
        await tx.batch_update_nodes(changed, CollectionNames.USERS.value)
    return dict(holders)
