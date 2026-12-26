"""The reuse bump starts detached, with no org bound, and reads one org's files: it binds that org itself."""

from __future__ import annotations

from app.core import org_context
from app.services.paid_cache.bump import BumpEntry, BumpQueue


async def test_the_detached_bump_reads_the_store_inside_the_records_org() -> None:
    seen: list[str | None] = []

    class Store:
        def honours(self, _org_id: str, _capability: str) -> bool:
            return True

        async def fenced(self, _org_id: str, _record_id: str) -> bool:
            seen.append(org_context.bound_org_id())
            return True                         # fenced: the record's bump stops here

    queue = BumpQueue(Store())  # type: ignore[arg-type]
    # offer() starts the worker with spawn_detached, as a cache hit does.
    assert queue.offer(BumpEntry("org-1", "rec-1", "ocr_page/a.json", b"x", "e", 0, None)) == "queued"
    await queue.wait_idle()
    assert seen == ["org-1"]
