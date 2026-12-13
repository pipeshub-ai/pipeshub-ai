"""The demo sync waits for the sign-in personas before it writes memberships.

Accounts land in the graph a second or two after the API call that creates
them, while enabling the connector reaches the sync straight away. Group
membership silently skips a member the graph does not have yet, so the wait is
what keeps a first-run demo from leaving Alice and Bob out of every group.

The personas are optional, so the wait reports who is missing rather than
failing the sync: a demo loaded from the connectors page never creates them,
and that instance still has to end up with its records.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from app.connectors.sources.demo.connector import _people_to_create, _wait_for_members
from harness_core.testing.virtual_time import on_virtual_time
from tests.support.settle import settle

LOGGER = logging.getLogger(__name__)

ALICE = "alice@acme-demo.example"
BOB = "bob@acme-demo.example"


@pytest.mark.asyncio
async def test_returns_at_once_when_every_account_exists() -> None:
    present = {ALICE, BOB}

    async def lookup(email: str) -> object | None:
        return object() if email in present else None

    missing = await _wait_for_members(
        sorted(present), lookup, LOGGER, grace=1.0, timeout=2.0, poll=0.01
    )

    assert missing == []


@pytest.mark.asyncio
async def test_waits_for_an_account_that_arrives_late() -> None:
    calls: list[str] = []

    async def lookup(email: str) -> object | None:
        calls.append(email)
        return object() if calls.count(email) > 2 else None

    missing = await _wait_for_members(
        [BOB], lookup, LOGGER, grace=1.0, timeout=2.0, poll=0.01
    )

    assert missing == []
    assert calls.count(BOB) == 3


@pytest.mark.asyncio
async def test_keeps_waiting_past_the_grace_once_one_persona_has_arrived() -> None:
    """Alice arriving while the sync waits means Bob is on his way, so he gets the longer wait."""
    calls: list[str] = []

    async def lookup(email: str) -> object | None:
        calls.append(email)
        if email == ALICE:
            return object() if calls.count(ALICE) > 1 else None
        return object() if calls.count(BOB) > 4 else None

    missing = await _wait_for_members(
        [ALICE, BOB], lookup, LOGGER, grace=0.02, timeout=2.0, poll=0.01, expected=[ALICE, BOB],
    )

    assert missing == []
    assert calls.count(BOB) == 5


@on_virtual_time
async def test_a_persona_present_from_the_start_still_gets_the_long_wait_for_the_next_one() -> None:
    """Alice's account is there at the first lookup and Bob's lands well after the grace but inside
    the timeout: the first-run script creates them one after another. The wait used to count only
    arrivals from the second lookup on, so Bob was missed and left out of every group."""
    loop = asyncio.get_running_loop()
    started = loop.time()

    async def lookup(email: str) -> object | None:
        return object() if email == ALICE or loop.time() - started >= 30.0 else None

    missing = await _wait_for_members(
        [ALICE, BOB], lookup, LOGGER, grace=15.0, timeout=60.0, poll=1.0, expected=[ALICE, BOB],
    )

    assert missing == []


@on_virtual_time
async def test_an_expected_persona_that_never_arrives_is_reported_after_the_timeout() -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()

    async def lookup(email: str) -> object | None:
        return object() if email == ALICE else None

    missing = await _wait_for_members(
        [ALICE, BOB], lookup, LOGGER, grace=15.0, timeout=60.0, poll=1.0, expected=[ALICE, BOB],
    )

    assert missing == [BOB]
    assert 60.0 <= loop.time() - started < 62.0


@on_virtual_time
async def test_expected_personas_get_only_the_grace_while_none_of_them_has_an_account() -> None:
    """A demo loaded from the connectors page never creates them: its sync is not held for a minute."""
    loop = asyncio.get_running_loop()
    started = loop.time()

    async def lookup(_email: str) -> object | None:
        return None

    missing = await _wait_for_members(
        [ALICE, BOB], lookup, LOGGER, grace=15.0, timeout=60.0, poll=1.0, expected=[ALICE, BOB],
    )

    assert missing == [ALICE, BOB]
    assert loop.time() - started < 20.0


@pytest.mark.asyncio
async def test_gives_up_on_personas_this_instance_never_creates() -> None:
    """Demo data without personas: the sync goes on, for the installer alone."""

    async def lookup(_email: str) -> object | None:
        return None

    missing = await _wait_for_members(
        [ALICE, BOB], lookup, LOGGER, grace=0.02, timeout=5.0, poll=0.01
    )

    assert missing == [ALICE, BOB]


@on_virtual_time
async def test_accounts_already_there_do_not_stretch_the_wait_for_ones_never_created() -> None:
    """The full test company: the default personas have had accounts for a while, its own
    sign-in personas get none from the first-run script. They get the grace, not the long wait.
    On the loop's own clock, so the bound measures the wait's deadlines, not a busy host."""

    async def lookup(email: str) -> object | None:
        return object() if email == ALICE else None

    loop = asyncio.get_running_loop()
    started = loop.time()
    missing = await _wait_for_members(
        [ALICE, BOB], lookup, LOGGER, grace=0.05, timeout=5.0, poll=0.01, expected=[ALICE],
    )

    assert missing == [BOB]
    assert loop.time() - started < 1.0


@on_virtual_time
async def test_a_volume_only_persona_gets_the_grace_alone_however_late_it_would_arrive() -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()

    async def lookup(email: str) -> object | None:
        return object() if email == ALICE or loop.time() - started >= 30.0 else None

    missing = await _wait_for_members(
        [ALICE, BOB], lookup, LOGGER, grace=15.0, timeout=60.0, poll=1.0, expected=[ALICE],
    )

    assert missing == [BOB]
    assert loop.time() - started < 20.0


@pytest.mark.asyncio
async def test_an_empty_list_does_not_wait() -> None:
    async def lookup(_email: str) -> object | None:  # pragma: no cover - never called
        raise AssertionError("no account should be looked up")

    waited = settle(_wait_for_members([], lookup, LOGGER))
    assert await waited == []


# ---------------------------------------------------------------- _people_to_create

PEOPLE = [
    {"id": "alice", "email": ALICE, "login": True},
    {"id": "bob", "email": BOB, "login": True},
    {"id": "dana", "email": "dana@acme-demo.example"},
]


def test_creates_everyone_when_both_personas_have_accounts() -> None:
    kept = _people_to_create(PEOPLE, set())

    assert [p["id"] for p in kept] == ["alice", "bob", "dana"]


def test_leaves_out_a_persona_with_no_account() -> None:
    """A row written here would race the account the outbox is about to create."""
    assert [p["id"] for p in _people_to_create(PEOPLE, {BOB})] == ["alice", "dana"]


def test_keeps_the_authors_whatever_the_personas_did() -> None:
    """Authors never have accounts, and nothing else ever writes their rows."""
    kept = _people_to_create(PEOPLE, {ALICE, BOB, "dana@acme-demo.example"})

    assert [p["id"] for p in kept] == ["dana"]
