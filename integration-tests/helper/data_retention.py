"""Changing ``dataRetention`` in the platform settings for one test, and putting it back after.

A save replaces ``dataRetention`` as a whole, so each change sends back what was read with only the given sections
changed. The janitor's purges and the full-sync delete are dry runs by default; a test turns on the one it checks.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

PLATFORM_SETTINGS = "/api/v1/configurationManager/platform/settings"
JANITOR_STATUS = "/api/v1/configurationManager/platform/janitor"

# What the save accepts under dataRetention; the read may carry more (an edition's keys), which are not sent back.
_SECTIONS = ("fullSyncDelete", "indexingOffDeindex", "perUserDisconnectDelete", "vendorRevoke", "tasks")


def read_retention(client: PipeshubClient) -> dict[str, Any]:
    resp = client.request("GET", PLATFORM_SETTINGS)
    assert resp.status_code == 200, f"reading platform settings: {resp.status_code} {resp.text[:300]}"
    return dict(resp.json().get("dataRetention") or {})


def save_retention(client: PipeshubClient, retention: dict[str, Any]) -> Any:
    return client.request("POST", PLATFORM_SETTINGS, json={"dataRetention": retention})


def _sendable(retention: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in retention.items() if k in _SECTIONS or isinstance(v, (int, float))}
    out.pop("tasks", None)
    return out


@contextmanager
def retention_changed(client: PipeshubClient, **sections: dict[str, Any]) -> Iterator[None]:
    """``dataRetention`` with ``sections`` merged in (``tasks`` merged per task) for the block, then as it was."""
    before = read_retention(client)
    after = _sendable(before)
    for name, value in sections.items():
        if name == "tasks":
            after["tasks"] = {**(before.get("tasks") or {}), **value}
        else:
            after[name] = {**(before.get(name) or {}), **value}
    resp = save_retention(client, after)
    assert resp.status_code == 200, f"saving dataRetention: {resp.status_code} {resp.text[:300]}"
    try:
        yield
    finally:
        restore = _sendable(before)
        restore["tasks"] = before.get("tasks") or {}
        save_retention(client, restore)


@contextmanager
def retention_values_changed(client: PipeshubClient, **values: int) -> Iterator[None]:
    """``dataRetention`` with these top-level numbers (``fileVersionsKeep=2``, ...) for the block, then as it was."""
    before = read_retention(client)
    after = {**_sendable(before), "tasks": before.get("tasks") or {}, **values}
    resp = save_retention(client, after)
    assert resp.status_code == 200, f"saving dataRetention {values}: {resp.status_code} {resp.text[:300]}"
    try:
        yield
    finally:
        save_retention(client, {**_sendable(before), "tasks": before.get("tasks") or {}})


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
