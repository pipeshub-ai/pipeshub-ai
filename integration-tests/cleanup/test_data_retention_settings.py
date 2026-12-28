"""The data retention settings an admin saves, and the janitor status they steer.

A value is saved and read back; a value outside its bounds, or a switch for a task that does not exist, is refused
instead of stored (a typo must not empty a store or be kept and never read); the janitor status lists the tasks of
both services with their switches.
"""

from __future__ import annotations

import pytest
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

from helper.data_retention import (
    janitor_task,
    read_retention,
    retention_changed,
    retention_saves_held,
    retention_values_kept,
    save_retention,
    wait_for,
    without_tasks,
)

pytestmark = [pytest.mark.integration, pytest.mark.cleanup]


def test_a_saved_value_is_read_back_and_put_back(pipeshub_client: PipeshubClient) -> None:
    before = read_retention(pipeshub_client)
    days = 45 if before.get("mailLogDays") != 45 else 46
    with (retention_changed(pipeshub_client, tasks={"mailLog": {"dryRun": True}}),
          retention_values_kept(pipeshub_client, "mailLogDays")):
        with retention_saves_held(pipeshub_client):
            retention = without_tasks(read_retention(pipeshub_client))
            assert retention.get("mailLogDays") != days, "the value to save is stored already, so the save would prove nothing"
            resp = save_retention(pipeshub_client, {**retention, "mailLogDays": days})
        assert resp.status_code == 200, f"saving mailLogDays={days}: {resp.status_code} {resp.text[:300]}"
        after = read_retention(pipeshub_client)
        assert after.get("mailLogDays") == days, f"mailLogDays read back as {after.get('mailLogDays')}, saved {days}"
        assert (after.get("tasks") or {}).get("mailLog", {}).get("dryRun") is True, (
            f"a save without tasks dropped the stored task switches: {after.get('tasks')}")
    assert read_retention(pipeshub_client).get("mailLogDays") == before.get("mailLogDays"), "the setting was not put back"


@pytest.mark.parametrize("body, why", [
    ({"softDeleteGraceDays": 0}, "a grace window under its one-day floor"),
    ({"userActivitiesDays": 7}, "sign-in history kept for less than the refresh token lifetime"),
    ({"tasks": {"noSuchTask": {"enabled": False}}}, "a switch for a task that does not exist"),
    ({"fullSyncDelete": {"maxDeleteFraction": 2}}, "a delete share above one"),
])
def test_an_out_of_bounds_value_is_refused(pipeshub_client: PipeshubClient, body: dict, why: str) -> None:
    with retention_saves_held(pipeshub_client):
        before = read_retention(pipeshub_client)
        resp = save_retention(pipeshub_client, body)
        after = read_retention(pipeshub_client)
    assert resp.status_code == 400, f"{why} was accepted: {resp.status_code} {resp.text[:300]}"
    assert after == before, f"{why} was refused but the stored settings changed: {before} -> {after}"


def test_the_janitor_status_lists_the_tasks_of_both_services(pipeshub_client: PipeshubClient) -> None:
    # The Node service runs userPurge; the connectors service runs tempDirs. Each lists once it has run.
    for name in ("userPurge", "tempDirs"):
        task = wait_for(lambda name=name: janitor_task(pipeshub_client, name), f"janitor task {name} in the status",
                        timeout=300, interval=10)
        assert isinstance(task.get("enabled"), bool) and isinstance(task.get("dryRun"), bool), task
        assert task.get("lastRunAt"), f"{name} is listed but has never run: {task}"
