"""A save that names a person a delete removed after the look-up runs again once, and never for ever."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.common import people_gone
from app.services.graph_db.neo4j.neo4j_client import LinkedPersonGone
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.log_capture import logged_line


@pytest.fixture(autouse=True)
def nothing_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(people_gone, "_SEEN", {})


def _provider(*, there: list[str], explicit: bool = True) -> Neo4jProvider:
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = logging.getLogger("people-gone")
    provider.client = MagicMock()
    provider.client.opens_explicit_transaction = lambda _explicit: explicit
    provider.client.execute_query = AsyncMock(return_value=[{"people": there}])
    provider.validator = MagicMock()
    provider._note_role_carriers = AsyncMock()
    return provider


async def _save(provider: Neo4jProvider, transaction: str | None = "txn", to: str = "person/p1") -> None:
    await provider.replace_record_entity_relations("r1", ["users", "person"], "INFERRED", [{
        "_from": "records/r1", "_to": to, "edgeType": "OWNED_BY", "origin": "INFERRED", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }], transaction)


async def test_a_missing_person_is_a_conflict_once_and_then_only_logged(caplog: pytest.LogCaptureFixture) -> None:
    provider = _provider(there=[])
    with pytest.raises(LinkedPersonGone) as raised:
        await _save(provider)
    assert provider.is_transient_error(raised.value) is True and provider.is_write_conflict(raised.value) is True
    await _save(provider)
    logged_line(caplog.records, logging.WARNING, "saved without them")


@pytest.mark.parametrize(("explicit", "transaction"), [(False, "txn"), (True, None)])
async def test_where_the_caller_would_not_run_again_it_is_only_logged(explicit: bool, transaction: str | None, caplog: pytest.LogCaptureFixture) -> None:
    await _save(_provider(there=[], explicit=explicit), transaction)
    logged_line(caplog.records, logging.WARNING, "saved without them")


async def test_a_person_who_is_there_and_a_record_without_one_are_saved_as_before() -> None:
    await _save(_provider(there=["p1"]))
    provider = _provider(there=[])
    await _save(provider, to="users/u1")
    assert "$people" not in provider.client.execute_query.await_args.args[0]


def test_what_was_seen_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(people_gone, "_MOST", 2)
    assert all(people_gone.look_up_again({("r", str(i))}) for i in range(5))
    assert list(people_gone._SEEN) == [("r", "3"), ("r", "4")]
