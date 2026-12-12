"""The old copy a swap lets go of is released under its virtual record's guard, so a duplicate cannot attach to it in between."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.indexing import vrid_guard
from app.modules.pipeline import leases as leases_mod
from app.modules.pipeline.leases import RecordLeases
from app.modules.transformers.swap_commit import SwapCommitter
from app.modules.transformers.vectorstore import VectorStore, VirtualRecordBusy
from tests.support.lease_fakes import OwnedLeases
from tests.support.vrid_release_world import World

KEY = "record:vrid:org-1:vr-old"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> OwnedLeases:
    env = SimpleNamespace(concurrency_lease_seconds=30.0, record_lease_wait_seconds=0.1)
    monkeypatch.setattr(leases_mod, "messaging_env", env)
    monkeypatch.setattr(vrid_guard, "messaging_env", env)
    monkeypatch.setattr(leases_mod, "_POLL_S", 0.01)
    fake = OwnedLeases()
    leases = RecordLeases()
    leases.bind(fake)
    monkeypatch.setattr(VectorStore, "vrid_leases", leases)
    return fake


def _committer(fake: OwnedLeases) -> tuple[SwapCommitter, list[str]]:
    held: list[str] = []

    async def release(_org: str, _vrid: str) -> str:
        held.append(fake.owner.get(KEY, ""))
        return "deleted"

    orchestrator = SimpleNamespace(graph_provider=AsyncMock(), vector_store=MagicMock(), release_abandoned_virtual_record=release)
    return SwapCommitter(orchestrator), held  # type: ignore[arg-type]


async def test_release_unheld_under_guard(fake: OwnedLeases) -> None:
    committer, held = _committer(fake)

    await committer._release_unheld("org-1", "vr-old")

    assert len(held) == 1 and held[0].startswith("swap-release:vr-old")
    assert fake.owner == {}


async def test_release_unheld_waits_out_an_attach_and_never_runs_without_it(fake: OwnedLeases) -> None:
    committer, held = _committer(fake)
    fake.owner[KEY] = "dedup:rec-2"

    with pytest.raises(VirtualRecordBusy):
        await committer._release_unheld("org-1", "vr-old")

    assert held == []


async def test_an_unheld_copy_is_released_mapping_last(fake: OwnedLeases, monkeypatch: pytest.MonkeyPatch) -> None:
    """The committer already holds the guard when it calls the release: the helper enters it again (no deadlock), and the copy goes points, then content, then the mapping row."""
    import asyncio

    from app.services.vector_db import membership

    monkeypatch.setattr(membership, "EMPTY_CONFIRM_DELAY_SECONDS", 0)
    world = World()
    world.graph.rows["vr-old"] = {"id": "vr-old", "orgId": "org-1"}
    orchestrator = SimpleNamespace(
        graph_provider=world.graph, vector_store=MagicMock(),
        release_abandoned_virtual_record=world.pipeline.release_abandoned_virtual_record,
    )

    await asyncio.wait_for(SwapCommitter(orchestrator)._release_unheld("org-1", "vr-old"), timeout=2)  # type: ignore[arg-type]

    assert world.events == ["points", "blobs", "stage_states", "mapping"]
    assert "vr-old" not in world.graph.rows
    assert fake.owner == {}
