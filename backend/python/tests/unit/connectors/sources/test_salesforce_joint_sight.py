"""The texts of records while the connected account does not see everything, and when Salesforce ends the sync."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.connectors.sources.salesforce.eligibility import READERS_SOQL
from app.connectors.sources.salesforce.sight import Sight
from app.services.graph_db.common.record_visibility import (
    indexed_copy_fields,
    is_readable_record,
)
from tests.unit.connectors.sources.salesforce_http_world import (
    ADMIN,
    ANOTHER_ORG,
    DEALS,
    SEES_ALL,
    VIEW_ALL_ON_EACH,
    Asked,
    HttpWorld,
    day_spent,
)
from tests.unit.connectors.sources.test_salesforce_discussions import OFFER
from tests.unit.connectors.sources.test_salesforce_field_security import CASE
from tests.unit.connectors.sources.test_salesforce_full_sync import indexed  # noqa: F401
from tests.unit.connectors.sources.test_salesforce_restored_items import DEAL, TASK

if TYPE_CHECKING:
    import httpx

    from app.sources.client.salesforce.salesforce import SalesforceResponse
    from tests.unit.connectors.sources.test_salesforce_without_chatter import _World

COMPLETED, FAILED = ProgressStatus.COMPLETED.value, ProgressStatus.FAILED.value
WAITING = {ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value}
AMOUNT = "opportunity.amount"


@pytest.mark.parametrize("blind", ["normal", "full"])
@pytest.mark.parametrize(("kind", "record"), [("Opportunity", DEAL), ("Case", CASE)])
async def test_it_is_gone_after_the_first_full_sync_that_sees_the_record_again(
    indexed: _World, kind: str, record: str, blind: str,  # noqa: F811
) -> None:
    post = indexed.org.post(record, "Old words", at=indexed.org.later())
    await indexed.sync_and_index()
    assert "Old words" in indexed.found(record)

    connector, look = indexed.connector, indexed.connector._look_around

    async def sees_less(*_: object) -> None:
        connector._sight = Sight(now_ms=1, hidden={kind})

    connector._look_around = sees_less
    row = indexed.org.rows[kind].pop(record)
    indexed.org.hours += 1
    indexed.org.delete(post)
    indexed.org.hours += 1
    await (indexed.full_sync() if blind == "full" else indexed.sync())
    assert "Old words" in indexed.found(record), "nobody could tell"

    connector._look_around = look
    indexed.org.rows[kind][record] = row
    indexed.org.hours += 1
    await indexed.full_sync()
    await indexed.index()
    assert indexed.found(record), "it has a text"
    assert "Old words" not in indexed.found(record)


@pytest.mark.parametrize("view_all_data", [True, False])
async def test_without_the_right_to_activities_all_but_the_tasks_keeps_coming(indexed: _World, *, view_all_data: bool) -> None:  # noqa: F811
    """Files are filed by the record as it is stored, so they do not wait for the tasks. Each later sync is the same."""
    org, steps = indexed.org, ("deals", "cases", "files")
    org.lists_posts = view_all_data
    org.refused, org.no_object = {"Task": (400, "INVALID_TYPE")}, {"Task"}
    before = {step: indexed.point(step)["lastSyncTimestamp"] for step in steps}
    org.edit("Opportunity", DEAL, Amount=70000.0, LastModifiedDate=org.later())
    org.edit("Case", CASE, Subject="Leaking valve", LastModifiedDate=org.later())
    org.add_file(OFFER, "offer.pdf", DEAL, "Opportunity")
    org.rows["ContentVersion"][f"068{OFFER[3:]}"].update(SystemModstamp=org.later())

    await indexed.connector.run_sync()

    assert indexed.stored(DEAL)["amount"] == 70000.0
    assert indexed.trash.row(CASE)["recordName"] == "Leaking valve"
    assert indexed.trash.row(f"{OFFER}-{DEAL}")["recordName"] == "offer.pdf"
    assert [step for step in steps if indexed.point(step)["lastSyncTimestamp"] <= before[step]] == []
    assert indexed.trash.row(TASK), "what was synced before is kept"
    told = "\n".join(call.args[0].message for call in indexed.connector._notify.await_args_list)
    assert "Access Activities" in told
    assert ("Give the connected user View All Data" in told) != view_all_data


class _TwelveDeals:
    """Of 50000 each, and the indexer, which asks the connector for each text. The account loses its right for real here, in
    Salesforce behind HTTP, and gets it back."""

    def __init__(self, world: HttpWorld, monkeypatch: pytest.MonkeyPatch) -> None:
        self.http, self.org, self.hidden = world, world.org, set()
        self.people_read_for: object = None
        monkeypatch.setattr(world.connector, "_field_rights", self._rights)
        for deal in DEALS:
            self.org.rows["Opportunity"][deal]["Amount"] = 50000.0
        ask = self.org._query

        def only_what_is_selected(q: str, *, deleted: bool) -> SalesforceResponse:
            answer = ask(q, deleted=deleted)
            if answer.success and "Amount" not in q.partition(" FROM ")[0]:
                answer.data["records"] = [{k: v for k, v in row.items() if k != "Amount"} for row in answer.data["records"]]
            return answer

        self.org._query = only_what_is_selected

    async def _rights(self, api_version: str, sobject: str, **_: bool) -> tuple[frozenset[str], frozenset[str]]:
        rights = self.http.connector._rights_of_now(api_version)
        if rights is not self.people_read_for:  # asked for once a sync, as field_security.py does
            async for _ in self.http.connector._whole_list(api_version, READERS_SOQL):
                pass
            self.people_read_for = rights
        asked = frozenset({AMOUNT} if sobject == "Opportunity" else ())
        return asked, asked & self.hidden

    async def sync(self, day: int, *, full: bool = False) -> set[str]:
        """The deals whose text is made again in the hours after this sync. Within them the platform also sends what waits
        without an event (indexing_main.py, _republish_stranded_records)."""
        self.org.days = day
        await (self.http.full_sync() if full else self.http.sync())
        sent = {key for key, _ in self.http.trash.events}
        self.http.trash.events.clear()
        made = set()
        for deal in DEALS:
            row = self.http.trash.row(deal)
            if row["_key"] not in sent and row["indexingStatus"] not in WAITING:
                continue
            try:
                await self.http.index(deal)
            except HTTPException as e:
                row.update(indexingStatus=FAILED, reason=str(e.detail))
            else:
                row.update(indexingStatus=COMPLETED, reason=None, **indexed_copy_fields(COMPLETED))
                made.add(deal)
        return made

    def amounts(self) -> list[float | None]:
        rows = self.http.trash.graph.collections[CollectionNames.DEALS.value]
        return [rows[self.http.trash.row(deal)["_key"]].get("amount") for deal in DEALS]

    def found(self) -> set[str]:
        return {deal for deal in DEALS if is_readable_record(self.http.trash.row(deal))}


@pytest.mark.parametrize("back", ["normal", "full"])
@pytest.mark.parametrize("seen", [0, 3], ids=["no deal", "three of twelve"])
async def test_a_field_hidden_while_deals_are_out_of_sight_goes_at_once_and_their_texts_come_back_with_the_right(
    monkeypatch: pytest.MonkeyPatch, back: str, seen: int,
) -> None:
    world = _TwelveDeals(await HttpWorld(monkeypatch).start(), monkeypatch)
    everything, nothing = [50000.0] * len(DEALS), [None] * len(DEALS)
    assert await world.sync(0) == set(DEALS)

    world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {"Opportunity"}
    world.org.sees[ADMIN] = set(DEALS[:seen])
    for day in (1, 2):
        assert await world.sync(day) == set()
    assert (world.amounts(), world.found()) == (everything, set(DEALS)), "kept, and nothing is hidden yet"

    world.hidden.add(AMOUNT)
    await world.sync(3)
    assert (world.amounts(), world.found()) == (nothing, set(DEALS[:seen]))
    assert await world.sync(4) == set()

    world.org.rights[ADMIN] = SEES_ALL
    await world.sync(10, full=back == "full")
    assert (world.amounts(), world.found()) == (nothing, set(DEALS))
    assert await world.sync(11) == set(), "once"


@pytest.mark.parametrize(("ended_at", "out"), [("FROM User", False), ("FROM Product2", True)], ids=["the people", "the products"])
async def test_a_sync_that_salesforce_ends_asks_nothing_more_for_the_texts(
    monkeypatch: pytest.MonkeyPatch, ended_at: str, *, out: bool,
) -> None:
    """What it took out before is sent to be made again all the same. What was hidden before that goes with the next sync."""
    world = _TwelveDeals(await HttpWorld(monkeypatch).start(), monkeypatch)
    assert await world.sync(0) == set(DEALS)
    world.hidden.add(AMOUNT)
    refused: list[Asked] = []

    def from_there_on(_: int, asked: Asked) -> httpx.Response | None:
        if not refused and ended_at not in asked.soql:
            return None
        refused.append(asked)
        return day_spent()

    calm, world.org.trouble = world.org.trouble, from_there_on
    with pytest.raises(HTTPException):
        await world.http.sync()

    assert [asked.soql for asked in refused[1:]] == []
    sent = {key for key, _ in world.http.trash.events}
    assert {deal for deal in DEALS if world.http.trash.row(deal)["_key"] in sent} == (set(DEALS) if out else set())
    assert world.found() == (set() if out else set(DEALS))

    world.org.trouble = calm
    assert await world.sync(1) == set(DEALS)
    assert (world.amounts(), world.found()) == ([None] * len(DEALS), set(DEALS))


async def test_another_org_decides_nothing_about_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """Somebody signed in to the wrong one. What it hides, and from whom, is about its own people."""
    world = _TwelveDeals(await HttpWorld(monkeypatch).start(), monkeypatch)
    assert await world.sync(0) == set(DEALS)
    world.hidden.add(AMOUNT)

    world.http.sign_in(ADMIN, ANOTHER_ORG)
    with pytest.raises(HTTPException):
        await world.http.sync()

    assert world.org.asked == []
    assert (world.amounts(), world.found(), world.http.trash.events) == ([50000.0] * len(DEALS), set(DEALS), [])
