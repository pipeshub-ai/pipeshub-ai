"""The alerts can fire only if the watch task is run and the series are served."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from app.connectors.sources.custom_source import watch
from app.plugins import telemetry
from app.plugins.telemetry import custom_source_series
from app.services.janitor.registry import default_tasks
from tests.unit.telemetry.test_ops_exporter import _collector, _text

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_the_janitor_runs_the_watch_task() -> None:
    assert "customSourceWatch" in {task.name for task in default_tasks(None, None)}


def test_the_two_services_that_count_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[str] = []
    monkeypatch.setattr(custom_source_series, "publish", published.append)
    monkeypatch.setattr(telemetry, "get_capability", lambda _: None)
    for service in ("connector_service", "query_service", "indexing_service"):
        telemetry.plugin.register(MagicMock(service_name=service))
    assert published == ["connector", "query"]


def test_what_this_process_counts_is_on_the_metrics_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_METRICS_ENABLED", "true")
    monkeypatch.setenv("PIPESHUB_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(custom_source_series, "_started", None)
    watch.reset()
    watch.search_filter_refused()
    watch.set_gauge(watch.NOT_INDEXED_AGE, 90_000.0, 900)
    assert custom_source_series.publish("connector", interval=3600)
    for _ in range(200):
        if list(tmp_path.rglob("*.json")):
            break
        time.sleep(0.05)
    served = _text(_collector(tmp_path, now=time.time()))
    watch.reset()
    lines = served.splitlines()
    assert f"{watch.FILTER_REFUSED} 1.0" in lines
    assert f"{watch.NOT_INDEXED_AGE} 90000.0" in lines
