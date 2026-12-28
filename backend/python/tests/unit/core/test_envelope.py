"""Signed broker envelope v2 and the consumer wrapper."""

import json
import time
import uuid
from collections.abc import Iterator

import pytest

from app.core import envelope
from app.core.envelope import (
    DuplicateEnvelope,
    EnvelopeRejected,
    assert_may_start,
    compute_sig,
    derive_key,
    open_envelope,
    sign,
)
from app.core.org_context import OrgContext
from app.exceptions.non_retryable import NonRetryableError
from app.plugins.telemetry.modules import envelope_metrics
from app.utils import logging_fields
from tests.support.undecodable_json import DEEP, LONG_INT

KEY = derive_key("test-scopedJwtSecret-from-config-service")
OTHER_KEY = derive_key("another-secret")
CTX_B = OrgContext("org_b", "u1", "user", "jwt", "req-1")
TOPIC = "record-events"


def _msg(payload=None, ctx=CTX_B, **kw) -> dict:
    return sign(KEY, TOPIC, payload or {"orgId": "org_b", "recordId": "r1"}, ctx, **kw)


async def _open(msg, topic=TOPIC, keys=(KEY,), **kw) -> envelope.Opened:
    return await open_envelope(topic, msg, keys=keys, required=kw.pop("required", False), **kw)


def test_key_and_signature_match_the_shared_vector() -> None:
    # the same vector is asserted by the Node suite (tests/libs/context/envelope.test.ts)
    key = derive_key("vector-secret")
    assert key.hex() == "1477ea7d774181ea88495e8e9203338d6b9472d957b1671cbc08266e574576fa"
    ctx = {"eventId": "evt-1", "orgId": "org_b", "userId": "u1", "requestId": "req-1", "issuedAt": 1700000000}
    body = '{"orgId":"org_b","n":1}'
    assert compute_sig(key, "record-events", ctx, body, "record.created") == "bf5S2YKNK43EZq5bjcjbFTxu7s8h3JddJbQ311Nw7UU"
    assert compute_sig(key, "record-events", ctx, body) == "1FlNqHKd4JVp7RXiOotLTUVSLd2YKzG6S5S3Ned6row"


async def test_valid_message_binds_signed_org() -> None:
    opened = await _open(_msg())
    assert opened.ctx.org_id == "org_b" and opened.ctx.source == "envelope"
    assert opened.message["payload"] == {"orgId": "org_b", "recordId": "r1"} and "ctx" not in opened.message


async def test_the_verified_event_id_reaches_the_context_but_not_an_unverified_one() -> None:
    message = _msg()
    opened = await _open(message)
    assert opened.ctx.event_id == message["ctx"]["eventId"]
    # Without a key the message is processed as a legacy one: its ctx names no authority, so no event id.
    legacy = await _open(_msg(), keys=())
    assert legacy.ctx.event_id is None


async def test_payload_swap_under_valid_ctx_is_rejected() -> None:
    m = _msg()
    m["payload"] = json.dumps({"orgId": "org_b", "recordId": "attacker", "action": "delete"}, separators=(",", ":"))
    with pytest.raises(EnvelopeRejected) as e:
        await _open(m)
    assert e.value.reason == "bad_signature" and isinstance(e.value, NonRetryableError)


async def test_forged_consistent_org_rewrite_is_rejected() -> None:
    m = _msg()
    m["ctx"]["orgId"] = "org_x"
    m["payload"] = json.dumps({"orgId": "org_x"})
    with pytest.raises(EnvelopeRejected, match="bad_signature"):
        await _open(m)


async def test_bad_signature_with_a_key_configured_is_rejected() -> None:
    with pytest.raises(EnvelopeRejected, match="bad_signature"):
        await _open(_msg(), keys=(OTHER_KEY,))


async def test_v2_message_with_no_key_configured_is_processed_counted_and_logged(caplog) -> None:
    before = envelope_metrics.UNVERIFIED._metric.labels(TOPIC)._value.get()
    with caplog.at_level("WARNING"):
        opened = await _open(_msg(), keys=())
    assert (opened.ctx.org_id, opened.ctx.source) == ("org_b", "legacy-payload")
    assert opened.message["payload"] == {"orgId": "org_b", "recordId": "r1"} and "ctx" not in opened.message
    assert envelope_metrics.UNVERIFIED._metric.labels(TOPIC)._value.get() == before + 1
    assert "no key configured" in caplog.text


async def test_v2_message_with_no_key_is_dead_lettered_once_the_flag_is_on() -> None:
    with pytest.raises(EnvelopeRejected, match="no_key"):
        await _open(_msg(), keys=(), required=True)


async def test_producer_signs_only_when_the_flag_and_a_key_are_on(monkeypatch) -> None:
    from app.core.org_context import bind

    flat = {"eventType": "T", "payload": {"orgId": "org_b", "n": 1}, "requestId": "r"}
    envelope.configure(None, KEY)
    try:
        with bind(CTX_B):
            plain = envelope.sign_message(TOPIC, flat)
            assert {k: v for k, v in plain.items() if k != "eventId"} == flat  # flag off: v1 plus an event id
            assert plain["eventId"]
            monkeypatch.setenv("ENVELOPE_SIGN", "true")
            signed = envelope.sign_message(TOPIC, flat)
            assert isinstance(signed["payload"], str) and signed["eventType"] == "T" and signed["ctx"]["v"] == 2
            assert (await _open(signed)).message["payload"] == flat["payload"]  # round trip
            other_org = {**flat, "payload": {"orgId": "org_x"}}
            unsigned_other = envelope.sign_message(TOPIC, other_org)  # never sign a payload for another org
            assert "ctx" not in unsigned_other and unsigned_other["payload"] == other_org["payload"]
        unsigned = envelope.sign_message(TOPIC, flat)  # no org bound: v1 plus an event id
        assert "ctx" not in unsigned and unsigned["payload"] == flat["payload"] and unsigned["eventId"]
    finally:
        envelope.configure(None)


async def test_previous_key_accepted_during_rotation() -> None:
    assert (await _open(_msg(), keys=(OTHER_KEY, KEY))).ctx.org_id == "org_b"


async def test_new_event_id_on_old_signature_and_other_topic_are_rejected() -> None:
    m = _msg()
    m["ctx"]["eventId"] = str(uuid.uuid4())
    with pytest.raises(EnvelopeRejected, match="bad_signature"):
        await _open(m)
    with pytest.raises(EnvelopeRejected, match="bad_signature"):
        await _open(_msg(), topic="entity-events")


async def test_payload_org_must_match_ctx_org() -> None:
    m = _msg(payload={"orgId": "org_a"})  # signed correctly, but names another org
    with pytest.raises(EnvelopeRejected, match="org_mismatch"):
        await _open(m)


async def test_stale_and_future_issued_at_are_rejected(monkeypatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    with pytest.raises(EnvelopeRejected, match="stale"):
        await _open(_msg(issued_at=int(time.time()) - 3600))
    with pytest.raises(EnvelopeRejected, match="future"):
        await _open(_msg(issued_at=int(time.time()) + 3600))


async def test_malformed_ctx_is_rejected() -> None:
    for bad in ({"v": 1}, "x", {"v": 2, "eventId": "e", "orgId": "o", "sig": "s", "issuedAt": "1"}):
        with pytest.raises(EnvelopeRejected, match="malformed"):
            await _open({"ctx": bad, "payload": "{}"})
    m = _msg()
    m["payload"] = {"orgId": "org_b"}  # v2 payload must be the signed string
    with pytest.raises(EnvelopeRejected, match="malformed"):
        await _open(m)


class _Inbox:
    """In memory, keyed like platform.consumer_inbox: (org, consumer, event id)."""

    def __init__(self, fail: str = "") -> None:
        self.ids: set[tuple[str, str, str]] = set()
        self.fail = fail

    async def seen(self, consumer, ctx) -> bool:
        if self.fail == "seen":
            raise ConnectionError("down")
        return (ctx.org_id, consumer, ctx.event_id) in self.ids

    async def record(self, consumer, ctx) -> None:
        if self.fail == "record":
            raise ConnectionError("down")
        self.ids.add((ctx.org_id, consumer, ctx.event_id))


@pytest.fixture
def configured_key() -> Iterator[None]:
    async def keys() -> tuple[bytes, ...]:
        return (KEY,)

    envelope.configure(keys)
    yield
    envelope.configure(None)


async def _consume(inbox, m, consumer="g") -> envelope.Opened:
    """One delivery through the consumer path: open (inbox check), then record once the handler succeeded."""
    opened = await envelope.open_configured(TOPIC, m, inbox=inbox, consumer=consumer)
    await envelope.record_processed(inbox, consumer, opened.ctx)
    return opened


async def test_the_same_envelope_delivered_twice_is_processed_once(configured_key) -> None:
    inbox, m = _Inbox(), _msg()
    await _consume(inbox, m)
    with pytest.raises(DuplicateEnvelope):
        await envelope.open_configured(TOPIC, json.loads(json.dumps(m)), inbox=inbox, consumer="g")


async def test_a_replayed_envelope_is_rejected_by_any_later_delivery(configured_key) -> None:
    inbox, m = _Inbox(), _msg()
    await _consume(inbox, m)
    for _ in range(3):
        with pytest.raises(DuplicateEnvelope):
            await envelope.open_configured(TOPIC, m, inbox=inbox, consumer="g")


async def test_a_message_whose_handler_failed_is_not_recorded_and_runs_again(configured_key) -> None:
    inbox, m = _Inbox(), _msg()
    await envelope.open_configured(TOPIC, m, inbox=inbox, consumer="g")   # the handler failed: nothing recorded
    assert inbox.ids == set()
    await _consume(inbox, m)                                               # the retry runs
    assert len(inbox.ids) == 1


async def test_each_consumer_group_and_org_keeps_its_own_record(configured_key) -> None:
    inbox, m = _Inbox(), _msg()
    await _consume(inbox, m, consumer="g1")
    await _consume(inbox, m, consumer="g2")   # another group on the topic still gets the event
    other_org = _msg(payload={"orgId": "org_c"}, ctx=OrgContext("org_c", None, "service", "jwt", "r"))
    await _consume(inbox, other_org, consumer="g1")
    assert {(o, c) for o, c, _ in inbox.ids} == {("org_b", "g1"), ("org_b", "g2"), ("org_c", "g1")}


async def test_an_unsigned_message_is_matched_by_its_event_id_and_one_without_an_id_never(configured_key) -> None:
    inbox = _Inbox()
    unsigned = {"eventType": "x", "payload": {"orgId": "org_b"}, "eventId": "e-1"}
    await _consume(inbox, unsigned)
    with pytest.raises(DuplicateEnvelope):
        await envelope.open_configured(TOPIC, unsigned, inbox=inbox, consumer="g")
    old_producer = {"eventType": "x", "payload": {"orgId": "org_b"}}
    await _consume(inbox, old_producer)
    await _consume(inbox, old_producer)   # nothing to match on: runs each time, as before
    assert len(inbox.ids) == 1


async def test_an_inbox_that_cannot_answer_lets_the_message_run_and_is_counted(configured_key) -> None:
    for op in ("seen", "record"):
        before = envelope_metrics.INBOX_ERRORS._metric.labels(op)._value.get()
        opened = await _consume(_Inbox(fail=op), _msg())
        assert opened.ctx.org_id == "org_b"
        assert envelope_metrics.INBOX_ERRORS._metric.labels(op)._value.get() == before + 1


def test_the_inbox_keeps_an_id_as_long_as_any_copy_could_still_be_accepted(monkeypatch) -> None:
    monkeypatch.setenv("ENVELOPE_MAX_AGE_SECONDS", "900")
    monkeypatch.setenv("ENVELOPE_ADMITTED_MAX_AGE_SECONDS", "60")
    assert envelope.replay_window_seconds() == 900 + envelope.MAX_FUTURE_SKEW_SECONDS
    monkeypatch.setenv("ENVELOPE_ADMITTED_MAX_AGE_SECONDS", "86400")
    assert envelope.replay_window_seconds() == 86400 + envelope.MAX_FUTURE_SKEW_SECONDS


async def test_n_minus_1_message_without_ctx_is_accepted_and_counted_before_the_flag() -> None:
    before = envelope_metrics.CTX_MISSING._metric.labels(TOPIC)._value.get()
    legacy = {"eventType": "x", "payload": {"orgId": "org_b"}, "requestId": "req-9"}
    opened = await _open(legacy)
    assert (opened.ctx.org_id, opened.ctx.source) == ("org_b", "legacy-payload")
    assert envelope_metrics.CTX_MISSING._metric.labels(TOPIC)._value.get() == before + 1
    # no org anywhere: stays unbound, so current() fails closed
    assert (await _open({"eventType": "x", "payload": {}})).ctx is None


async def test_missing_ctx_is_dead_lettered_once_the_flag_is_on() -> None:
    with pytest.raises(EnvelopeRejected, match="ctx_missing"):
        await _open({"payload": {"orgId": "org_b"}}, required=True)


def test_org_scoped_writer_refuses_to_start_with_the_flag_off(monkeypatch) -> None:
    monkeypatch.delenv("ENVELOPE_CTX_REQUIRED", raising=False)
    assert_may_start(writes_org_scoped_tables=False)
    with pytest.raises(RuntimeError):
        assert_may_start(writes_org_scoped_tables=True)
    monkeypatch.setenv("ENVELOPE_CTX_REQUIRED", "true")
    assert_may_start(writes_org_scoped_tables=True)


async def test_indexing_parse_helper_uses_a_valid_ctx_else_the_counted_fallback() -> None:
    from app.services.messaging.config import StreamMessage

    async def keys() -> tuple[bytes, ...]:
        return (KEY,)

    envelope.configure(keys)
    try:
        signed = _msg(event_type="T")
        m = await envelope.open_stream_message(TOPIC, signed, StreamMessage)
        assert m.org_ctx.source == "envelope" and m.payload["recordId"] == "r1"
        v1 = await envelope.open_stream_message(TOPIC, {"eventType": "T", "payload": {"orgId": "org_z"}}, StreamMessage)
        assert v1.org_ctx.source == "legacy-payload" and v1.org_ctx.org_id == "org_z"
        bad = _msg(event_type="T")
        bad["ctx"]["orgId"] = "org_x"
        with pytest.raises(EnvelopeRejected):
            await envelope.open_stream_message(TOPIC, bad, StreamMessage)
    finally:
        envelope.configure(None)


# --- event type, window, stripped ctx, key failures, wire keys ------------------------------


def _typed(event_type="record.created", **kw) -> dict:
    m = _msg(event_type=event_type, **kw)
    assert m["eventType"] == event_type
    return m


async def test_event_type_is_signed() -> None:
    assert (await _open(_typed())).message["eventType"] == "record.created"
    for tampered in ("deleteRecord", ""):
        m = _typed()
        m["eventType"] = tampered
        with pytest.raises(EnvelopeRejected, match="bad_signature"):
            await _open(m)
    m = _msg()  # signed with no event type, then given one
    m["eventType"] = "deleteRecord"
    with pytest.raises(EnvelopeRejected, match="bad_signature"):
        await _open(m)


async def test_producer_signs_the_event_type(monkeypatch) -> None:
    from app.core.org_context import bind

    envelope.configure(None, KEY)
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    try:
        with bind(CTX_B):
            signed = envelope.sign_message(TOPIC, {"eventType": "T", "payload": {"orgId": "org_b"}})
        signed["eventType"] = "other"
        with pytest.raises(EnvelopeRejected, match="bad_signature"):
            await _open(signed)
    finally:
        envelope.configure(None)


async def test_stale_signature_follows_the_mode(monkeypatch, caplog) -> None:
    old = _msg(issued_at=int(time.time()) - 901)
    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")
    monkeypatch.setattr(logging_fields, "_log_once_last", {})
    before = envelope_metrics.STALE._metric.labels(TOPIC)._value.get()
    with caplog.at_level("ERROR"):
        assert (await _open(old)).ctx.org_id == "org_b"  # shadow: counted and logged, accepted
    assert envelope_metrics.STALE._metric.labels(TOPIC)._value.get() == before + 1 and "older than" in caplog.text
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    with pytest.raises(EnvelopeRejected, match="stale"):
        await _open(old)
    assert (await _open(_msg(issued_at=int(time.time()) - 600))).ctx.org_id == "org_b"  # inside the default window
    monkeypatch.setenv("ENVELOPE_MAX_AGE_SECONDS", "1200")
    assert (await _open(old)).ctx.org_id == "org_b"  # the window is configurable
    for bad in ("soon", "nan", "inf", "0"):
        monkeypatch.setenv("ENVELOPE_MAX_AGE_SECONDS", bad)
        with pytest.raises(ValueError):
            envelope.max_age_seconds()


async def test_a_dropped_stale_control_message_names_its_event_type_and_record(monkeypatch) -> None:
    """A stale message dropped in enforce mode is counted by reason and event type and says which record it was about."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    old = _msg({"orgId": "org_b", "recordId": "rec-lost"}, issued_at=int(time.time()) - 901, event_type="purgePaidResults")
    counter = envelope_metrics.REJECTED._metric.labels(TOPIC, "stale", "purgePaidResults")
    by_type = envelope_metrics.STALE_BY_TYPE._metric.labels(TOPIC, "purgePaidResults")
    before, before_type = counter._value.get(), by_type._value.get()
    with pytest.raises(EnvelopeRejected) as dropped:
        await _open(old)
    assert counter._value.get() == before + 1 and by_type._value.get() == before_type + 1
    assert (dropped.value.event_type, dropped.value.record_id) == ("purgePaidResults", "rec-lost")
    assert dropped.value.facts() == {"event_type": "purgePaidResults", "record_id": "rec-lost"}
    assert "reason=stale" in dropped.value.describe() and "age_seconds=9" in dropped.value.describe()


# --- a newRecord that only waited in the broker ----------------------------------------------

NOW = 1_800_000_000.0
WAITED = 920  # seconds behind a backlog: past the 900 s signature age


def _waited(event_type: str = "newRecord", *, signed_ago: int = WAITED, record_id: str = "rec-late") -> dict:
    """A message signed ``signed_ago`` seconds before ``NOW``."""
    return _msg({"orgId": "org_b", "recordId": record_id}, issued_at=int(NOW) - signed_ago, event_type=event_type)


async def _open_at(msg: dict, accepted_at: float | None, **kw) -> envelope.Opened:
    return await _open(msg, now=lambda: NOW, accepted_at=accepted_at, **kw)


def _late_count(event_type: str = "newRecord") -> float:
    return envelope_metrics.LATE_ACCEPTED._metric.labels(TOPIC, event_type)._value.get()


def test_only_the_events_that_index_a_record_or_its_name_and_the_stage_jobs_may_run_late() -> None:
    from app.config.constants.arangodb import EventTypes
    from app.modules.pipeline.coordinator import STAGE_JOB_EVENT
    from app.modules.pipeline.followers import FOLLOWER_EVENT
    from app.services.messaging.record_titles import EVENT_TYPE as RECORD_TITLE_EVENT

    assert envelope.WAIT_TOLERANT_EVENT_TYPES == {
        EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value, STAGE_JOB_EVENT, FOLLOWER_EVENT,
        RECORD_TITLE_EVENT,
    }


@pytest.mark.parametrize("event_type", ["updateRecord", "reindexRecord", "stageJob", "followerJob", "recordTitle"])
async def test_every_other_tolerant_event_that_waited_in_the_broker_is_processed_and_a_copy_added_later_is_not(
    monkeypatch, event_type: str,
) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    stale = envelope_metrics.STALE_BY_TYPE._metric.labels(TOPIC, event_type)
    before = (_late_count(event_type), stale._value.get())
    opened = await _open_at(_waited(event_type), accepted_at=NOW - WAITED + 2)
    assert opened.late_seconds == WAITED and opened.message["eventType"] == event_type
    assert (_late_count(event_type), stale._value.get()) == (before[0] + 1, before[1])
    for accepted_at in (NOW, NOW - WAITED + 901, None):  # a replay now, one second past the age at entry, no broker time
        with pytest.raises(EnvelopeRejected, match="stale") as dropped:
            await _open_at(_waited(event_type), accepted_at=accepted_at)
        assert dropped.value.event_type == event_type
    assert (_late_count(event_type), stale._value.get()) == (before[0] + 1, before[1] + 3)


async def test_a_new_record_event_that_waited_in_the_broker_is_processed_and_counted_as_late(monkeypatch, caplog) -> None:
    """Signed, taken by the broker two seconds later, and read 920 s after that: only the backlog made it old."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    monkeypatch.setattr(logging_fields, "_log_once_last", {})
    stale = envelope_metrics.STALE._metric.labels(TOPIC)
    by_type = envelope_metrics.STALE_BY_TYPE._metric.labels(TOPIC, "newRecord")
    rejected = envelope_metrics.REJECTED._metric.labels(TOPIC, "stale", "newRecord")
    before = (_late_count(), stale._value.get(), by_type._value.get(), rejected._value.get())
    with caplog.at_level("INFO", logger=envelope.__name__):
        opened = await _open_at(_waited(), accepted_at=NOW - WAITED + 2)
    assert opened.ctx.org_id == "org_b" and opened.message["payload"]["recordId"] == "rec-late"
    assert opened.late_seconds == WAITED
    assert (_late_count(), stale._value.get(), by_type._value.get(), rejected._value.get()) == (before[0] + 1, *before[1:])
    [line] = [r for r in caplog.records if r.name == envelope.__name__]
    assert line.levelname == "INFO" and "event_type=newRecord" in line.getMessage() and "age_seconds=920" in line.getMessage()
    assert "rec-late" not in line.getMessage()
    # The line is a notice, not one per message: a second one inside 30 s is counted and not logged again.
    with caplog.at_level("INFO", logger=envelope.__name__):
        await _open_at(_waited(), accepted_at=NOW - WAITED + 2)
    assert _late_count() == before[0] + 2 and len([r for r in caplog.records if r.name == envelope.__name__]) == 1


async def test_a_message_inside_the_signature_age_is_not_late(monkeypatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    before = _late_count()
    opened = await _open_at(_waited(signed_ago=600), accepted_at=NOW - 598)
    assert opened.late_seconds is None and _late_count() == before


async def test_an_old_envelope_written_to_the_broker_again_is_still_stale(monkeypatch) -> None:
    """The replay the age check exists for: the copy gets the broker's time of the second write."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    before = _late_count()
    rejected = envelope_metrics.REJECTED._metric.labels(TOPIC, "stale", "newRecord")
    rejected_before = rejected._value.get()
    for accepted_at in (NOW, NOW - 5, NOW - WAITED + 901):  # written just now, a moment ago, one second past the age
        with pytest.raises(EnvelopeRejected, match="stale") as dropped:
            await _open_at(_waited(), accepted_at=accepted_at)
        assert (dropped.value.event_type, dropped.value.record_id) == ("newRecord", "rec-late")
    assert _late_count() == before and rejected._value.get() == rejected_before + 3


@pytest.mark.parametrize(
    "accepted_at",
    [
        None,  # a transport that does not say when the broker took the message
        NOW - WAITED - 301,  # an entry dated before the message was signed, past the skew
        0.009,  # no time at all in the id
        NOW + 3600,  # an entry dated in the future
    ],
)
async def test_without_a_believable_broker_time_the_age_check_is_the_plain_one(monkeypatch, accepted_at) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    with pytest.raises(EnvelopeRejected, match="stale"):
        await _open_at(_waited(), accepted_at=accepted_at)


async def test_a_wait_in_the_broker_is_bounded_by_the_admission_cap(monkeypatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    day = envelope.DEFAULT_ADMITTED_MAX_AGE_SECONDS
    inside = _waited(signed_ago=day - 10)
    assert (await _open_at(inside, accepted_at=NOW - day + 12)).late_seconds == day - 10
    with pytest.raises(EnvelopeRejected, match="stale"):
        await _open_at(_waited(signed_ago=day + 10), accepted_at=NOW - day - 8)
    monkeypatch.setenv("ENVELOPE_ADMITTED_MAX_AGE_SECONDS", "3600")
    with pytest.raises(EnvelopeRejected, match="stale"):
        await _open_at(inside, accepted_at=NOW - day + 12)


@pytest.mark.parametrize(
    "event_type", ["deleteRecord", "deindexRecord", "purgePaidResults", "syncVectorMembership", "bulkDeleteRecords", ""],
)
async def test_every_other_event_type_keeps_the_age_check(monkeypatch, event_type: str) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    before = _late_count(event_type)
    with pytest.raises(EnvelopeRejected, match="stale"):
        await _open_at(_waited(event_type), accepted_at=NOW - WAITED + 2)
    assert _late_count(event_type) == before


async def test_a_late_message_still_passes_every_other_check(monkeypatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    accepted_at = NOW - WAITED + 2
    relabelled = _waited("deleteRecord")
    relabelled["eventType"] = "newRecord"  # the event type is signed: a stale delete cannot be passed off as a newRecord
    with pytest.raises(EnvelopeRejected, match="bad_signature"):
        await _open_at(relabelled, accepted_at=accepted_at)
    with pytest.raises(EnvelopeRejected, match="bad_signature"):
        await _open_at(_waited(), accepted_at=accepted_at, keys=(OTHER_KEY,))
    with pytest.raises(EnvelopeRejected, match="bad_signature"):
        await _open_at(_waited(), accepted_at=accepted_at, topic="entity-events")
    other_org = sign(KEY, TOPIC, {"orgId": "org_a", "recordId": "r"}, CTX_B, event_type="newRecord", issued_at=int(NOW) - WAITED)
    with pytest.raises(EnvelopeRejected, match="org_mismatch"):
        await _open_at(other_org, accepted_at=accepted_at)
    malformed = _waited()
    malformed["ctx"]["v"] = 1
    with pytest.raises(EnvelopeRejected, match="malformed"):
        await _open_at(malformed, accepted_at=accepted_at)
    early = _msg(issued_at=int(NOW) + 3600, event_type="newRecord")
    with pytest.raises(EnvelopeRejected, match="future"):
        await _open_at(early, accepted_at=NOW)


async def test_shadow_mode_does_not_count_a_late_message_as_stale(monkeypatch, caplog) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")
    monkeypatch.setattr(logging_fields, "_log_once_last", {})
    stale = envelope_metrics.STALE._metric.labels(TOPIC)
    before = stale._value.get()
    with caplog.at_level("INFO", logger=envelope.__name__):
        assert (await _open_at(_waited(), accepted_at=NOW - WAITED + 2)).late_seconds == WAITED
    assert stale._value.get() == before
    assert [r.levelname for r in caplog.records if r.name == envelope.__name__] == ["INFO"]


async def test_the_parse_helper_marks_a_late_message_and_never_takes_the_mark_from_the_wire(monkeypatch) -> None:
    from app.services.messaging.config import StreamMessage

    async def keys() -> tuple[bytes, ...]:
        return (KEY,)

    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    monkeypatch.setattr(envelope, "_keys", keys)
    issued = int(time.time()) - WAITED
    late = _msg(issued_at=issued, event_type="newRecord")
    m = await envelope.open_stream_message(TOPIC, late, StreamMessage, accepted_at=issued + 1.5)
    assert m.eventType == "newRecord" and WAITED <= m.late_seconds < WAITED + 60
    assert "late_seconds" not in m.model_dump() and "late_seconds" not in m.model_dump_json()
    with pytest.raises(EnvelopeRejected, match="stale"):
        await envelope.open_stream_message(TOPIC, late, StreamMessage)  # no broker time: as before
    on_time = await envelope.open_stream_message(TOPIC, {**_msg(event_type="newRecord"), "late_seconds": 5}, StreamMessage)
    assert on_time.late_seconds is None
    unsigned = {"eventType": "newRecord", "payload": {"orgId": "org_b"}, "late_seconds": 5}
    assert (await envelope.open_stream_message(TOPIC, unsigned, StreamMessage)).late_seconds is None


async def test_an_admitted_message_past_the_age_says_how_old_it_is_and_is_counted_neither_late_nor_stale(monkeypatch) -> None:
    """Opened in time once (the PostgreSQL queue keeps the proof): it runs whatever its type, and its age is told."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    stale = envelope_metrics.STALE._metric.labels(TOPIC)
    before = (_late_count("deleteRecord"), stale._value.get())
    assert (await _open_at(_waited("deleteRecord"), accepted_at=None, admitted=True)).late_seconds == WAITED
    assert (await _open_at(_waited("deleteRecord", signed_ago=600), accepted_at=None, admitted=True)).late_seconds is None
    assert (_late_count("deleteRecord"), stale._value.get()) == before


@pytest.mark.parametrize("how", ["accepted in time", "admitted", "shadow mode"])
async def test_the_parse_helper_takes_the_download_url_off_a_message_past_the_age(monkeypatch, how: str) -> None:
    from app.services.messaging.config import StreamMessage

    async def keys() -> tuple[bytes, ...]:
        return (KEY,)

    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow" if how == "shadow mode" else "enforce")
    monkeypatch.setattr(envelope, "_keys", keys)
    issued = int(time.time()) - WAITED
    given = {"accepted in time": {"accepted_at": issued + 1.5}, "admitted": {"admitted": True}}.get(how, {})
    body = {"orgId": "org_b", "recordId": "r", "signedUrl": "https://files.test/v1"}
    late = await envelope.open_stream_message(TOPIC, _msg(body, issued_at=issued, event_type="updateRecord"), StreamMessage, **given)
    assert late.payload == {"orgId": "org_b", "recordId": "r"} and late.late_seconds >= WAITED
    on_time = await envelope.open_stream_message(TOPIC, _msg(body, event_type="updateRecord"), StreamMessage, admitted=how == "admitted")
    assert on_time.payload == body and on_time.late_seconds is None


async def test_a_dropped_future_message_names_its_event_type_and_record() -> None:
    future = _msg({"orgId": "org_b", "recordId": "rec-early"}, issued_at=int(time.time()) + 3600, event_type="purgePaidResults")
    counter = envelope_metrics.REJECTED._metric.labels(TOPIC, "future", "purgePaidResults")
    before = counter._value.get()
    with pytest.raises(EnvelopeRejected) as dropped:
        await _open(future)
    assert dropped.value.facts() == {"event_type": "purgePaidResults", "record_id": "rec-early"}
    assert counter._value.get() == before + 1


async def test_a_rejection_before_the_signature_verified_never_names_an_event_type(monkeypatch) -> None:
    """The event type of a message that failed verification is the sender's claim: it is not a metric label or a log field."""
    forged = _msg(issued_at=int(time.time()) - 901, event_type="purgePaidResults")
    forged["eventType"] = "attacker-chosen"
    counter = envelope_metrics.REJECTED._metric.labels(TOPIC, "bad_signature", "")
    before = counter._value.get()
    with pytest.raises(EnvelopeRejected) as dropped:
        await _open(forged)
    assert dropped.value.reason == "bad_signature" and dropped.value.facts() == {}
    assert counter._value.get() == before + 1


async def test_stripped_ctx_is_counted_as_stripped_while_signing_is_on(monkeypatch) -> None:
    legacy = {"eventType": "x", "payload": {"orgId": "org_b"}}
    stripped, missing = envelope_metrics.STRIPPED._metric.labels(TOPIC), envelope_metrics.CTX_MISSING._metric.labels(TOPIC)
    monkeypatch.delenv("ENVELOPE_SIGN", raising=False)
    s0, m0 = stripped._value.get(), missing._value.get()
    await _open(legacy)  # producer flag off: plain v1
    assert (stripped._value.get(), missing._value.get()) == (s0, m0 + 1)
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")
    assert (await _open(legacy)).ctx.source == "legacy-payload"  # shadow: counted, accepted
    assert (stripped._value.get(), missing._value.get()) == (s0 + 1, m0 + 1)
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    with pytest.raises(EnvelopeRejected, match="ctx_stripped"):
        await _open(legacy)


async def test_stripped_v2_message_has_the_v1_shape() -> None:
    m = _msg()
    del m["ctx"]
    opened = await _open(m)
    assert opened.message["payload"] == {"orgId": "org_b", "recordId": "r1"}
    assert opened.ctx.org_id == "org_b" and opened.ctx.source == "legacy-payload"
    m["payload"] = "not json"
    with pytest.raises(EnvelopeRejected, match="malformed"):
        await _open(m)


async def test_wire_org_ctx_key_is_dropped() -> None:
    m = _msg()
    m["org_ctx"] = "forged"
    assert "org_ctx" not in (await _open(m)).message
    assert "org_ctx" not in (await _open({"payload": {"orgId": "org_b"}, "org_ctx": "forged"})).message


async def test_no_key_while_signing_is_never_silent(monkeypatch, caplog) -> None:
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")
    before = envelope_metrics.UNVERIFIED._metric.labels(TOPIC)._value.get()
    monkeypatch.setattr(logging_fields, "_log_once_last", {})
    with caplog.at_level("ERROR"):
        assert (await _open(_msg(), keys=())).ctx.source == "legacy-payload"
    assert envelope_metrics.UNVERIFIED._metric.labels(TOPIC)._value.get() == before + 1 and "key unavailable" in caplog.text
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    with pytest.raises(EnvelopeRejected, match="no_key"):
        await _open(_msg(), keys=())


async def test_producer_without_a_key_is_counted_and_fails_closed_in_enforce(monkeypatch) -> None:
    from app.core.org_context import bind

    envelope.configure(None)
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    flat = {"eventType": "T", "payload": {"orgId": "org_b"}}
    counter = envelope_metrics.UNSIGNED._metric.labels(TOPIC, "no_key")
    before = counter._value.get()
    with bind(CTX_B):
        monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")
        sent = envelope.sign_message(TOPIC, flat)
        assert {k: v for k, v in sent.items() if k != "eventId"} == flat and sent["eventId"]
        assert counter._value.get() == before + 1
        monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
        with pytest.raises(RuntimeError, match="no key"):
            envelope.sign_message(TOPIC, flat)
    assert "ctx" not in envelope.sign_message(TOPIC, flat)  # no org bound: counted, sent as v1 plus an event id
    assert envelope_metrics.UNSIGNED._metric.labels(TOPIC, "no_org")._value.get() >= 1


class _Config:
    def __init__(self, fail_times) -> None:
        self.fail_times, self.calls = fail_times, 0

    async def get_config(self, key, use_cache=True) -> dict[str, str]:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionError("config store down")
        return {"scopedJwtSecret": "s3cret"}


async def test_failed_key_load_is_retried_in_the_background(monkeypatch) -> None:
    import asyncio

    sleeps = []
    real_sleep = asyncio.sleep

    async def fast_sleep(delay) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(envelope.asyncio, "sleep", fast_sleep)
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    cfg = _Config(fail_times=5)  # all four startup attempts fail, the second retry succeeds
    await envelope.configure_from_config(cfg)
    assert envelope._keys is None and envelope._retry_task  # degraded, not silently off
    for _ in range(50):
        await real_sleep(0)
        if envelope._keys is not None:
            break
    try:
        assert envelope._sign_key == derive_key("s3cret") and sleeps[:3] == [1, 2, 4]
    finally:
        envelope.configure(None)


async def test_invalid_settings_stop_startup(monkeypatch) -> None:
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforced")
    with pytest.raises(ValueError):
        await envelope.configure_from_config(_Config(0))
    monkeypatch.delenv("ORG_CONTEXT_MODE")
    monkeypatch.setenv("ENVELOPE_MAX_AGE_SECONDS", "-1")
    with pytest.raises(ValueError):
        await envelope.configure_from_config(_Config(0))


# F34: json.loads fails in three ways on text that can never decode. Only JSONDecodeError used to count as poison.
CAUSES = {"nesting_too_deep": (DEEP, RecursionError), "integer_too_long": (LONG_INT, ValueError)}


@pytest.mark.parametrize(("text", "cause"), CAUSES.values(), ids=CAUSES.keys())
def test_text_that_can_never_decode_raises_json_decode_error(text: str, cause: type) -> None:
    with pytest.raises(json.JSONDecodeError) as e:
        envelope.decode_json(text)
    assert type(e.value.__cause__) is cause


def test_a_syntax_error_keeps_its_own_position() -> None:
    with pytest.raises(json.JSONDecodeError) as e:
        envelope.decode_json('{"a": 1,}')
    assert e.value.pos == 8 and e.value.__cause__ is None


def test_decodable_text_at_the_limits_still_decodes() -> None:
    assert envelope.decode_json('{"n": ' + "1" * 4300 + "}") == {"n": int("1" * 4300)}
    # Deep but well under every CPython build's C recursion limit (1500 on some 3.12 builds).
    assert envelope.decode_json("[" * 500 + "]" * 500) is not None


@pytest.mark.parametrize(("text", "cause"), CAUSES.values(), ids=CAUSES.keys())
def test_a_double_encoded_message_that_can_never_decode_raises_json_decode_error(text: str, cause: type) -> None:
    with pytest.raises(json.JSONDecodeError) as e:
        envelope.decode_message(json.dumps(text))
    assert type(e.value.__cause__) is cause


def test_decode_message_decodes_a_double_encoded_body_once_more() -> None:
    assert envelope.decode_message(json.dumps(json.dumps({"a": 1}))) == {"a": 1}
    assert envelope.decode_message('{"a": "{}"}') == {"a": "{}"}  # only the top level is decoded twice


@pytest.mark.parametrize("text", [DEEP, LONG_INT], ids=CAUSES.keys())
async def test_a_payload_string_that_can_never_decode_is_malformed(text: str) -> None:
    with pytest.raises(EnvelopeRejected, match="malformed"):  # unsigned (v1 shape)
        await _open({"eventType": "newRecord", "payload": text})
    m = _msg()
    m["payload"] = text
    m["ctx"]["sig"] = compute_sig(KEY, TOPIC, m["ctx"], text, m.get("eventType", ""))
    with pytest.raises(EnvelopeRejected, match="malformed"):  # validly signed
        await _open(m)


# F54: a lone surrogate (valid JSON, "\ud800") cannot be encoded for the signature; decided by the message, so poison.
@pytest.mark.parametrize("field", ["payload", "eventId"])
async def test_a_lone_surrogate_in_a_signed_message_is_malformed(field: str) -> None:
    m = _msg()
    if field == "payload":
        m["payload"] = '{"orgId": "org_b", "n": "\ud800"}'
    else:
        m["ctx"]["eventId"] = "evt-\ud800"
    with pytest.raises(EnvelopeRejected, match="malformed"):
        await _open(m)


# F54: only json.loads's verdict on the text is converted; MemoryError and other RuntimeErrors are the process.
@pytest.mark.parametrize("error", [MemoryError(), RuntimeError("cannot schedule new futures after shutdown")],
                         ids=["memory", "runtime"])
def test_decode_json_leaves_process_errors_alone(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    def failing(_text: str) -> None:
        raise error

    monkeypatch.setattr(json, "loads", failing)
    with pytest.raises(type(error)) as e:
        envelope.decode_json("{}")
    assert e.value is error


# ---- the event id is the identity of an event, signed or not ---------------------------------------------


def test_every_message_gets_its_own_event_id_and_a_stamped_one_is_kept(monkeypatch) -> None:
    monkeypatch.delenv("ENVELOPE_SIGN", raising=False)
    flat = {"eventType": "T", "payload": {"orgId": "org_b"}}

    first, second = envelope.sign_message(TOPIC, flat), envelope.sign_message(TOPIC, flat)

    uuid.UUID(first["eventId"])
    assert first["eventId"] != second["eventId"]
    assert "eventId" not in flat, "the caller's message is not mutated"
    assert envelope.sign_message(TOPIC, {**flat, "eventId": "evt-fixed"})["eventId"] == "evt-fixed"


async def test_an_unsigned_message_hands_its_event_id_to_the_consumers_context(monkeypatch) -> None:
    monkeypatch.delenv("ENVELOPE_SIGN", raising=False)
    sent = envelope.sign_message(TOPIC, {"eventType": "T", "payload": {"orgId": "org_b", "recordId": "r1"}})

    opened = await _open(sent, keys=())

    assert opened.ctx.event_id == sent["eventId"]
    assert opened.ctx.source == "legacy-payload"


async def test_a_message_from_an_older_producer_has_no_event_id() -> None:
    opened = await _open({"eventType": "T", "payload": {"orgId": "org_b", "recordId": "r1"}}, keys=())

    assert opened.ctx.event_id is None
