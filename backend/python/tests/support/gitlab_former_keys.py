"""The GitLab connector as it was when a merge request was stored under its bare id, as an issue is.

``former_keys(monkeypatch)`` is a context in which a sync leaves what that version left, for tests that go on from there.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

from app.connectors.sources.gitlab import merge_requests, projects
from app.connectors.sources.gitlab.item_keys import ItemKeys

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

    from app.models.entities import Record


async def _lookup(self: ItemKeys, issue_id: int) -> Record | None:
    return await self.processor.get_record_by_external_id(self.connector_id, str(issue_id))


async def _nothing(self: ItemKeys) -> int:
    return 0


@contextmanager
def former_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as old:
        old.setattr(merge_requests, "merge_request_key", str)
        old.setattr(ItemKeys, "stored_issue", _lookup)
        old.setattr(ItemKeys, "bring_in_line", _nothing)
        old.setattr(projects, "last_sync", lambda time_ms: {"last_sync_time": time_ms})
        yield
