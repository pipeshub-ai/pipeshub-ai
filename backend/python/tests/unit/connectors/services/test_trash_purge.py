"""The trash purge's scheduling, leadership, budgets and bookkeeping.

The graph here is an in-memory store that answers as both real stores do: the
keyset walk by (deletedAtTimestamp, key), a deleting connector's rows moving the
cursor without being returned, and the due check made again at delete time.
``tests/integration/test_trash_purge_e2e.py`` runs the same purge on a real
Neo4j and ArangoDB.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import EventTypes
from app.connectors.services import trash_purge as purge_module
from app.connectors.services.owed_files import OWED_DIRECTORY
from app.connectors.services.trash_purge import (
    OUTBOX_DIRECTORY,
    STATE_KEY,
    Outcome,
    PurgeSettings,
    TrashPurgeError,
    TrashPurger,
    stored_document_ids,
)
from app.core import org_context
from app.exceptions.graph_db_exceptions import GraphLockUnavailableError
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from app.services.graph_db.common.utils import trash_purge_row
from tests.support.config_double import bridge_cas_class
from tests.support.log_capture import assert_not_logged, logged_line
from tests.support.platform_event_capture import event_calls, replace_event_listener

DAY_MS = 24 * 60 * 60 * 1000
ORG = "org-1"
# The shape of an external organization node's id (a uuid5), which no org id has.
EXTERNAL_ORG = "0005eb0c-7a10-5a02-a43f-b6bce9eefcfe"
DOC_A = "65f1c0ffee0123456789abcd"
DOC_B = "65f1c0ffee0123456789abce"


def _ms(year: int, month: int, day: int, hour: int) -> int:
    return int(datetime(year, month, day, hour, 30, tzinfo=timezone.utc).timestamp() * 1000)


NOW = _ms(2026, 10, 4, 3)


class _Graph:
    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        # parent key -> child keys (PARENT_CHILD or ATTACHMENT), whatever the child's state.
        self.children: dict[str, set[str]] = {}
        self.app_status: dict[str, str] = {}
        self.lock_unavailable = False
        self.lose_answer = False
        self.orgs_unreadable = False
        self.walk_index_ready = True
        # Kept groups nothing belongs to any more, in the order the store would remove them.
        self.empty_kept_groups: list[str] = []
        self.on_group_page = None
        self.refuse: set[str] = set()
        self.refuse_counting = False
        self.groups_removed: list[str] = []
        self.calls: list[str] = []
        self.org_keys = [ORG]
        self.external_org_keys: list[str] = []
        self.block_deletes: list[tuple[list[str], dict]] = []
        self.block_delete_error: Exception | None = None

    def trash(self, key: str, *, days_ago: float, connector: str = "kb-1", **extra: object) -> None:
        self.records[key] = {
            "_key": key, "orgId": ORG, "connectorId": connector, "connectorName": "KB", "origin": "UPLOAD",
            "externalRecordId": DOC_A, "isDeleted": True, "deletedAtTimestamp": NOW - int(days_ago * DAY_MS),
            "virtualRecordId": f"vr-{key}", "version": 1, **extra,
        }

    def _due(self, rec: dict, cutoff: int, max_attempts: int) -> bool:
        return (
            rec.get("isDeleted") is True
            and rec.get("deletedAtTimestamp") is not None
            and rec["deletedAtTimestamp"] <= cutoff
            and (rec.get("purgeAttempts") or 0) < max_attempts
        )

    def _has_children(self, key: str) -> bool:
        return bool(self.children.get(key, set()) & set(self.records))

    def _row(self, rec: dict) -> dict:
        payload = {"orgId": rec["orgId"], "recordId": rec["_key"], "virtualRecordId": rec.get("virtualRecordId"),
                   "connectorId": rec["connectorId"], "version": rec.get("version", 1)}
        return trash_purge_row(rec["_key"], rec, {"isFile": True}, payload)

    async def get_purgeable_trashed_records(
        self, org_id, deleted_before, *, after=None, limit=500, max_attempts=5, transaction=None,
    ) -> dict:
        self.calls.append("list")
        due = sorted(
            (r for r in self.records.values() if r["orgId"] == org_id and self._due(r, deleted_before, max_attempts)),
            key=lambda r: (r["deletedAtTimestamp"], r["_key"]),
        )
        if after:
            due = [r for r in due if (r["deletedAtTimestamp"], r["_key"]) > tuple(after)]
        page = due[:limit]
        live_connector = [r for r in page if self.app_status.get(r["connectorId"]) != "DELETING"]
        rows = [self._row(r) for r in live_connector if not self._has_children(r["_key"])]
        last = page[-1] if len(page) >= limit else None
        return {
            "records": rows,
            "held": sum(1 for r in live_connector if self._has_children(r["_key"])),
            "liveHeld": [r["_key"] for r in live_connector if self._has_live_child(r["_key"])],
            "next": (last["deletedAtTimestamp"], last["_key"]) if last else None,
        }

    def _has_live_child(self, key: str) -> bool:
        return any(
            child in self.records and self.records[child].get("isDeleted") is not True
            for child in self.children.get(key, set())
        )

    async def is_trash_walk_index_ready(self) -> bool:
        return self.walk_index_ready

    async def purge_trashed_records(
        self, record_ids, org_id, deleted_before, *, max_attempts=5, transaction=None,
    ) -> dict:
        self.calls.append("purge")
        if self.lock_unavailable:
            raise GraphLockUnavailableError("syncs hold the locks")
        if self.refuse & set(record_ids):
            raise RuntimeError("graph refused the write")
        purged, kept = [], []
        for key in dict.fromkeys(record_ids):
            rec = self.records.get(key)
            if rec is None or rec["orgId"] != org_id:
                continue  # not stored here: in neither list, as both stores answer
            if (
                self._due(rec, deleted_before, max_attempts)
                and self.app_status.get(rec["connectorId"]) != "DELETING" and not self._has_children(key)
            ):
                purged.append(self._row(self.records.pop(key)))
            else:
                kept.append(key)
        if self.lose_answer:
            self.lose_answer = False
            raise ConnectionResetError("answer lost after the commit")
        return {"purged": purged, "kept": kept}

    async def record_purge_failure(self, record_ids, org_id, error, transaction=None, *, failed_at=None) -> int:
        if self.refuse_counting:
            raise RuntimeError("graph down")
        counted = 0
        for key in record_ids:
            rec = self.records.get(key)
            if rec and rec["orgId"] == org_id and rec.get("isDeleted") is True:
                rec["purgeAttempts"] = (rec.get("purgeAttempts") or 0) + 1
                rec["purgeLastError"] = error
                rec["purgeLastFailedAt"] = failed_at
                counted += 1
        return counted

    async def reset_stuck_purges(self, org_id, max_attempts, failed_before, *, limit=1000, transaction=None) -> int:
        self.calls.append("reset")
        stuck = [
            r for r in self.records.values()
            if r["orgId"] == org_id and r.get("isDeleted") is True and r.get("deletedAtTimestamp") is not None
            and (r.get("purgeAttempts") or 0) >= max_attempts and (r.get("purgeLastFailedAt") or 0) <= failed_before
        ][:limit]
        for rec in stuck:
            rec["purgeAttempts"] = 0
        return len(stuck)

    async def get_trash_purge_stats(self, org_id, max_attempts=5, transaction=None) -> dict:
        trashed = [r for r in self.records.values()
                   if r["orgId"] == org_id and r.get("isDeleted") is True and r.get("deletedAtTimestamp") is not None]
        stuck = [r for r in trashed if (r.get("purgeAttempts") or 0) >= max_attempts]
        pending = [r["deletedAtTimestamp"] for r in trashed if r not in stuck]
        return {"trashed": len(trashed), "stuck": len(stuck), "oldestDeletedAt": min(pending) if pending else None}

    async def purge_trash_kept_record_groups(self, org_id, *, limit=100, transaction=None) -> list[str]:
        removed, self.empty_kept_groups = self.empty_kept_groups[:limit], self.empty_kept_groups[limit:]
        self.groups_removed.extend(removed)
        if removed and self.on_group_page:
            self.on_group_page()
        return removed

    async def get_document(self, key, collection, transaction=None, raise_on_error=False) -> dict | None:
        return copy.deepcopy(self.records.get(key))

    async def delete_blocks_for_records(self, record_ids, transaction=None, **guard) -> int:
        self.block_deletes.append((list(record_ids), guard))
        if self.block_delete_error is not None:
            raise self.block_delete_error
        return 0

    async def get_all_orgs(self, *, active=True, is_external=False, transaction=None, raise_on_error=False) -> list[dict]:
        if self.orgs_unreadable:
            if raise_on_error:
                raise RuntimeError("graph down")
            return []
        if is_external:
            # An external organization (a CRM account): a node inside ORG, not an org.
            return [{"_key": key, "isExternal": True, "parentOrgId": ORG} for key in self.external_org_keys]
        return [{"_key": key} for key in self.org_keys]


class _KV:
    def __init__(self, purge_settings: dict | None = None) -> None:
        self.values: dict[str, Any] = {PLATFORM_SETTINGS_KEY: {"softDeletePurge": purge_settings or {}}}

    async def get_config(self, key, default=None, use_cache=False, *, raise_on_error=False) -> object:
        return copy.deepcopy(self.values.get(key, default))

    async def set_config(self, key, value) -> bool:
        self.values[key] = json.loads(json.dumps(value))
        return True

    async def delete_config(self, key) -> bool:
        return self.values.pop(key, None) is not None

    async def list_keys_in_directory(self, directory) -> list[str]:
        return sorted(k for k in self.values if k.startswith(directory))

    def outbox(self) -> dict:
        return {k: v for k, v in self.values.items() if k.startswith(OUTBOX_DIRECTORY)}

bridge_cas_class(_KV)


class _OrgKV(_KV):
    """Platform settings per org, answered for the org bound when they are read; unbound raises."""

    def __init__(self, settings_by_org: dict[str, dict]) -> None:
        super().__init__()
        self.settings_by_org = settings_by_org

    async def get_config(self, key, default=None, use_cache=False, *, raise_on_error=False) -> object:
        if key == PLATFORM_SETTINGS_KEY:
            return {"softDeletePurge": copy.deepcopy(self.settings_by_org.get(org_context.current_org_id(), {}))}
        return await super().get_config(key, default, use_cache, raise_on_error=raise_on_error)


class _SharedLease:
    """Redis SET NX semantics over one shared key, as VectorMembershipBackfillLeaderLock uses."""

    def __init__(self, owner: str, store: dict[str, str]) -> None:
        self.owner = owner
        self.store = store

    async def try_acquire(self) -> bool:
        holder = self.store.setdefault("leader", self.owner)
        return holder == self.owner

    async def refresh(self) -> bool:
        return self.store.get("leader") == self.owner

    async def release(self) -> None:
        if self.store.get("leader") == self.owner:
            del self.store["leader"]

    async def close(self) -> None:
        return None


class _Broker:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.accept = True

    async def send_messages(self, topic, messages) -> list[bool]:
        if self.accept:
            self.events.extend(m for _k, m in messages)
        return [self.accept] * len(messages)

    def deleted(self) -> list[str]:
        return [e["payload"]["recordId"] for e in self.events if e["eventType"] == EventTypes.DELETE_RECORD.value]


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOFT_DELETE_PURGE_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("SOFT_DELETE_PURGE_MIN_AGE_SECONDS", raising=False)
    monkeypatch.delenv("SOFT_DELETE_PURGE_MAX_RUN_SECONDS", raising=False)
    monkeypatch.delenv("SOFT_DELETE_PURGE_STUCK_RESET_SECONDS", raising=False)


def _purger(
    graph: _Graph, kv: _KV, broker: _Broker | None = None, *, lease=None, now: int = NOW, monotonic=None, detacher=None,
) -> TrashPurger:
    return TrashPurger(
        MagicMock(), graph, kv, broker or _Broker(), lease or _SharedLease("me", {}),
        clock=lambda: now, sleep=AsyncMock(), monotonic=monotonic or (lambda: 0.0), detacher=detacher,
    )


class TestSettings:
    def test_defaults_are_the_designs(self, clean_env) -> None:
        s = PurgeSettings.from_config(None)
        assert (s.enabled, s.interval_days, s.min_age_days, s.run_hour_utc, s.page_size, s.max_attempts) == (
            True, 14, 14, 3, 500, 5
        )
        assert (s.max_records_per_run, s.max_run_minutes, s.page_pause_ms) == (500_000, 120, 200)
        assert s.min_age_ms == 14 * DAY_MS

    def test_values_are_bounded_and_bad_ones_fall_back(self, clean_env) -> None:
        s = PurgeSettings.from_config({
            "enabled": "no", "intervalDays": 0, "minAgeDays": 0, "pageSize": 100_000,
            "runHourUtc": "x", "maxAttempts": True,
        })
        assert s.enabled is True, "only a real boolean switches it off"
        assert s.interval_days == 1
        assert s.min_age_days == 1, "a mistyped 0 must not empty the trash"
        assert s.page_size == 1000
        assert s.run_hour_utc == 3 and s.max_attempts == 5

    def test_environment_overrides_in_seconds(self, clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SOFT_DELETE_PURGE_INTERVAL_SECONDS", "300")
        monkeypatch.setenv("SOFT_DELETE_PURGE_MIN_AGE_SECONDS", "0")
        s = PurgeSettings.from_config({"minAgeDays": 30})
        assert s.min_age_ms == 0
        assert s.is_due(None, _ms(2026, 10, 4, 15)), "no run hour with the interval overridden"
        assert not s.is_due(NOW, NOW + 299_000)
        assert s.is_due(NOW, NOW + 300_000)


class TestIsDue:
    def test_only_at_the_run_hour(self, clean_env) -> None:
        s = PurgeSettings()
        assert s.is_due(None, _ms(2026, 10, 4, 3))
        assert not s.is_due(None, _ms(2026, 10, 4, 4))

    def test_counts_whole_days_since_the_last_start(self, clean_env) -> None:
        s = PurgeSettings()
        last = _ms(2026, 10, 4, 3) + 20 * 60 * 1000
        assert not s.is_due(last, _ms(2026, 10, 17, 3))
        # A tick earlier in the hour than last time still counts on the 14th day.
        assert s.is_due(last, _ms(2026, 10, 18, 3) - 20 * 60 * 1000)


class TestTick:
    async def test_of_two_replicas_only_the_leader_purges(self, clean_env) -> None:
        graph, kv, shared = _Graph(), _KV(), {}
        graph.trash("a", days_ago=20)
        shared["leader"] = "other"

        assert await _purger(graph, kv, lease=_SharedLease("me", shared)).tick() == Outcome.NOT_LEADER
        assert graph.calls == [] and STATE_KEY not in kv.values

        del shared["leader"]
        assert await _purger(graph, kv, lease=_SharedLease("me", shared)).tick() == Outcome.FINISHED
        assert "a" not in graph.records
        assert shared == {}, "the lease is let go after the tick"

    async def test_the_kill_switch_stops_it(self, clean_env) -> None:
        graph, kv = _Graph(), _KV({"enabled": False})
        graph.trash("a", days_ago=20)
        assert await _purger(graph, kv).tick() == Outcome.DISABLED
        assert "a" in graph.records and graph.calls == []

    async def test_not_due_outside_the_run_hour(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("a", days_ago=20)
        assert await _purger(graph, kv, now=_ms(2026, 10, 4, 9)).tick() == Outcome.NOT_DUE
        assert graph.calls == []

    async def test_the_kill_switch_turned_off_mid_run_stops_at_the_page_and_resumes_later(self, clean_env) -> None:
        graph, kv = _Graph(), _KV({"pageSize": 1})
        graph.trash("a", days_ago=20)
        graph.trash("b", days_ago=19)
        listing = graph.get_purgeable_trashed_records

        async def switch_off_after_the_first_page(*args, **kwargs) -> dict:
            page = await listing(*args, **kwargs)
            kv.values[PLATFORM_SETTINGS_KEY]["softDeletePurge"]["enabled"] = False
            return page

        graph.get_purgeable_trashed_records = switch_off_after_the_first_page
        assert await _purger(graph, kv).tick() == Outcome.STOPPED
        assert set(graph.records) == {"b"}
        assert kv.values[STATE_KEY]["status"] == "running"

        graph.get_purgeable_trashed_records = listing
        kv.values[PLATFORM_SETTINGS_KEY]["softDeletePurge"]["enabled"] = True
        assert await _purger(graph, kv, now=_ms(2026, 10, 5, 11)).tick() == Outcome.FINISHED
        assert graph.records == {}, "resumed outside the run hour: it is the same run"

    async def test_the_record_budget_pauses_the_run_until_the_next_tick(self, clean_env) -> None:
        graph, kv = _Graph(), _KV({"pageSize": 1, "maxRecordsPerRun": 1})
        graph.trash("a", days_ago=20)
        graph.trash("b", days_ago=19)

        assert await _purger(graph, kv).tick() == Outcome.PAUSED
        assert set(graph.records) == {"b"}
        assert await _purger(graph, kv).tick() == Outcome.PAUSED
        assert graph.records == {}
        assert await _purger(graph, kv).tick() == Outcome.FINISHED

    async def test_the_time_budget_pauses_the_run(self, clean_env) -> None:
        graph, kv = _Graph(), _KV({"maxRunMinutes": 1})
        graph.trash("a", days_ago=20)
        clock = iter([0.0, 0.0, 61.0])
        assert await _purger(graph, kv, monotonic=lambda: next(clock)).tick() == Outcome.PAUSED
        assert "a" in graph.records

    async def test_a_deleting_connectors_trash_moves_the_cursor_and_stays(self, clean_env) -> None:
        graph, kv = _Graph(), _KV({"pageSize": 1})
        graph.trash("a", days_ago=20, connector="going")
        graph.trash("b", days_ago=19)
        graph.app_status["going"] = "DELETING"

        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert set(graph.records) == {"a"}

    async def test_without_the_walk_index_the_tick_waits(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("a", days_ago=20)
        graph.walk_index_ready = False

        assert await _purger(graph, kv).tick() == Outcome.INDEX_NOT_READY
        assert "list" not in graph.calls and STATE_KEY not in kv.values

        graph.walk_index_ready = True
        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert graph.records == {}

    async def test_with_the_trash_turned_off_what_is_in_it_still_goes(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        kv.values[PLATFORM_SETTINGS_KEY]["featureFlags"] = {"ENABLE_SOFT_DELETE": False}
        graph.trash("a", days_ago=20)
        graph.trash("young", days_ago=3)

        assert await _purger(graph, kv).tick() == Outcome.FINISHED

        assert set(graph.records) == {"young"}, "the retention still holds"


class TestPerOrgSettings:
    async def test_an_external_organization_is_not_purged_as_an_org(self, clean_env) -> None:
        graph = _Graph()
        graph.external_org_keys = [EXTERNAL_ORG]
        graph.trash("a", days_ago=20)

        class _SeenKV(_KV):
            def __init__(self) -> None:
                super().__init__()
                self.bound: list[str] = []

            async def get_config(self, key, default=None, use_cache=False, *, raise_on_error=False) -> object:
                if key == PLATFORM_SETTINGS_KEY:
                    self.bound.append(org_context.current_org_id())
                return await super().get_config(key, default, use_cache, raise_on_error=raise_on_error)

        kv = _SeenKV()
        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert "a" not in graph.records
        assert EXTERNAL_ORG not in kv.bound and set(kv.bound) == {ORG}

    async def test_an_org_switched_off_is_passed_over_and_the_others_purge(self, clean_env) -> None:
        graph, kv = _Graph(), _OrgKV({ORG: {"enabled": False}})
        graph.org_keys = [ORG, "org-2"]
        graph.trash("a", days_ago=20)
        graph.trash("b", days_ago=20, orgId="org-2")

        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert set(graph.records) == {"a"}

    async def test_each_org_keeps_its_own_retention(self, clean_env) -> None:
        graph, kv = _Graph(), _OrgKV({ORG: {"minAgeDays": 30}})
        graph.org_keys = [ORG, "org-2"]
        graph.trash("a", days_ago=20)
        graph.trash("b", days_ago=20, orgId="org-2")

        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert set(graph.records) == {"a"}

    async def test_an_unreadable_org_setting_stops_the_tick_instead_of_using_the_defaults(self, clean_env) -> None:
        graph, kv = _Graph(), _OrgKV({"org-2": {"minAgeDays": 30}})
        graph.org_keys = [ORG, "org-2"]
        graph.trash("b", days_ago=20, orgId="org-2")
        read = kv.get_config

        async def org_2_unreadable(key, default=None, use_cache=False, *, raise_on_error=False) -> object:
            if key == PLATFORM_SETTINGS_KEY and org_context.current_org_id() == "org-2":
                if raise_on_error:
                    raise ConnectionError("store did not answer")
                return default
            return await read(key, default, use_cache, raise_on_error=raise_on_error)

        kv.get_config = org_2_unreadable
        # The default 14-day retention would remove "b"; its org keeps it for 30 days.
        with pytest.raises(ConnectionError):
            await _purger(graph, kv).tick()
        assert "b" in graph.records

        kv.get_config = read
        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert "b" in graph.records

    async def test_with_every_org_off_it_is_disabled(self, clean_env) -> None:
        graph, kv = _Graph(), _OrgKV({ORG: {"enabled": False}, "org-2": {"enabled": False}})
        graph.org_keys = [ORG, "org-2"]
        graph.trash("a", days_ago=20)

        assert await _purger(graph, kv).tick() == Outcome.DISABLED
        assert graph.calls == []

    async def test_the_service_wide_cap_stops_the_run_and_the_next_tick_resumes(
        self, clean_env, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        graph, kv = _Graph(), _OrgKV({ORG: {"pageSize": 1}, "org-2": {"pageSize": 1}})
        graph.org_keys = [ORG, "org-2"]
        graph.trash("a", days_ago=20)
        graph.trash("b", days_ago=20, orgId="org-2")
        clock = {"now": 0.0}
        listing = graph.get_purgeable_trashed_records

        async def a_page_takes_a_minute(*args, **kwargs) -> dict:
            clock["now"] += 61
            return await listing(*args, **kwargs)

        graph.get_purgeable_trashed_records = a_page_takes_a_minute
        monkeypatch.setenv("SOFT_DELETE_PURGE_MAX_RUN_SECONDS", "60")

        # Each org's own budget (maxRunMinutes, 120) is far off; the cap across orgs is not.
        assert await _purger(graph, kv, monotonic=lambda: clock["now"]).tick() == Outcome.PAUSED
        assert set(graph.records) == {"b"}
        assert kv.values[STATE_KEY]["status"] == "running"

        monkeypatch.delenv("SOFT_DELETE_PURGE_MAX_RUN_SECONDS")
        assert await _purger(graph, kv, monotonic=lambda: clock["now"]).tick() == Outcome.FINISHED
        assert graph.records == {}

    async def test_a_run_starts_on_any_enabled_orgs_schedule(self, clean_env) -> None:
        graph, kv = _Graph(), _OrgKV({ORG: {"runHourUtc": 9}})
        graph.org_keys = [ORG, "org-2"]
        graph.trash("a", days_ago=20)
        graph.trash("b", days_ago=20, orgId="org-2")

        assert await _purger(graph, kv, now=_ms(2026, 10, 4, 9)).tick() == Outcome.FINISHED
        assert graph.records == {}


class TestTrees:
    async def test_a_trashed_tree_goes_leaves_first_in_one_run(self, clean_env) -> None:
        graph, kv, broker = _Graph(), _KV({"pageSize": 2}), _Broker()
        for key in ("root", "mid", "leaf_a", "leaf_b"):
            graph.trash(key, days_ago=20)
        graph.children = {"root": {"mid"}, "mid": {"leaf_a", "leaf_b"}}

        assert await _purger(graph, kv, broker).tick() == Outcome.FINISHED

        assert graph.records == {}
        order = broker.deleted()
        assert set(order[:2]) == {"leaf_a", "leaf_b"} and order[2:] == ["mid", "root"]
        assert kv.values[STATE_KEY]["lastCounts"]["purged"] == 4

    async def test_a_record_with_a_live_child_stays_and_the_walk_ends(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("folder", days_ago=20)
        graph.trash("other", days_ago=20)
        graph.records["child"] = {"_key": "child", "orgId": ORG, "connectorId": "kb-1", "isDeleted": False}
        graph.children = {"folder": {"child"}}

        assert await _purger(graph, kv).tick() == Outcome.FINISHED

        assert set(graph.records) == {"folder", "child"}
        assert graph.calls.count("list") == 2, "a second walk finds nothing more to remove"

    async def test_a_failure_is_tried_once_per_run_however_many_walks(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("bad", days_ago=20)
        graph.trash("parent", days_ago=20)
        graph.trash("leaf", days_ago=20)
        graph.children = {"parent": {"leaf"}}
        graph.refuse = {"bad"}

        assert await _purger(graph, kv).tick() == Outcome.FINISHED

        assert set(graph.records) == {"bad"}
        assert graph.records["bad"]["purgeAttempts"] == 1


def _live_child_tree(graph: _Graph) -> None:
    graph.trash("folder", days_ago=20)
    graph.records["child"] = {"_key": "child", "orgId": ORG, "connectorId": "kb-1", "isDeleted": False}
    graph.children = {"folder": {"child"}}


class TestLiveChildren:
    @pytest.mark.parametrize(("raw", "expected"), [
        (None, "dryRun"), ("detach", "detach"), ("dryRun", "dryRun"), ("hold", "hold"), ("DETACH", "hold"), (1, "hold"),
    ])
    def test_live_children_setting_parsing(self, clean_env, raw: object, expected: str) -> None:
        assert PurgeSettings.from_config({} if raw is None else {"liveChildren": raw}).live_children == expected

    async def test_live_held_dry_run_counts_and_does_not_detach(self, clean_env) -> None:
        graph, kv, detacher = _Graph(), _KV(), AsyncMock()
        _live_child_tree(graph)

        with event_calls("trash.records.purged", "result", "count") as counted:
            assert await _purger(graph, kv, detacher=detacher).tick() == Outcome.FINISHED

        detacher.assert_not_awaited()
        assert set(graph.records) == {"folder", "child"}
        assert ("live_child_held", 1) in [c.args for c in counted.call_args_list]

    async def test_hold_neither_counts_nor_detaches(self, clean_env) -> None:
        graph, kv, detacher = _Graph(), _KV({"liveChildren": "hold"}), AsyncMock()
        _live_child_tree(graph)

        with event_calls("trash.records.purged", "result", "count") as counted:
            assert await _purger(graph, kv, detacher=detacher).tick() == Outcome.FINISHED

        detacher.assert_not_awaited()
        assert "live_child_held" not in [c.args[0] for c in counted.call_args_list]

    async def test_live_held_detach_then_rewalk_purges_parent(self, clean_env) -> None:
        graph, kv, broker = _Graph(), _KV({"liveChildren": "detach"}), _Broker()
        _live_child_tree(graph)
        graph.trash("other", days_ago=20)

        async def detach(org_id: str, ids: list[str]) -> dict[str, int]:
            assert (org_id, ids) == (ORG, ["folder"])
            graph.children["folder"].discard("child")
            return {"parents": 1, "children": 1}

        with event_calls("trash.records.purged", "result", "count") as counted:
            assert await _purger(graph, kv, broker, detacher=detach).tick() == Outcome.FINISHED

        assert set(graph.records) == {"child"}, "the parent went in the walk after the detach, in the same run"
        assert sorted(broker.deleted()) == ["folder", "other"]
        assert ("detached", 1) in [c.args for c in counted.call_args_list]

    async def test_detacher_failure_does_not_count_purge_attempt(self, clean_env) -> None:
        graph, kv = _Graph(), _KV({"liveChildren": "detach"})
        _live_child_tree(graph)
        detacher = AsyncMock(side_effect=RuntimeError("graph down"))

        assert await _purger(graph, kv, detacher=detacher).tick() == Outcome.FINISHED

        detacher.assert_awaited_once()
        assert "folder" in graph.records and "purgeAttempts" not in graph.records["folder"]

    async def test_detach_mode_without_a_detacher_only_counts(self, clean_env) -> None:
        graph, kv = _Graph(), _KV({"liveChildren": "detach"})
        _live_child_tree(graph)

        with event_calls("trash.records.purged", "result", "count") as counted:
            assert await _purger(graph, kv).tick() == Outcome.FINISHED

        assert "folder" in graph.records
        assert ("live_child_held", 1) in [c.args for c in counted.call_args_list]

    async def test_a_parent_with_only_trashed_children_is_not_live_held(self, clean_env) -> None:
        graph, kv, detacher = _Graph(), _KV({"liveChildren": "detach"}), AsyncMock()
        graph.trash("folder", days_ago=20)
        graph.trash("young_child", days_ago=1)
        graph.children = {"folder": {"young_child"}}

        assert await _purger(graph, kv, detacher=detacher).tick() == Outcome.FINISHED

        detacher.assert_not_awaited()
        assert set(graph.records) == {"folder", "young_child"}


class TestStuckReset:
    def test_stuck_reset_window_is_bounded_and_defaults_to_a_week(self, clean_env) -> None:
        assert PurgeSettings.from_config(None).stuck_reset_ms == 7 * DAY_MS
        assert PurgeSettings.from_config({"stuckResetDays": 0}).stuck_reset_days == 1
        assert PurgeSettings.from_config({"stuckResetDays": 9999}).stuck_reset_days == 365

    def test_stuck_reset_env_override(self, clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SOFT_DELETE_PURGE_STUCK_RESET_SECONDS", "60")
        assert PurgeSettings.from_config({"stuckResetDays": 30}).stuck_reset_ms == 60_000

    async def test_a_failure_stamps_the_purger_clock(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("bad", days_ago=20)
        graph.refuse = {"bad"}

        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert graph.records["bad"]["purgeLastFailedAt"] == NOW

    async def test_stuck_reset_runs_once_per_org_walk_start_and_the_run_retries(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("old_failure", days_ago=30, purgeAttempts=5, purgeLastFailedAt=NOW - 8 * DAY_MS)
        graph.trash("legacy", days_ago=30, purgeAttempts=5)
        graph.trash("recent_failure", days_ago=30, purgeAttempts=5, purgeLastFailedAt=NOW - DAY_MS)

        with event_calls("trash.records.purged", "result", "count") as counted:
            assert await _purger(graph, kv).tick() == Outcome.FINISHED

        assert set(graph.records) == {"recent_failure"}
        assert graph.calls[0] == "reset" and graph.calls.count("reset") == 1
        assert ("reset", 2) in [c.args for c in counted.call_args_list]

    async def test_a_resumed_walk_does_not_reset_again(self, clean_env) -> None:
        graph, kv = _Graph(), _KV({"pageSize": 1, "maxRecordsPerRun": 1})
        graph.trash("a", days_ago=20)
        graph.trash("b", days_ago=19)

        assert await _purger(graph, kv).tick() == Outcome.PAUSED
        assert await _purger(graph, kv).tick() == Outcome.PAUSED
        assert graph.calls.count("reset") == 1

    async def test_reset_pages_until_a_short_page(self, clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
        graph, kv = _Graph(), _KV()
        monkeypatch.setattr(purge_module, "STUCK_RESET_PAGE_SIZE", 2)
        for key in ("s1", "s2", "s3"):
            graph.trash(key, days_ago=30, purgeAttempts=5)

        assert await _purger(graph, kv).tick() == Outcome.FINISHED

        assert graph.calls.count("reset") == 2
        assert graph.records == {}

    async def test_stuck_metric_emitted_per_finished_run(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("stuck", days_ago=30, purgeAttempts=5, purgeLastFailedAt=NOW - DAY_MS)

        with event_calls("trash.records.purged", "result", "count") as counted:
            assert await _purger(graph, kv).tick() == Outcome.FINISHED

        assert [c.args for c in counted.call_args_list if c.args[0] == "stuck"] == [("stuck", 1)]


class TestPageFailures:
    async def test_locks_that_cannot_be_taken_pause_without_counting_a_failure(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("a", days_ago=20)
        graph.lock_unavailable = True

        assert await _purger(graph, kv).tick() == Outcome.PAUSED
        assert "purgeAttempts" not in graph.records["a"]
        assert kv.values[STATE_KEY]["status"] == "running"

        graph.lock_unavailable = False
        broker = _Broker()
        assert await _purger(graph, kv, broker).tick() == Outcome.FINISHED
        assert broker.deleted() == ["a"], "the saved page owed nothing; the run removed it once"

    async def test_events_the_broker_refuses_stay_owed_for_the_records_that_went(self, clean_env) -> None:
        graph, kv, broker = _Graph(), _KV(), _Broker()
        graph.trash("a", days_ago=20)
        graph.trash("young", days_ago=1)
        broker.accept = False

        assert await _purger(graph, kv, broker).tick() == Outcome.PAUSED
        [entry] = kv.outbox().values()
        assert list(entry["items"]) == ["a"]
        assert entry["items"]["a"]["documentIds"] == [DOC_A]
        assert await kv.list_keys_in_directory(OWED_DIRECTORY) == [], "the outbox holds them; a second list would grow each tick"

        broker.accept = True
        assert await _purger(graph, kv, broker).tick() == Outcome.FINISHED
        assert broker.deleted() == ["a"]
        assert kv.outbox() == {}
        # From here the broker could lose or refuse the message, so the files are on the list until they are gone.
        [key] = await kv.list_keys_in_directory(OWED_DIRECTORY)
        assert kv.values[key]["payload"]["documentIds"] == [DOC_A]

    async def test_a_delete_event_is_sent_only_after_its_row_is_gone(self, clean_env) -> None:
        """The deleteRecord handler skips the id-keyed cleanup of an id that reads live (a record pushed again under
        the same key). That is only right if no producer sends the event while its row is still live."""
        graph, kv = _Graph(), _KV()
        graph.trash("a", days_ago=20)
        graph.trash("b", days_ago=20)
        live_at_send: list[str] = []

        class _Checking(_Broker):
            async def send_messages(self, topic, messages) -> list[bool]:
                for _key, message in messages:
                    if message["eventType"] == EventTypes.DELETE_RECORD.value:
                        key = message["payload"]["recordId"]
                        row = graph.records.get(key)
                        if row is not None and row.get("isDeleted") is not True:
                            live_at_send.append(key)
                        assert row is None, f"{key} still has a row when its deleteRecord is sent"
                return await super().send_messages(topic, messages)

        broker = _Checking()
        assert await _purger(graph, kv, broker).tick() == Outcome.FINISHED

        assert sorted(broker.deleted()) == ["a", "b"] and live_at_send == []

    async def test_a_delete_whose_answer_is_lost_still_sends_its_cleanup(self, clean_env) -> None:
        graph, kv, broker = _Graph(), _KV(), _Broker()
        graph.trash("a", days_ago=20)
        graph.trash("young", days_ago=1)
        graph.trash("restored", days_ago=20)
        graph.records["restored"]["isDeleted"] = False
        graph.lose_answer = True

        listing = graph.get_purgeable_trashed_records

        async def list_before_the_restore(*args, **kwargs) -> dict:
            graph.records["restored"]["isDeleted"] = True
            page = await listing(*args, **kwargs)
            graph.records["restored"]["isDeleted"] = False
            return page

        graph.get_purgeable_trashed_records = list_before_the_restore
        assert await _purger(graph, kv, broker).tick() == Outcome.FINISHED

        assert broker.deleted() == ["a"]
        stored = [e for e in broker.events if e["eventType"] == EventTypes.DELETE_STORED_DOCUMENTS.value]
        assert [e["payload"]["documentIds"] for e in stored] == [[DOC_A]]
        # The purge's own block delete may not have run: the recovered id gets the guarded one (CG24 Q5 interim).
        assert graph.block_deletes == [(["a"], {"only_if_record_gone": True, "raise_edge_errors": True})]

    async def test_a_failed_block_delete_of_a_recovered_id_still_sends_its_cleanup(self, clean_env, caplog) -> None:
        graph, kv, broker = _Graph(), _KV(), _Broker()
        graph.trash("a", days_ago=20)
        graph.lose_answer = True
        graph.block_delete_error = RuntimeError("blocks query text")
        purger = _purger(graph, kv, broker)
        purger.logger = logging.getLogger("test.trash_purge.blocks")
        with caplog.at_level(logging.INFO, logger=purger.logger.name):
            assert await purger.tick() == Outcome.FINISHED
        assert broker.deleted() == ["a"]
        logged_line(caplog.records, logging.WARNING, "trash_purge.recovered_blocks_not_removed")
        assert_not_logged(caplog.records, "blocks query text")

    async def test_a_page_answered_in_full_deletes_no_blocks_here(self, clean_env) -> None:
        graph, kv, broker = _Graph(), _KV(), _Broker()
        graph.trash("a", days_ago=20)
        assert await _purger(graph, kv, broker).tick() == Outcome.FINISHED
        assert broker.deleted() == ["a"] and graph.block_deletes == []
        assert kv.outbox() == {}
        assert kv.values[STATE_KEY]["lastCounts"]["purged"] == 1

    async def test_a_record_the_graph_refuses_is_counted_and_the_rest_go(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("a", days_ago=20)
        graph.trash("bad", days_ago=19)
        graph.refuse = {"bad"}

        assert await _purger(graph, kv).tick() == Outcome.FINISHED

        assert set(graph.records) == {"bad"}
        assert graph.records["bad"]["purgeAttempts"] == 1
        assert graph.records["bad"]["purgeLastError"] == "RuntimeError: graph refused the write"
        assert kv.values[STATE_KEY]["lastCounts"] == {"purged": 1, "kept": 0, "failed": 1, "groups": 0}

    async def test_a_failure_that_cannot_be_counted_stops_the_tick(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("bad", days_ago=20)
        graph.refuse = {"bad"}
        graph.refuse_counting = True

        with pytest.raises(TrashPurgeError):
            await _purger(graph, kv).tick()
        assert "bad" in graph.records
        assert kv.values[STATE_KEY]["status"] == "running"

        # The record is still there, so the saved page owes nothing.
        graph.refuse, graph.refuse_counting = set(), False
        broker = _Broker()
        assert await _purger(graph, kv, broker).tick() == Outcome.FINISHED
        assert broker.deleted() == ["bad"]
        assert kv.outbox() == {}

    async def test_draining_an_interrupted_page_removes_the_blocks_of_what_went(self, clean_env) -> None:
        """A process that stopped after the purge committed may not have run its block delete; the drain runs the guarded one."""
        graph, kv, broker = _Graph(), _KV(), _Broker()
        graph.trash("a", days_ago=20)
        broker.accept = False
        assert await _purger(graph, kv, broker).tick() == Outcome.PAUSED
        [(key, entry)] = kv.outbox().items()
        graph.trash("restored", days_ago=20)
        kv.values[key] = {**entry, "items": {**entry["items"], "restored": entry["items"]["a"]}}
        graph.block_deletes.clear()

        broker.accept = True
        assert await _purger(graph, kv, broker).tick() == Outcome.FINISHED
        # Only the record that is gone: a record still there keeps its blocks.
        assert graph.block_deletes[0] == (["a"], {"only_if_record_gone": True, "raise_edge_errors": True})
        assert kv.outbox() == {}

    async def test_a_malformed_outbox_entry_is_dropped(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        kv.values[f"{OUTBOX_DIRECTORY}junk"] = "not a page"
        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert kv.outbox() == {}


class TestOrgListing:
    async def test_a_failed_org_listing_starts_no_run_and_the_next_tick_does(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("a", days_ago=20)
        graph.orgs_unreadable = True

        with pytest.raises(TrashPurgeError):
            await _purger(graph, kv).tick()
        assert STATE_KEY not in kv.values
        assert "a" in graph.records

        graph.orgs_unreadable = False
        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert graph.records == {}


class TestKeptGroups:
    async def test_the_kill_switch_stops_between_group_pages_and_the_run_resumes(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.empty_kept_groups = [f"g{i:03d}" for i in range(purge_module.GROUP_PAGE_SIZE + 50)]
        settings = kv.values[PLATFORM_SETTINGS_KEY]["softDeletePurge"]
        graph.on_group_page = lambda: settings.update(enabled=False)

        assert await _purger(graph, kv).tick() == Outcome.STOPPED
        assert len(graph.groups_removed) == purge_module.GROUP_PAGE_SIZE
        assert kv.values[STATE_KEY]["status"] == "running", "the org is not done yet"

        graph.on_group_page = None
        settings["enabled"] = True
        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        assert graph.empty_kept_groups == [] and len(graph.groups_removed) == purge_module.GROUP_PAGE_SIZE + 50
        assert kv.values[STATE_KEY]["lastCounts"]["groups"] == purge_module.GROUP_PAGE_SIZE + 50


class TestBookkeeping:
    async def test_the_backlog_gauges_count_pending_and_stuck(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        graph.trash("young", days_ago=3)
        graph.trash("stuck", days_ago=40, purgeAttempts=5, purgeLastFailedAt=NOW - DAY_MS)
        with event_calls("trash.backlog.measured", "pending", "stuck", "oldest_pending_age_seconds") as gauges:
            assert await _purger(graph, kv).tick() == Outcome.FINISHED
        gauges.assert_called_once_with(1, 1, pytest.approx(3 * 24 * 3600, rel=1e-6))

    async def test_a_finished_run_records_when_it_started(self, clean_env) -> None:
        graph, kv = _Graph(), _KV()
        assert await _purger(graph, kv).tick() == Outcome.FINISHED
        state = kv.values[STATE_KEY]
        assert state["status"] == "idle" and state["run"] is None
        assert state["lastStartedAt"] == NOW
        assert await _purger(graph, kv, now=NOW + DAY_MS).tick() == Outcome.NOT_DUE


class TestStoredDocuments:
    def test_an_upload_a_local_fs_copy_and_a_web_copy(self) -> None:
        assert stored_document_ids({"uploadDocumentId": DOC_A}) == [DOC_A]
        assert stored_document_ids({"filePath": f"storage://{DOC_B}"}) == [DOC_B]
        assert stored_document_ids({"storageDocumentId": DOC_B}) == [DOC_B]

    def test_only_storage_document_ids_once_each(self) -> None:
        row = {"uploadDocumentId": DOC_A, "filePath": "/docs/a.pdf", "storageDocumentId": DOC_A}
        assert stored_document_ids(row) == [DOC_A]
        assert stored_document_ids({"filePath": "storage://not-an-id", "storageDocumentId": ""}) == []


class TestLiveChildDetacher:
    async def test_detaches_through_the_edition_processor_bound_to_the_org(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        container = MagicMock()
        container.data_store = AsyncMock(return_value="store")
        seen: dict[str, Any] = {}

        class _Processor:
            def __init__(self, logger, store, config) -> None:
                seen["store"] = store

            async def initialize(self, *, org_agnostic: bool = False) -> None:
                seen["org_agnostic"] = org_agnostic

            async def detach_live_children_of_trashed(self, parent_ids: list[str]) -> dict[str, int]:
                seen["org"], seen["ids"] = org_context.current_org_id(), parent_ids
                return {"parents": 1, "children": 2}

        monkeypatch.setattr(purge_module, "get_data_entities_processor_cls", lambda: _Processor)

        out = await purge_module.live_child_detacher(container)(ORG, ["folder"])

        assert out == {"parents": 1, "children": 2}
        assert seen == {"store": "store", "org_agnostic": True, "org": ORG, "ids": ["folder"]}


class TestLoop:
    async def test_a_failed_tick_is_counted_and_retried_later(self, monkeypatch: pytest.MonkeyPatch) -> None:
        container = MagicMock()
        container.messaging_producer = _Broker()
        sleeps: list[float] = []

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > 2:
                raise asyncio.CancelledError

        tick = AsyncMock(side_effect=[RuntimeError("graph down"), Outcome.FINISHED])
        monkeypatch.setattr(purge_module.MessagingUtils, "_get_redis_config", AsyncMock(return_value=MagicMock()))
        monkeypatch.setattr(purge_module.TrashPurger, "tick", tick)
        monkeypatch.setenv("SOFT_DELETE_PURGE_TICK_SECONDS", "60")
        monkeypatch.setenv("SOFT_DELETE_PURGE_STARTUP_GRACE_SECONDS", "0")
        runs = MagicMock()
        replace_event_listener(monkeypatch, "trash.purge.finished", runs, "status", "duration_seconds")

        with pytest.raises(asyncio.CancelledError):
            await purge_module.run_trash_purge_loop(container, _Graph(), sleep=sleep)

        assert tick.await_count == 2
        assert sleeps == [0.0, 120.0, 60.0], "backs off after a failure, then back to the hour"
        runs.assert_called_once_with("failed")
