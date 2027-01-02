"""``helper/data_retention.py``: tests of several workers change the deployment's settings at the same time."""

from __future__ import annotations

import copy
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from helper.data_retention import (
    retention_changed,
    retention_values_changed,
    retention_values_kept,
    save_retention,
    without_tasks,
)

LIVE = {"enabled": True, "dryRun": False}


class _Deployment:
    """The platform settings route: a save replaces ``dataRetention`` except ``tasks``, which merge by task name."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.stored: dict[str, Any] = {"mailLogDays": 30, "fullSyncDelete": {"enabled": False, "dryRun": True},
                                       "tasks": {"mailLog": {"dryRun": False}}}

    def request(self, method: str, _path: str, json: dict[str, Any] | None = None) -> SimpleNamespace:
        if method == "POST":
            assert json is not None
            sent = json["dataRetention"]
            self.stored = copy.deepcopy({**sent, "tasks": {**self.stored["tasks"], **sent.get("tasks", {})}})
        return SimpleNamespace(status_code=200, text="", json=lambda: {"dataRetention": copy.deepcopy(self.stored)})


def _on_defaults_dropped(stored: dict[str, Any]) -> dict[str, Any]:
    """``stored`` without the tasks put back on their defaults (``{}``), which the save keeps as entries."""
    return {**stored, "tasks": {name: switches for name, switches in stored["tasks"].items() if switches != {}}}


@pytest.fixture
def deployment(request: pytest.FixtureRequest) -> _Deployment:
    return _Deployment(f"http://unit/{request.node.name}")


def test_one_test_putting_its_task_back_leaves_the_task_of_another_live(deployment: _Deployment) -> None:
    before = copy.deepcopy(deployment.stored)
    first = retention_changed(deployment, tasks={"chatAbandonedUploads": LIVE})
    second = retention_changed(deployment, tasks={"projectPurge": LIVE, "conversationPurge": LIVE})
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    assert deployment.stored["tasks"]["projectPurge"] == LIVE
    assert deployment.stored["tasks"]["chatAbandonedUploads"] == {}
    second.__exit__(None, None, None)
    assert _on_defaults_dropped(deployment.stored) == before


def test_a_second_change_of_one_setting_waits_for_the_first(deployment: _Deployment) -> None:
    entered = threading.Event()

    def other_worker() -> None:
        with retention_changed(deployment, tasks={"userPurge": LIVE}):
            entered.set()

    worker = threading.Thread(target=other_worker, daemon=True)
    with retention_changed(deployment, tasks={"userPurge": LIVE}):
        worker.start()
        assert not entered.wait(0.5)
        assert deployment.stored["tasks"]["userPurge"] == LIVE
    assert entered.wait(10)
    worker.join(10)
    assert deployment.stored["tasks"]["userPurge"] == {}


def test_blocks_nest_and_each_puts_back_what_it_found(deployment: _Deployment) -> None:
    before = copy.deepcopy(deployment.stored)
    with retention_changed(deployment, fullSyncDelete={**LIVE, "maxDeleteFraction": 0}):
        with retention_changed(deployment, fullSyncDelete={"maxDeleteFraction": 1.0}):
            assert deployment.stored["fullSyncDelete"] == {**LIVE, "maxDeleteFraction": 1.0}
        assert deployment.stored["fullSyncDelete"] == {**LIVE, "maxDeleteFraction": 0}
        with retention_values_changed(deployment, mailLogDays=45, fileVersionsKeep=2):
            assert (deployment.stored["mailLogDays"], deployment.stored["fileVersionsKeep"]) == (45, 2)
    assert deployment.stored == before


def test_a_kept_value_is_saved_by_the_test_alone_and_put_back(deployment: _Deployment) -> None:
    before = copy.deepcopy(deployment.stored)
    with retention_values_kept(deployment, "mailLogDays"):
        assert deployment.stored == before  # nothing was saved for the test: its own save has to change the value
        save_retention(deployment, {**without_tasks(before), "mailLogDays": 45})
        assert deployment.stored == {**before, "mailLogDays": 45}  # the sections it did not change are still there
    assert deployment.stored == before
