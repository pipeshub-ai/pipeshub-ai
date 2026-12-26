"""Every delete request has an entry of its own, and settling an intent removes what was read and nothing else."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.connectors.services import connector_intents
from app.connectors.services.connector_intents import (
    KEYS,
    ConnectorIntentStore,
)
from app.services.graph_db.common.utils import NOBODYS_ORG, held_by_another_org

from .test_late_write_sweep import Config


class RefusedError(Exception):
    pass


STORE = ConnectorIntentStore("/services/cleanup/pending/", RefusedError, "cleanup")
EARLIER = "/services/cleanup/pending/c1"


async def record(config: Config, org: str = "org-a", at: int = 1, **fields: object) -> None:
    await STORE.record(config, org_id=org, connector_id="c1", now_ms=at, **fields)


async def pending(config: Config) -> list[tuple[str, int]]:
    return [(i["orgId"], i["requestedAt"]) for i in await STORE.list(config)]


async def read(config: Config, org: str = "org-a") -> dict:
    intent = await STORE.read(config, org, "c1")
    assert intent is not None
    return intent


@pytest.mark.parametrize("org", ["org-a", "org-b"])
async def test_a_delete_recorded_between_the_read_and_the_delete_stays_pending(
    monkeypatch: pytest.MonkeyPatch, org: str,
) -> None:
    """A newer delete, of the same org or another one, is recorded right before the entry that was read is deleted."""
    config = Config()
    await record(config)
    intent = await read(config)
    real, at = Config.delete_config, [5]

    async def racing(self: Config, *a: object, **kw: object) -> object:
        at[0] += 1
        await STORE.record(self, org_id=org, connector_id="c1", now_ms=at[0])
        return await real(self, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(Config, "delete_config", racing)
        assert await STORE.clear(config, intent)

    assert await pending(config) == [(org, 6)]
    assert all(key not in config.kv for key in intent[KEYS])


async def test_a_clear_deletes_only_the_entries_that_were_read() -> None:
    config = Config()
    await record(config, at=1)
    intent = await read(config)
    await record(config, at=2)
    await record(config, "org-b", at=3)
    newer = {k: v for k, v in config.kv.items() if v["requestedAt"] > 1}  # type: ignore[index]

    assert await STORE.clear(config, intent)

    assert config.kv == newer and await pending(config) == [("org-a", 2), ("org-b", 3)]


@pytest.mark.parametrize("repeated", [False, True], ids=["", "the client repeats a write itself"])
async def test_an_intent_reported_as_not_recorded_does_not_arrive_later(repeated: bool) -> None:
    """The store answers the write only after the caller was told that nothing is recorded."""
    config, sent, kept_for = Config(), [], []
    create = config.create_config_if_absent

    async def slow(key: str, value: object, *, ttl_seconds: int | None = None, **_: object) -> bool:
        if not sent:
            sent.append((key, value))
            raise ConnectionError("no answer")
        kept_for.append(ttl_seconds)
        return await create(key, value) and not repeated

    config.create_config_if_absent = slow
    with pytest.raises(RefusedError):
        await record(config)

    assert not await create(*sent[0]) and await pending(config) == []
    assert kept_for == [3600], "what keeps it out goes by itself"


@pytest.mark.parametrize("error", [ConnectionError("no answer"), ValueError("what was stored cannot be read back")])
async def test_an_intent_that_is_stored_is_recorded_whatever_the_store_says_after(error: Exception) -> None:
    config, errors = Config(), [error]
    create = config.create_config_if_absent

    async def stores_and_raises(key: str, value: object, **_: object) -> bool:
        created = await create(key, value)
        if errors:
            raise errors.pop()
        return created

    config.create_config_if_absent = stores_and_raises
    await record(config)
    assert await pending(config) == [("org-a", 1)]


async def test_a_store_that_never_answers_is_not_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector_intents, "_SETTLE_SECONDS", 0.01)
    config, answers = Config(), [ConnectionError("no answer")]

    async def silent(*_: object, **__: object) -> bool:
        if answers:
            raise answers.pop()
        await asyncio.Event().wait()
        return True

    config.create_config_if_absent = silent
    with pytest.raises(RefusedError) as refused:
        await asyncio.wait_for(record(config), 5)
    assert isinstance(refused.value.__cause__, connector_intents.IntentWriteUnanswered)


async def test_a_delete_recorded_during_a_reschedule_is_not_replaced() -> None:
    config = Config()
    await record(config, at=1)
    intent = await read(config)
    await record(config, at=2)
    assert await STORE.reschedule(config, intent, next_attempt_at=9)
    assert sorted(v["requestedAt"] for v in config.kv.values()) == [1, 2]  # type: ignore[index]
    assert (await read(config)).get("nextAttemptAt") is None  # the newer delete is not held back
    assert await STORE.clear(config, await read(config)) and config.kv == {}


async def test_the_attempts_of_a_request_saved_in_parts_are_counted_on_one_entry() -> None:
    """A store lists its keys in any order: an attempt counted on one entry and read from another would start the backoff again."""
    config = Config()
    for part in ("g1", "g2", "g3"):
        await record(config, at=1, recordGroupIds=[part])
    for attempt in range(1, 7):
        config.kv = dict(sorted(config.kv.items(), reverse=attempt % 2 == 0))
        assert await STORE.reschedule(config, await read(config), next_attempt_at=100 + attempt)
        intent = await read(config)
        assert (intent["attempts"], intent["nextAttemptAt"]) == (attempt, 100 + attempt)
    assert sorted(intent["recordGroupIds"]) == ["g1", "g2", "g3"]


async def test_a_retried_delete_is_one_intent_with_the_groups_of_every_attempt() -> None:
    config = Config()
    await record(config, at=1, recordGroupIds=["g1", "g2"])
    await record(config, at=2, recordGroupIds=["g2", "g3"])
    [intent] = await STORE.list(config)
    assert (intent["requestedAt"], intent["recordGroupIds"]) == (2, ["g2", "g3", "g1"])
    assert intent == await read(config)
    assert await STORE.clear(config, intent) and config.kv == {}


async def test_nothing_about_where_an_intent_was_read_is_stored() -> None:
    config = Config()
    await record(config)
    await STORE.reschedule(config, await read(config), next_attempt_at=9)
    [stored] = config.kv.values()
    assert stored == {"orgId": "org-a", "connectorId": "c1", "requestedAt": 1, "attempts": 1, "nextAttemptAt": 9}


async def test_two_orgs_intents_for_one_connector_id_live_apart() -> None:
    config = Config()
    await record(config, "org-a", 1)
    await record(config, "org-b", 2)
    assert await pending(config) == [("org-a", 1), ("org-b", 2)]
    assert await STORE.clear(config, await read(config, "org-a"))
    assert await pending(config) == [("org-b", 2)]


async def test_an_earlier_versions_intent_is_pending_for_its_own_org_until_it_is_settled() -> None:
    config = Config()
    config.kv[EARLIER] = earlier = {"orgId": "org-a", "connectorId": "c1", "requestedAt": 1, "recordGroupIds": ["g1"]}
    assert await STORE.read(config, "org-b", "c1") is None
    intent = await read(config)

    for attempt in (1, 2):
        assert await STORE.reschedule(config, intent, next_attempt_at=9)
        intent = await read(config)
        assert (intent["attempts"], intent["recordGroupIds"]) == (attempt, ["g1"])
        assert len(config.kv) == 2  # rescheduled in one entry of its own

    assert await STORE.clear(config, intent)
    assert config.kv[EARLIER] == earlier  # left where it is
    assert await pending(config) == [] and await STORE.read(config, "org-a", "c1") is None


@pytest.mark.parametrize("owner", ["org-a", "org-b"])
async def test_no_call_ever_writes_or_deletes_an_earlier_versions_key(owner: str) -> None:
    class Guarded(Config):
        async def set_config(self, key: str, value: object, **kw: object) -> bool:
            assert key != EARLIER
            return await super().set_config(key, value, **kw)

        async def delete_config(self, key: str) -> bool:
            assert key != EARLIER
            return await super().delete_config(key)

    config = Guarded()
    config.kv[EARLIER] = {"orgId": owner, "connectorId": "c1", "requestedAt": 1}
    await record(config, at=2)
    await STORE.reschedule(config, await read(config), next_attempt_at=9)
    assert await STORE.clear(config, await read(config))
    assert await pending(config) == ([] if owner == "org-a" else [("org-b", 1)])


@pytest.mark.parametrize("theirs", [("org-b", 2), ("org-a", 2)])
async def test_an_old_replica_recording_another_delete_around_a_clear_loses_nothing(theirs: tuple[str, int]) -> None:
    config = Config()
    config.kv[EARLIER] = {"orgId": "org-a", "connectorId": "c1", "requestedAt": 1}
    intent = await read(config)
    config.kv[EARLIER] = later = {"orgId": theirs[0], "connectorId": "c1", "requestedAt": theirs[1]}
    assert await STORE.clear(config, intent)
    assert config.kv[EARLIER] == later and await pending(config) == [theirs]


async def test_a_settled_entry_stays_settled_when_the_org_deletes_again() -> None:
    config = Config()
    config.kv[EARLIER] = {"orgId": "org-a", "connectorId": "c1", "requestedAt": 1, "recordGroupIds": ["old"]}
    await STORE.clear(config, await read(config))
    await record(config, at=8)
    [intent] = await STORE.list(config)
    assert intent["requestedAt"] == 8 and "recordGroupIds" not in intent
    assert await STORE.clear(config, intent) and await pending(config) == []


async def test_a_settled_entry_that_cannot_be_written_keeps_the_intent_pending() -> None:
    class Refuses(Config):
        async def set_config(self, key: str, value: object, **_kw: object) -> bool:
            return False

    config = Refuses()
    config.kv[EARLIER] = {"orgId": "org-a", "connectorId": "c1", "requestedAt": 1}
    assert not await STORE.clear(config, await read(config))
    assert await pending(config) == [("org-a", 1)]


async def test_an_intent_that_cannot_be_recorded_raises() -> None:
    class Refuses(Config):
        async def set_config(self, key: str, value: object, **_kw: object) -> bool:
            return False

    with pytest.raises(RefusedError):
        await record(Refuses())


async def test_an_unreadable_earlier_entry_does_not_keep_the_orgs_own_intent_from_settling() -> None:
    class Corrupt(Config):
        async def get_config(self, key: str, *a: object, **kw: object) -> object:
            if key == EARLIER and kw.get("raise_on_error"):
                raise ValueError("cannot decrypt")
            return await super().get_config(key, *a, **kw)

    config = Corrupt()
    config.kv[EARLIER] = "corrupt"
    await record(config)
    assert await STORE.clear(config, await read(config))
    assert config.kv == {EARLIER: "corrupt"}


async def test_an_intent_of_the_org_that_cannot_be_read_raises() -> None:
    config = Config()
    await record(config)
    config.read_error = ConnectionError("down")
    with pytest.raises(ConnectionError):
        await STORE.read(config, "org-a", "c1")


async def test_an_entry_another_completer_already_removed_counts_as_cleared() -> None:
    config = Config()
    await record(config)
    intent = await read(config)
    config.kv.clear()
    assert await STORE.clear(config, intent)


async def test_an_entry_whose_key_names_another_org_or_connector_is_not_listed() -> None:
    config = Config()
    config.kv["/services/cleanup/pending/org-b/c1/r"] = {"orgId": "org-a", "connectorId": "c1", "requestedAt": 1}
    config.kv["/services/cleanup/pending/org-a/c2/r"] = {"orgId": "org-a", "connectorId": "c1", "requestedAt": 1}
    config.kv[EARLIER] = {"orgId": "org-a", "connectorId": "other", "requestedAt": 1}
    assert await STORE.list(config) == []


async def test_a_malformed_group_list_does_not_stop_the_listing() -> None:
    config = Config()
    config.kv[EARLIER] = {"orgId": "org-a", "connectorId": "c1", "requestedAt": 1, "recordGroupIds": 3}
    await STORE.record(config, org_id="org-b", connector_id="c2", now_ms=1)
    assert {i["orgId"] for i in await STORE.list(config)} == {"org-a", "org-b"}


@pytest.mark.parametrize(("app", "links", "other"), [
    ({"orgId": "org-b"}, ["org-a"], True), ({"orgId": NOBODYS_ORG}, ["org-a"], True), ({"orgId": "org-a"}, ["org-b"], False),
    *(({"orgId": blank}, links, other) for blank in (None, "") for links, other in (
        ([], False), (["org-a"], False), (["org-a", "org-a"], False), (["org-a", "org-b"], True), (["org-b"], True),
    )),
])
async def test_an_app_that_names_no_org_is_another_orgs_when_another_org_links_it(app: dict, links: list[str], other: bool) -> None:
    for edges in ([{"from_id": org} for org in links], [{"_from": f"organizations/{org}"} for org in links]):
        graph = AsyncMock(get_edges_to_node=AsyncMock(return_value=edges))
        assert await held_by_another_org(graph, "c1", app, "org-a") is other


async def test_links_that_cannot_be_read_raise() -> None:
    graph = AsyncMock(get_edges_to_node=AsyncMock(side_effect=RuntimeError("down")))
    with pytest.raises(RuntimeError):
        await held_by_another_org(graph, "c1", {}, "org-a")
    assert graph.get_edges_to_node.await_args.kwargs == {"raise_on_error": True}


async def test_a_malformed_request_time_does_not_stop_the_listing() -> None:
    config = Config()
    config.kv["/services/cleanup/pending/org-a/c1/bad"] = {"orgId": "org-a", "connectorId": "c1", "requestedAt": "soon"}
    await record(config, at=2)
    await record(config, "org-b", at=3)
    assert await pending(config) == [("org-a", 2), ("org-b", 3)]
