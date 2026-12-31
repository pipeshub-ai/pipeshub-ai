"""A record delete removes the record's text from stored conversations: inline on ``deleteRecord``, where a failure
raises so the broker redelivers, and through the intent a connector or knowledge base delete records before its graph
cascade. An outage of the graph never reads as a deletion."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.services import conversation_redaction_intents as intents
from app.exceptions.indexing_exceptions import IndexingError
from app.modules.indexing import conversation_redaction as mod
from tests.support.config_double import bridge_cas_class
from tests.unit.services.messaging.test_record_delete_guard import (
    LIVE,
    ORG,
    PAYLOAD,
    REC,
    World,
)

pytestmark = pytest.mark.unit

RECORDS = CollectionNames.RECORDS.value


# --- the call to Node ---------------------------------------------------------------------------------------


class Node:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls: list[tuple[str, dict, dict]] = []

    async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        self.calls.append((url, json, headers))
        return self.status, {"citations": len(json["recordIds"]), "messages": 1}


@pytest.fixture
def node_call(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    minted: list[dict] = []
    monkeypatch.setattr("app.services.janitor.node_call.nodejs_endpoint", AsyncMock(return_value="http://node"))
    monkeypatch.setattr("app.services.janitor.node_call.mint_service_token", lambda _s, claims: minted.append(claims) or "tok")
    return minted


def _config() -> AsyncMock:
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "secret"}
    return config


async def test_node_is_asked_in_pages_with_a_purge_token_for_the_org(node_call: list[dict]) -> None:
    node = Node()
    ids = [f"r{i:03d}" for i in range(mod.MAX_RECORD_IDS_PER_CALL + 5)] + ["r000", ""]

    changed = await mod.redact_record_text(_config(), ORG, ids, node)

    assert [c[0] for c in node.calls] == [f"http://node{mod.REDACT_PATH}"] * 2
    assert [len(c[1]["recordIds"]) for c in node.calls] == [mod.MAX_RECORD_IDS_PER_CALL, 5]
    assert node_call == [{"orgId": ORG, "scopes": ["conversation:purge"]}] * 2
    assert changed == mod.MAX_RECORD_IDS_PER_CALL + 5


async def test_saved_calls_whose_cards_node_cleared_are_settled_as_expired_so_no_answer_runs_them(
    node_call: list[dict],
) -> None:
    from app.agents.agent_loop import tool_approvals
    from app.agents.constants.mcp_server_constants import (
        get_mcp_tool_approval_claim_path,
    )

    class Settling(Node):
        async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
            self.calls.append((url, json, headers))
            return 200, {"citations": 1, "messages": 1, "approvals": [{"approvalId": "a1"}, {"interactionId": "i2", "runId": "r"}]}

    config = _config()
    claims: dict[str, Any] = {"/services/mcp/tool-approvals/claims/a0": {"claimedAt": 1}}
    config.create_config_if_absent.side_effect = lambda key, value, **_k: claims.setdefault(key, value) is value

    await mod.redact_record_text(config, ORG, ["r1"], Settling())

    record = claims[get_mcp_tool_approval_claim_path("a1")]
    assert tool_approvals._outcome_of(record).answer == "expired"
    assert len(claims) == 2

    # A later answer to the card is told it was used, and nothing runs.
    pending = tool_approvals.PendingCall.model_construct(org_id=ORG, user_id="u", conversation_id="c", expires_at=1e12)
    config.get_config.side_effect = lambda key, *a, **k: claims.get(key)
    with patch.object(tool_approvals, "_read", new=AsyncMock(side_effect=[pending.model_dump(by_alias=True), record])), \
            patch.object(tool_approvals.PendingCall, "model_validate", return_value=pending):
        claim = await tool_approvals.claim_pending(config, "a1", org_id=ORG, user_id="u", conversation_id="c")
    assert claim.status == "used" and claim.outcome is not None and claim.outcome.answer == "expired"


async def test_records_whose_redaction_expired_saved_calls_are_finished_only_after_the_calls_are_settled(
    node_call: list[dict],
) -> None:
    """Node leaves the records unfinished (`finish`) when its redaction expired saved calls: they are finished here,
    after the claims, so a failure to settle them leaves the records for a redelivery or the sweep."""
    order: list[str] = []

    class Settling(Node):
        async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
            self.calls.append((url, json, headers))
            order.append(url.removeprefix("http://node"))
            if url.endswith(mod.FINISH_PATH):
                return 200, {"finished": 1}
            return 200, {"citations": 1, "messages": 1, "approvals": [{"approvalId": "a1"}], "finish": "req-1"}

    config = _config()
    config.create_config_if_absent.side_effect = lambda *_a, **_k: order.append("claim") or True
    node = Settling()

    await mod.redact_record_text(config, ORG, ["r1"], node)

    assert order == [mod.REDACT_PATH, "claim", mod.FINISH_PATH]
    assert node.calls[-1][1] == {"recordIds": ["r1"], "request": "req-1"}

    order.clear()
    config.create_config_if_absent.side_effect = ConnectionError("store down")
    with pytest.raises(ConnectionError):
        await mod.redact_record_text(config, ORG, ["r1"], Settling())
    assert mod.FINISH_PATH not in order


async def test_a_refused_or_unreachable_node_raises_for_a_redelivery(node_call: list[dict]) -> None:
    with pytest.raises(IndexingError):
        await mod.redact_record_text(_config(), ORG, ["r1"], Node(status=503))
    config = AsyncMock()
    config.get_config.return_value = {}
    with pytest.raises(IndexingError):
        await mod.redact_record_text(config, ORG, ["r1"], Node())


async def test_gone_ids_are_those_the_graph_does_not_hold_and_an_outage_raises() -> None:
    graph = AsyncMock()
    graph.get_existing_keys.return_value = {"held", "trashed"}
    assert await mod.gone_record_ids(graph, ["held", "gone", "trashed", "gone"]) == ["gone"]
    graph.get_existing_keys.assert_awaited_once_with(RECORDS, ["held", "gone", "trashed"])

    graph.get_existing_keys.side_effect = ConnectionError("graph down")
    with pytest.raises(ConnectionError):
        await mod.gone_record_ids(graph, ["gone"])


# --- deleteRecord ---------------------------------------------------------------------------------------------


async def test_a_record_delete_redacts_the_record_in_its_org() -> None:
    world = World([None])

    await world.delete()

    world.handler._redact_conversations.assert_awaited_once_with(ORG, [REC])


async def test_a_failed_redaction_fails_the_delete_so_the_broker_redelivers() -> None:
    world = World([None])
    world.handler._redact_conversations.side_effect = IndexingError("Node down")

    with pytest.raises(IndexingError):
        await world.delete()


async def test_a_late_delete_of_an_id_live_again_still_redacts_the_earlier_life_s_text() -> None:
    world = World([LIVE])

    await world.delete()

    world.handler._redact_conversations.assert_awaited_once_with(ORG, [REC])


# --- the intent of a connector or knowledge base delete ---------------------------------------------------------


@bridge_cas_class
class Kv:
    """A key-value store: what set_config, get_config, delete_config and list_keys_in_directory do."""

    def __init__(self, *, refuse_writes: bool = False) -> None:
        self.kv: dict[str, Any] = {}
        self.refuse_writes = refuse_writes

    async def set_config(self, key: str, value: Any, **_kw: Any) -> bool:  # noqa: ANN401
        if self.refuse_writes:
            return False
        self.kv[key] = value
        return True

    async def get_config(self, key: str, default: Any = None, **_kw: Any) -> Any:  # noqa: ANN401
        if key == "/services/secretKeys":
            return {"scopedJwtSecret": "secret"}
        return self.kv.get(key, default)

    async def delete_config(self, key: str) -> bool:
        return self.kv.pop(key, None) is not None

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in self.kv if k.startswith(directory)]


def _graph(*held: str, fails: bool = False, connector: dict | None = None) -> AsyncMock:
    graph = AsyncMock()
    # The deleted connector's app row: gone by default, as after a delete that finished.
    graph.get_document.return_value = connector
    if fails:
        graph.get_existing_keys.side_effect = ConnectionError("graph down")
    else:
        graph.get_existing_keys.side_effect = lambda _c, keys: {k for k in keys if k in held}
    return graph


async def test_a_delete_records_its_ids_in_chunks_before_the_graph_and_refuses_to_start_when_it_cannot() -> None:
    kv = Kv()
    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=[f"r{i}" for i in range(5001)])
    assert len(keys) == 2 and all(k.startswith(f"{intents.DIRECTORY}{ORG}/c1/") for k in keys)
    assert [len(kv.kv[k]["recordIds"]) for k in keys] == [5000, 1]
    assert {kv.kv[k]["armed"] for k in keys} == {False}

    with pytest.raises(intents.RedactionIntentError):
        await intents.record_redaction_intent(Kv(refuse_writes=True), org_id=ORG, connector_id="c1", record_ids=["r1"])


async def test_a_delete_names_the_connector_and_its_record_groups_and_asks_for_those_the_graph_no_longer_holds(node_call: list[dict]) -> None:
    kv, node = Kv(), Node()
    held = {"apps": {"c1"}, "recordGroups": {"g-left"}, "records": set()}
    graph = AsyncMock()
    graph.get_documents_paginated.side_effect = [[{"_key": "g-gone"}, {"_key": "g-left"}]]
    graph.get_existing_keys.side_effect = lambda collection, keys: held[collection] & set(keys)
    graph.get_document.return_value = {"_key": "c1", "status": "DELETING"}
    ids = await mod.connector_container_ids(graph, "c1")
    assert ids == ["c1", "g-gone", "g-left"]

    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=[], container_ids=ids)
    # Another attempt of the same delete stores none of them again.
    assert await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=[], container_ids=ids) == keys
    purge = AsyncMock(return_value=[])

    async def redact(c: Any, o: str, ids: list[str], _t: Any = None) -> int:  # noqa: ANN401
        return await mod.redact_record_text(c, o, ids, node)

    with patch.object(intents, "redact_record_text", new=redact), patch.object(intents.paid_results_cleanup, "purge_paid_results", purge):
        # The cascade stopped part way: only what went is asked for.
        await intents.settle_after_delete(kv, graph, MagicMock(), keys)
        assert [c[1]["recordIds"] for c in node.calls] == [["g-gone"]]
        assert kv.kv[keys[0]]["recordIds"] == ["c1", "g-left"]
        held["apps"], held["recordGroups"], graph.get_document.return_value = set(), set(), None
        await intents.settle_after_delete(kv, graph, MagicMock(), keys)
    assert [c[1]["recordIds"] for c in node.calls] == [["g-gone"], ["c1", "g-left"]] and kv.kv == {}
    purge.assert_not_awaited()  # no container has model results


async def test_after_the_cascade_the_gone_records_are_redacted_and_the_intent_goes(node_call: list[dict]) -> None:
    kv, node = Kv(), Node()
    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["gone", "kept"])

    async def redact(c: Any, o: str, ids: list[str], _t: Any = None) -> int:  # noqa: ANN401
        return await mod.redact_record_text(c, o, ids, node)

    with patch.object(intents, "redact_record_text", new=redact):
        await intents.settle_after_delete(kv, _graph("kept"), MagicMock(), keys)

    assert [c[1]["recordIds"] for c in node.calls] == [["gone"]]
    assert kv.kv == {}


@pytest.mark.parametrize(("connector", "kept"), [({"_key": "c1", "status": "DELETING"}, True), ({"_key": "c1"}, False), (None, False)])
async def test_records_a_stopped_cascade_left_stay_in_the_intent_while_the_connector_is_being_deleted(
    node_call: list[dict], connector: dict | None, kept: bool,
) -> None:
    """A cascade that stopped part way can leave records a later listing no longer finds (their type edge went): they
    stay until the connector is gone or its delete was reverted."""
    kv, node = Kv(), Node()
    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["gone", "left"])

    async def redact(c: Any, o: str, ids: list[str], _t: Any = None) -> int:  # noqa: ANN401
        return await mod.redact_record_text(c, o, ids, node)

    with patch.object(intents, "redact_record_text", new=redact):
        await intents.settle_after_delete(kv, _graph("left", connector=connector), MagicMock(), keys)

    assert [c[1]["recordIds"] for c in node.calls] == [["gone"]]
    if kept:
        assert kv.kv[keys[0]]["recordIds"] == ["left"] and kv.kv[keys[0]]["armed"] is True
    else:
        assert kv.kv == {}


async def test_a_held_record_a_later_cascade_removed_with_the_connector_is_redacted_before_the_intent_goes(
    node_call: list[dict],
) -> None:
    """A record still held at the first read, removed (with its connector) by a retry's cascade before the connector
    is read: it is read again and redacted, not dropped with the intent."""
    kv, node = Kv(), Node()
    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["gone", "late"])
    graph = _graph()
    reads = iter([{"late"}, set()])
    graph.get_existing_keys.side_effect = lambda _c, keys: next(reads) & set(keys)

    async def redact(c: Any, o: str, ids: list[str], _t: Any = None) -> int:  # noqa: ANN401
        return await mod.redact_record_text(c, o, ids, node)

    with patch.object(intents, "redact_record_text", new=redact):
        await intents.settle_after_delete(kv, graph, MagicMock(), keys)

    assert [c[1]["recordIds"] for c in node.calls] == [["gone"], ["late"]]
    assert kv.kv == {}


async def test_a_settle_that_fails_leaves_the_intent_armed_for_the_janitor_and_never_raises(node_call: list[dict]) -> None:
    kv = Kv()
    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["gone"])
    logger = MagicMock()

    async def redact(c: Any, o: str, ids: list[str], _t: Any = None) -> int:  # noqa: ANN401
        return await mod.redact_record_text(c, o, ids, Node(status=503))

    with patch.object(intents, "redact_record_text", new=redact):
        await intents.settle_after_delete(kv, _graph(), logger, keys)
    await intents.settle_after_delete(kv, _graph(fails=True), logger, keys)

    assert kv.kv[keys[0]]["armed"] is True and kv.kv[keys[0]]["recordIds"] == ["gone"]
    assert logger.warning.call_count == 2


async def test_a_new_attempt_settles_what_the_one_before_it_left_and_stores_no_id_twice(node_call: list[dict]) -> None:
    """The first run was killed in its cascade: its entry was never armed, and the next run's listing no longer has the
    records it did delete."""
    kv, node = Kv(), Node()
    first = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["r1", "r2", "r3"])
    other = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c2", record_ids=["x"])
    given_up = await intents.record_redaction_intent(
        kv, org_id=ORG, connector_id="c1", record_ids=["r0"], armed=True, confirmed=True)

    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["r3", "r4"])
    assert keys[:1] == first and [kv.kv[k]["recordIds"] for k in keys] == [["r1", "r2", "r3"], ["r4"]]
    assert await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["r3", "r4"]) == sorted(keys)
    assert await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=[]) == sorted(keys)

    async def redact(c: Any, o: str, ids: list[str], _t: Any = None) -> int:  # noqa: ANN401
        return await mod.redact_record_text(c, o, ids, node)

    with patch.object(intents, "redact_record_text", new=redact), \
            patch.object(intents.paid_results_cleanup, "purge_paid_results", AsyncMock(return_value=[])) as purge:
        await intents.settle_after_delete(kv, _graph(), MagicMock(), keys)
    assert sorted(i for c in node.calls for i in c[1]["recordIds"]) == ["r1", "r2", "r3", "r4"]
    assert sorted(i for c in purge.await_args_list for i in c.args[2]) == ["r1", "r2", "r3", "r4"]
    assert sorted(kv.kv) == sorted([*other, *given_up])


@pytest.mark.parametrize("somebody_waits", [True, False])
async def test_the_purges_share_one_limit_only_when_somebody_waits_for_them(somebody_waits: bool) -> None:
    """In the background each entry has its own, or a large connector's stored results would wait for the daily task."""
    kv = Kv()
    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=[f"r{i}" for i in range(5001)])
    with patch.object(intents, "redact_record_text", new=AsyncMock(return_value=1)), \
            patch.object(intents.paid_results_cleanup, "purge_paid_results", AsyncMock(return_value=[])) as purge:
        await intents.settle_after_delete(kv, _graph(), MagicMock(), keys, **({"purge_seconds": 60.0} if somebody_waits else {}))
    limits = [c.kwargs["until"] for c in purge.await_args_list]
    assert len(limits) == 2 and len(set(limits)) == 1 and (limits[0] is not None) is somebody_waits


async def test_an_earlier_entry_that_cannot_be_read_never_stops_a_delete() -> None:
    """Its ids are stored again, and it stays."""
    kv = Kv()
    [broken] = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["r1"])
    real_get = kv.get_config

    async def get_config(key: str, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
        if key == broken:
            raise ValueError("written with another key")
        return await real_get(key, *args, **kw)

    kv.get_config = get_config  # type: ignore[method-assign]
    [key] = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["r1"])
    assert key != broken and set(kv.kv) == {broken, key} and kv.kv[key]["recordIds"] == ["r1"]


async def test_every_entry_is_armed_before_the_first_call_to_node() -> None:
    """A stop during the calls, which can take minutes, leaves none to wait a day."""
    kv = Kv()
    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=[f"r{i}" for i in range(5001)])
    seen: list[set[bool]] = []

    async def redact(*_a: Any) -> int:  # noqa: ANN401
        seen.append({e["armed"] for e in kv.kv.values()})
        return 1

    with patch.object(intents, "redact_record_text", new=redact):
        await intents.settle_after_delete(kv, _graph(), MagicMock(), keys)
    assert seen == [{True}, {True}] and kv.kv == {}


async def test_what_a_gone_connector_s_delete_left_is_settled_whatever_its_age_within_the_time_it_has() -> None:
    kv, redacted = Kv(), []

    async def redact(_c: Any, _o: str, ids: list[str], _t: Any = None) -> int:  # noqa: ANN401
        redacted.extend(ids)
        return 1

    for record in ("r1", "r2"):
        assert await kv.set_config(f"{intents.DIRECTORY}{ORG}/c1/{record}", {
            "orgId": ORG, "connectorId": "c1", "recordIds": [record], "requestedAt": intents.get_epoch_timestamp_in_ms(), "armed": False})
    with patch.object(intents, "redact_record_text", new=redact):
        with patch.object(intents, "LEFT_SECONDS", 0.0):
            await intents.settle_left_entries(kv, _graph(), MagicMock(), ORG, "c1")
        assert redacted == [] and {e["armed"] for e in kv.kv.values()} == {True}  # the janitor's, if nothing else comes
        await intents.settle_left_entries(kv, _graph(), MagicMock(), ORG, "c1")
    assert redacted == ["r1", "r2"] and kv.kv == {}


async def test_the_janitor_settles_armed_intents_and_unarmed_ones_a_day_old() -> None:
    kv = Kv()
    armed, fresh, stale = [await intents.record_redaction_intent(kv, org_id=ORG, connector_id=c, record_ids=["r"]) for c in ("a", "b", "c")]
    kv.kv[armed[0]]["armed"] = True
    now = kv.kv[fresh[0]]["requestedAt"]
    kv.kv[stale[0]]["requestedAt"] = now - intents.STALE_MS

    due = await intents.due_entries(kv, now_ms=now, limit=10)

    assert sorted(k for k, _ in due) == sorted([armed[0], stale[0]])
    assert len(await intents.due_entries(kv, now_ms=now, limit=1)) == 1


async def test_a_record_moved_to_the_trash_keeps_its_conversation_text_until_it_is_purged() -> None:
    """A source delete moves a record to the trash (``softDeleteRecords``, vectors only): it can be restored, so its
    answers keep their text. Its purge sends the hard delete's ``deleteRecord`` (``trash_purge``), which redacts."""
    from app.config.constants.arangodb import EventTypes
    from app.services.messaging.config import IndexingEvent
    from tests.support.record_handler import make_record_handler

    handler = make_record_handler()
    handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock(return_value={"success": True})

    events = [
        e.event async for e in handler.process_event(
            EventTypes.SOFT_DELETE_RECORDS.value, {"orgId": ORG, "virtualRecordIds": ["vr1"], "batchId": "b"},
        ) if e.event != IndexingEvent.START_DOWNLOAD
    ]

    assert events == ["parsing_complete", "indexing_complete"]
    handler._redact_conversations.assert_not_awaited()

    world = World([None])
    await world.delete()
    world.handler._redact_conversations.assert_awaited_once_with(ORG, [REC])


async def test_a_delete_given_up_on_leaves_an_armed_intent_for_the_janitor_and_never_raises() -> None:
    """Node unreachable on every attempt: the consumer gives the delete up, and the record's redaction is left to the
    janitor, whatever the graph holds then (an org emptied by this delete is otherwise never swept again)."""
    from app.config.constants.arangodb import EventTypes
    from app.services.messaging.config import StreamMessage
    from tests.support.record_handler import make_record_handler

    handler = make_record_handler()
    handler.config_service = Kv()
    message = StreamMessage(eventType=EventTypes.DELETE_RECORD.value, payload=dict(PAYLOAD))

    await handler.on_message_abandoned(message, reason="retries exhausted", attempts=3)

    [(key, entry)] = handler.config_service.kv.items()
    assert key.startswith(f"{intents.DIRECTORY}{ORG}/")
    assert entry["recordIds"] == [REC] and entry["orgId"] == ORG and entry["armed"] is True and entry["confirmed"] is True

    handler.config_service = Kv(refuse_writes=True)
    await handler.on_message_abandoned(message, reason="retries exhausted", attempts=3)


async def test_a_confirmed_delete_s_intent_redacts_an_id_the_graph_holds_again(node_call: list[dict]) -> None:
    """The record was purged and its id pushed again: the earlier life's text still goes, as the inline step does."""
    kv, node = Kv(), Node()
    keys = await intents.record_redaction_intent(kv, org_id=ORG, connector_id="c1", record_ids=["again"], armed=True, confirmed=True)

    async def redact(c: Any, o: str, ids: list[str], _t: Any = None) -> int:  # noqa: ANN401
        return await mod.redact_record_text(c, o, ids, node)

    with patch.object(intents, "redact_record_text", new=redact):
        await intents.settle_entry(kv, _graph("again", connector={"_key": "c1"}), keys[0], kv.kv[keys[0]])

    assert [c[1]["recordIds"] for c in node.calls] == [["again"]]
    assert kv.kv == {}
