"""The old copy a swap lets go of is released under its virtual record's guard, so a duplicate cannot attach to it in between."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.indexing import vrid_guard
from app.modules.pipeline import leases as leases_mod
from app.modules.pipeline.leases import RecordLeases
from app.modules.transformers import swap_commit
from app.modules.transformers.swap_commit import SwapCommitter
from app.modules.transformers.vectorstore import VectorStore, VirtualRecordBusy
from tests.support.lease_fakes import OwnedLeases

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


def _committer(fake: OwnedLeases, monkeypatch: pytest.MonkeyPatch) -> tuple[SwapCommitter, list[str]]:
    held: list[str] = []

    async def rewrite(*_a: Any, **_k: Any) -> str:  # noqa: ANN401
        held.append(fake.owner.get(KEY, ""))
        return "deleted"

    monkeypatch.setattr(swap_commit, "rewrite_or_delete_virtual_record", rewrite)
    blob = MagicMock()
    blob.delete_storage_docs_for_vrid = AsyncMock(side_effect=lambda *_a: held.append(fake.owner.get(KEY, "")))
    orchestrator = SimpleNamespace(graph_provider=AsyncMock(), vector_store=MagicMock(), blob_storage=blob)
    return SwapCommitter(orchestrator), held  # type: ignore[arg-type]


async def test_release_unheld_under_guard(fake: OwnedLeases, monkeypatch: pytest.MonkeyPatch) -> None:
    committer, held = _committer(fake, monkeypatch)

    await committer._release_unheld("org-1", "vr-old")

    assert len(held) == 2 and all(owner.startswith("swap-release:vr-old") for owner in held)
    assert fake.owner == {}


async def test_release_unheld_waits_out_an_attach_and_never_runs_without_it(fake: OwnedLeases, monkeypatch: pytest.MonkeyPatch) -> None:
    committer, held = _committer(fake, monkeypatch)
    fake.owner[KEY] = "dedup:rec-2"

    with pytest.raises(VirtualRecordBusy):
        await committer._release_unheld("org-1", "vr-old")

    assert held == []
