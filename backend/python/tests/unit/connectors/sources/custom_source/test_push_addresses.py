"""The question who has the addresses: an answer for every one of them, or an error."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import jwt
import pytest

from app.config.constants.service import config_node_constants
from app.connectors.sources.custom_source import push_addresses
from app.connectors.sources.custom_source.push_addresses import (
    AddressAnswer,
    NoAnswer,
    ask_addresses,
)
from app.services.janitor.node_call import NodeCallError

ORG = "a" * 24


class Node:
    def __init__(self, *, status: int = 200, answer: Any = None) -> None:  # noqa: ANN401
        self.status, self.answer, self.asked = status, answer, []

    async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        token = jwt.decode(headers["Authorization"][7:], options={"verify_signature": False})
        self.asked.append((url, token["orgId"], token["scopes"], json["addresses"]))
        return self.status, self.answer if self.answer is not None else {"answers": [answer(a) for a in json["addresses"]]}


def answer(address: str, **over: Any) -> dict:  # noqa: ANN401
    return {"address": address, "accountId": None, "life": None, "onHold": False, "usedBefore": False, **over}


def config() -> Any:  # noqa: ANN401
    async def get_config(key: str, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        return {"scopedJwtSecret": "s" * 40} if key == config_node_constants.SECRET_KEYS.value else {}

    return AsyncMock(get_config=get_config)


async def test_the_question_names_the_org_and_its_own_scope() -> None:
    node = Node(answer={"answers": [answer("a@x.io", accountId="u1", life="l1", onHold=True, usedBefore=True)]})
    assert await ask_addresses(config(), ORG, ["a@x.io"], transport=node) == {"a@x.io": AddressAnswer("u1", "l1", True, True)}
    ((url, org, scopes, asked),) = node.asked
    assert url.endswith("/api/v1/users/internal/push-addresses")
    assert (org, scopes, asked) == (ORG, ["push_address:read"], ["a@x.io"])


async def test_many_addresses_go_in_batches_each_once() -> None:
    node, wanted = Node(), [f"{i:04}@x.io" for i in range(push_addresses.BATCH + 1)]
    assert (await ask_addresses(config(), ORG, [*wanted, wanted[0]], transport=node)).keys() == set(wanted)
    assert [len(a[3]) for a in node.asked] == [push_addresses.BATCH, 1]


@pytest.mark.parametrize("found", [
    {}, [], {"answers": None}, {"answers": []}, {"answers": ["a@x.io"]}, {"answers": [answer("b@x.io")]},
    {"answers": [answer("a@x.io"), answer("a@x.io")]}, {"answers": [answer("a@x.io"), answer("b@x.io")]},
    {"answers": [answer("a@x.io", onHold=None)]}, {"answers": [answer("a@x.io", usedBefore="no")]},
    {"answers": [answer("a@x.io", accountId="")]}, {"answers": [answer("a@x.io", life=3)]},
    *({"answers": [{k: v for k, v in answer("a@x.io").items() if k != gone}]} for gone in answer("")),
])
async def test_an_odd_answer_is_an_error_and_never_means_free(found: Any) -> None:  # noqa: ANN401
    with pytest.raises(NoAnswer):
        await ask_addresses(config(), ORG, ["a@x.io"], transport=Node(answer=found))


async def test_a_refusal_is_an_error() -> None:
    with pytest.raises(NodeCallError):
        await ask_addresses(config(), ORG, ["a@x.io"], transport=Node(status=500, answer={}))
