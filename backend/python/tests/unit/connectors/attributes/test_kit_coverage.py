"""The kit's coverage: a key reads ``indexed`` only while every pass since it became indexed read it.

Chunk places are by position, so a field added ahead of others pushes the last one out of the fetched window. Records
read while it is out hold no value for it; it must not stay ``indexed`` out there, nor bring ``indexed`` back with it.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.connectors.core.attributes.kit import AttributeKit
from app.modules.attributes import coverage as cov
from tests.unit.connectors.attributes.fakes import FakeTicketsSource

ORG, CONNECTOR = "org-1", "conn-fake-1"
LOG = logging.getLogger("kit-coverage-test")


class _Config:
    def __init__(self) -> None:
        self.saved: dict[str, Any] = {}

    async def get_config(self, key: str, *_: object, **__: object) -> Any:  # noqa: ANN401
        return self.saved.get(key)

    async def compare_and_set_config(self, key: str, expected: object, value: object) -> bool:
        if self.saved.get(key) != expected:
            return False
        self.saved[key] = value
        return True


def _field(n: int) -> dict[str, Any]:
    return {"id": n, "title": f"Field {n}", "type": "integer", "visible_in_portal": True}


SITE = [_field(n) for n in range(1_000, 1_000 + 500)]
LAST = f"{CONNECTOR}/1499"


async def _pass(kit: AttributeKit, config: _Config, fields: list[dict[str, Any]], *, complete: bool,
                stale: bool = False) -> dict[str, str]:
    found = kit.definitions(fields)
    await kit.record_coverage(config, ORG, found.definitions, found.fetched.values(), complete=complete, log=LOG,
                              stale=stale)
    return await cov.CoverageStore(config).load(ORG, CONNECTOR)


@pytest.mark.asyncio
async def test_a_key_pushed_out_of_the_fetched_window_does_not_keep_or_bring_back_indexed() -> None:
    kit, config = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE"), _Config()
    assert (await _pass(kit, config, SITE, complete=True))[LAST] == cov.INDEXED

    pushed = [_field(1), *SITE]  # sorts first: the last field moves to place 501
    assert "1499" not in kit.definitions(pushed).fetched
    state = await _pass(kit, config, pushed, complete=True)
    assert state[LAST] == cov.BUILDING, "not read by this pass, so its values are not current"

    back = await _pass(kit, config, SITE, complete=False)
    assert back[LAST] == cov.BUILDING, "records read while it was out hold no value for it"
    assert (await _pass(kit, config, SITE, complete=True))[LAST] == cov.INDEXED


@pytest.mark.asyncio
async def test_a_key_read_by_every_pass_keeps_indexed_through_an_incomplete_one() -> None:
    kit, config = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE"), _Config()
    await _pass(kit, config, SITE, complete=True)
    assert (await _pass(kit, config, SITE, complete=False))[LAST] == cov.INDEXED


@pytest.mark.asyncio
async def test_a_stale_pass_takes_indexed_away_from_the_keys_it_read() -> None:
    """A pass whose reads cannot show the values current (a sync window) is not merely unfinished: no later pass under
    the same window would read the records it skipped, so keeping ``indexed`` would answer stale values as exact."""
    kit, config = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE"), _Config()
    await _pass(kit, config, SITE, complete=True)
    assert (await _pass(kit, config, SITE, complete=False, stale=True))[LAST] == cov.BUILDING
    assert (await _pass(kit, config, SITE, complete=True))[LAST] == cov.INDEXED
