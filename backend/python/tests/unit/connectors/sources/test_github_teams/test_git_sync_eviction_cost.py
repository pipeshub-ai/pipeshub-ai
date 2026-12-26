"""What the delta-run pack eviction costs in graph reads.

After a full sync of N files whose records are still pending indexing, an incremental git-content run reads the stored
statuses of the pack members a page at a time (one read per page), never one read per member."""
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import size_budget
from tests.support.git_sync_rig import make_rig
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [needs_setpriv, pytest.mark.timeout(600)]
N = 1500
PAGE = 500


async def test_pack_eviction_reads_are_paged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = await make_rig(tmp_path, {1: {f"d{i % 9}/f{i}.py": f"{i}\n".encode() * 3 for i in range(N)}})
    try:
        repos = rig.repos()[0]
        g = repos.git
        head = rig.source.head()
        assert await repos._full_sync(rig.source.repo(), head) is True
        g._last_paths[g.key_of(1)] = 1_000_000

        async def git_is_cheaper(*_a: object, **_k: object) -> object:
            return SimpleNamespace(source=SimpleNamespace(value="git"))

        monkeypatch.setattr(g, "_price", git_is_cheaper)
        roomy = size_budget.Budget(10**12, 10**12, 10**12, 10**9)
        monkeypatch.setattr(g, "_measure", lambda sample=False: roomy)
        single = [0]
        real = rig.proc.get_record_by_external_id

        async def counted(*a: object, **k: object) -> object:
            single[0] += 1
            return await real(*a, **k)

        rig.proc.get_record_by_external_id = counted  # type: ignore[method-assign]
        packs = g.content.pack_members(g.key_of(1))
        members = sum(len(p.record_ids) for p in packs)
        # indexing has done everything but the last file of each pack (the worst order for a scan that stops at the first pending)
        last = {p.record_ids[-1] for p in packs}
        for rec in rig.proc.records.values():
            rec.indexing_status = "QUEUED" if getattr(rec, "file_path", None) in last else "COMPLETED"
        per_run = []
        for i in range(3):
            (rig.source.seed / "d0/f0.py").write_bytes(f"edit {i}\n".encode())
            new = rig.source.commit(f"e{i}")
            before, batched_before = single[0], getattr(rig.proc, "batched_reads", 0)
            assert await repos._incremental_sync(rig.source.repo(), head, new) is True
            per_run.append((single[0] - before, getattr(rig.proc, "batched_reads", 0) - batched_before))
            head = new
        assert members >= N
        for one_by_one, pages in per_run:
            assert one_by_one <= 3, f"stored records were read on their own, per member: {per_run} (members={members}; the run reads its one changed record)"
            assert 1 <= pages <= (members // PAGE + 2) * 3, f"pages read per run: {per_run} (members={members})"
    finally:
        try:
            await rig.close()
        finally:
            await rig.host.stop()
