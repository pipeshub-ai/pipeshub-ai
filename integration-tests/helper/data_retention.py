"""Changing ``dataRetention`` in the platform settings for one test, and putting it back after.

A save replaces ``dataRetention`` as a whole, so each change sends back what was read with only the given settings
changed. The janitor's purges and the full-sync delete are dry runs by default; a test turns on the one it checks.

The settings are the deployment's, and tests of other xdist workers change them at the same time. So a test holds each
setting it changes until it has put it back, reads and saves under one lock, and puts back only what it changed: putting
back everything it had read would turn off a purge that another worker is waiting for.
"""

from __future__ import annotations

import hashlib
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from filelock import FileLock
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

PLATFORM_SETTINGS = "/api/v1/configurationManager/platform/settings"
JANITOR_STATUS = "/api/v1/configurationManager/platform/janitor"

KEEP = object()  # a change that saves nothing itself: the setting is held, and put back after
# What the save accepts under dataRetention; the read may carry more (an edition's keys), which are not sent back.
_SECTIONS = ("fullSyncDelete", "indexingOffDeindex", "perUserDisconnectDelete", "vendorRevoke", "tasks")


def read_retention(client: PipeshubClient) -> dict[str, Any]:
    resp = client.request("GET", PLATFORM_SETTINGS)
    assert resp.status_code == 200, f"reading platform settings: {resp.status_code} {resp.text[:300]}"
    return dict(resp.json().get("dataRetention") or {})


def save_retention(client: PipeshubClient, retention: dict[str, Any]) -> Any:
    return client.request("POST", PLATFORM_SETTINGS, json={"dataRetention": retention})


def without_tasks(retention: dict[str, Any]) -> dict[str, Any]:
    """Everything a save accepts of ``retention`` except the task switches: a save replaces what it is not sent."""
    out = {k: v for k, v in retention.items() if k in _SECTIONS or isinstance(v, (int, float))}
    out.pop("tasks", None)
    return out


def _lock(client: PipeshubClient, name: str) -> FileLock:
    """The lock ``name`` of this deployment, shared by every worker of the run. Reentrant, so blocks can nest."""
    root = Path(tempfile.gettempdir()) / "pipeshub-it-retention"
    root.mkdir(exist_ok=True)
    deployment = hashlib.sha256(client.base_url.encode()).hexdigest()[:12]
    return FileLock(str(root / f"{deployment}-{name}.lock"), is_singleton=True)


def retention_saves_held(client: PipeshubClient) -> FileLock:
    """No other test saves ``dataRetention`` inside this block. Keep it short: every other change waits for it."""
    return _lock(client, "save")


def _read(retention: dict[str, Any], path: tuple[str, ...]) -> Any:  # noqa: ANN401
    parent, key = (retention, path[0]) if len(path) == 1 else (retention.get(path[0]) or {}, path[1])
    return parent.get(key)


def _save_with(client: PipeshubClient, now: dict[str, Any], values: dict[tuple[str, ...], Any]) -> Any:  # noqa: ANN401
    """Saves ``now`` with the setting at each path replaced; ``None`` puts it on its default."""
    body = {**without_tasks(now), "tasks": dict(now.get("tasks") or {})}
    for path, value in values.items():
        parent, key = (body, path[0]) if len(path) == 1 else (body[path[0]], path[1])
        if value is None and path[0] == "tasks":
            parent[key] = {}  # a save merges tasks by name: one left out would keep its stored switches
        elif value is None:
            parent.pop(key, None)
        else:
            parent[key] = value
    return save_retention(client, body)


@contextmanager
def _changed(client: PipeshubClient, changes: dict[tuple[str, ...], Any]) -> Iterator[None]:
    with ExitStack() as held:
        # In one order for every caller, so that two of them never wait for each other.
        for path in sorted(changes):
            held.enter_context(_lock(client, "-".join(path)))
        with retention_saves_held(client):
            now = read_retention(client)
            before = {path: _read(now, path) for path in changes}
            to_save = {
                path: {**(before[path] or {}), **value} if isinstance(value, dict) else value
                for path, value in changes.items() if value is not KEEP
            }
            resp = _save_with(client, now, to_save) if to_save else None
        assert resp is None or resp.status_code == 200, f"saving dataRetention {changes}: {resp.status_code} {resp.text[:300]}"
        try:
            yield
        finally:
            with retention_saves_held(client):
                _save_with(client, read_retention(client), before)


@contextmanager
def retention_changed(client: PipeshubClient, **sections: dict[str, Any]) -> Iterator[None]:
    """``dataRetention`` with ``sections`` merged in (``tasks`` merged per task) for the block, then as it was."""
    changes: dict[tuple[str, ...], Any] = {(name,): value for name, value in sections.items() if name != "tasks"}
    changes.update({("tasks", task): value for task, value in (sections.get("tasks") or {}).items()})
    with _changed(client, changes):
        yield


@contextmanager
def retention_values_kept(client: PipeshubClient, *names: str) -> Iterator[None]:
    """These top-level numbers are this test's to save in the block; after it they are as they were."""
    with _changed(client, {(name,): KEEP for name in names}):
        yield


@contextmanager
def retention_values_changed(client: PipeshubClient, **values: int) -> Iterator[None]:
    """``dataRetention`` with these top-level numbers (``fileVersionsKeep=2``, ...) for the block, then as it was."""
    with _changed(client, {(name,): value for name, value in values.items()}):
        yield


def janitor_task(client: PipeshubClient, name: str) -> dict[str, Any] | None:
    resp = client.request("GET", JANITOR_STATUS)
    assert resp.status_code == 200, f"reading the janitor status: {resp.status_code} {resp.text[:300]}"
    return next((t for t in resp.json().get("tasks") or [] if t.get("name") == name), None)


def wait_for(check: Any, description: str, timeout: float, interval: float = 5) -> Any:  # noqa: ANN401
    """Polls ``check`` until it returns something truthy; fails the test with ``description`` after ``timeout``."""
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out after {timeout}s waiting for {description}"
        time.sleep(interval)
