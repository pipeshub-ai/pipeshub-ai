"""Every Slack record builder says whether its record is part of a thread, so ``in_thread`` never reads a default.

Slack marks a reply by a ``thread_ts`` that differs from its ``ts``; a parent's ``thread_ts`` equals its own ``ts``
(https://docs.slack.dev/messaging/retrieving-messages, read 2026-12-30).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
from app.connectors.sources.slack.common.threads import is_thread_reply
from app.models.entities import MessageRecord, RecordType


def _team() -> tuple[Any, Any, Any]:
    from app.connectors.sources.slack.team import connector as mod
    from tests.unit.connectors.sources.test_slack_team_connector import (
        _connector_pipeline_ready,
    )

    c = _connector_pipeline_ready()
    rl = mod.RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
    return c, mod, mod.ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "chan"}, rl)


def _individual() -> tuple[Any, Any, Any]:
    from app.connectors.sources.slack.individual import connector as mod
    from tests.unit.connectors.sources.test_slack_individual_connector import (
        _ctx,
        _make_connector,
    )

    c = _make_connector()
    c.data_entities_processor.on_record_content_update = AsyncMock()
    return c, mod, _ctx(c)


CONNECTORS = pytest.mark.parametrize("make", [_team, _individual], ids=["team", "individual"])
PARENT = {"ts": "100.0", "user": "U1", "text": "parent", "thread_ts": "100.0", "reply_count": 1}
REPLY = {"ts": "101.0", "user": "U1", "text": "reply", "thread_ts": "100.0"}
PLAIN = {"ts": "102.0", "user": "U1", "text": "plain"}


@pytest.mark.parametrize(("message", "expected"), [(PARENT, False), (REPLY, True), (PLAIN, False),
                                                   ({"ts": "1.0", "thread_ts": ""}, False)])
def test_a_reply_is_a_message_whose_thread_ts_is_another_message(message: dict, expected: bool) -> None:
    assert is_thread_reply(message) is expected


def test_the_flag_is_written_only_when_the_save_read_it() -> None:
    def record(in_thread: bool | None) -> MessageRecord:
        return MessageRecord(org_id="o", record_name="m", record_type=RecordType.MESSAGE, external_record_id="1.0",
                             version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE,
                             connector_id="c", mime_type=MimeTypes.BLOCKS.value, in_thread=in_thread)

    assert "inThread" not in record(None).to_arango_record()
    assert record(False).to_arango_record()["inThread"] is False
    assert MessageRecord.from_arango_record({"inThread": True}, {
        "_key": "k", "orgId": "o", "recordName": "m", "recordType": "MESSAGE", "externalRecordId": "1.0",
        "version": 0, "origin": "CONNECTOR", "connectorId": "c", "createdAtTimestamp": 1,
        "updatedAtTimestamp": 1}).in_thread is True


@CONNECTORS
@pytest.mark.parametrize(("message", "expected"), [(PARENT, False), (REPLY, True), (PLAIN, False)])
async def test_the_reindex_builder_says_whether_the_message_is_a_reply(make, message: dict, expected: bool) -> None:
    c, _, ctx = make()
    assert (await c._to_message_record(dict(message), ctx)).in_thread is expected


@CONNECTORS
@pytest.mark.parametrize(("message", "expected"), [(REPLY, True), (PLAIN, False)])
async def test_an_edited_message_is_saved_with_whether_it_is_a_reply(make, message: dict, expected: bool) -> None:
    c, _, _ = make()
    existing = MessageRecord(org_id="org-test", record_name="m", record_type=RecordType.MESSAGE,
                             external_record_id=message["ts"], external_record_group_id="C1", record_group_id="rg",
                             version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE,
                             connector_id=c.connector_id, mime_type=MimeTypes.BLOCKS.value, content="old")
    c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
    edited = {**message, "text": "new", "edited": {"ts": "200.0"}}
    with patch.object(type(c), "_record_changed", return_value=True), \
            patch.object(type(c), "_reindex_root_rg_id", new=AsyncMock(return_value=None)):
        assert await c._handle_edited_message(edited, "C1", message["ts"]) == 1
    assert c.data_entities_processor.on_record_content_update.await_args.args[0].in_thread is expected


@CONNECTORS
async def test_a_thread_burst_is_in_its_thread_even_the_one_holding_the_parent(make) -> None:
    c, mod, ctx = make()
    burst = mod.ConversationalBurst(messages=[dict(PARENT), dict(REPLY)], start_ts=100.0, end_ts=101.0)
    assert (await c._build_thread_burst_record(burst, "100.0", "trg", ctx)).in_thread is True


@CONNECTORS
async def test_a_channel_message_is_in_a_thread_only_when_it_is_a_reply(make) -> None:
    c, mod, ctx = make()
    for message, expected in ((PLAIN, False), ({**REPLY, "subtype": "thread_broadcast"}, True)):
        records, _ = await c._process_single(dict(message), ctx)
        assert [r.in_thread for r, _ in records if isinstance(r, MessageRecord)] == [expected]
    burst = mod.ConversationalBurst(messages=[dict(PLAIN), {**PLAIN, "ts": "103.0"}], start_ts=102.0, end_ts=103.0)
    records, _ = await c._process_burst(burst, ctx)
    assert [r.in_thread for r, _ in records if isinstance(r, MessageRecord)] == [False]
