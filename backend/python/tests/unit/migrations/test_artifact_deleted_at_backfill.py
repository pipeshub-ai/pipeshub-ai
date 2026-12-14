"""The artifact deletedAt backfill: discarded artifact records get the timestamp the trash purge selects on."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

from app.migrations import artifact_deleted_at_backfill as mod
from app.migrations.artifact_deleted_at_backfill import (
    MIGRATION_FLAG_KEY,
    run_artifact_deleted_at_backfill,
)

NOW = 1_800_000_000_000


class FakeGraph:
    """Applies the provider's selection rule to in-memory records."""

    def __init__(self, records: dict[str, dict[str, Any]], orgs: tuple[str, ...] = ("org-1",)) -> None:
        self.records = records
        self.orgs = orgs
        self.calls: list[tuple[str, int]] = []

    async def get_all_orgs(self, *, active: bool = True, raise_on_error: bool = False, **_: object) -> list[dict]:
        return [{"_key": o} for o in self.orgs]

    async def backfill_trash_timestamps(
        self, org_id: str, *, record_type: str, reasons: list[str], limit: int = 1000, transaction: str | None = None,
    ) -> int:
        self.calls.append((org_id, limit))
        due = [
            r for r in self.records.values()
            if r.get("orgId") == org_id and r.get("isDeleted") is True and r.get("deletedAtTimestamp") is None
            and r.get("recordType") == record_type and r.get("reason") in reasons
        ][:limit]
        for r in due:
            r["deletedAtTimestamp"] = r.get("updatedAtTimestamp") or NOW
            r["deleteSource"] = "SYSTEM"
        return len(due)


class FakeConfig:
    def __init__(self, flag: dict | None = None) -> None:
        self.kv: dict[str, Any] = {MIGRATION_FLAG_KEY: flag} if flag else {}

    async def get_config(self, key: str, default: Any = None) -> Any:  # noqa: ANN401
        return self.kv.get(key, default)

    async def set_config(self, key: str, value: Any) -> bool:  # noqa: ANN401
        self.kv[key] = value
        return True


def _artifact(reason: str, *, org: str = "org-1", updated: int | None = 100, **extra: object) -> dict[str, Any]:
    return {"orgId": org, "isDeleted": True, "recordType": "ARTIFACT", "reason": reason,
            "updatedAtTimestamp": updated, **extra}


async def test_backfills_only_discarded_artifacts_from_their_update_time() -> None:
    graph = FakeGraph({
        "loser": _artifact("ARTIFACT_CREATE_RACE_LOSER", updated=111),
        "copy": _artifact("ARTIFACT_COPY_FAILED", updated=None),
        "draft": _artifact("ARTIFACT_DRAFT_DISCARDED"),
        "stamped": _artifact("ARTIFACT_COPY_FAILED", deletedAtTimestamp=5),
        "kb-file": {"orgId": "org-1", "isDeleted": True, "recordType": "FILE", "reason": "ARTIFACT_COPY_FAILED"},
        "live": {**_artifact("ARTIFACT_COPY_FAILED"), "isDeleted": False},
    })
    config = FakeConfig()
    with patch.object(mod, "get_epoch_timestamp_in_ms", return_value=NOW):
        result = await run_artifact_deleted_at_backfill(graph, config, logging.getLogger("t"))

    assert result == {"success": True, "stamped": 2}
    assert graph.records["loser"]["deletedAtTimestamp"] == 111
    assert graph.records["copy"]["deletedAtTimestamp"] == NOW
    assert graph.records["loser"]["deleteSource"] == "SYSTEM"
    assert "deletedAtTimestamp" not in graph.records["draft"]
    assert graph.records["stamped"]["deletedAtTimestamp"] == 5
    assert "deletedAtTimestamp" not in graph.records["kb-file"]
    assert "deletedAtTimestamp" not in graph.records["live"]
    assert config.kv[MIGRATION_FLAG_KEY]["done"] is True


async def test_pages_each_org_until_a_short_page() -> None:
    records = {f"r{i}": _artifact("ARTIFACT_COPY_FAILED") for i in range(5)}
    records.update({f"o{i}": _artifact("ARTIFACT_COPY_FAILED", org="org-2") for i in range(2)})
    graph = FakeGraph(records, orgs=("org-1", "org-2"))
    with patch.object(mod, "PAGE", 2):
        result = await run_artifact_deleted_at_backfill(graph, FakeConfig(), logging.getLogger("t"))

    assert result["stamped"] == 7
    assert [c[0] for c in graph.calls] == ["org-1", "org-1", "org-1", "org-2", "org-2"]


async def test_is_idempotent_and_skipped_once_the_flag_is_set() -> None:
    graph = FakeGraph({"copy": _artifact("ARTIFACT_COPY_FAILED")})
    config = FakeConfig()
    await run_artifact_deleted_at_backfill(graph, config, logging.getLogger("t"))
    graph.calls.clear()

    again = await run_artifact_deleted_at_backfill(graph, config, logging.getLogger("t"))

    assert again["skipped"] is True
    assert graph.calls == []


async def test_a_failed_org_leaves_the_flag_unset_for_the_next_start() -> None:
    class Failing(FakeGraph):
        async def backfill_trash_timestamps(self, org_id: str, **kwargs: object) -> int:
            raise RuntimeError("graph down")

    config = FakeConfig()
    result = await run_artifact_deleted_at_backfill(Failing({}), config, logging.getLogger("t"))

    assert result["success"] is False
    assert MIGRATION_FLAG_KEY not in config.kv
