"""Who has the addresses a source names, and may anything be given to them: one question to the user service.

Asked before the writing transaction. There is an answer for every address, or the call raises: an address that was not
answered is never taken as free.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from app.config.constants.service import TokenScopes
from app.services.janitor.node_call import post_to_node

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping

    from app.config.configuration_service import ConfigurationService
    from app.services.janitor.node_call import NodeTransport

PATH = "/api/v1/users/internal/push-addresses"
#: The most addresses one request may name.
BATCH = 500
_MIN, _MAX = 3, 320


@dataclass(frozen=True)
class AddressAnswer:
    """``account_id``: the account with this address, unless it was removed. ``life`` is "" for one never on hold."""

    account_id: str | None = None
    life: str = ""
    on_hold: bool = False
    used_before: bool = False


def possible(address: str) -> bool:
    """Whether an account can have the address. The user service refuses a whole request that names one it cannot."""
    # An account's address is stored fully lowered: one that changes under that is someone else's.
    # Its length is counted there in UTF-16 units.
    length = len(address.encode("utf-16-le", "surrogatepass")) // 2
    return "@" in address and address == address.lower() == address.strip() and _MIN <= length <= _MAX \
        and not any(unicodedata.category(c) == "Cc" for c in address)


class NoAnswer(RuntimeError):
    """The user service answered something else than what was asked."""


def _answer(found: object) -> tuple[str, AddressAnswer]:
    if not isinstance(found, dict):
        raise NoAnswer("an answer is not an object")
    address, account, life = found.get("address"), found.get("accountId"), found.get("life")
    held, used = found.get("onHold"), found.get("usedBefore")
    if not (
        isinstance(address, str) and isinstance(held, bool) and isinstance(used, bool)
        and "accountId" in found and (account is None or (isinstance(account, str) and account))
        and "life" in found and (life is None or isinstance(life, str))
    ):
        raise NoAnswer("an answer has a missing or a wrong value")
    return address, AddressAnswer(account, life or "", held, used)


async def ask_addresses(
    config_service: ConfigurationService, org_id: str, addresses: Collection[str], *,
    transport: NodeTransport | None = None,
) -> dict[str, AddressAnswer]:
    """An answer for every address, keyed as it was asked."""
    wanted = sorted(set(addresses))
    out: dict[str, AddressAnswer] = {}
    for start in range(0, len(wanted), BATCH):
        batch = wanted[start:start + BATCH]
        body = await post_to_node(
            config_service, org_id, TokenScopes.PUSH_ADDRESS_READ, PATH, {"addresses": batch}, transport
        )
        answers = body.get("answers") if isinstance(body, dict) else None
        if not isinstance(answers, list):
            raise NoAnswer("the answer has no list")
        found = [_answer(a) for a in answers]
        if sorted(address for address, _ in found) != batch:
            raise NoAnswer(f"{len(found)} answers to {len(batch)} addresses, or to others")
        out.update(found)
    return out


def asker(config_service: ConfigurationService) -> Callable[[str, Collection[str]], Awaitable[Mapping[str, AddressAnswer]]]:
    """``ask_addresses`` for one configuration: ``(org_id, addresses)``."""
    return partial(ask_addresses, config_service)
