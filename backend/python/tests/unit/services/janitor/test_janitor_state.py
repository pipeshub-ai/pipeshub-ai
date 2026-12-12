"""Janitor task state: the stored shape, and the attempt ledger's block, reset and cap."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.providers.encrypted_store import is_unencrypted_key
from app.services.janitor.state import (
    DAY_MS,
    AttemptLedger,
    JanitorStateError,
    TaskState,
    load_state,
    save_state,
    state_key,
)
from tests.support.config_double import bridge_cas

NOW = 1_800_000_000_000


def test_round_trip() -> None:
    state = TaskState(
        cursor={"after": "k1"}, last_run_at=NOW, last_finished_at=NOW + 5, last_outcome="finished",
        last_counts={"processed": 3, "deleted": 2}, dry_run=True, consecutive_failures=1, next_at=NOW + 60_000,
        backlog=7, attempts={"org:o1": {"n": 2, "first": NOW}},
    )
    raw = state.to_dict()
    assert raw["service"] == "python" and raw["lastOutcome"] == "finished" and raw["dryRun"] is True
    assert TaskState.from_dict(raw) == state


def test_from_dict_tolerates_garbage() -> None:
    assert TaskState.from_dict(None) == TaskState()
    state = TaskState.from_dict({"cursor": [1], "lastRunAt": "x", "attempts": {"a": {"n": "x"}, "b": 3}, "lastCounts": {"a": True}})
    assert state.cursor == {} and state.last_run_at is None and state.attempts == {} and state.last_counts == {}


def test_state_key_is_plaintext_for_node() -> None:
    assert state_key("heartbeat") == "/services/janitor/heartbeat/state"
    assert is_unencrypted_key(state_key("heartbeat"))


async def test_load_and_save() -> None:
    config = bridge_cas(AsyncMock())  # save_state writes with update_config, through the mock's set_config
    config.get_config.return_value = None
    assert await load_state(config, "heartbeat") == TaskState()
    config.get_config.assert_awaited_with("/services/janitor/heartbeat/state", use_cache=False, raise_on_error=True)
    config.set_config.return_value = True
    await save_state(config, "heartbeat", TaskState(last_outcome="finished"))
    key, value = config.set_config.await_args.args
    assert key == "/services/janitor/heartbeat/state" and value["lastOutcome"] == "finished"


async def test_unreadable_state_raises_and_unsaved_state_raises() -> None:
    config = bridge_cas(AsyncMock())
    config.get_config.side_effect = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await load_state(config, "heartbeat")
    config.get_config.side_effect = None
    config.get_config.return_value = None
    config.set_config.return_value = False
    with pytest.raises(JanitorStateError):
        await save_state(config, "heartbeat", TaskState())


def test_ledger_blocks_after_five_failures() -> None:
    state = TaskState()
    ledger = AttemptLedger(state, now_ms=NOW)
    for _ in range(4):
        ledger.fail("org:o1")
    assert not ledger.blocked("org:o1")
    ledger.fail("org:o1")
    assert ledger.blocked("org:o1")
    assert state.attempts["org:o1"] == {"n": 5, "first": NOW}
    ledger.ok("org:o1")
    assert not ledger.blocked("org:o1") and "org:o1" not in state.attempts


def test_ledger_resets_seven_days_after_the_first_failure() -> None:
    state = TaskState()
    ledger = AttemptLedger(state, now_ms=NOW)
    for _ in range(5):
        ledger.fail("org:o1")
    assert AttemptLedger(state, now_ms=NOW + 7 * DAY_MS - 1).blocked("org:o1")
    later = AttemptLedger(state, now_ms=NOW + 7 * DAY_MS)
    assert not later.blocked("org:o1")
    assert "org:o1" not in state.attempts
    later.fail("org:o1")
    assert state.attempts["org:o1"] == {"n": 1, "first": NOW + 7 * DAY_MS}


def test_ledger_cap_drops_the_oldest_and_warns_once() -> None:
    state = TaskState()
    logger = MagicMock()
    for i in range(3):
        AttemptLedger(state, now_ms=NOW + i, cap=3).fail(f"item:{i}")
    ledger = AttemptLedger(state, now_ms=NOW + 10, cap=3, logger=logger)
    ledger.fail("item:new")
    ledger.fail("item:newer")
    assert set(state.attempts) == {"item:2", "item:new", "item:newer"}
    assert logger.warning.call_count == 1
