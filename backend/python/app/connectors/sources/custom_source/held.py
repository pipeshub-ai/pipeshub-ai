"""The addresses a source waits for that an administrator can confirm, and the confirmation.

The user service knows which accounts are on hold and lifts the hold; ``doors.open_soon`` then opens the account as after
a join, so there is no second rule for what it may read. A confirmation that was cut short is finished by sending it
again, or by the clean-up pass.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from app.config.constants.service import TokenScopes
from app.connectors.sources.custom_source.doors import open_soon
from app.services.graph_db.push_rows import push_rows_for
from app.services.janitor.node_call import NodeCallError, post_to_node

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.services.janitor.node_call import NodeTransport

PATH = "/api/v1/users/internal/push-holds"
CONFIRM_PATH = f"{PATH}/confirm"

Confirmed = Literal["applied", "unchanged", "checking"]


class Held:
    """Every method names the organization and the source. ``limit`` is at most what the user service takes at once."""

    def __init__(
        self, store: GraphDataStore, config_service: ConfigurationService, *, transport: NodeTransport | None = None,
    ) -> None:
        self._store, self._config, self._transport = store, config_service, transport
        self._rows = push_rows_for(store.graph_provider)

    async def page(self, org_id: str, connector_id: str, after: str, limit: int) -> tuple[list[tuple[str, str]], str | None]:
        """``(address, seen)`` among the next ``limit`` waiting addresses after ``after``, and where to go on (None:
        done). A page may be empty and not the last: most addresses wait for somebody who has not joined."""
        found = await self._rows.page_held(org_id, connector_id, after, limit + 1)
        addresses = found[:limit]
        if not addresses:
            return [], None
        body = await post_to_node(
            self._config, org_id, TokenScopes.PUSH_ADDRESS_READ, PATH, {"addresses": addresses}, self._transport,
        )
        holds = body.get("holds") if isinstance(body, dict) else None
        if not isinstance(holds, list):
            raise NodeCallError("the answer has no list")
        seen: dict[str, str] = {}
        for hold in holds:
            if not (isinstance(hold, dict) and hold.get("address") in addresses
                    and isinstance(hold.get("seen"), str) and hold["seen"]):
                raise NodeCallError("an answer has a missing or a wrong value")
            seen[hold["address"]] = hold["seen"]
        return [(a, seen[a]) for a in addresses if a in seen], addresses[-1] if len(found) > limit else None

    async def confirm(self, org_id: str, connector_id: str, address: str, seen: str, confirmed_by: str) -> Confirmed:
        """The account that had ``address`` when the administrator saw it (``seen``) is taken off hold and opened.
        ``applied``: this call lifted the hold; ``unchanged`` also for an address this source does not wait for;
        ``checking``: the hold stays for now, and the same confirmation is to be sent again: what the account could open
        before is still being closed, or this call was the first to look the account up."""
        if not await self._rows.holds(org_id, connector_id, address):
            return "unchanged"
        body = await post_to_node(
            self._config, org_id, TokenScopes.PUSH_HOLD_CONFIRM, CONFIRM_PATH,
            {"address": address, "seen": seen, "confirmedBy": confirmed_by}, self._transport,
        )
        if not (isinstance(body, dict) and isinstance(body.get("lifted"), bool) and "accountId" in body):
            raise NodeCallError("the answer has a missing or a wrong value")
        if isinstance(account := body["accountId"], str) and account:
            open_soon(self._store, self._config, org_id, [account])
        if body["lifted"]:
            return "applied"
        return "checking" if body.get("checking") is True else "unchanged"
