"""Who sees the Acme Corp demo data: each person's switch, and its default."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.demo_data import access
from app.modules.demo_data.access import (
    demo_data_status,
    excluded_demo_connector_ids,
    org_has_real_data,
    org_real_data_state,
    preference_key,
    refuse_hidden_demo_record,
    write_preference,
)
from app.utils.error_class import classify_error, level_for
from tests.support.graph_read_errors import SENTINELS, marked_internal, unmarked
from tests.support.log_capture import failure_line

DEMO = {"_key": "demo-1", "type": "Demo"}
JIRA = {"_key": "jira-1", "type": "JIRA"}
KB = {"_key": "kb-1", "type": "KB"}


@pytest.fixture(autouse=True)
def _fresh_caches() -> None:
    access.clear_caches()


def _graph(apps: list[dict[str, Any]], indexed: set[str] = frozenset()) -> MagicMock:
    graph = MagicMock()
    graph.get_org_apps = AsyncMock(return_value=apps)
    graph.get_records_by_status = AsyncMock(
        side_effect=lambda org_id, connector_id, statuses, limit=None: ["r"] if connector_id in indexed else []
    )
    return graph


def _config(saved: dict[str, Any] | None = None) -> MagicMock:
    store = {} if saved is None else {preference_key("org", "u1"): saved}
    config = MagicMock()
    config.get_config = AsyncMock(side_effect=lambda key, use_cache=True, **_: store.get(key))
    config.set_config = AsyncMock(side_effect=lambda key, value: store.__setitem__(key, value) or True)
    config.delete_config = AsyncMock(side_effect=lambda key: store.pop(key, None) is not None)
    config.store = store
    return config


@pytest.mark.asyncio
async def test_without_a_demo_there_is_nothing_to_switch() -> None:
    status = await demo_data_status(_graph([JIRA]), _config(), "org", "u1")
    assert status.to_dict()["hasDemo"] is False
    assert await excluded_demo_connector_ids(_graph([JIRA]), _config(), "org", "u1") == frozenset()


@pytest.mark.asyncio
async def test_on_by_default_until_the_org_has_its_own_data() -> None:
    before = await demo_data_status(_graph([DEMO, JIRA]), _config(), "org", "u1")
    assert before.include is True and before.chosen is None

    access.clear_caches()
    graph = _graph([DEMO, JIRA], indexed={"jira-1"})
    after = await demo_data_status(graph, _config(), "org", "u1")
    assert after.include is False and after.real_data is True
    assert await excluded_demo_connector_ids(graph, _config(), "org", "u1") == frozenset({"demo-1"})


@pytest.mark.asyncio
async def test_a_persons_choice_wins_over_the_default() -> None:
    graph = _graph([DEMO, JIRA], indexed={"jira-1"})
    assert (await demo_data_status(graph, _config({"include": True}), "org", "u1")).include is True
    access.clear_caches()
    quiet = _graph([DEMO])
    assert await excluded_demo_connector_ids(quiet, _config({"include": False}), "org", "u1") == frozenset({"demo-1"})


@pytest.mark.asyncio
async def test_only_other_sources_count_as_real_data_and_connectors_are_checked_first() -> None:
    graph = _graph([KB, DEMO, JIRA], indexed={"demo-1"})
    assert await org_has_real_data(graph, "org") is False
    checked = [c.args[1] for c in graph.get_records_by_status.await_args_list]
    assert checked == ["jira-1", "kb-1"]

    access.clear_caches()
    assert await org_has_real_data(_graph([DEMO, KB], indexed={"kb-1"}), "org") is True


@pytest.mark.asyncio
async def test_the_answer_is_reused_for_a_while_then_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(access.time, "monotonic", lambda: now[0])
    graph = _graph([DEMO, JIRA], indexed={"jira-1"})
    assert await org_has_real_data(graph, "org") is True
    assert await org_has_real_data(graph, "org") is True
    assert graph.get_records_by_status.await_count == 1

    # An org that deleted its data gets the demo back by default, after a while.
    graph.get_records_by_status = AsyncMock(return_value=[])
    now[0] += access._REAL_DATA_TTL_S + 1
    assert await org_has_real_data(graph, "org") is False


@pytest.mark.asyncio
async def test_saving_and_clearing_the_choice() -> None:
    config = _config()
    await write_preference(config, "org", "u1", include=False)
    assert config.store[preference_key("org", "u1")] == {"include": False}

    await write_preference(config, "org", "u1", include=None)
    assert preference_key("org", "u1") not in config.store

    # Back to the default when nothing is saved is not an error.
    await write_preference(config, "org", "u1", include=None)
    config.delete_config.assert_awaited_once()


@pytest.mark.asyncio
async def test_clearing_a_choice_that_went_although_the_store_answered_false_is_saved() -> None:
    """etcd: a delete retried after its answer was lost finds nothing and answers False."""
    config = _config({"include": False})
    config.delete_config = AsyncMock(side_effect=lambda key: config.store.pop(key) and False)

    await write_preference(config, "org", "u1", include=None)

    assert preference_key("org", "u1") not in config.store


@pytest.mark.asyncio
async def test_clearing_a_choice_that_is_still_there_is_reported() -> None:
    config = _config({"include": False})
    config.delete_config = AsyncMock(return_value=False)

    with pytest.raises(RuntimeError):
        await write_preference(config, "org", "u1", include=None)


@pytest.mark.asyncio
async def test_a_failed_save_is_reported() -> None:
    config = _config()
    config.set_config = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError):
        await write_preference(config, "org", "u1", include=True)



@pytest.mark.asyncio
async def test_requests_that_miss_together_share_one_look() -> None:
    import asyncio

    graph = _graph([DEMO, JIRA, KB])
    results = await asyncio.gather(*(org_has_real_data(graph, "org") for _ in range(5)))
    assert results == [False] * 5
    graph.get_org_apps.assert_awaited_once()
    assert graph.get_records_by_status.await_count == 2


@pytest.mark.asyncio
async def test_many_collections_are_probed_in_batches_and_stop_at_the_first_hit() -> None:
    apps = [{"_key": f"kb-{i}", "type": "KB"} for i in range(40)]
    graph = _graph(apps, indexed={"kb-3"})
    assert await org_has_real_data(graph, "org") is True
    assert graph.get_records_by_status.await_count == access._PROBE_BATCH



@pytest.mark.asyncio
async def test_a_failed_probe_is_not_taken_for_no_real_data() -> None:
    graph = _graph([DEMO, JIRA])
    graph.get_records_by_status = AsyncMock(side_effect=RuntimeError("graph unavailable"))
    with pytest.raises(RuntimeError):
        await org_has_real_data(graph, "org")

    # Nothing was cached, so the next look sees the real data.
    graph.get_records_by_status = AsyncMock(return_value=["r"])
    assert await org_has_real_data(graph, "org") is True


@pytest.mark.asyncio
async def test_one_probe_finding_a_record_wins_over_another_failing() -> None:
    graph = _graph([DEMO, JIRA, KB])
    graph.get_records_by_status = AsyncMock(side_effect=[RuntimeError("down"), ["r"]])
    assert await org_has_real_data(graph, "org") is True



@pytest.mark.asyncio
async def test_a_failed_app_listing_is_not_remembered_as_no_demo_or_no_real_data() -> None:
    # The demo check asks the listing to raise when it fails; the real-data look
    # still reads the providers' [] as a failure.
    graph = _graph([])
    graph.get_org_apps = AsyncMock(side_effect=RuntimeError("graph unavailable"))
    assert await access.demo_connector_ids(graph, "org") == ()
    assert graph.get_org_apps.await_args.kwargs["raise_on_error"] is True
    graph.get_org_apps = AsyncMock(return_value=[])
    assert await org_has_real_data(graph, "org") is False

    graph.get_org_apps = AsyncMock(return_value=[DEMO, JIRA])
    graph.get_records_by_status = AsyncMock(return_value=["r"])
    assert await access.demo_connector_ids(graph, "org") == ("demo-1",)
    assert await org_has_real_data(graph, "org") is True


@pytest.mark.asyncio
async def test_an_org_without_the_demo_asks_for_demo_apps_only_and_remembers_the_answer() -> None:
    graph = _graph([])
    assert await access.demo_connector_ids(graph, "org") == ()
    assert await access.demo_connector_ids(graph, "org") == ()
    graph.get_org_apps.assert_awaited_once()
    assert graph.get_org_apps.await_args.kwargs["app_type"] == access.DEMO_CONNECTOR_TYPE


@pytest.mark.asyncio
async def test_an_admin_turning_it_off_for_everyone_overrides_each_choice() -> None:
    config = _config({"include": True})
    config.store[access.workspace_key("org")] = {"enabled": False}
    status = await demo_data_status(_graph([DEMO]), config, "org", "u1")
    assert status.include is False and status.chosen is True
    assert status.to_dict()["offForEveryone"] is True
    assert await excluded_demo_connector_ids(_graph([DEMO]), config, "org", "u1") == frozenset({"demo-1"})


@pytest.mark.asyncio
async def test_the_demo_is_on_for_the_organization_until_an_admin_says_otherwise() -> None:
    config = _config()
    assert await access.read_workspace_enabled(config, "org") is True
    await access.write_workspace_enabled(config, "org", enabled=False)
    assert await access.read_workspace_enabled(config, "org") is False
    await access.write_workspace_enabled(config, "org", enabled=True)
    assert (await demo_data_status(_graph([DEMO]), config, "org", "u1")).include is True



@pytest.mark.asyncio
async def test_off_for_everyone_holds_even_when_the_real_data_probe_fails() -> None:
    graph = _graph([DEMO, JIRA])
    graph.get_records_by_status = AsyncMock(side_effect=RuntimeError("graph unavailable"))
    config = _config({"include": True})
    config.store[access.workspace_key("org")] = {"enabled": False}

    assert await excluded_demo_connector_ids(graph, config, "org", "u1") == frozenset({"demo-1"})
    status = await demo_data_status(graph, config, "org", "u1")
    assert status.include is False and status.off_for_everyone is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("include_pref", "expected"), [(True, frozenset()), (False, frozenset({"demo-1"}))])
async def test_excluded_demo_skips_real_data_probe_when_preference_is_set(
    include_pref: bool, expected: frozenset[str],
) -> None:
    graph = _graph([DEMO, JIRA])
    graph.get_records_by_status = AsyncMock(side_effect=AssertionError("must not probe when preference is set"))
    config = _config({"include": include_pref})

    assert await excluded_demo_connector_ids(graph, config, "org", "u1") == expected
    graph.get_records_by_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreadable_organization_setting_keeps_the_demo_out() -> None:
    config = _config({"include": True})
    real_get = config.get_config.side_effect

    def get(key: str, use_cache: bool = True, *, raise_on_error: bool = False) -> dict | None:
        if key == access.workspace_key("org"):
            assert raise_on_error, "a failed read must not look like a missing setting"
            raise ConnectionError("store unavailable")
        return real_get(key, use_cache)

    config.get_config = AsyncMock(side_effect=get)
    graph = _graph([DEMO])

    assert await excluded_demo_connector_ids(graph, config, "org", "u1") == frozenset({"demo-1"})
    with pytest.raises(ConnectionError):
        await demo_data_status(graph, config, "org", "u1")


@pytest.mark.asyncio
async def test_off_for_everyone_is_reported_even_when_the_demo_apps_cannot_be_listed() -> None:
    config = _config()
    config.store[access.workspace_key("org")] = {"enabled": False}

    # A failed listing answers [] like an org without the demo.
    status = await demo_data_status(_graph([]), config, "org", "u1")
    assert status.to_dict()["offForEveryone"] is True and status.include is False


@pytest.mark.asyncio
async def test_a_failed_listing_is_unknown_not_no_real_data() -> None:
    graph = _graph([])
    assert await org_real_data_state(graph, "org") is None
    assert await org_has_real_data(graph, "org") is False


# ---- Opening a switched-off demo record by id (refuse_hidden_demo_record, shared by both services' record routes) ----

@pytest.mark.parametrize("error", [unmarked, marked_internal], ids=["unrecorded", "client_recorded"])
async def test_an_unreadable_setting_hides_nothing_and_is_logged_once_without_its_text(
    error: Any, caplog: pytest.LogCaptureFixture,  # noqa: ANN401
) -> None:
    cause = error()
    with patch.object(access, "is_hidden_demo_record", AsyncMock(side_effect=cause)), \
         caplog.at_level(logging.DEBUG, logger=access.__name__):
        assert await refuse_hidden_demo_record(MagicMock(), MagicMock(), "org", "u1", "demo-1") is None
    failure_line(caplog.records, "record_open.demo_setting_failed", classify_error(cause), level_for(classify_error(cause)),
                 *SENTINELS)


async def test_a_switched_off_demo_record_is_not_found() -> None:
    with patch.object(access, "is_hidden_demo_record", AsyncMock(return_value=True)):
        with pytest.raises(HTTPException) as refused:
            await refuse_hidden_demo_record(MagicMock(), MagicMock(), "org", "u1", "demo-1")
    assert (refused.value.status_code, refused.value.detail) == (404, "Record not found")


async def test_a_record_shown_to_the_person_is_not_refused() -> None:
    check = AsyncMock(return_value=False)
    with patch.object(access, "is_hidden_demo_record", check):
        assert await refuse_hidden_demo_record(MagicMock(), MagicMock(), "org", "u1", "jira-1") is None
    check.assert_awaited_once()


async def test_a_record_without_a_connector_reads_no_setting() -> None:
    graph, config = _graph([DEMO]), _config()
    assert await refuse_hidden_demo_record(graph, config, "org", "u1", None) is None
    graph.get_org_apps.assert_not_awaited()
    config.get_config.assert_not_awaited()
