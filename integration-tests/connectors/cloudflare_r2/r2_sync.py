# pyright: ignore-file

"""Connector settings scoped to one folder, and waiting for a sync, shared by the R2 test modules."""

import time
from typing import Any

from connectors.cloudflare_r2.conftest import r2_bucket, r2_connector_config
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

SYNC_TIMEOUT = 900


def _finished_after(client: PipeshubClient, connector_id: str, since_ms: int) -> dict[str, Any] | None:
    connector = client.get_connector(connector_id)
    finished = connector.get("lastSyncFinishedAtTimestamp") or 0
    return connector if finished > since_ms and connector.get("status") == "IDLE" else None


def wait_for_sync(client: PipeshubClient, connector_id: str, since_ms: int) -> dict[str, Any]:
    deadline = time.monotonic() + SYNC_TIMEOUT
    while time.monotonic() < deadline:
        done = _finished_after(client, connector_id, since_ms)
        if done:
            return done
        time.sleep(5)
    raise TimeoutError(f"no sync of {connector_id} finished within {SYNC_TIMEOUT}s")


def config_for(prefix: str, buckets: list[str] | None = None, jurisdiction: str | None = None, **auth: Any) -> dict[str, Any]:
    """Settings that sync only ``prefix`` of the chosen buckets, with indexing left to manual."""
    config = r2_connector_config(jurisdiction, **auth)
    config["filters"] = {
        "sync": {
            "values": {
                "buckets": {"operator": "in", "value": buckets or [r2_bucket()], "type": "multiselect"},
                "folder_paths": {"operator": "in", "value": [prefix.rstrip("/")], "type": "list"},
            }
        },
        # Sync is under test, not indexing: keep the files off the embedding pipeline.
        "indexing": {"values": {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}},
    }
    return config
